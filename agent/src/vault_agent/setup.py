"""`vault-agent init`: put the agent's files into a vault and write a starter config.

Never overwrites: existing notes, skills, routines and config are left exactly as they are.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from importlib import resources
from pathlib import Path

MARKINGS_HEADING = "## Agent markings (reserved)"


def _templates() -> Path:
    return Path(str(resources.files("vault_agent") / "templates"))


def _copy_missing(src: Path, dst: Path, done: list[str], root: Path):
    for f in sorted(src.rglob("*")):
        if f.is_dir():
            continue
        target = dst / f.relative_to(src)
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, target)
        done.append(f"added {target.relative_to(root)}")


def init_vault(vault: Path) -> list[str]:
    """Add Agent/, CLAUDE.md (or its agent section), .gitignore and the agent style to a vault."""
    if not vault.is_dir():
        raise SystemExit(f"{vault} is not a folder")
    tpl = _templates() / "vault"
    done: list[str] = []
    _copy_missing(tpl / "Agent", vault / "Agent", done, vault)
    # Only touch .obsidian/ once Obsidian has made it: creating it early in a synced vault would clash with
    # the settings arriving from the owner's other devices.
    obs = vault / ".obsidian"
    if obs.is_dir():
        _copy_missing(tpl / ".obsidian" / "snippets", obs / "snippets", done, vault)

    gi = vault / ".gitignore"
    if not gi.exists():
        shutil.copyfile(tpl / ".gitignore", gi)
        done.append("added .gitignore")

    claude_md = vault / "CLAUDE.md"
    full = (tpl / "CLAUDE.md").read_text(encoding="utf-8")
    if not claude_md.exists():
        claude_md.write_text(full, encoding="utf-8")
        done.append("added CLAUDE.md")
    elif MARKINGS_HEADING not in claude_md.read_text(encoding="utf-8"):
        section = full[full.index(MARKINGS_HEADING):]
        with claude_md.open("a", encoding="utf-8") as fh:
            fh.write("\n" + section)
        done.append("added the agent-markings section to your CLAUDE.md")

    # turn the style on: Obsidian keeps enabled snippets in .obsidian/appearance.json
    if obs.is_dir():
        ap = obs / "appearance.json"
        try:
            data = json.loads(ap.read_text(encoding="utf-8")) if ap.exists() else {}
        except json.JSONDecodeError:
            data = None
            done.append("could not read .obsidian/appearance.json: turn on the 'agent' snippet in "
                        "Settings > Appearance > CSS snippets")
        if data is not None and "agent" not in data.get("enabledCssSnippets", []):
            data.setdefault("enabledCssSnippets", []).append("agent")
            ap.write_text(json.dumps(data, indent=2), encoding="utf-8")
            done.append("turned on the 'agent' CSS snippet")
    else:
        done.append("no .obsidian folder yet: open the vault in Obsidian once, then run init again "
                    "to add the agent style")
    return done


def init_config(config_dir: Path, vault: Path, provider: str) -> list[str]:
    done: list[str] = []
    config_dir.mkdir(parents=True, exist_ok=True)
    cfg = config_dir / "config.toml"
    if cfg.exists():
        done.append(f"kept your existing {cfg}")
    else:
        text = (_templates() / "config.toml").read_text(encoding="utf-8")
        text = re.sub(r'(?m)^vault = ".*"', f"vault = {json.dumps(str(vault))}", text, count=1)
        text = re.sub(r'(?m)^provider = "[^"]*"', f"provider = {json.dumps(provider)}", text, count=1)
        if (vault / ".stfolder").exists():
            text = re.sub(r'(?m)^# require_marker = ".stfolder"', 'require_marker = ".stfolder"', text, count=1)
        cfg.write_text(text, encoding="utf-8")
        done.append(f"wrote {cfg}")
    sec = config_dir / "secrets.env"
    if not sec.exists():
        sec.write_text((_templates() / "secrets.env").read_text(encoding="utf-8"), encoding="utf-8")
        done.append(f"wrote {sec} (only you can read it)")
    os.chmod(sec, 0o600)
    return done


def init(vault: Path, config_dir: Path, provider: str):
    vault = vault.resolve()
    for line in init_vault(vault) + init_config(config_dir, vault, provider):
        print(f"- {line}")
    print(f"\nNext: check {config_dir / 'config.toml'}, then try `vault-agent status`.")
