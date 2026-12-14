"""Vault tools for the agent: the only way any model backend touches the vault.

The rules that matter are enforced here in code, not just in the prompt:
- paths are confined to the vault; dot-folders (.obsidian, .git, .stversions, .trash, ...) are off limits
- new notes can only be created inside Agent/
- any change to one of your notes stamps `agent_edited:` in its frontmatter
- agent output added to your notes is always an `> [!agent]` callout
- big rewrites/deletions are refused; they have to go through add_suggestion
- moving, renaming and trashing notes only happen for suggestions you approved
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
from pathlib import Path

AGENT_DIR = "Agent"
SUGGESTIONS_NOTE = f"{AGENT_DIR}/Suggestions.md"
MAX_READ_CHARS = 60_000
MAX_EDIT_REMOVAL = 0.30          # an edit may not remove more than 30% of a note you wrote
BLOCK_KINDS = ("note", "summary", "answer", "todo", "plan", "cleanup")


class ToolError(Exception):
    pass


def now() -> dt.datetime:
    return dt.datetime.now().replace(microsecond=0)


def stamp() -> str:
    return now().strftime("%Y-%m-%d %H:%M")


# --------------------------------------------------------------------------- frontmatter

FM_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


def set_frontmatter_key(text: str, key: str, value: str) -> str:
    """Add or replace one `key: value` line, leaving every other frontmatter line untouched."""
    line = f"{key}: {value}"
    m = FM_RE.match(text)
    if not m:
        return f"---\n{line}\n---\n{text}"
    body = m.group(1)
    if re.search(rf"(?m)^{re.escape(key)}:.*$", body):
        body = re.sub(rf"(?m)^{re.escape(key)}:.*$", line, body, count=1)
    else:
        body = f"{body}\n{line}" if body.strip() else line
    return f"---\n{body}\n---\n" + text[m.end():]


def is_agent_owned(rel: str) -> bool:
    return rel == AGENT_DIR or rel.startswith(AGENT_DIR + "/")


# --------------------------------------------------------------------------- vault

class Vault:
    def __init__(self, root: str | Path, state_dir: str | Path, mode: str = "normal",
                 approved_paths: list[str] | None = None):
        self.root = Path(root).resolve()
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.mode = mode                       # "normal" or "apply" (approved suggestion)
        self.approved_paths = set(approved_paths or [])
        self.edited: set[str] = set()
        self.created: set[str] = set()
        self.suggested: list[str] = []
        self.blocks = 0

    # ---- paths
    def rel(self, p: Path) -> str:
        return p.relative_to(self.root).as_posix()

    def resolve(self, rel: str, must_exist: bool = True) -> Path:
        rel = (rel or "").strip().replace("\\", "/").lstrip("/")
        if not rel:
            raise ToolError("empty path")
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise ToolError(f"{rel}: outside the vault")
        parts = self.rel(p).split("/")
        if any(part.startswith(".") for part in parts):
            raise ToolError(f"{rel}: hidden/system folders (.obsidian, .git, .stversions, .trash...) are off limits")
        if must_exist and not p.exists():
            raise ToolError(f"{rel}: no such note")
        return p

    def iter_notes(self):
        for p in sorted(self.root.rglob("*.md")):
            r = self.rel(p)
            if any(part.startswith(".") for part in r.split("/")) or ".sync-conflict-" in r:
                continue
            yield p, r

    def _write(self, p: Path, text: str):
        tmp = p.with_name(f".{p.name}.agent-tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(p)

    def _mark_edit(self, p: Path, text: str) -> str:
        r = self.rel(p)
        if not is_agent_owned(r):
            text = set_frontmatter_key(text, "agent_edited", now().strftime("%Y-%m-%d"))
        self.edited.add(r)
        return text

    # ---- read-only tools
    def list_notes(self, folder: str = "", changed_within_hours: float | None = None) -> str:
        base = self.resolve(folder) if folder else self.root
        cutoff = None
        if changed_within_hours:
            cutoff = now().timestamp() - float(changed_within_hours) * 3600
        rows = []
        for p, r in self.iter_notes():
            if base != self.root and base not in p.parents:
                continue
            st = p.stat()
            if cutoff and st.st_mtime < cutoff:
                continue
            rows.append(f"{r}\t{dt.datetime.fromtimestamp(st.st_mtime):%Y-%m-%d %H:%M}\t{st.st_size}B")
        return "\n".join(rows) or "(no notes)"

    def read_note(self, path: str) -> str:
        p = self.resolve(path)
        text = p.read_text(encoding="utf-8", errors="replace")
        if len(text) > MAX_READ_CHARS:
            return text[:MAX_READ_CHARS] + f"\n\n[truncated: note is {len(text)} chars]"
        return text

    def search_notes(self, query: str, is_regex: bool = False, max_results: int = 50) -> str:
        try:
            rx = re.compile(query if is_regex else re.escape(query), re.I)
        except re.error as e:
            raise ToolError(f"bad regex: {e}")
        out = []
        for p, r in self.iter_notes():
            for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    out.append(f"{r}:{i}: {line.strip()[:200]}")
                    if len(out) >= max_results:
                        return "\n".join(out) + "\n[more results truncated]"
        return "\n".join(out) or "(no matches)"

    # ---- writing tools
    def edit_note(self, path: str, old_text: str, new_text: str) -> str:
        p = self.resolve(path)
        r = self.rel(p)
        text = p.read_text(encoding="utf-8")
        n = text.count(old_text) if old_text else 0
        if n != 1:
            raise ToolError(f"old_text must match exactly once in {r} (found {n}); re-read the note and copy it exactly")
        if not is_agent_owned(r) and r not in self.approved_paths:
            removed = len(old_text) - len(new_text)
            if removed > 0 and removed > MAX_EDIT_REMOVAL * max(len(text), 1):
                raise ToolError("this edit removes too much of the note; propose it with add_suggestion instead")
            fm = FM_RE.match(text)
            if fm and old_text in fm.group(0) and not all(
                    l in new_text for l in old_text.splitlines() if ":" in l):
                raise ToolError("don't drop or rewrite existing frontmatter keys; only add new ones")
        text = text.replace(old_text, new_text, 1)
        self._write(p, self._mark_edit(p, text))
        return f"edited {r}"

    def add_agent_block(self, path: str, kind: str, title: str, body: str, after_text: str | None = None) -> str:
        if kind not in BLOCK_KINDS:
            raise ToolError(f"kind must be one of {BLOCK_KINDS}")
        p = self.resolve(path)
        r = self.rel(p)
        lines = [f"> [!agent] {kind.capitalize()} · {title.strip()} · {stamp()}"]
        lines += [("> " + l) if l.strip() else ">" for l in body.strip().splitlines()]
        block = "\n".join(lines) + "\n"
        text = p.read_text(encoding="utf-8")
        if after_text:
            idx = [i for i, l in enumerate(text.splitlines(keepends=True)) if after_text.strip() in l]
            if len(idx) != 1:
                raise ToolError(f"after_text must match exactly one line in {r} (found {len(idx)})")
            ls = text.splitlines(keepends=True)
            i = idx[0]
            if not ls[i].endswith("\n"):
                ls[i] += "\n"
            ls.insert(i + 1, block)
            text = "".join(ls)
        else:
            text = text.rstrip("\n") + "\n\n" + block
        self._write(p, self._mark_edit(p, text))
        self.blocks += 1
        return f"added {kind} block to {r}"

    def create_note(self, path: str, content: str) -> str:
        if not path.endswith(".md"):
            path += ".md"
        p = self.resolve(path, must_exist=False)
        r = self.rel(p)
        if not is_agent_owned(r) and r not in self.approved_paths:
            raise ToolError(f"new notes go inside {AGENT_DIR}/; to create one elsewhere use add_suggestion")
        if p.exists():
            raise ToolError(f"{r} already exists; edit it instead")
        if re.search(r'[:*?"<>|\\]', p.name):
            raise ToolError('filenames cannot contain : * ? " < > | \\')
        p.parent.mkdir(parents=True, exist_ok=True)
        text = set_frontmatter_key(content, "agent_created", stamp())
        if "tags:" not in text.split("\n---", 1)[0]:
            text = set_frontmatter_key(text, "tags", "[agent]")
        self._write(p, text)
        self.created.add(r)
        return f"created {r}"

    def append_to_note(self, path: str, content: str) -> str:
        """Append raw text: only for notes inside Agent/ (e.g. today's briefing)."""
        p = self.resolve(path)
        r = self.rel(p)
        if not is_agent_owned(r):
            raise ToolError("append_to_note only works inside Agent/; use add_agent_block for your notes")
        self._write(p, p.read_text(encoding="utf-8").rstrip("\n") + "\n\n" + content.strip() + "\n")
        self.edited.add(r)
        return f"appended to {r}"

    # ---- suggestions
    def add_suggestion(self, title: str, reason: str, action_type: str, path: str = "",
                       new_path: str = "", instructions: str = "") -> str:
        if action_type not in ("move", "rename", "trash", "rewrite", "merge", "create", "other"):
            raise ToolError("action_type must be move, rename, trash, rewrite, merge, create or other")
        if action_type in ("move", "rename", "trash", "rewrite", "merge") and path:
            self.resolve(path)
        sfile = self.state_dir / "suggestions.json"
        data = json.loads(sfile.read_text()) if sfile.exists() else {}
        day = now().strftime("%Y%m%d")
        n = 1 + sum(1 for k in data if k.startswith(f"S{day}-"))
        sid = f"S{day}-{n}"
        data[sid] = dict(title=title, reason=reason, action_type=action_type, path=path,
                         new_path=new_path, instructions=instructions, created=stamp(), status="pending")
        sfile.write_text(json.dumps(data, indent=2))
        note = self.root / SUGGESTIONS_NOTE
        if not note.exists():
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text("---\ntags: [agent]\n---\n# Agent suggestions\n\n"
                            "Tick **Approve** on a suggestion and the agent carries it out within a few minutes. "
                            "Delete a suggestion block to dismiss it.\n", encoding="utf-8")
        what = {"move": f"Move `{path}` → `{new_path}`", "rename": f"Rename `{path}` → `{new_path}`",
                "trash": f"Move `{path}` to Obsidian's trash"}.get(action_type, f"{action_type.capitalize()}: {path}".rstrip(": "))
        body = [f"> [!agent-suggestion] {title.strip()} · {stamp()}", f"> **{what}**", f"> {reason.strip()}"]
        if instructions:
            body += [">", *[f"> {l}" for l in instructions.strip().splitlines()]]
        body += [">", f"> - [ ] Approve {sid}"]
        self._write(note, note.read_text(encoding="utf-8").rstrip("\n") + "\n\n" + "\n".join(body) + "\n")
        self.suggested.append(sid)
        return f"suggestion {sid} added to {SUGGESTIONS_NOTE}"

    # ---- approved-suggestion actions (never offered to the model in normal runs)
    def move_note(self, path: str, new_path: str) -> str:
        src = self.resolve(path)
        if not new_path.endswith(".md"):
            new_path += ".md"
        dst = self.resolve(new_path, must_exist=False)
        if dst.exists():
            raise ToolError(f"{self.rel(dst)} already exists")
        dst.parent.mkdir(parents=True, exist_ok=True)
        old_name, new_name = src.stem, dst.stem
        shutil.move(src, dst)
        fixed = 0
        if old_name != new_name:        # keep [[wikilinks]] working
            rx = re.compile(r"\[\[" + re.escape(old_name) + r"(?=[\]|#])")
            for p, r in self.iter_notes():
                t = p.read_text(encoding="utf-8")
                t2, k = rx.subn("[[" + new_name, t)
                if k:
                    self._write(p, t2)
                    fixed += k
        self.edited.update({self.rel(dst)})
        return f"moved {path} → {self.rel(dst)} ({fixed} links updated)"

    def trash_note(self, path: str) -> str:
        src = self.resolve(path)
        trash = self.root / ".trash"
        trash.mkdir(exist_ok=True)
        dst = trash / src.name
        if dst.exists():
            dst = trash / f"{src.stem} {now():%Y%m%d%H%M%S}{src.suffix}"
        shutil.move(src, dst)
        return f"moved {path} to .trash/"


# --------------------------------------------------------------------------- tool specs

def _s(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


STR = {"type": "string"}
TOOL_SPECS = {
    "list_notes": ("List notes (path, last modified, size). Optionally only a folder, or only notes changed in the last N hours.",
                   _s({"folder": STR, "changed_within_hours": {"type": "number"}}, [])),
    "read_note": ("Read a note's full Markdown.", _s({"path": STR}, ["path"])),
    "search_notes": ("Search all notes line by line (case-insensitive). Returns path:line: text.",
                     _s({"query": STR, "is_regex": {"type": "boolean"}}, ["query"])),
    "edit_note": ("Make a small, exact edit: replace old_text (must occur exactly once) with new_text. "
                  "For formatting fixes and small cleanups. Large rewrites or removals are refused: use add_suggestion.",
                  _s({"path": STR, "old_text": STR, "new_text": STR}, ["path", "old_text", "new_text"])),
    "add_agent_block": ("Add your output (summary, answer, todos, plan, note) to a note as a marked agent callout. "
                        "after_text: a unique piece of the line to insert it after (e.g. the @agent request line); "
                        "omit to append at the end. body is Markdown; use '- [ ] ' for todos.",
                        _s({"path": STR, "kind": {"type": "string", "enum": list(BLOCK_KINDS)},
                            "title": STR, "body": STR, "after_text": STR}, ["path", "kind", "title", "body"])),
    "create_note": ("Create a new note. Only allowed inside Agent/ (e.g. Agent/Daily/2026-01-31.md).",
                    _s({"path": STR, "content": STR}, ["path", "content"])),
    "append_to_note": ("Append Markdown to a note inside Agent/ (e.g. today's briefing).",
                       _s({"path": STR, "content": STR}, ["path", "content"])),
    "add_suggestion": ("Propose a change that needs the owner's approval: moving, renaming, trashing, merging or "
                       "rewriting notes, creating notes outside Agent/, or anything else structural. "
                       "The owner ticks Approve in Agent/Suggestions.md and it is carried out later.",
                       _s({"title": STR, "reason": STR,
                           "action_type": {"type": "string", "enum": ["move", "rename", "trash", "rewrite", "merge", "create", "other"]},
                           "path": STR, "new_path": STR, "instructions": STR}, ["title", "reason", "action_type"])),
}
APPLY_ONLY_SPECS = {
    "move_note": ("Move or rename a note (approved suggestions only). Updates [[wikilinks]].",
                  _s({"path": STR, "new_path": STR}, ["path", "new_path"])),
}


def tool_specs(mode: str) -> dict:
    specs = dict(TOOL_SPECS)
    if mode == "apply":
        specs.update(APPLY_ONLY_SPECS)
    return specs


def call_tool(vault: Vault, name: str, args: dict) -> tuple[str, bool]:
    """Run a tool; returns (result_text, is_error)."""
    specs = tool_specs(vault.mode)
    if name not in specs:
        return f"unknown tool {name}", True
    schema = specs[name][1]
    if not isinstance(args, dict):
        return "tool input must be a JSON object", True
    missing = [k for k in schema["required"] if k not in args]
    extra = [k for k in args if k not in schema["properties"]]
    if missing or extra:
        return f"bad input: missing {missing} unexpected {extra}", True
    try:
        return getattr(vault, name)(**args), False
    except ToolError as e:
        return f"refused: {e}", True
    except (OSError, UnicodeDecodeError) as e:
        return f"error: {e}", True
