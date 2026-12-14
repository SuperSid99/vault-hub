"""The MCP server (how CLI agents reach the vault) and the Claude Code backend, with a fake `claude` binary."""
import asyncio
import json
import os
import stat
import sys
import textwrap

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from vault_agent import backends  # noqa: E402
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
cfg = json.load(open(argv[argv.index("--mcp-config") + 1]))["mcpServers"]["vault"]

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
    env = backends._claude_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env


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
