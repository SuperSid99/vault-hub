"""Isolation: CLI agents run as another user (a fake sudo here) and reach the vault only through the vault MCP
service with a per-run token."""
import json
import socket
import sys
import threading
import time

import pytest

pytest.importorskip("mcp")
import uvicorn  # noqa: E402

from vault_agent import agent, backends, mcp_server, runs  # noqa: E402
from vault_agent.tools import Vault  # noqa: E402

from conftest import write  # noqa: E402
from test_mcp_and_cli_agents import FAKE_CLAUDE_ANY, FAKE_CODEX, FAKE_GEMINI, make_fake  # noqa: E402

FAKE_SUDO = r'''#!/bin/sh
# Fake sudo: records how it was called, then runs the command as the same user.
# Expected form: sudo -n -u USER -- command...
printf '%s\n' "$@" >> {log}
[ -n "{refuse}" ] && {{ echo "sudo: a password is required" >&2; exit 1; }}
[ "$1" = "-n" ] && [ "$2" = "-u" ] && [ "$4" = "--" ] || {{ echo "bad sudo call" >&2; exit 2; }}
shift 4
exec "$@"
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def service(vault, tmp_path):
    """The real vault MCP service on a free local port."""
    state = tmp_path / "state"
    app, _ = mcp_server.service_app(vault, state)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield type("Svc", (), {"url": f"http://127.0.0.1:{port}/mcp", "state": state})
    server.should_exit = True
    t.join(5)


@pytest.fixture
def iso(tmp_path, service):
    """[isolation] settings with a fake sudo and a fake home for the agent user."""
    home = tmp_path / "runner-home"
    home.mkdir()
    log = tmp_path / "sudo-calls.txt"
    sudo = tmp_path / "sudo"
    sudo.write_text(FAKE_SUDO.format(log=log, refuse=""))
    sudo.chmod(0o755)
    return {"user": "vault-runner", "url": service.url, "sudo": str(sudo), "home": str(home), "_log": log}


def sudo_calls(iso) -> str:
    return iso["_log"].read_text() if iso["_log"].exists() else ""


@pytest.fixture
def v(vault, service):
    write(vault, "n.md", "@agent hi\n")
    return Vault(vault, service.state)


def no_live_tokens(state) -> bool:
    return not list(runs.runs_dir(state).glob("*.json"))


@pytest.mark.parametrize("kind,body,name", [("claude-code", FAKE_CLAUDE_ANY, "claude"), ("codex", FAKE_CODEX, "codex"),
                                            ("gemini-cli", FAKE_GEMINI, "gemini")])
def test_isolated_cli_reaches_the_vault_only_through_the_service(kind, body, name, v, iso, tmp_path, monkeypatch):
    exe, log = make_fake(tmp_path, name, body)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "owner-secret")
    monkeypatch.setenv("SOME_OWNER_SECRET", "owner-secret")
    res = backends.run({"type": kind, "command": str(exe), "isolation": iso}, "SYSTEM", "TASK", v)
    assert res.ok, res.error
    assert "> [!agent] Answer · Hi" in (v.root / "n.md").read_text()
    assert v.edited == {"n.md"} and v.blocks == 1                    # collected by the service, folded back
    call = json.loads(log.read_text())
    assert "owner-secret" not in json.dumps(call)                    # nothing of the owner's environment
    assert not any(k.startswith("SOME_OWNER") for k in call["env_keys"])
    assert call["cwd"].startswith(iso["home"]) and "/work/" in call["cwd"]
    calls = sudo_calls(iso)
    assert calls.startswith("-n\n-u\nvault-runner\n--\nenv\n-i\n")
    assert "VAULT_ROOT" not in calls and "vault_agent.mcp_server" not in calls   # only the service
    assert no_live_tokens(v.state_dir)                               # the run's token is gone


def test_gemini_settings_do_not_keep_the_token(v, iso, tmp_path):
    exe, _ = make_fake(tmp_path, "gemini", FAKE_GEMINI)
    assert backends.run({"type": "gemini-cli", "command": str(exe), "isolation": iso}, "s", "t", v).ok
    settings = tmp_path / "runner-home/work/gemini-work/.gemini/settings.json"
    assert settings.read_text() == "{}"


def test_codex_gets_the_token_by_environment_not_arguments(v, iso, tmp_path):
    exe, log = make_fake(tmp_path, "codex", FAKE_CODEX)
    assert backends.run({"type": "codex", "command": str(exe), "isolation": iso}, "s", "t", v).ok
    call = json.loads(log.read_text())
    assert "VAULT_MCP_TOKEN" in call["env_keys"]
    assert 'mcp_servers.vault.bearer_token_env_var="VAULT_MCP_TOKEN"' in call["argv"]
    assert not any("Bearer" in a for a in call["argv"])


def test_sudo_that_wants_a_password_makes_the_provider_unavailable(v, iso, tmp_path):
    Path = type(tmp_path)
    Path(iso["sudo"]).write_text(FAKE_SUDO.format(log=iso["_log"], refuse="yes"))
    exe, _ = make_fake(tmp_path, "claude", FAKE_CLAUDE_ANY)
    res = backends.run({"type": "claude-code", "command": str(exe), "isolation": iso}, "s", "t", v)
    assert not res.ok and res.kind == "unavailable" and "hub/isolate.sh" in res.error
    assert no_live_tokens(v.state_dir)


def test_cli_missing_for_the_agent_user(v, iso):
    res = backends.run({"type": "codex", "command": "definitely-not-installed-xyz", "isolation": iso}, "s", "t", v)
    assert not res.ok and res.kind == "unavailable" and "not installed for vault-runner" in res.error


def test_a_token_only_works_during_its_run_and_carries_its_rules(v, service):
    import asyncio
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    async def call(token, name, args):
        async with create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client(service.url, http_client=http) as (r, w, *_):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    return await s.call_tool(name, args)

    normal = runs.start(service.state, "normal")
    r = asyncio.run(call(normal, "move_note", {"path": "n.md", "new_path": "m.md"}))
    assert r.is_error and "approved" in r.content[0].text
    r = asyncio.run(call(normal, "read_note", {"path": "../outside.md"}))
    assert r.is_error and "outside the vault" in r.content[0].text
    runs.finish(service.state, normal)
    with pytest.raises(BaseException):
        asyncio.run(call(normal, "read_note", {"path": "n.md"}))     # finished: refused at the door

    apply = runs.start(service.state, "apply", ["n.md", "m.md"])
    r = asyncio.run(call(apply, "move_note", {"path": "n.md", "new_path": "m.md"}))
    assert not r.is_error and (v.root / "m.md").exists()
    runs.finish(service.state, apply)


def test_requests_without_a_live_token_get_401(service):
    import urllib.error
    import urllib.request
    for headers in ({}, {"Authorization": "Bearer made-up"}):
        req = urllib.request.Request(service.url, data=b"{}", method="POST", headers=headers)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 401


def test_old_tokens_expire(tmp_path):
    tok = runs.start(tmp_path, "normal")
    f = next(runs.runs_dir(tmp_path).glob("*.json"))
    data = json.loads(f.read_text())
    data["created"] -= runs.MAX_AGE + 1
    f.write_text(json.dumps(data))
    assert runs.lookup(tmp_path, tok) is None and not f.exists()
    assert oct(runs.runs_dir(tmp_path).stat().st_mode)[-3:] == "700"


def test_status_reports_the_service(env, iso, capsys):
    cfg = env.config / "config.toml"
    cfg.write_text(cfg.read_text() + f'\n[isolation]\nuser = "vault-runner"\nurl = "{iso["url"]}"\n')
    agent.main(["status"])
    assert f"CLI agents run as vault-runner; vault service up at {iso['url']}" in capsys.readouterr().out
    cfg.write_text(cfg.read_text().replace(iso["url"], "http://127.0.0.1:9/mcp"))
    agent.main(["status"])
    assert "NOT REACHABLE" in capsys.readouterr().out


def test_agent_passes_isolation_to_cli_providers(env, iso, tmp_path):
    """End to end through `vault-agent poll`: a request answered by an isolated Claude Code."""
    exe, log = make_fake(tmp_path, "claude", FAKE_CLAUDE_ANY)
    cfg = env.config / "config.toml"
    cfg.write_text(cfg.read_text().replace('provider = "fake"', 'provider = "cc"', 1)
                   + f'\n[providers.cc]\ntype = "claude-code"\ncommand = "{exe}"\n'
                   + f'\n[isolation]\nuser = "vault-runner"\nurl = "{iso["url"]}"\nsudo = "{iso["sudo"]}"\n'
                   + f'home = "{iso["home"]}"\n')
    write(env.vault, "n.md", "@agent hi\n")
    agent.main(["poll"])
    assert "> [!agent] Answer · Hi" in (env.vault / "n.md").read_text()
    assert sudo_calls(iso).startswith("-n\n-u\nvault-runner\n")
