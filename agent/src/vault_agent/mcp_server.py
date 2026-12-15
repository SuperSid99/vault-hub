"""The vault tools as an MCP server, with the same rules as every other backend.

Two ways to run it:

  per run (stdio)   An agent CLI starts it for one run; settings come from environment variables
                    (VAULT_ROOT, VAULT_AGENT_STATE, VAULT_AGENT_MODE, VAULT_AGENT_APPROVED, VAULT_AGENT_RUNFILE).

  service (HTTP)    `python -m vault_agent.mcp_server --http` runs one long-lived server as the vault's owner,
                    on 127.0.0.1 only. Agents running as a separate, low-permission user reach the vault only
                    through it. Every request must carry a live run token (`Authorization: Bearer ...`, see
                    runs.py); the token decides the run's rules and collects what it did.
                    Other apps (Claude Desktop, Cursor, Claude Code on a laptop, ...) can use it too, each with
                    its own device token (clients.py), when it's published on your tailnet (hub/remote-mcp.sh).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError
from mcp.server.transport_security import TransportSecuritySettings

from . import clients, runs
from .tools import Vault, call_tool


def bearer(headers) -> str | None:
    if not headers:
        return None
    for k, v in dict(headers).items():
        if k.lower() == "authorization" and str(v).lower().startswith("bearer "):
            return str(v)[7:].strip()
    return None


class StdioBinding:
    """One run, configured by environment variables; reports what it did in a run file."""

    def __init__(self):
        self.vault = Vault(os.environ["VAULT_ROOT"], os.environ["VAULT_AGENT_STATE"],
                           mode=os.environ.get("VAULT_AGENT_MODE", "normal"),
                           approved_paths=json.loads(os.environ.get("VAULT_AGENT_APPROVED", "[]")))
        self.run_file = Path(os.environ["VAULT_AGENT_RUNFILE"])
        self.apply_tools = self.vault.mode == "apply"

    def call(self, name: str, args: dict, ctx: Context | None) -> tuple[str, bool]:
        out, err = call_tool(self.vault, name, args)
        v = self.vault
        self.run_file.write_text(json.dumps({"edited": sorted(v.edited), "created": sorted(v.created),
                                             "suggested": v.suggested, "blocks": v.blocks}))
        return out, err


class ServiceBinding:
    """Many runs over HTTP, told apart by their run tokens; and devices, by their device tokens."""
    apply_tools = True              # listed for everyone; only works in a run that has an approved suggestion

    def __init__(self, root: Path, state_dir: Path):
        self.root, self.state_dir = Path(root), Path(state_dir)

    def call(self, name: str, args: dict, ctx: Context | None) -> tuple[str, bool]:
        token = bearer(ctx.headers if ctx else None)
        run = runs.lookup(self.state_dir, token)
        if run is None:
            return self.device_call(token, name, args)
        v = Vault(self.root, self.state_dir, mode=run["mode"], approved_paths=run["approved"])
        if name == "move_note" and v.mode != "apply":
            return "move_note only works while carrying out a suggestion the owner approved; use add_suggestion", True
        out, err = call_tool(v, name, args)
        if not err:
            runs.record(self.state_dir, token, edited=v.edited, created=v.created, suggested=v.suggested,
                        blocks=v.blocks)
        return out, err

    def device_call(self, token: str | None, name: str, args: dict) -> tuple[str, bool]:
        device = clients.lookup(self.state_dir, token)
        if device is None:
            return "this token is not valid (any more)", True
        dname, scope = device
        if not clients.allowed(scope, name):
            if name == "move_note":
                out = "moves and renames need the owner's approval: use add_suggestion"
            else:
                out = f"this device ({dname}) has read-only access to the vault"
            clients.log(self.state_dir, dname, name, args, False)
            return out, True
        out, err = call_tool(Vault(self.root, self.state_dir), name, args)
        clients.log(self.state_dir, dname, name, args, not err)
        return out, err


def build(binding) -> MCPServer:
    server = MCPServer("vault")

    def _call(name: str, ctx: Context | None, **args) -> str:
        args = {k: v for k, v in args.items() if v is not None}
        out, err = binding.call(name, args, ctx)
        if err:
            raise MCPToolError(out)
        return out

    @server.tool()
    def list_notes(ctx: Context, folder: str | None = None, changed_within_hours: float | None = None) -> str:
        """List notes (path, last modified, size). Optionally only a folder, or only notes changed in the last N hours."""
        return _call("list_notes", ctx, folder=folder, changed_within_hours=changed_within_hours)

    @server.tool()
    def read_note(ctx: Context, path: str) -> str:
        """Read a note's full Markdown."""
        return _call("read_note", ctx, path=path)

    @server.tool()
    def search_notes(ctx: Context, query: str, is_regex: bool | None = None) -> str:
        """Search all notes line by line (case-insensitive). Returns path:line: text."""
        return _call("search_notes", ctx, query=query, is_regex=is_regex)

    @server.tool()
    def edit_note(ctx: Context, path: str, old_text: str, new_text: str) -> str:
        """Small exact edit: replace old_text (must occur exactly once) with new_text. Large rewrites are refused: use add_suggestion."""
        return _call("edit_note", ctx, path=path, old_text=old_text, new_text=new_text)

    @server.tool()
    def add_agent_block(ctx: Context, path: str, kind: str, title: str, body: str, after_text: str | None = None) -> str:
        """Add your output to a note as a marked agent callout. kind: note, summary, answer, todo, plan or cleanup.
        after_text: unique piece of the line to insert after (e.g. the @agent request line); omit to append at the end."""
        return _call("add_agent_block", ctx, path=path, kind=kind, title=title, body=body, after_text=after_text)

    @server.tool()
    def create_note(ctx: Context, path: str, content: str) -> str:
        """Create a new note. Only allowed inside Agent/."""
        return _call("create_note", ctx, path=path, content=content)

    @server.tool()
    def append_to_note(ctx: Context, path: str, content: str) -> str:
        """Append Markdown to a note inside Agent/ (e.g. today's briefing)."""
        return _call("append_to_note", ctx, path=path, content=content)

    @server.tool()
    def add_suggestion(ctx: Context, title: str, reason: str, action_type: str, path: str | None = None,
                       new_path: str | None = None, instructions: str | None = None) -> str:
        """Propose a change that needs the owner's approval (move, rename, trash, rewrite, merge, create, other)."""
        return _call("add_suggestion", ctx, title=title, reason=reason, action_type=action_type, path=path,
                     new_path=new_path, instructions=instructions)

    if binding.apply_tools:
        @server.tool()
        def move_note(ctx: Context, path: str, new_path: str) -> str:
            """Move or rename a note. Only works while carrying out a suggestion the owner approved. Updates [[wikilinks]]."""
            return _call("move_note", ctx, path=path, new_path=new_path)

    return server


def require_token(app, state_dir: Path):
    """ASGI wrapper: refuse any HTTP request without a live run token or a device token, before MCP sees it."""
    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])}
            token = bearer(headers)
            if runs.lookup(state_dir, token) is None and clients.lookup(state_dir, token) is None:
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body",
                            "body": b"a vault-agent run token or device token is required\n"})
                return
        await app(scope, receive, send)
    return guarded


def security(allow_hosts=()) -> TransportSecuritySettings:
    """Which Host names requests may use. Every request needs a token anyway; this also stops a web page from
    reaching the service by DNS rebinding. "*" turns the Host check off (e.g. behind a proxy you control)."""
    hosts = [h.strip() for h in allow_hosts if h.strip()]
    if "*" in hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    names = ["127.0.0.1", "localhost", "[::1]", *hosts]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[x for n in names for x in (n, n + ":*")],
        allowed_origins=[x for n in names for scheme in ("http", "https") for x in (f"{scheme}://{n}",
                                                                                     f"{scheme}://{n}:*")])


def service_app(root: Path, state_dir: Path, allow_hosts=()):
    runs.sweep(state_dir)
    server = build(ServiceBinding(root, state_dir))
    app = server.streamable_http_app(stateless_http=True, json_response=True, transport_security=security(allow_hosts))
    return require_token(app, state_dir), server


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m vault_agent.mcp_server", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--http", action="store_true", help="run as the long-lived service")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--vault", help="vault folder (default: from config.toml)")
    ap.add_argument("--state", help="state folder (default: the agent's)")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="another host name clients may use, e.g. hub.example.ts.net (repeatable; * for any)")
    args = ap.parse_args(argv)
    if not args.http:
        build(StdioBinding()).run()
        return
    from . import agent
    root = Path(args.vault or agent.load_config()["agent"]["vault"]).expanduser()
    state = Path(args.state) if args.state else agent.STATE_DIR
    if not root.is_dir():
        sys.exit(f"vault {root} not found")
    app, _ = service_app(root, state, args.allow_host)
    import uvicorn                       # the app's own lifespan starts and stops the MCP session manager
    print(f"vault MCP service for {root} on http://{args.host}:{args.port}/mcp", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
