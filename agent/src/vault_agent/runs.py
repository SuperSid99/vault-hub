"""Run tokens for the vault MCP service.

When agents run as a separate, low-permission user, they reach the vault through one long-running MCP service
(running as the vault's owner) instead of a server of their own. Every agent run gets a fresh random token:
the service accepts only live tokens, and each token carries that run's rules (normal or apply mode, the notes
an approved suggestion may change) and collects what the run did. The token is deleted when the run ends.

Only a hash of the token is stored, in a folder only the owner can read.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import time
from pathlib import Path

MAX_AGE = 4 * 3600          # a run token is never valid for longer than this, even if a run never finished


def runs_dir(state_dir: Path) -> Path:
    d = Path(state_dir) / "runs"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _file(state_dir: Path, token: str) -> Path:
    return runs_dir(state_dir) / (hashlib.sha256(token.encode()).hexdigest() + ".json")


def start(state_dir: Path, mode: str = "normal", approved: list[str] | None = None) -> str:
    token = secrets.token_urlsafe(32)
    f = _file(state_dir, token)
    f.write_text(json.dumps({"mode": mode, "approved": sorted(set(approved or [])), "created": time.time(),
                             "edited": [], "created_notes": [], "suggested": [], "blocks": 0}))
    os.chmod(f, 0o600)
    return token


def lookup(state_dir: Path, token: str | None) -> dict | None:
    """The run for a token, or None if it is unknown, finished or too old."""
    if not token:
        return None
    f = _file(state_dir, token)
    try:
        run = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if time.time() - run.get("created", 0) > MAX_AGE:
        f.unlink(missing_ok=True)
        return None
    return run


@contextlib.contextmanager
def _locked(state_dir: Path):
    with open(runs_dir(state_dir) / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def record(state_dir: Path, token: str, edited=(), created=(), suggested=(), blocks: int = 0):
    """Add what a tool call did to the run (called by the service after each successful change)."""
    with _locked(state_dir):
        run = lookup(state_dir, token)
        if run is None:
            return
        run["edited"] = sorted(set(run["edited"]) | set(edited))
        run["created_notes"] = sorted(set(run["created_notes"]) | set(created))
        run["suggested"] = run["suggested"] + [s for s in suggested if s not in run["suggested"]]
        run["blocks"] += blocks
        _file(state_dir, token).write_text(json.dumps(run))


def finish(state_dir: Path, token: str) -> dict:
    """End a run: its token stops working. Returns what the run did."""
    with _locked(state_dir):
        run = lookup(state_dir, token) or {}
        _file(state_dir, token).unlink(missing_ok=True)
    return run


def sweep(state_dir: Path):
    """Remove tokens of runs that never finished (e.g. after a crash)."""
    for f in runs_dir(state_dir).glob("*.json"):
        try:
            if time.time() - json.loads(f.read_text()).get("created", 0) > MAX_AGE:
                f.unlink()
        except (OSError, json.JSONDecodeError):
            f.unlink(missing_ok=True)
