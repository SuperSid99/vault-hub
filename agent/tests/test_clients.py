"""Device tokens: other apps using the vault tools through the service."""
import asyncio
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

pytest.importorskip("mcp")
import uvicorn  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client  # noqa: E402

from vault_agent import agent, clients, mcp_server  # noqa: E402

from conftest import write  # noqa: E402
from test_isolation import free_port  # noqa: E402


def serve(vault, state, allow_hosts=()):
    app, _ = mcp_server.service_app(vault, state, allow_hosts)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    return server, t, f"http://127.0.0.1:{port}/mcp"


@pytest.fixture
def svc(vault, tmp_path):
    state = tmp_path / "state"
    server, t, url = serve(vault, state, ["hub.example.ts.net"])
    yield type("Svc", (), {"url": url, "state": state, "vault": vault})
    server.should_exit = True
    t.join(5)


def call(url, token, name, args, headers=None):
    async def go():
        h = {"Authorization": f"Bearer {token}", **(headers or {})}
        async with create_mcp_http_client(headers=h) as http:
            async with streamable_http_client(url, http_client=http) as (r, w, *_):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    return await s.call_tool(name, args)
    return asyncio.run(go())


def text(r):
    return r.content[0].text


def test_read_only_device_reads_but_cannot_write(svc):
    write(svc.vault, "n.md", "hello world\n")
    tok = clients.add(svc.state, "phone", "read")
    assert "hello world" in text(call(svc.url, tok, "read_note", {"path": "n.md"}))
    assert "n.md" in text(call(svc.url, tok, "search_notes", {"query": "hello"}))
    r = call(svc.url, tok, "edit_note", {"path": "n.md", "old_text": "hello", "new_text": "bye"})
    assert r.is_error and "read-only" in text(r)
    assert (svc.vault / "n.md").read_text() == "hello world\n"
    log = (svc.state / "clients.log").read_text()
    assert "phone  read_note  n.md  ok" in log and "phone  edit_note  n.md  refused" in log


def test_read_write_device_gets_the_guarded_tools(svc):
    write(svc.vault, "n.md", "hello world\n")
    tok = clients.add(svc.state, "laptop")
    assert not call(svc.url, tok, "edit_note", {"path": "n.md", "old_text": "hello", "new_text": "hi"}).is_error
    assert (svc.vault / "n.md").read_text().endswith("hi world\n")
    r = call(svc.url, tok, "create_note", {"path": "elsewhere.md", "content": "x"})
    assert r.is_error and not (svc.vault / "elsewhere.md").exists()          # same rules: new notes only in Agent/
    r = call(svc.url, tok, "move_note", {"path": "n.md", "new_path": "m.md"})
    assert r.is_error and "add_suggestion" in text(r)
    r = call(svc.url, tok, "read_note", {"path": "../../etc/passwd"})
    assert r.is_error


def test_removed_or_made_up_tokens_are_refused(svc):
    tok = clients.add(svc.state, "old-laptop")
    assert clients.remove(svc.state, "old-laptop")
    for bad in (tok, "vh_made-up", ""):
        req = urllib.request.Request(svc.url, data=b"{}", method="POST", headers={"Authorization": f"Bearer {bad}"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 401


def test_only_known_host_names_are_answered(svc):
    tok = clients.add(svc.state, "laptop", "read")
    write(svc.vault, "n.md", "x\n")
    assert not call(svc.url, tok, "read_note", {"path": "n.md"}, {"Host": "hub.example.ts.net"}).is_error
    with pytest.raises(BaseException):
        call(svc.url, tok, "read_note", {"path": "n.md"}, {"Host": "evil.example.com"})


def test_tokens_are_stored_only_as_hashes(tmp_path):
    tok = clients.add(tmp_path, "laptop")
    raw = (tmp_path / "clients.json").read_text()
    assert tok not in raw and json.loads(raw)["laptop"]["scope"] == "write"
    assert oct((tmp_path / "clients.json").stat().st_mode)[-3:] == "600"
    assert clients.lookup(tmp_path, tok) == ("laptop", "write")
    with pytest.raises(ValueError):
        clients.add(tmp_path, "laptop")                                    # no silent replacement


def test_client_cli(env, capsys):
    cfg = env.config / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[remote]\nurl = "https://hub.example.ts.net:8443/mcp"\n')
    agent.main(["client", "add", "laptop", "--read-only"])
    out = capsys.readouterr().out
    tok = next(w for w in out.split() if w.startswith("vh_"))
    assert "https://hub.example.ts.net:8443/mcp" in out and "mcp-remote" in out and "claude mcp add" in out
    assert clients.lookup(env.state, tok) == ("laptop", "read")
    agent.main(["client", "list"])
    assert "laptop: read-only" in capsys.readouterr().out
    agent.main(["client", "remove", "laptop"])
    assert clients.lookup(env.state, tok) is None
