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

from . import backends, cli_agents, setup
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


TIERS = ("small", "medium", "large")
TIER_ALIASES = {"haiku": "small", "sonnet": "medium", "opus": "large", "low": "small", "high": "large"}
TIER_WORDS = "small|medium|large|haiku|sonnet|opus"
COOLDOWN_FILE = "unavailable.json"


def norm_tier(x) -> str | None:
    """'opus' -> 'large', 'Medium' -> 'medium'; None for anything that isn't a tier."""
    t = str(x or "").strip().lower()
    t = TIER_ALIASES.get(t, t)
    return t if t in TIERS else None


def tier_settings(pcfg: dict, tier: str | None) -> dict:
    """What to change in a provider's settings to run at this tier: {"model": ...} and/or {"effort": ...}.
    `models` may use small/medium/large or haiku/sonnet/opus as keys; a value is a model name or a table such as
    { model = "...", effort = "low" }. Empty when the provider has no tiers (it then always uses `model`)."""
    if not tier:
        return {}
    models = pcfg.get("models") or {}
    legacy = {v: k for k, v in TIER_ALIASES.items() if k in ("haiku", "sonnet", "opus")}
    v = models.get(tier, models.get(legacy.get(tier, ""), None))
    if v is None:
        return {}
    return {"model": v} if isinstance(v, str) else dict(v)


def provider_chain(cfg: dict, first: str | None) -> list[str]:
    """The provider to use, then the fallbacks from [agent] fallback, skipping ones that are cooling down after
    hitting a limit (unless every one is)."""
    names = [first or os.environ.get("VAULT_AGENT_PROVIDER") or cfg["agent"]["provider"]]
    for n in cfg["agent"].get("fallback", []):
        if n not in names:
            names.append(n)
    for n in names:
        if n not in cfg.get("providers", {}):
            sys.exit(f"provider {n!r} is not in config.toml (have: {', '.join(cfg.get('providers', {}))})")
    cool = load_json(COOLDOWN_FILE)
    ready = [n for n in names if cool.get(n, {}).get("until", 0) <= time.time()]
    return ready or names


def cool_down(cfg: dict, name: str, why: str):
    minutes = float(cfg.get("agent", {}).get("cooldown_minutes", 30))
    cool = load_json(COOLDOWN_FILE)
    cool[name] = {"until": time.time() + minutes * 60, "why": why[:200]}
    save_json(COOLDOWN_FILE, cool)


def clear_cool_down(name: str):
    cool = load_json(COOLDOWN_FILE)
    if cool.pop(name, None) is not None:
        save_json(COOLDOWN_FILE, cool)


TRIAGE_PROMPT = """You route requests for a note-taking assistant to the cheapest model size that will do them well.
small: mechanical work (formatting, extracting, short factual lookups, simple lists).
medium: most work (summaries, todos, organising, ordinary questions, rewriting a paragraph).
large: hard work (multi-step reasoning, planning and strategy, synthesis across many notes, careful writing, \
ambiguous or high-stakes questions).
Context: {context}
Request: {request}

Reply with one word (small, medium or large), then ' - ' and a reason of at most 8 words."""


def triage(cfg: dict, chain: list[str], request: str, context: str) -> tuple[str, str]:
    """Ask the smallest model which size this request needs. Returns (tier, reason)."""
    default = norm_tier(cfg.get("routing", {}).get("default")) or "medium"
    tiered = [n for n in chain if cfg["providers"][n].get("models")]
    if not tiered:
        return default, "provider has no model sizes"
    prompt = TRIAGE_PROMPT.format(context=context, request=request)
    out = ""
    for name in tiered:
        pcfg = {**cfg["providers"][name], "isolation": cfg.get("isolation") or {}}
        out = backends.ask(pcfg, tier_settings(pcfg, "small").get("model"), prompt, STATE_DIR)
        if out.strip():
            break
    m = re.match(rf"\W*({TIER_WORDS})\b\W*(.*)", out.strip(), re.I | re.S)
    if not m:
        return default, f"triage unclear ({out[:40]!r}), using default"
    reason = m.group(2).strip().splitlines()[0][:80] if m.group(2).strip() else "triage"
    return norm_tier(m.group(1)), reason


def execute(cfg: dict, provider: str | None, trigger: str, task: str, vault: Vault,
            tier: str | None = None, why: str = "") -> backends.RunResult:
    """Run one task with git snapshots before and after, and an Activity.md entry.
    tier picks the model size on providers that define `models`. A failed run is retried once on the next size
    up; when a provider is unavailable (usage limit, sign-in, not installed...) the task moves to the next
    provider in the chain."""
    root = vault.root
    git_commit(root, f"snapshot before agent {trigger}")
    claude_md = (root / "CLAUDE.md").read_text(encoding="utf-8") if (root / "CLAUDE.md").exists() else ""
    system = SYSTEM_PROMPT.format(claude_md=claude_md.strip(), agent_dir=AGENT_DIR)
    escalate = cfg.get("routing", {}).get("escalate_on_failure", True)
    tier = norm_tier(tier)
    chain = provider_chain(cfg, provider)
    res = backends.RunResult(ok=False, error="no provider ran")
    for i, pname in enumerate(chain):
        pcfg = cfg["providers"][pname]
        t, w = tier, why
        while True:
            run_cfg = {**pcfg, **tier_settings(pcfg, t), "isolation": cfg.get("isolation") or {}}
            label = run_cfg.get("model") or pcfg.get("type", "?")
            print(f"[{stamp()}] {trigger} via {pname}/{label} ({t or 'fixed'}: {w or '-'})")
            t0 = time.time()
            res = backends.run(run_cfg, system, task, vault)
            secs = int(time.time() - t0)
            status = "ok" if res.ok else f"FAILED: {res.error}"
            changes = (f"edited {len(vault.edited)}, created {len(vault.created)}, blocks {vault.blocks}, "
                       f"suggestions {len(vault.suggested)}")
            tokens = f"{res.usage.get('input', 0)}+{res.usage.get('output', 0)} tok" if res.usage else ""
            summary = (res.text or res.error or "").strip().splitlines()[0][:160] if (res.text or res.error) else ""
            touched = sorted(vault.edited | vault.created)
            links = ", ".join(f"[[{x[:-3] if x.endswith('.md') else x}]]" for x in touched[:8])
            model_note = f"{pname}/{res.model or label}" + (f" ({w})" if w else "")
            activity(root, f"**{trigger}** · {model_note} · {status} · {changes} · {tokens} · {secs}s"
                           + (f" · {links}" if links else "") + (f"\n  - {summary}" if summary else ""))
            sha = git_commit(root, f"agent({trigger}): {summary or status}"[:200])
            print(f"  {status}; {changes}; {tokens}; commit {sha or '-'}\n  {res.text[:500]}")
            if res.ok or res.kind == "unavailable" or "declined" in res.error.lower():
                break
            nxt = TIERS[TIERS.index(t) + 1] if t in TIERS[:-1] else None
            if not escalate or not nxt or not tier_settings(pcfg, nxt):
                break
            t, w = nxt, f"retry on a bigger model after: {res.error[:60]}"
        if res.ok:
            clear_cool_down(pname)
            break
        if res.kind != "unavailable":
            break
        cool_down(cfg, pname, res.error)
        if i + 1 < len(chain):
            why = f"{pname} unavailable, using {chain[i + 1]}" + (f"; {why}" if why else "")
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
            forced = re.match(rf"\(?({TIER_WORDS})\)?\s*:\s*(.*)", req, re.I)
            if forced:                              # "@agent large: ..." (or opus:) picks the size yourself
                tiers.append((norm_tier(forced.group(1)), "you asked for it"))
                req = forced.group(2)
            if req.startswith("/"):
                name, _, rest = req[1:].partition(" ")
                body = skill_text(root, name)
                if body is None:
                    names = sorted(f.stem for f in (root / AGENT_DIR / "Skills").glob("*.md"))
                    sk = f"(There is no skill called /{name}. Tell the owner, and list the skills: {', '.join(names)}.)"
                    tiers.append(("small", "unknown skill"))
                else:
                    fm, instructions = split_frontmatter(body)
                    chosen_provider = chosen_provider or fm.get("provider")
                    if not forced:
                        tiers.append((norm_tier(fm.get("model")) or "medium", f"/{name} skill default"))
                    sk = f"Skill /{name}: follow these instructions:\n{instructions.strip()}\nExtra input: {rest or '(none)'}"
            elif not forced:
                tiers.append(triage(cfg, provider_chain(cfg, chosen_provider), req,
                                    f"request left in a note of {note_words} words"))
            blocks.append(f"- line {q['line']}: `{q['text']}`\n  {sk}".rstrip())
        tiers = [(t, w) for t, w in tiers if t in TIERS] or [("medium", "default")]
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
                res = execute(cfg, provider, f"apply {sid}", task, vault, tier="medium", why="approved change")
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
    if norm_tier(fm.get("model")):
        tier, why = norm_tier(fm["model"]), "set in the routine"
    elif len(changed) > big:
        tier, why = "large", f"{len(changed)} notes changed (more than {big})"
    else:
        tier, why = norm_tier(rcfg.get("routine")) or "medium", f"{len(changed)} notes changed"
    res = execute(cfg, provider or fm.get("provider"), name.lower(), task, vault, tier=tier, why=why)
    if res.ok:
        state[name] = time.time()
        save_json("routines.json", state)


def service_state(iso: dict) -> str:
    """Is the vault MCP service answering? (It refuses requests without a run token, so 401 means up.)"""
    import urllib.error
    import urllib.request
    url = iso.get("url", "http://127.0.0.1:8765/mcp")
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="POST", data=b"{}"), timeout=3)
    except urllib.error.HTTPError as e:
        return f"up at {url}" if e.code == 401 else f"answering with HTTP {e.code} at {url}"
    except OSError as e:
        return f"NOT REACHABLE at {url} ({e})"
    return f"up at {url}, but not asking for a token (is it the vault service?)"


# --------------------------------------------------------------------------- CLI

SIGN_IN_WARN_DAYS = 7


def sign_ins(cfg: dict, names) -> list[tuple[str, dict]]:
    """(provider, sign-in) for the Claude Code providers among names, as far as they can be checked."""
    out = []
    for n in dict.fromkeys(names):
        pcfg = cfg["providers"].get(n, {})
        if pcfg.get("type") == "claude-code":
            info = cli_agents.claude_sign_in({**pcfg, "isolation": cfg.get("isolation") or {}}, STATE_DIR)
            if info:
                out.append((n, info))
    return out


def sign_in_text(info: dict) -> tuple[str, bool]:
    """A description, and whether it needs the owner's attention."""
    if not info["signed_in"]:
        return "NOT signed in", True
    if not info["expires"]:
        return "signed in", False
    days = (info["expires"] - time.time()) / 86400
    when = dt.datetime.fromtimestamp(info["expires"]).strftime("%Y-%m-%d")
    if days < 0:
        return f"sign-in ENDED on {when}", True
    return f"signed in until {when} ({days:.0f} days)", days < SIGN_IN_WARN_DAYS


def warn_sign_ins(cfg: dict, root: Path, provider: str | None):
    """Unattended, a sign-in that runs out just stops the agent: say so in Activity.md while there's time."""
    for n, info in sign_ins(cfg, [provider or cfg["agent"]["provider"], *cfg["agent"].get("fallback", [])]):
        text, attention = sign_in_text(info)
        if attention:
            user = (cfg.get("isolation") or {}).get("user")
            how = "hub/runner-cli.sh login claude (on the hub)" if user else "run `claude auth login` on the hub"
            activity(root, f"⚠️ **{n}**: Claude Code is {text}. Sign in again: {how}")
            print(f"warning: {n}: {text}")


def client_command(cfg: dict, args):
    from . import clients
    if args.client_cmd == "list":
        devices = clients.load(STATE_DIR)
        if not devices:
            print("no devices yet: vault-agent client add NAME")
        for name, c in sorted(devices.items()):
            used = dt.datetime.fromtimestamp(c["last_used"]).strftime("%Y-%m-%d %H:%M") if c.get("last_used") else "never"
            print(f"{name}: {'read-write' if c['scope'] == 'write' else 'read-only'}, "
                  f"added {dt.datetime.fromtimestamp(c['created']):%Y-%m-%d}, last used {used}")
        print(f"what they did: {STATE_DIR / 'clients.log'}")
        return
    if args.client_cmd == "remove":
        print(f"removed {args.name}: its token no longer works" if clients.remove(STATE_DIR, args.name)
              else f"no device called {args.name}")
        return
    try:
        token = clients.add(STATE_DIR, args.name, "read" if args.read_only else "write")
    except ValueError as e:
        sys.exit(str(e))
    url = (cfg.get("remote") or {}).get("url") or (cfg.get("isolation") or {}).get("url") or "http://127.0.0.1:8765/mcp"
    print(client_instructions(args.name, url, token, args.read_only))


def client_instructions(name: str, url: str, token: str, read_only: bool) -> str:
    desktop = {"mcpServers": {"vault": {"command": "npx", "args": ["-y", "mcp-remote", url, "--header",
                                                                    "Authorization:${VAULT_AUTH}"],
                                        "env": {"VAULT_AUTH": f"Bearer {token}"}}}}
    cursor = {"mcpServers": {"vault": {"url": url, "headers": {"Authorization": f"Bearer {token}"}}}}
    local = url.startswith(("http://127.0.0.1", "http://localhost"))
    where = ("\n(That address only works on this machine. To reach it from your other devices, run "
             "hub/remote-mcp.sh.)" if local else "")
    can = "read" if read_only else "read and (carefully) edit"
    return "\n".join([
        f'Device "{name}" can now {can} the vault. Its token is shown only this once:',
        "", f"    {token}", "",
        f"Server: {url}{where}",
        f"Remove its access any time: vault-agent client remove {name}", "",
        "Claude Code:",
        f'    claude mcp add --transport http vault {url} --header "Authorization: Bearer {token}"', "",
        "Claude Desktop (Settings > Developer > Edit Config, merge into claude_desktop_config.json; needs Node.js):",
        json.dumps(desktop, indent=2), "",
        "Cursor (~/.cursor/mcp.json) and other apps that take a URL and headers:",
        json.dumps(cursor, indent=2), ""])


def main(argv=None):
    ap = argparse.ArgumentParser(prog="vault-agent", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", help="override the configured provider for this run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daily")
    r = sub.add_parser("routine"); r.add_argument("name"); r.add_argument("--force", action="store_true")
    sub.add_parser("poll")
    a = sub.add_parser("ask"); a.add_argument("text")
    sub.add_parser("status")
    c = sub.add_parser("client", help="give other apps (Claude Desktop, Cursor, ...) access to the vault tools")
    csub = c.add_subparsers(dest="client_cmd", required=True)
    ca = csub.add_parser("add", help="make a token for a device and show how to set it up")
    ca.add_argument("name", help="a short name for the device or app, e.g. laptop-claude")
    ca.add_argument("--read-only", action="store_true", help="only list, read and search notes")
    csub.add_parser("list")
    cr = csub.add_parser("remove", help="take a device's access away")
    cr.add_argument("name")
    i = sub.add_parser("init", help="set up a vault and a config file")
    i.add_argument("--vault", required=True, help="path to the Obsidian vault")
    i.add_argument("--provider", dest="init_provider", default="claude-login",
                   help="default provider to write into a new config (default: claude-login)")
    args = ap.parse_args(argv)
    if args.cmd == "init":
        setup.init(Path(args.vault).expanduser(), CONFIG_DIR, args.init_provider)
        return
    cfg = load_config()
    if args.cmd == "client":
        client_command(cfg, args)
        return
    root = Path(cfg["agent"]["vault"]).expanduser()
    marker = cfg["agent"].get("require_marker", "")
    if not root.is_dir() or (marker and not (root / marker).exists()):
        # guards against an unmounted drive: an empty mount point looks like an empty vault
        sys.exit(f"vault {root} not mounted/available" + (f" (no {marker})" if marker else ""))

    if args.cmd == "status":
        pending, settling = find_requests(Vault(root, STATE_DIR))
        print(f"vault: {root}")
        iso = cfg.get("isolation") or {}
        if iso.get("user"):
            print(f"isolation: CLI agents run as {iso['user']}; vault service {service_state(iso)}")
        cool = load_json(COOLDOWN_FILE)
        for n in [args.provider or cfg["agent"]["provider"], *cfg["agent"].get("fallback", [])]:
            pc = cfg["providers"].get(n, {})
            c = cool.get(n, {})
            note = (f"; resting until {dt.datetime.fromtimestamp(c['until']):%H:%M} ({c.get('why', '')[:60]})"
                    if c.get("until", 0) > time.time() else "")
            sizes = ", ".join(f"{t}={tier_settings(pc, t).get('model') or tier_settings(pc, t).get('effort')}"
                              for t in TIERS if tier_settings(pc, t))
            print(f"provider: {n} ({pc.get('type', '?')}{'; ' + sizes if sizes else ''}){note}")
            for _, info in sign_ins(cfg, [n]):
                text, attention = sign_in_text(info)
                print(f"  {'!! ' if attention else ''}{text}")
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
            warn_sign_ins(cfg, root, args.provider)
        elif args.cmd == "routine":
            run_routine(cfg, args.provider, args.name, force=args.force)
        elif args.cmd == "ask":
            vault = Vault(root, STATE_DIR)
            tier, why = triage(cfg, provider_chain(cfg, args.provider), args.text, "asked from the terminal")
            execute(cfg, args.provider, "ask", f"Today is {now():%A %Y-%m-%d %H:%M}. Request from the owner "
                    f"(terminal): {args.text}\nIf you produce something worth keeping, put it in a note under "
                    f"{AGENT_DIR}/; otherwise just answer.", vault, tier=tier, why=why)


if __name__ == "__main__":
    main()
