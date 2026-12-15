"""The MCP server (how CLI agents reach the vault) and the Claude Code backend, with a fake `claude` binary."""
import asyncio
import json
import os
import stat
import sys
import tomllib
from pathlib import Path

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from vault_agent import backends, cli_agents  # noqa: E402
from vault_agent.tools import Vault  # noqa: E402

from conftest import write  # noqa: E402


def server_params(vault, state, mode="normal", approved=()):
    state.mkdir(parents=True, exist_ok=True)
    return StdioServerParameters(command=sys.executable, args=["-m", "vault_agent.mcp_server"], env={
        **os.environ, "VAULT_ROOT": str(vault), "VAULT_AGENT_STATE": str(state), "VAULT_AGENT_MODE": mode,
        "VAULT_AGENT_APPROVED": json.dumps(list(approved)), "VAULT_AGENT_RUNFILE": str(state / "run.json")})


async def session_do(params, fn):
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await fn(s)


def test_mcp_server_exposes_the_vault_tools_with_the_same_rules(vault, tmp_path):
    write(vault, "n.md", "hello\n@agent hi\n")
    state = tmp_path / "state"

    async def go(s):
        names = sorted(t.name for t in (await s.list_tools()).tools)
        ok = await s.call_tool("add_agent_block", {"path": "n.md", "kind": "answer", "title": "Hi",
                                                    "body": "hello back", "after_text": "@agent hi"})
        bad = await s.call_tool("read_note", {"path": "../escape.md"})
        new = await s.call_tool("create_note", {"path": "Elsewhere/x.md", "content": "x"})
        return names, ok, bad, new

    names, ok, bad, new = asyncio.run(session_do(server_params(vault, state), go))
    assert names == ["add_agent_block", "add_suggestion", "append_to_note", "create_note", "edit_note",
                     "list_notes", "read_note", "search_notes"]           # no move_note outside apply mode
    assert not ok.is_error and "> [!agent] Answer · Hi" in (vault / "n.md").read_text()
    assert bad.is_error and "outside the vault" in bad.content[0].text
    assert new.is_error and "inside Agent/" in new.content[0].text
    run = json.loads((state / "run.json").read_text())
    assert run["edited"] == ["n.md"] and run["blocks"] == 1


def test_mcp_server_offers_move_only_in_apply_mode(vault, tmp_path):
    async def names(s):
        return {t.name for t in (await s.list_tools()).tools}
    assert "move_note" in asyncio.run(session_do(server_params(vault, tmp_path / "s", mode="apply"), names))


FAKE_CLAUDE = r'''#!{python}
"""Fake `claude -p`: records how it was called, then acts like a model using the vault over MCP."""
import asyncio, json, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

argv = sys.argv[1:]
task = sys.stdin.read()
open({log!r}, "w").write(json.dumps({{"argv": argv, "task": task}}))
raw = argv[argv.index("--mcp-config") + 1]
cfg = (json.loads(raw) if raw.lstrip().startswith("{{") else json.load(open(raw)))["mcpServers"]["vault"]

async def main():
    p = StdioServerParameters(command=cfg["command"], args=cfg["args"], env=cfg["env"])
    async with stdio_client(p) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await s.call_tool("add_agent_block", {{"path": "n.md", "kind": "todo", "title": "Todos",
                                                   "body": "- [ ] one", "after_text": "@agent todos"}})
asyncio.run(main())
print(json.dumps({{"result": "Added a todo list.", "is_error": False,
                  "usage": {{"input_tokens": 7, "output_tokens": 3}}, "total_cost_usd": 0.0}}))
'''


@pytest.fixture
def fake_claude(tmp_path):
    exe, log = tmp_path / "claude", tmp_path / "claude-call.json"
    exe.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(log)))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return exe, log


def test_claude_code_backend_runs_sandboxed_with_only_vault_tools(vault, tmp_path, fake_claude, monkeypatch):
    exe, log = fake_claude
    write(vault, "n.md", "@agent todos\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    v = Vault(vault, tmp_path / "state")
    res = backends.run({"type": "claude-code", "command": str(exe), "model": "haiku", "effort": "low"},
                       "SYSTEM", "TASK TEXT", v)
    assert res.ok and res.text == "Added a todo list." and res.usage["input"] == 7
    call = json.loads(log.read_text())
    argv = call["argv"]
    assert call["task"] == "TASK TEXT"
    assert argv[argv.index("--tools") + 1] == ""                         # no built-in shell/file/web tools
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--allowedTools") + 1] == "mcp__vault"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--model") + 1] == "haiku" and argv[argv.index("--effort") + 1] == "low"
    assert "> [!agent] Todo · Todos" in (vault / "n.md").read_text()
    assert v.edited == {"n.md"} and v.blocks == 1                       # what the MCP server did is folded back


def test_claude_code_backend_hides_api_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "y")
    env = cli_agents.cli_env("claude-code", {})
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert cli_agents.cli_env("claude-code", {"keep_api_keys": True})["ANTHROPIC_API_KEY"] == "x"


def test_claude_code_backend_reports_missing_install(vault, tmp_path):
    res = backends.run({"type": "claude-code", "command": str(tmp_path / "nope")}, "s", "t", Vault(vault, tmp_path / "s"))
    assert not res.ok and "not installed" in res.error


def test_claude_code_backend_reports_garbage_output(vault, tmp_path):
    exe = tmp_path / "claude"
    exe.write_text("#!/bin/sh\necho 'You have hit your usage limit' >&2\nexit 1\n")
    exe.chmod(0o755)
    res = backends.run({"type": "claude-code", "command": str(exe)}, "s", "t", Vault(vault, tmp_path / "s"))
    assert not res.ok and "usage limit" in res.error


def test_unknown_backend_type(vault, tmp_path):
    res = backends.run({"type": "carrier-pigeon"}, "s", "t", Vault(vault, tmp_path / "s"))
    assert not res.ok and "unknown provider type" in res.error


# --------------------------------------------------------------------------- Codex and Gemini CLIs

FAKE_HEADER = r'''#!{python}
import asyncio, json, os, sys, tomllib
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
argv = sys.argv[1:]
prompt = sys.stdin.read()
open({log!r}, "w").write(json.dumps({{"argv": argv, "prompt": prompt, "cwd": os.getcwd(),
                                     "env_keys": sorted(os.environ)}}))
MODE = {mode!r}

async def use_vault(spec):
    async def work(s):
        await s.initialize()
        r = await s.call_tool("add_agent_block", {{"path": "n.md", "kind": "answer", "title": "Hi",
                                                   "body": "hello", "after_text": "@agent hi"}})
        if r.is_error:
            raise SystemExit("tool failed: " + r.content[0].text)
    url = spec.get("url") or spec.get("httpUrl")
    if url:                                    # the vault service, with this run's token
        from mcp.client.streamable_http import streamable_http_client, create_mcp_http_client
        async with create_mcp_http_client(headers=spec["headers"]) as http:
            async with streamable_http_client(url, http_client=http) as (r, w, *_):
                async with ClientSession(r, w) as s:
                    await work(s)
        return
    p = StdioServerParameters(command=spec["command"], args=spec["args"], env=spec["env"])
    async with stdio_client(p) as (r, w):
        async with ClientSession(r, w) as s:
            await work(s)
'''

FAKE_CODEX = FAKE_HEADER + r'''
over = {{}}
for i, a in enumerate(argv):
    if a == "-c":
        k, v = argv[i + 1].split("=", 1)
        over[k] = tomllib.loads("x = " + v)["x"]
if MODE == "limit":
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "You've hit your usage limit. Try again later."}}}}))
    sys.exit(1)
if "mcp_servers.vault.url" in over:
    tok = os.environ[over["mcp_servers.vault.bearer_token_env_var"]]
    asyncio.run(use_vault({{"url": over["mcp_servers.vault.url"], "headers": {{"Authorization": "Bearer " + tok}}}}))
elif "mcp_servers.vault.command" in over:
    asyncio.run(use_vault({{"command": over["mcp_servers.vault.command"], "args": over["mcp_servers.vault.args"],
                           "env": over["mcp_servers.vault.env"]}}))
open(argv[argv.index("-o") + 1], "w").write("Answered the request.")
print(json.dumps({{"type": "thread.started"}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 11, "output_tokens": 4}}}}))
'''

FAKE_GEMINI = FAKE_HEADER + r'''
settings = json.load(open(os.path.join(os.getcwd(), ".gemini", "settings.json")))
policy = open(argv[argv.index("--admin-policy") + 1]).read()
open({log!r} + ".policy", "w").write(policy)
if MODE == "limit":
    print(json.dumps({{"error": {{"type": "ApiError", "message": "Quota exceeded for quota metric", "code": 429}}}}))
    sys.exit(1)
if "vault" in settings.get("mcpServers", {{}}):
    asyncio.run(use_vault(settings["mcpServers"]["vault"]))
print("Loaded cached credentials.")
print(json.dumps({{"response": "Answered the request.",
                  "stats": {{"models": {{"gemini-x": {{"tokens": {{"prompt": 21, "candidates": 6, "total": 27}}}}}}}}}}))
'''

FAKE_CLAUDE_ANY = FAKE_HEADER + r'''
raw = argv[argv.index("--mcp-config") + 1]
spec = json.loads(raw)["mcpServers"]["vault"]
asyncio.run(use_vault(spec))
print(json.dumps({{"result": "Answered the request.", "is_error": False,
                  "usage": {{"input_tokens": 3, "output_tokens": 2}}}}))
'''


def make_fake(tmp_path, name, body, mode="ok"):
    exe, log = tmp_path / name, tmp_path / f"{name}-call.json"
    exe.write_text(body.format(python=sys.executable, log=str(log), mode=mode))
    exe.chmod(0o755)
    return exe, log


@pytest.fixture
def vault_with_request(vault, tmp_path):
    write(vault, "n.md", "@agent hi\n")
    return Vault(vault, tmp_path / "state")


def test_codex_backend_runs_read_only_with_the_vault_tools(vault_with_request, tmp_path, monkeypatch):
    v = vault_with_request
    exe, log = make_fake(tmp_path, "codex", FAKE_CODEX)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    res = backends.run({"type": "codex", "command": str(exe), "model": "gpt-x", "effort": "high"}, "SYSTEM", "TASK", v)
    assert res.ok and res.text == "Answered the request." and res.usage == {"input": 11, "output": 4}
    call = json.loads(log.read_text())
    argv = call["argv"]
    assert argv[:1] == ["exec"] and argv[-1] == "-"                       # prompt on stdin
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    for flag in ("--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules"):
        assert flag in argv
    assert 'mcp_servers.vault.default_tools_approval_mode="approve"' in argv
    assert argv[argv.index("-m") + 1] == "gpt-x" and 'model_reasoning_effort="high"' in argv
    assert call["prompt"].startswith("# Your instructions\n\nSYSTEM") and call["prompt"].endswith("TASK")
    assert call["cwd"].endswith("codex-work") and "OPENAI_API_KEY" not in call["env_keys"]
    assert "> [!agent] Answer · Hi" in (v.root / "n.md").read_text() and v.blocks == 1


def test_codex_usage_limit_is_unavailable(vault_with_request, tmp_path):
    exe, _ = make_fake(tmp_path, "codex", FAKE_CODEX, mode="limit")
    res = backends.run({"type": "codex", "command": str(exe)}, "s", "t", vault_with_request)
    assert not res.ok and res.kind == "unavailable" and "usage limit" in res.error


def test_gemini_backend_allows_only_the_vault_tools(vault_with_request, tmp_path, monkeypatch):
    v = vault_with_request
    exe, log = make_fake(tmp_path, "gemini", FAKE_GEMINI)
    monkeypatch.setenv("GEMINI_API_KEY", "should-not-leak")
    res = backends.run({"type": "gemini-cli", "command": str(exe), "model": "gemini-x"}, "SYSTEM", "TASK", v)
    assert res.ok and res.text == "Answered the request." and res.usage == {"input": 21, "output": 6}
    call = json.loads(log.read_text())
    argv = call["argv"]
    assert argv[argv.index("-o") + 1] == "json" and "--skip-trust" in argv and "-p" in argv
    assert argv[argv.index("--allowed-mcp-server-names") + 1] == "vault"
    assert argv[argv.index("--admin-policy") + 1] == argv[argv.index("--policy") + 1]
    assert argv[argv.index("-m") + 1] == "gemini-x"
    assert call["cwd"].endswith("gemini-work") and "GEMINI_API_KEY" not in call["env_keys"]
    policy = tomllib.loads(Path(str(log) + ".policy").read_text())
    rules = sorted(policy["rule"], key=lambda r: -r["priority"])
    assert rules[0] == {"toolName": "*", "mcpName": "vault", "decision": "allow", "priority": 999}
    assert all("toolName" in r for r in rules)                           # Gemini CLI rejects rules without it
    assert rules[1]["toolName"] == "*" and rules[1]["decision"] == "deny"
    assert "> [!agent] Answer · Hi" in (v.root / "n.md").read_text() and v.edited == {"n.md"}


def test_gemini_quota_is_unavailable(vault_with_request, tmp_path):
    exe, _ = make_fake(tmp_path, "gemini", FAKE_GEMINI, mode="limit")
    res = backends.run({"type": "gemini-cli", "command": str(exe)}, "s", "t", vault_with_request)
    assert not res.ok and res.kind == "unavailable" and "Quota exceeded" in res.error


def test_triage_through_codex_and_gemini_has_no_vault_tools(tmp_path):
    exe, log = make_fake(tmp_path, "codex", FAKE_CODEX)
    assert backends.ask({"type": "codex", "command": str(exe)}, "small-model", "which size?") == "Answered the request."
    argv = json.loads(log.read_text())["argv"]
    assert not any(a.startswith("mcp_servers.") for a in argv) and argv[argv.index("-m") + 1] == "small-model"
    exe, log = make_fake(tmp_path, "gemini", FAKE_GEMINI)
    assert backends.ask({"type": "gemini-cli", "command": str(exe)}, None, "which size?", tmp_path / "st") == \
        "Answered the request."
    argv = json.loads(log.read_text())["argv"]
    assert argv[argv.index("--allowed-mcp-server-names") + 1] == "none"
    assert 'toolName = "*"' in Path(str(log) + ".policy").read_text()


def test_missing_cli_is_unavailable(vault, tmp_path):
    for kind in ("codex", "gemini-cli", "claude-code"):
        res = backends.run({"type": kind, "command": str(tmp_path / "missing")}, "s", "t", Vault(vault, tmp_path / "s"))
        assert not res.ok and res.kind == "unavailable" and "not installed" in res.error
