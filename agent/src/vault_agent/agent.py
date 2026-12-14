"""vault-agent: personal assistant for the Obsidian vault.

  vault-agent daily            run the daily routine (Agent/Routines/Daily.md)
  vault-agent routine NAME     run any routine in Agent/Routines/
  vault-agent poll             handle pending @agent requests and approved suggestions (cheap when idle)
  vault-agent ask "TEXT"       one-off request from the terminal
  vault-agent status           show config and pending work
  vault-agent init --vault DIR set up a vault (Agent/ folder, CLAUDE.md, style) and a config file;
                               never overwrites anything that exists
Add --provider NAME to any command to override the configured model provider.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import yaml

from . import backends, setup
from .tools import AGENT_DIR, SUGGESTIONS_NOTE, Vault, is_agent_owned, now, stamp

CONFIG_DIR = Path(os.environ.get("VAULT_AGENT_CONFIG", Path.home() / ".config/vault-agent"))
STATE_DIR = Path(os.environ.get("VAULT_AGENT_STATE", Path.home() / ".local/state/vault-agent"))
SETTLE_SECONDS = 60          # don't act on a note that changed in the last minute (you may still be typing)
MAX_ATTEMPTS = 2
REQ_RE = re.compile(r"(?<![\w/@])@agent\b[:,]?\s*(.*)$", re.I)
APPROVE_RE = re.compile(r"^(\s*>?\s*-\s*\[[xX]\]\s*Approve\s+(S\d{8}-\d+))\s*$")

SYSTEM_PROMPT = """You are the owner's personal assistant, working inside their Obsidian vault on an \
always-on machine. The vault syncs live to their laptop, phone and tablet, so every change you make shows up there \
within seconds. You can only act through the vault tools you are given.

# The owner's rules for this vault (from CLAUDE.md)
{claude_md}

# How your work is marked (the owner relies on this)
- Everything you write into the owner's notes goes in through add_agent_block, which wraps it in a \
`> [!agent]` callout with a timestamp. Never imitate that callout or hand-write agent markers with edit_note.
- edit_note is for small fixes to the owner's own text: formatting, broken Markdown, list or heading syntax, \
typos, consistent tags. Every note you edit is stamped `agent_edited` automatically, and every run is a separate \
git commit the owner can review or undo.
- New notes can only be created inside {agent_dir}/ (briefings, plans, summaries).

# Edit directly vs. suggest
Do directly: formatting and cleanup fixes; adding summaries, answers, todos and plans as agent blocks; \
answering @agent requests; writing briefings in {agent_dir}/.
Suggest with add_suggestion instead, and do not do it yourself: moving, renaming, merging, splitting or trashing \
notes; rewriting or reorganising the owner's wording; changing existing frontmatter values; creating notes \
outside {agent_dir}/; anything you are unsure about.

# Style
Be concise and concrete. Use Obsidian Markdown ([[wikilinks]] to existing notes, - [ ] for todos). \
Don't invent facts about the owner; if a question needs information the vault doesn't have, say what is missing. \
Leave notes you have nothing useful to add to alone. When you finish, reply with a 1-3 line plain-text summary \
of what you did."""


# --------------------------------------------------------------------------- config & state

def load_config() -> dict:
    cfg_file = CONFIG_DIR / "config.toml"
    if not cfg_file.exists():
        sys.exit(f"missing {cfg_file}")
    cfg = tomllib.loads(cfg_file.read_text())
    secrets = CONFIG_DIR / "secrets.env"
    if secrets.exists():
        for line in secrets.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if v.strip():
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return cfg


def provider_cfg(cfg: dict, name: str | None) -> tuple[str, dict]:
    name = name or os.environ.get("VAULT_AGENT_PROVIDER") or cfg["agent"]["provider"]
    providers = cfg.get("providers", {})
    if name not in providers:
        sys.exit(f"provider {name!r} is not in config.toml (have: {', '.join(providers)})")
    return name, providers[name]


def load_json(name: str) -> dict:
    f = STATE_DIR / name
    return json.loads(f.read_text()) if f.exists() else {}


def save_json(name: str, data: dict):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / name).write_text(json.dumps(data, indent=2))


@contextlib.contextmanager
def run_lock(wait: bool):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "lock", "w") as fh:
        deadline = time.time() + (900 if wait else 0)
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    print("another agent run is in progress; skipping")
                    sys.exit(0)
                time.sleep(10)
        yield


# --------------------------------------------------------------------------- git & log

def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def git_commit(root: Path, message: str) -> str:
    if not (root / ".git").exists():
        return ""
    git(root, "add", "-A")
    if git(root, "diff", "--cached", "--quiet").returncode == 0:
        return ""
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "--short", "HEAD").stdout.strip()


def git_push(root: Path):
    if git(root, "remote").stdout.strip():
        git(root, "push", "-q", "origin", "HEAD")


def activity(root: Path, line: str):
    f = root / AGENT_DIR / "Activity.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    if not f.exists():
        f.write_text("---\ntags: [agent]\n---\n# Agent activity\n\nEvery agent run, newest at the bottom. "
                     "Each run is also its own git commit.\n\n", encoding="utf-8")
    with f.open("a", encoding="utf-8") as fh:
        fh.write(f"- {stamp()} · {line}\n")


TIERS = ("haiku", "sonnet", "opus")
NO_ESCALATE = ("authentication", "rate limit", "usage limit", "not installed", "declined")


def tier_model(pcfg: dict, tier: str | None) -> str | None:
    """Model name for a tier on this provider, or None if the provider doesn't do tiers (e.g. Ollama)."""
    models = pcfg.get("models", {})
    return models.get(tier) if tier else None


def triage(cfg: dict, pcfg: dict, request: str, context: str) -> tuple[str, str]:
    """Ask the cheapest model which tier this request needs. Returns (tier, reason)."""
    default = cfg.get("routing", {}).get("default", "sonnet")
    if not pcfg.get("models"):
        return default, "provider has no model tiers"
    prompt = ("You route requests for a note-taking assistant to the cheapest model that will do them well.\n"
              "haiku: mechanical work (formatting, extracting, short factual lookups, simple lists).\n"
              "sonnet: most work (summaries, todos, organising, ordinary questions, rewriting a paragraph).\n"
              "opus: hard work (multi-step reasoning, planning and strategy, synthesis across many notes, "
              "careful writing, ambiguous or high-stakes questions).\n"
              f"Context: {context}\nRequest: {request}\n\n"
              "Reply with one word (haiku, sonnet or opus), then ' - ' and a reason of at most 8 words.")
    out = backends.ask(pcfg, tier_model(pcfg, "haiku"), prompt)
    m = re.match(r"\W*(haiku|sonnet|opus)\b\W*(.*)", out.strip(), re.I | re.S)
    if not m:
        return default, f"triage unclear ({out[:40]!r}), using default"
    return m.group(1).lower(), m.group(2).strip().splitlines()[0][:80] if m.group(2).strip() else "triage"


def execute(cfg: dict, provider: str | None, trigger: str, task: str, vault: Vault,
            tier: str | None = None, why: str = "") -> backends.RunResult:
    """Run one task with git snapshots before and after, and an Activity.md entry.
    tier picks the model (haiku/sonnet/opus) on providers that define `models`; a failed run is retried
    once on the next tier up."""
    root = vault.root
    git_commit(root, f"snapshot before agent {trigger}")
    pname, pcfg = provider_cfg(cfg, provider)
    claude_md = (root / "CLAUDE.md").read_text(encoding="utf-8") if (root / "CLAUDE.md").exists() else ""
    system = SYSTEM_PROMPT.format(claude_md=claude_md.strip(), agent_dir=AGENT_DIR)
    escalate = cfg.get("routing", {}).get("escalate_on_failure", True)
    while True:
        run_cfg = dict(pcfg)
        if tier_model(pcfg, tier):
            run_cfg["model"] = tier_model(pcfg, tier)
        print(f"[{stamp()}] {trigger} via {pname}/{run_cfg.get('model', '?')} ({tier or 'fixed'}: {why or '-'})")
        t0 = time.time()
        res = backends.run(run_cfg, system, task, vault)
        secs = int(time.time() - t0)
        status = "ok" if res.ok else f"FAILED: {res.error}"
        changes = f"edited {len(vault.edited)}, created {len(vault.created)}, blocks {vault.blocks}, suggestions {len(vault.suggested)}"
        tokens = f"{res.usage.get('input', 0)}+{res.usage.get('output', 0)} tok" if res.usage else ""
        summary = (res.text or res.error or "").strip().splitlines()[0][:160] if (res.text or res.error) else ""
        touched = sorted(vault.edited | vault.created)
        links = ", ".join(f"[[{t[:-3] if t.endswith('.md') else t}]]" for t in touched[:8])
        model_note = f"{pname}/{res.model or run_cfg.get('model', '?')}" + (f" ({why})" if why else "")
        activity(root, f"**{trigger}** · {model_note} · {status} · {changes} · {tokens} · {secs}s"
                       + (f" · {links}" if links else "") + (f"\n  - {summary}" if summary else ""))
        sha = git_commit(root, f"agent({trigger}): {summary or status}"[:200])
        print(f"  {status}; {changes}; {tokens}; commit {sha or '-'}\n  {res.text[:500]}")
        nxt = TIERS[TIERS.index(tier) + 1] if tier in TIERS[:-1] else None
        if res.ok or not escalate or not nxt or not tier_model(pcfg, nxt) \
                or any(s in res.error.lower() for s in NO_ESCALATE):
            break
        tier, why = nxt, f"retry on a bigger model after: {res.error[:60]}"
    git_push(root)
    return res


# --------------------------------------------------------------------------- @agent requests

def strip_inline_code(line: str) -> str:
    return re.sub(r"`[^`]*`", "", line)


def find_requests(vault: Vault, settle: float = SETTLE_SECONDS, only: str | None = None) -> tuple[dict[str, list], int]:
    pending: dict[str, list] = {}
    settling = 0
    for p, r in vault.iter_notes():
        if is_agent_owned(r) or (only and r != only):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if "@agent" not in text.lower():
            continue
        lines = text.splitlines()
        in_code = False
        found = []
        for i, line in enumerate(lines):
            s = line.strip()
            if s.startswith("```"):
                in_code = not in_code
                continue
            if in_code or s.startswith(">"):
                continue
            m = REQ_RE.search(strip_inline_code(line))
            if not m:
                continue
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and lines[j].lstrip().startswith("> [!agent"):
                continue          # already answered
            found.append({"line": i + 1, "text": s, "request": m.group(1).strip()})
        if found:
            if time.time() - p.stat().st_mtime < settle:
                settling += 1
            else:
                pending[r] = found
    return pending, settling


def skill_text(root: Path, name: str) -> str | None:
    d = root / AGENT_DIR / "Skills"
    for f in d.glob("*.md"):
        if f.stem.lower() == name.lower():
            return f.read_text(encoding="utf-8")
    return None


def split_frontmatter(text: str) -> tuple[dict, str]:
    m = re.match(r"\A---\n(.*?)\n---\n?", text, re.S)
    if not m:
        return {}, text
    try:
        return (yaml.safe_load(m.group(1)) or {}), text[m.end():]
    except yaml.YAMLError:
        return {}, text[m.end():]


def req_key(path: str, text: str) -> str:
    return hashlib.sha1(f"{path}\n{text}".encode()).hexdigest()[:16]


def handle_requests(cfg: dict, provider: str | None, pending: dict[str, list]):
    root = Path(cfg["agent"]["vault"]).expanduser()
    attempts = load_json("attempts.json")
    for path, reqs in pending.items():
        reqs = [q for q in reqs if attempts.get(req_key(path, q["text"]), 0) < MAX_ATTEMPTS]
        if not reqs:
            continue
        chosen_provider = provider
        blocks = []
        tiers: list[tuple[str, str]] = []          # (tier, reason) per request; the note gets the biggest
        note_words = len((root / path).read_text(encoding="utf-8", errors="replace").split())
        for q in reqs:
            req = q["request"]
            sk = ""
            forced = re.match(r"\(?(haiku|sonnet|opus)\)?[:\s]\s*(.*)", req, re.I)
            if forced:                              # "@agent opus: ..." picks the model yourself
                tiers.append((forced.group(1).lower(), "you asked for it"))
                req = forced.group(2)
            if req.startswith("/"):
                name, _, rest = req[1:].partition(" ")
                body = skill_text(root, name)
                if body is None:
                    names = sorted(f.stem for f in (root / AGENT_DIR / "Skills").glob("*.md"))
                    sk = f"(There is no skill called /{name}. Tell the owner, and list the skills: {', '.join(names)}.)"
                    tiers.append(("haiku", "unknown skill"))
                else:
                    fm, instructions = split_frontmatter(body)
                    chosen_provider = chosen_provider or fm.get("provider")
                    if not forced:
                        tiers.append((str(fm.get("model", "sonnet")).lower(), f"/{name} skill default"))
                    sk = f"Skill /{name}: follow these instructions:\n{instructions.strip()}\nExtra input: {rest or '(none)'}"
            elif not forced:
                _, pc = provider_cfg(cfg, chosen_provider)
                tiers.append(triage(cfg, pc, req, f"request left in a note of {note_words} words"))
            blocks.append(f"- line {q['line']}: `{q['text']}`\n  {sk}".rstrip())
        tiers = [(t, w) for t, w in tiers if t in TIERS] or [("sonnet", "default")]
        tier, why = max(tiers, key=lambda tw: TIERS.index(tw[0]))
        task = (f"Today is {now():%A %Y-%m-%d %H:%M}.\n\nThe owner left these @agent requests in the note "
                f"`{path}`:\n\n" + "\n".join(blocks) + "\n\nRead the note first. Handle each request. For each one, "
                "put your response directly under its line with add_agent_block, passing the request line as "
                "after_text (a request is only marked done once a callout sits right under it). Do any edits the "
                "request asks for, following the edit-vs-suggest rules.")
        vault = Vault(root, STATE_DIR)
        res = execute(cfg, chosen_provider, f"request in {path}", task, vault, tier=tier, why=why)
        still = find_requests(vault, settle=-1, only=path)[0].get(path, [])
        for q in reqs:
            k = req_key(path, q["text"])
            if any(s["text"] == q["text"] for s in still):
                attempts[k] = attempts.get(k, 0) + 1
                if attempts[k] >= MAX_ATTEMPTS:      # stop retrying: mark it so it isn't picked up forever
                    with contextlib.suppress(Exception):
                        vault.add_agent_block(path, "note", "Couldn't complete this request",
                                              f"I tried {MAX_ATTEMPTS} times and gave up. {res.error or ''}\n"
                                              "Edit the request line to make me try again.", after_text=q["text"])
                        git_commit(root, f"agent: gave up on a request in {path}")
            else:
                attempts.pop(k, None)
        save_json("attempts.json", attempts)


# --------------------------------------------------------------------------- approved suggestions

def handle_suggestions(cfg: dict, provider: str | None) -> int:
    root = Path(cfg["agent"]["vault"]).expanduser()
    note = root / SUGGESTIONS_NOTE
    if not note.exists():
        return 0
    data = load_json("suggestions.json")
    lines = note.read_text(encoding="utf-8").splitlines()
    todo = []
    for i, line in enumerate(lines):
        m = APPROVE_RE.match(line)
        if m and data.get(m.group(2), {}).get("status") == "pending":
            todo.append((i, m.group(2)))
    for i, sid in todo:
        s = data[sid]
        vault = Vault(root, STATE_DIR, mode="apply", approved_paths=[s.get("path", ""), s.get("new_path", "")])
        try:
            if s["action_type"] in ("move", "rename"):
                git_commit(root, f"snapshot before agent applies {sid}")
                result = vault.move_note(s["path"], s["new_path"])
                activity(root, f"**applied {sid}** · {result}")
                ok = True
            elif s["action_type"] == "trash":
                git_commit(root, f"snapshot before agent applies {sid}")
                result = vault.trash_note(s["path"])
                activity(root, f"**applied {sid}** · {result}")
                ok = True
            else:
                task = (f"Today is {now():%A %Y-%m-%d}. The owner approved suggestion {sid}: carry it out now.\n\n"
                        f"Title: {s['title']}\nAction: {s['action_type']}\nNote: {s.get('path')}\n"
                        f"New path: {s.get('new_path')}\nReason: {s['reason']}\nInstructions: {s.get('instructions')}\n\n"
                        "For this approved change you may rewrite the named note(s) and create the named new note.")
                res = execute(cfg, provider, f"apply {sid}", task, vault, tier="sonnet", why="approved change")
                ok, result = res.ok, (res.text or res.error)[:200]
        except Exception as e:  # noqa: BLE001 - record any failure on the suggestion itself
            ok, result = False, str(e)
        s["status"] = "applied" if ok else "failed"
        s["result"] = result
        lines[i] = f"{lines[i]} — {'✅ applied' if ok else '⚠️ failed'} {stamp()}: {result}"
        note.write_text("\n".join(lines) + "\n", encoding="utf-8")
        save_json("suggestions.json", data)
        git_commit(root, f"agent: {'applied' if ok else 'failed'} suggestion {sid}")
    if todo:
        git_push(root)
    return len(todo)


# --------------------------------------------------------------------------- routines

def run_routine(cfg: dict, provider: str | None, name: str, force: bool = False):
    root = Path(cfg["agent"]["vault"]).expanduser()
    f = root / AGENT_DIR / "Routines" / f"{name}.md"
    if not f.exists():
        sys.exit(f"no routine {f}")
    fm, instructions = split_frontmatter(f.read_text(encoding="utf-8"))
    state = load_json("routines.json")
    last = state.get(name)
    vault = Vault(root, STATE_DIR)
    since_h = None
    if last:
        since_h = max((time.time() - last) / 3600, 0.1)
    changed = [r for p, r in vault.iter_notes() if not is_agent_owned(r)
               and (not last or p.stat().st_mtime > last)]
    if not changed and not force:
        print(f"{name}: nothing changed since the last run; skipping")
        activity(root, f"**{name}** · skipped, nothing changed")
        state[name] = time.time()
        save_json("routines.json", state)
        return
    today = now().strftime("%Y-%m-%d")
    task = (f"Today is {now():%A %Y-%m-%d %H:%M}. Run the routine `{name}`.\n\n"
            f"Notes changed since the last run ({'last run ' + dt.datetime.fromtimestamp(last).strftime('%Y-%m-%d %H:%M') if last else 'first run'}):\n"
            + "\n".join(f"- {c}" for c in changed[:200])
            + ("\n- ... (more; use list_notes)" if len(changed) > 200 else "")
            + f"\n\nToday's briefing note: {AGENT_DIR}/Daily/{today}.md (create it; if it exists, append to it).\n"
            f"Pending suggestions you made earlier are in {SUGGESTIONS_NOTE}; don't repeat them.\n\n"
            f"Routine instructions:\n{instructions.strip()}")
    rcfg = cfg.get("routing", {})
    big = int(rcfg.get("routine_big_after_notes", 15))
    if fm.get("model"):
        tier, why = str(fm["model"]).lower(), "set in the routine"
    elif len(changed) > big:
        tier, why = "opus", f"{len(changed)} notes changed (more than {big})"
    else:
        tier, why = rcfg.get("routine", "sonnet"), f"{len(changed)} notes changed"
    res = execute(cfg, provider or fm.get("provider"), name.lower(), task, vault, tier=tier, why=why)
    if res.ok:
        state[name] = time.time()
        save_json("routines.json", state)


# --------------------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(prog="vault-agent", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", help="override the configured provider for this run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daily")
    r = sub.add_parser("routine"); r.add_argument("name"); r.add_argument("--force", action="store_true")
    sub.add_parser("poll")
    a = sub.add_parser("ask"); a.add_argument("text")
    sub.add_parser("status")
    i = sub.add_parser("init", help="set up a vault and a config file")
    i.add_argument("--vault", required=True, help="path to the Obsidian vault")
    i.add_argument("--provider", dest="init_provider", default="claude-login",
                   help="default provider to write into a new config (default: claude-login)")
    args = ap.parse_args(argv)
    if args.cmd == "init":
        setup.init(Path(args.vault).expanduser(), CONFIG_DIR, args.init_provider)
        return
    cfg = load_config()
    root = Path(cfg["agent"]["vault"]).expanduser()
    marker = cfg["agent"].get("require_marker", "")
    if not root.is_dir() or (marker and not (root / marker).exists()):
        # guards against an unmounted drive: an empty mount point looks like an empty vault
        sys.exit(f"vault {root} not mounted/available" + (f" (no {marker})" if marker else ""))

    if args.cmd == "status":
        pname, pcfg = provider_cfg(cfg, args.provider)
        pending, settling = find_requests(Vault(root, STATE_DIR))
        print(f"vault: {root}\nprovider: {pname} ({pcfg.get('type')}, {pcfg.get('model', '')})")
        print(f"pending @agent requests: {sum(map(len, pending.values()))} in {len(pending)} notes; {settling} notes still being edited")
        for k, v in load_json("routines.json").items():
            print(f"routine {k}: last run {dt.datetime.fromtimestamp(v):%Y-%m-%d %H:%M}")
        sug = load_json("suggestions.json")
        print(f"suggestions: {sum(1 for s in sug.values() if s['status'] == 'pending')} pending, {len(sug)} total")
        return

    if args.cmd == "poll":
        pending, _ = find_requests(Vault(root, STATE_DIR))
        note = root / SUGGESTIONS_NOTE
        has_approved = note.exists() and any(APPROVE_RE.match(l) for l in note.read_text(encoding="utf-8").splitlines())
        if not pending and not has_approved:
            return                                        # idle: no model call, no lock, nothing logged
        with run_lock(wait=False):
            handle_suggestions(cfg, args.provider)
            handle_requests(cfg, args.provider, pending)
        return

    with run_lock(wait=True):
        if args.cmd == "daily":
            run_routine(cfg, args.provider, "Daily")
        elif args.cmd == "routine":
            run_routine(cfg, args.provider, args.name, force=args.force)
        elif args.cmd == "ask":
            vault = Vault(root, STATE_DIR)
            tier, why = triage(cfg, provider_cfg(cfg, args.provider)[1], args.text, "asked from the terminal")
            execute(cfg, args.provider, "ask", f"Today is {now():%A %Y-%m-%d %H:%M}. Request from the owner "
                    f"(terminal): {args.text}\nIf you produce something worth keeping, put it in a note under "
                    f"{AGENT_DIR}/; otherwise just answer.", vault, tier=tier, why=why)


if __name__ == "__main__":
    main()
