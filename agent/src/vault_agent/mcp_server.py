"""MCP server exposing the vault tools to Claude Code, with the same rules as the other backends."""
from __future__ import annotations

import json
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError

from .tools import Vault, call_tool

vault = Vault(os.environ["VAULT_ROOT"], os.environ["VAULT_AGENT_STATE"],
              mode=os.environ.get("VAULT_AGENT_MODE", "normal"),
              approved_paths=json.loads(os.environ.get("VAULT_AGENT_APPROVED", "[]")))
RUN_FILE = Path(os.environ["VAULT_AGENT_RUNFILE"])
server = MCPServer("vault")


def _call(name: str, **args) -> str:
    args = {k: v for k, v in args.items() if v is not None}
    out, err = call_tool(vault, name, args)
    RUN_FILE.write_text(json.dumps({"edited": sorted(vault.edited), "created": sorted(vault.created),
                                    "suggested": vault.suggested, "blocks": vault.blocks}))
    if err:
        raise MCPToolError(out)
    return out


@server.tool()
def list_notes(folder: str | None = None, changed_within_hours: float | None = None) -> str:
    """List notes (path, last modified, size). Optionally only a folder, or only notes changed in the last N hours."""
    return _call("list_notes", folder=folder, changed_within_hours=changed_within_hours)


@server.tool()
def read_note(path: str) -> str:
    """Read a note's full Markdown."""
    return _call("read_note", path=path)


@server.tool()
def search_notes(query: str, is_regex: bool | None = None) -> str:
    """Search all notes line by line (case-insensitive). Returns path:line: text."""
    return _call("search_notes", query=query, is_regex=is_regex)


@server.tool()
def edit_note(path: str, old_text: str, new_text: str) -> str:
    """Small exact edit: replace old_text (must occur exactly once) with new_text. Large rewrites are refused: use add_suggestion."""
    return _call("edit_note", path=path, old_text=old_text, new_text=new_text)


@server.tool()
def add_agent_block(path: str, kind: str, title: str, body: str, after_text: str | None = None) -> str:
    """Add your output to a note as a marked agent callout. kind: note, summary, answer, todo, plan or cleanup.
    after_text: unique piece of the line to insert after (e.g. the @agent request line); omit to append at the end."""
    return _call("add_agent_block", path=path, kind=kind, title=title, body=body, after_text=after_text)


@server.tool()
def create_note(path: str, content: str) -> str:
    """Create a new note. Only allowed inside Agent/."""
    return _call("create_note", path=path, content=content)


@server.tool()
def append_to_note(path: str, content: str) -> str:
    """Append Markdown to a note inside Agent/ (e.g. today's briefing)."""
    return _call("append_to_note", path=path, content=content)


@server.tool()
def add_suggestion(title: str, reason: str, action_type: str, path: str | None = None,
                   new_path: str | None = None, instructions: str | None = None) -> str:
    """Propose a change that needs the owner's approval (move, rename, trash, rewrite, merge, create, other)."""
    return _call("add_suggestion", title=title, reason=reason, action_type=action_type, path=path,
                 new_path=new_path, instructions=instructions)


if vault.mode == "apply":
    @server.tool()
    def move_note(path: str, new_path: str) -> str:
        """Move or rename a note (approved suggestions only). Updates [[wikilinks]]."""
        return _call("move_note", path=path, new_path=new_path)


if __name__ == "__main__":
    server.run()
