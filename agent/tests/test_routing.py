"""Model sizes (small/medium/large, with the old Claude names as aliases), provider fallback and cool-downs."""
import json
import time

import pytest

from vault_agent import agent, backends

from conftest import write
from test_agent import answer_requests, models_used


def use_fallback(env, *names):
    cfg = env.config / "config.toml"
    cfg.write_text(cfg.read_text().replace('provider = "fake"\n', f'provider = "fake"\nfallback = {json.dumps(list(names))}\n', 1))


def test_tier_names_and_aliases():
    assert [agent.norm_tier(x) for x in ["opus", "Large", "haiku", "medium", "sonnet", "huge", None]] == \
        ["large", "large", "small", "medium", "medium", None, None]


def test_tier_settings_accept_names_tables_and_old_keys():
    p = {"models": {"small": "s", "large": {"model": "l", "effort": "high"}, "sonnet": "old-medium"}}
    assert agent.tier_settings(p, "small") == {"model": "s"}
    assert agent.tier_settings(p, "large") == {"model": "l", "effort": "high"}
    assert agent.tier_settings(p, "medium") == {"model": "old-medium"}
    assert agent.tier_settings({}, "large") == {}


def test_effort_only_tiers(env):
    """Providers like Codex can use one model at different reasoning efforts."""
    seen = []
    env.fake.script = lambda v, t, c: (seen.append((c.get("model"), c.get("effort"))), answer_requests(v, t, c))[1]
    cfg = env.config / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[providers.effort]\ntype = "fake"\nmodel = "one"\n'
                   'models = { small = { effort = "low" }, large = { effort = "high" } }\n')
    write(env.vault, "a.md", "@agent large: think hard\n")
    agent.main(["--provider", "effort", "poll"])
    assert seen == [("one", "high")]


@pytest.mark.parametrize("line,model", [("@agent large: plan it", "m-opus"), ("@agent small: fix", "m-haiku"),
                                        ("@agent opus: plan it", "m-opus"), ("@agent Medium: x", "m-sonnet")])
def test_forced_sizes_new_and_old_names(env, line, model):
    write(env.vault, "a.md", line + "\n")
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert models_used(env) == [model] and env.fake.triage_calls == []


def test_size_words_without_colon_are_just_words(env):
    write(env.vault, "a.md", "@agent large list of my books please\n")
    env.fake.triage_reply = "small - simple list"
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert len(env.fake.triage_calls) == 1 and models_used(env) == ["m-haiku"]
    assert "large list of my books" in env.fake.calls[0]["task"]


def test_triage_prompt_uses_size_names(env):
    write(env.vault, "a.md", "@agent hi\n")
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert "small, medium or large" in env.fake.triage_calls[0][1]


# --------------------------------------------------------------------------- fallback

def test_usage_limit_moves_the_task_to_the_next_provider_at_the_same_size(env):
    use_fallback(env, "backup")
    env.fake.fail_models = {"m-opus": "Claude usage limit reached; resets at 5pm"}
    env.fake.script = answer_requests
    write(env.vault, "a.md", "@agent large: plan it\n")
    agent.main(["poll"])
    assert models_used(env) == ["m-opus", "b-large"]
    act = (env.vault / "Agent/Activity.md").read_text()
    assert "fake unavailable, using backup" in act and "backup/b-large" in act
    assert "> [!agent] Answer" in (env.vault / "a.md").read_text()
    cool = json.loads((env.state / "unavailable.json").read_text())
    assert cool["fake"]["until"] > time.time() and "usage limit" in cool["fake"]["why"]


def test_a_resting_provider_is_skipped_until_its_cooldown_ends(env):
    use_fallback(env, "backup")
    env.fake.fail_models = {"m-sonnet": "rate limited: 429"}
    env.fake.script = answer_requests
    write(env.vault, "a.md", "@agent medium: one\n")
    agent.main(["poll"])
    assert models_used(env) == ["m-sonnet", "b-medium"]
    env.fake.calls.clear()
    write(env.vault, "b.md", "@agent medium: two\n")
    agent.main(["poll"])
    assert models_used(env) == ["b-medium"]                 # didn't knock on the limited provider again
    cool = json.loads((env.state / "unavailable.json").read_text())
    cool["fake"]["until"] = time.time() - 1                  # the cool-down has passed
    (env.state / "unavailable.json").write_text(json.dumps(cool))
    env.fake.fail_models = {}
    env.fake.calls.clear()
    write(env.vault, "c.md", "@agent medium: three\n")
    agent.main(["poll"])
    assert models_used(env) == ["m-sonnet"]
    assert "fake" not in json.loads((env.state / "unavailable.json").read_text())


def test_when_every_provider_is_resting_the_first_is_tried_anyway(env):
    use_fallback(env, "backup")
    env.state.mkdir(parents=True, exist_ok=True)
    until = time.time() + 999
    (env.state / "unavailable.json").write_text(json.dumps({"fake": {"until": until}, "backup": {"until": until}}))
    env.fake.script = answer_requests
    write(env.vault, "a.md", "@agent medium: x\n")
    agent.main(["poll"])
    assert models_used(env) == ["m-sonnet"]


def test_an_ordinary_failure_escalates_but_does_not_switch_provider(env):
    use_fallback(env, "backup")
    env.fake.fail_models = {"m-sonnet": "tool loop went wrong", "m-opus": "still wrong"}
    write(env.vault, "a.md", "@agent medium: x\n")
    agent.main(["poll"])
    assert models_used(env) == ["m-sonnet", "m-opus"]
    assert not (env.state / "unavailable.json").exists()


def test_triage_falls_through_to_the_next_provider(env):
    use_fallback(env, "backup")
    env.fake.fail_models = {"m-haiku": "limit"}              # the first provider's small model can't answer
    env.fake.triage_reply = "large - strategy"
    env.fake.script = answer_requests
    write(env.vault, "a.md", "@agent plan the year\n")
    agent.main(["poll"])
    assert [m for m, _ in env.fake.triage_calls] == ["m-haiku", "b-small"]
    assert models_used(env) == ["m-opus"]


def test_skill_provider_comes_first_then_the_fallbacks(env):
    use_fallback(env, "backup")
    write(env.vault, "Agent/Skills/deep.md", "---\nprovider: backup\nmodel: large\n---\nThink.")
    write(env.vault, "a.md", "@agent /deep\n")
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert models_used(env) == ["b-large"]


def test_unknown_fallback_provider_is_reported(env):
    use_fallback(env, "nope")
    write(env.vault, "a.md", "@agent medium: x\n")
    with pytest.raises(SystemExit, match="'nope' is not in config.toml"):
        agent.main(["poll"])


def test_status_shows_the_chain_sizes_and_rests(env, capsys):
    use_fallback(env, "backup")
    env.state.mkdir(parents=True, exist_ok=True)
    (env.state / "unavailable.json").write_text(json.dumps({"fake": {"until": time.time() + 600, "why": "usage limit"}}))
    agent.main(["status"])
    out = capsys.readouterr().out
    assert "provider: fake (fake; small=m-haiku, medium=m-sonnet, large=m-opus); resting until" in out
    assert "provider: backup (fake; small=b-small, medium=b-medium, large=b-large)" in out


@pytest.mark.parametrize("text,kind", [
    ("Claude AI usage limit reached|1765000000", "unavailable"), ("Error: 429 Too Many Requests", "unavailable"),
    ("RESOURCE_EXHAUSTED: Quota exceeded", "unavailable"), ("Not logged in · Please run /login", "unavailable"),
    ("connection refused", "unavailable"), ("Codex CLI is not installed on this machine", "unavailable"),
    ("When using Gemini API, you must specify the GEMINI_API_KEY environment variable.", "unavailable"),
    ("the model wrote invalid JSON", ""), ("response hit max_tokens", "")])
def test_error_classification(text, kind):
    assert backends.classify_error(text) == kind


def test_registry_has_every_builtin_backend(vault, tmp_path):
    from vault_agent.tools import Vault
    assert {"anthropic", "openai-compatible", "claude-code", "codex", "gemini-cli"} <= set(backends.registry())
    res = backends.run({"type": "nope"}, "s", "t", Vault(vault, tmp_path / "s"))
    assert "codex" in res.error and "gemini-cli" in res.error


def test_tool_calls_written_as_text_are_recognised():
    names = {"read_note", "add_agent_block"}
    content = ('<think>I should read it</think>\n```json\n{"name": "read_note", "arguments": {"path": "a.md"}}\n```\n'
               'then <tool_call>{"name": "add_agent_block", "arguments": "{\\"path\\": \\"a.md\\"}"}</tool_call> '
               'and {"name": "rm_rf", "arguments": {}} and {"not": "a call"}')
    assert backends.text_tool_calls(content, names) == [("read_note", {"path": "a.md"}),
                                                        ("add_agent_block", {"path": "a.md"})]
    assert backends.text_tool_calls("Here is your list:\n- [ ] milk", names) == []
