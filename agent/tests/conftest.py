"""Shared fixtures: a throwaway vault (a git repo), a config, and a scriptable fake model backend."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from vault_agent import agent, backends


def write(root: Path, rel: str, text: str, age: float = 3600) -> Path:
    """Write a note and backdate it, so it counts as settled (not still being typed)."""
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    t = time.time() - age
    os.utime(p, (t, t))
    return p


@pytest.fixture
def vault(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    (root / ".stfolder").mkdir()
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}.items():
        monkeypatch.setenv(k, v)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    return root


class FakeModel:
    """Stands in for a model provider. `script(vault, task, cfg)` performs the tool calls a model would make
    and returns the final text (or raises to simulate an error result)."""

    def __init__(self):
        self.calls: list[dict] = []
        self.script = lambda vault, task, cfg: "done"
        self.fail_models: dict[str, str] = {}      # model -> error text
        self.triage_reply = "sonnet - ordinary request"
        self.triage_calls: list[tuple] = []

    def run(self, cfg, system, task, vault):
        self.calls.append({"model": cfg.get("model"), "task": task, "system": system})
        if cfg.get("model") in self.fail_models:
            err = self.fail_models[cfg["model"]]
            return backends.RunResult(ok=False, model=cfg.get("model"), error=err, kind=backends.classify_error(err))
        text = self.script(vault, task, cfg)
        return backends.RunResult(ok=True, text=text, model=cfg.get("model"), usage={"input": 10, "output": 5})

    def ask(self, cfg, model, prompt, state_dir=None):
        self.triage_calls.append((model, prompt))
        if model in self.fail_models:
            return ""
        return self.triage_reply


CONFIG = """
[agent]
vault = "{vault}"
provider = "fake"
require_marker = ".stfolder"

[routing]
default = "sonnet"
routine = "sonnet"
routine_big_after_notes = 3
escalate_on_failure = true

[providers.fake]
type = "fake"
model = "m-sonnet"
models = {{ haiku = "m-haiku", sonnet = "m-sonnet", opus = "m-opus" }}   # old-style names still work

[providers.backup]
type = "fake"
model = "b-medium"
models = {{ small = "b-small", medium = "b-medium", large = {{ model = "b-large", effort = "high" }} }}

[providers.flat]
type = "fake"
model = "only-model"
"""


@pytest.fixture
def env(vault, tmp_path, monkeypatch):
    """Config + state dirs pointing at the test vault, with the fake backend wired in."""
    cfg_dir, state_dir = tmp_path / "config", tmp_path / "state"
    cfg_dir.mkdir()
    (cfg_dir / "config.toml").write_text(CONFIG.format(vault=vault))
    write(vault, "Agent/Routines/Daily.md", "---\ntags: [agent]\n---\nSummarise what changed.")
    monkeypatch.setattr(agent, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(agent, "STATE_DIR", state_dir)
    fake = FakeModel()
    backends.registry()
    monkeypatch.setitem(backends.BACKENDS, "fake", fake.run)
    monkeypatch.setattr(backends, "ask", fake.ask)
    return type("Env", (), {"vault": vault, "state": state_dir, "config": cfg_dir, "fake": fake})


def git_log(root: Path) -> list[str]:
    out = subprocess.run(["git", "-C", str(root), "log", "--format=%s"], capture_output=True, text=True).stdout
    return out.splitlines()
