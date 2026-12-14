"""`vault-agent init` sets up a vault and a config without ever overwriting anything."""
import json
import stat
import tomllib

from vault_agent import agent, setup

from conftest import write


def run_init(vault, cfg_dir, monkeypatch, *extra):
    monkeypatch.setattr(agent, "CONFIG_DIR", cfg_dir)
    agent.main(["init", "--vault", str(vault), *extra])


def test_init_sets_up_an_empty_vault(vault, tmp_path, monkeypatch):
    (vault / ".obsidian").mkdir()
    cfg_dir = tmp_path / "cfg"
    run_init(vault, cfg_dir, monkeypatch)
    for f in ["Agent/README.md", "Agent/Routines/Daily.md", "Agent/Skills/summarize.md", "CLAUDE.md",
              ".gitignore", ".obsidian/snippets/agent.css"]:
        assert (vault / f).exists(), f
    assert json.loads((vault / ".obsidian/appearance.json").read_text())["enabledCssSnippets"] == ["agent"]
    cfg = tomllib.loads((cfg_dir / "config.toml").read_text())
    assert cfg["agent"]["vault"] == str(vault.resolve())
    assert cfg["agent"]["provider"] == "claude-login" and cfg["agent"]["require_marker"] == ".stfolder"
    assert stat.S_IMODE((cfg_dir / "secrets.env").stat().st_mode) == 0o600


def test_init_never_overwrites(vault, tmp_path, monkeypatch):
    (vault / ".obsidian").mkdir()
    write(vault, "Agent/Skills/summarize.md", "MY OWN SKILL")
    write(vault, "CLAUDE.md", "# My rules\n")
    write(vault, ".gitignore", "mine\n")
    (vault / ".obsidian/appearance.json").write_text(json.dumps({"theme": "obsidian", "enabledCssSnippets": ["x"]}))
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.toml").write_text("MY CONFIG")
    run_init(vault, cfg_dir, monkeypatch)
    run_init(vault, cfg_dir, monkeypatch)                     # running it twice changes nothing more
    assert (vault / "Agent/Skills/summarize.md").read_text() == "MY OWN SKILL"
    assert (vault / ".gitignore").read_text() == "mine\n"
    assert (cfg_dir / "config.toml").read_text() == "MY CONFIG"
    claude_md = (vault / "CLAUDE.md").read_text()
    assert claude_md.startswith("# My rules\n") and claude_md.count(setup.MARKINGS_HEADING) == 1
    ap = json.loads((vault / ".obsidian/appearance.json").read_text())
    assert ap == {"theme": "obsidian", "enabledCssSnippets": ["x", "agent"]}


def test_init_without_obsidian_folder_and_plain_folder_vault(tmp_path, monkeypatch, capsys):
    vault = tmp_path / "plain"
    vault.mkdir()
    run_init(vault, tmp_path / "cfg", monkeypatch, "--provider", "ollama")
    assert "open the vault in Obsidian once" in capsys.readouterr().out
    assert not (vault / ".obsidian").exists()                  # left for Obsidian (and sync) to create
    cfg = tomllib.loads((tmp_path / "cfg/config.toml").read_text())
    assert cfg["agent"]["provider"] == "ollama" and "require_marker" not in cfg["agent"]


def test_template_config_is_valid_and_complete():
    cfg = tomllib.loads((setup._templates() / "config.toml").read_text())
    assert cfg["agent"]["provider"] in cfg["providers"]
    from vault_agent import agent, backends
    assert {p["type"] for p in cfg["providers"].values()} <= set(backends.registry())
    for name, p in cfg["providers"].items():               # every size resolves to a model or an effort
        assert all(agent.tier_settings(p, t) for t in agent.TIERS) or not p.get("models"), name
    assert agent.norm_tier(cfg["routing"]["default"]) and agent.norm_tier(cfg["routing"]["routine"])
