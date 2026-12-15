"""Device tokens: other apps (Claude Desktop, Claude Code on a laptop, Cursor, ...) using the vault tools.

Each device gets its own long-lived token, made with `vault-agent client add NAME`, and shown once. Only a hash
is kept. A token is either read-only (list, read, search) or read-write (also the guarded write tools; moves and
renames still need an approved suggestion). Remove a device's access any time with `vault-agent client remove`.
What each device did is logged in clients.log in the agent's state folder.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import secrets
import time
from contextlib import contextmanager
from pathlib import Path

PREFIX = "vh_"
READ_TOOLS = {"list_notes", "read_note", "search_notes"}
WRITE_TOOLS = {"edit_note", "add_agent_block", "create_note", "append_to_note", "add_suggestion"}
_TOUCH_EVERY = 300          # seconds between last_used updates


def _file(state_dir: Path) -> Path:
    return Path(state_dir) / "clients.json"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@contextmanager
def _locked(state_dir: Path):
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    with open(Path(state_dir) / "clients.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def load(state_dir: Path) -> dict:
    f = _file(state_dir)
    try:
        return json.loads(f.read_text()) if f.exists() else {}
    except json.JSONDecodeError:
        return {}


def _save(state_dir: Path, data: dict):
    f = _file(state_dir)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.chmod(0o600)
    tmp.replace(f)


def add(state_dir: Path, name: str, scope: str = "write") -> str:
    if scope not in ("read", "write"):
        raise ValueError("scope is read or write")
    name = name.strip()
    if not name or len(name) > 60:
        raise ValueError("give the device a short name, e.g. laptop or claude-desktop")
    token = PREFIX + secrets.token_urlsafe(32)
    with _locked(state_dir):
        data = load(state_dir)
        if name in data:
            raise ValueError(f"there's already a device called {name!r}: remove it first to make a new token")
        data[name] = {"hash": _hash(token), "scope": scope, "created": int(time.time()), "last_used": None}
        _save(state_dir, data)
    return token


def remove(state_dir: Path, name: str) -> bool:
    with _locked(state_dir):
        data = load(state_dir)
        if name not in data:
            return False
        del data[name]
        _save(state_dir, data)
    return True


def lookup(state_dir: Path, token: str | None) -> tuple[str, str] | None:
    """(name, scope) for a valid device token, else None."""
    if not token or not token.startswith(PREFIX):
        return None
    h = _hash(token)
    for name, c in load(state_dir).items():
        if secrets.compare_digest(c.get("hash", ""), h):
            if not c.get("last_used") or time.time() - c["last_used"] > _TOUCH_EVERY:
                with _locked(state_dir):
                    data = load(state_dir)
                    if name in data:
                        data[name]["last_used"] = int(time.time())
                        _save(state_dir, data)
            return name, c.get("scope", "read")
    return None


def allowed(scope: str, tool: str) -> bool:
    return tool in READ_TOOLS or (scope == "write" and tool in WRITE_TOOLS)


def log(state_dir: Path, name: str, tool: str, args: dict, ok: bool):
    where = args.get("path") or args.get("folder") or args.get("query") or ""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {name}  {tool}  {str(where)[:120]}  {'ok' if ok else 'refused'}\n"
    with open(Path(state_dir) / "clients.log", "a") as f:
        f.write(line)
