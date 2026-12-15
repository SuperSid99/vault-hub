"""End-to-end runs of the CLI against the fake backend: requests, suggestions, routines and model routing."""
import json
import os
import time

import pytest

from vault_agent import agent
from vault_agent.tools import Vault

from conftest import git_log, write


def answer_requests(vault: Vault, task: str, cfg) -> str:
    """What a well-behaved model does: answer each listed request right under its line."""
    path = task.split("`")[1]
    for line in task.splitlines():
        if line.startswith("- line ") and "`" in line:
            req = line.split("`")[1]
            vault.add_agent_block(path, "answer", "Answer", f"answer to {req}", after_text=req)
    return "answered"


# --------------------------------------------------------------------------- finding requests

def test_find_requests_skips_code_quotes_answered_and_agent_notes(env):
    write(env.vault, "n.md", "\n".join([
        "@agent first",
        "text with `@agent inline code`",
        "```", "@agent in a fence", "```",
        "> @agent in a quote",
        "email me@agent.com",
        "@agent answered already",
        "",
        "> [!agent] Answer · x · 2026-01-01 00:00",
        "@Agent, second one",
    ]))
    write(env.vault, "Agent/Daily/x.md", "@agent not for me")
    pending, settling = agent.find_requests(Vault(env.vault, env.state))
    assert [q["request"] for q in pending["n.md"]] == ["first", "second one"]
    assert list(pending) == ["n.md"] and settling == 0


def test_notes_still_being_typed_wait(env):
    write(env.vault, "n.md", "@agent do it", age=5)
    pending, settling = agent.find_requests(Vault(env.vault, env.state))
    assert pending == {} and settling == 1


# --------------------------------------------------------------------------- poll

def test_idle_poll_does_nothing(env):
    write(env.vault, "n.md", "nothing to do")
    agent.main(["poll"])
    assert env.fake.calls == [] and env.fake.triage_calls == []
    assert not (env.vault / "Agent/Activity.md").exists()


def test_poll_answers_a_request_with_commits_and_activity(env):
    write(env.vault, "n.md", "trip notes\n@agent turn this into todos\n")
    env.fake.script = answer_requests
    agent.main(["poll"])
    text = (env.vault / "n.md").read_text()
    assert "> [!agent] Answer · Answer" in text and "agent_edited:" in text
    log = git_log(env.vault)
    assert log[0].startswith("agent(request in n.md): answered") and log[1] == "snapshot before agent request in n.md"
    act = (env.vault / "Agent/Activity.md").read_text()
    assert "**request in n.md** · fake/m-sonnet (ordinary request) · ok · edited 1" in act
    env.fake.calls.clear()
    agent.main(["poll"])                                  # answered: not picked up again
    assert env.fake.calls == []


def test_poll_gives_up_after_two_attempts(env):
    write(env.vault, "n.md", "@agent impossible\n")
    env.fake.script = lambda v, t, c: "I could not"       # never adds the callout
    agent.main(["poll"])
    agent.main(["poll"])
    text = (env.vault / "n.md").read_text()
    assert "Couldn't complete this request" in text
    n = len(env.fake.calls)
    agent.main(["poll"])
    assert len(env.fake.calls) == n                       # stops retrying


def test_poll_skips_when_another_run_holds_the_lock(env):
    import fcntl
    write(env.vault, "n.md", "@agent hi\n")
    env.state.mkdir(parents=True, exist_ok=True)
    with open(env.state / "lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        with pytest.raises(SystemExit) as e:
            agent.main(["poll"])
        assert e.value.code == 0
    assert env.fake.calls == []


def test_unmounted_vault_is_refused(env):
    os.rmdir(env.vault / ".stfolder")
    with pytest.raises(SystemExit, match="not mounted"):
        agent.main(["status"])


# --------------------------------------------------------------------------- suggestions

def suggest(env, *args, **kw) -> str:
    return Vault(env.vault, env.state).add_suggestion(*args, **kw).split()[1]


def approve(env, sid):
    note = env.vault / "Agent/Suggestions.md"
    note.write_text(note.read_text().replace(f"- [ ] Approve {sid}", f"- [x] Approve {sid}"))


def test_unapproved_suggestions_are_left_alone(env):
    write(env.vault, "a.md", "x")
    suggest(env, "Trash a", "unused", "trash", path="a.md")
    agent.main(["poll"])
    assert (env.vault / "a.md").exists()


def test_approved_rename_and_trash_run_without_a_model(env):
    write(env.vault, "Old.md", "x")
    write(env.vault, "b.md", "link [[Old]]")
    write(env.vault, "junk.md", "x")
    s1 = suggest(env, "Rename", "clearer", "rename", path="Old.md", new_path="New.md")
    s2 = suggest(env, "Trash", "unused", "trash", path="junk.md")
    approve(env, s1)
    approve(env, s2)
    agent.main(["poll"])
    assert env.fake.calls == []
    assert (env.vault / "New.md").exists() and not (env.vault / "junk.md").exists()
    assert (env.vault / "b.md").read_text() == "link [[New]]"
    note = (env.vault / "Agent/Suggestions.md").read_text()
    assert note.count("✅ applied") == 2
    data = json.loads((env.state / "suggestions.json").read_text())
    assert {data[s1]["status"], data[s2]["status"]} == {"applied"}


def test_approved_rewrite_runs_the_model_in_apply_mode(env):
    write(env.vault, "a.md", "old wording " * 30)
    sid = suggest(env, "Rewrite", "clearer", "rewrite", path="a.md", instructions="shorten")
    approve(env, sid)
    seen = {}

    def script(v, task, cfg):
        seen["mode"], seen["approved"] = v.mode, v.approved_paths
        v.edit_note("a.md", "old wording " * 30, "new")        # a big rewrite is allowed for this note now
        return "rewrote it"
    env.fake.script = script
    agent.main(["poll"])
    assert seen["mode"] == "apply" and "a.md" in seen["approved"]
    assert (env.vault / "a.md").read_text().endswith("new")


# --------------------------------------------------------------------------- routines

def test_daily_skips_when_nothing_changed_and_runs_when_something_did(env):
    write(env.vault, "n.md", "x")
    agent.main(["daily"])                                     # first run: everything is new
    assert len(env.fake.calls) == 1 and "- n.md" in env.fake.calls[0]["task"]
    agent.main(["daily"])
    assert len(env.fake.calls) == 1
    assert "**Daily** · skipped, nothing changed" in (env.vault / "Agent/Activity.md").read_text()
    time.sleep(0.01)
    (env.vault / "n.md").write_text("changed")
    agent.main(["daily"])
    assert len(env.fake.calls) == 2


def test_failed_routine_is_retried_next_time(env):
    write(env.vault, "n.md", "x")
    env.fake.fail_models = {"m-sonnet": "boom", "m-opus": "boom"}
    agent.main(["daily"])
    assert not (env.state / "routines.json").exists() or "Daily" not in json.loads((env.state / "routines.json").read_text())


# --------------------------------------------------------------------------- routing

def models_used(env):
    return [c["model"] for c in env.fake.calls]


def test_triage_picks_the_tier_for_free_form_requests(env):
    write(env.vault, "n.md", "@agent plan my quarter\n")
    env.fake.triage_reply = "opus - strategy needs careful reasoning"
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert models_used(env) == ["m-opus"]
    assert env.fake.triage_calls[0][0] == "m-haiku"
    assert "(strategy needs careful reasoning)" in (env.vault / "Agent/Activity.md").read_text()


def test_unclear_triage_falls_back_to_the_default(env):
    write(env.vault, "n.md", "@agent something\n")
    env.fake.triage_reply = ""
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert models_used(env) == ["m-sonnet"]


def test_skill_default_and_forced_tier(env):
    write(env.vault, "Agent/Skills/format.md", "---\nmodel: haiku\n---\nFix formatting.")
    write(env.vault, "a.md", "@agent /format\n")
    write(env.vault, "b.md", "@agent opus: /format\n")
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert sorted(models_used(env)) == ["m-haiku", "m-opus"]
    assert env.fake.triage_calls == []                      # skills and forced tiers skip triage
    assert "Skill /format: follow these instructions:\nFix formatting." in env.fake.calls[0]["task"]


def test_unknown_skill_lists_the_real_ones(env):
    write(env.vault, "Agent/Skills/todos.md", "make todos")
    write(env.vault, "a.md", "@agent /nope\n")
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert "There is no skill called /nope" in env.fake.calls[0]["task"] and "todos" in env.fake.calls[0]["task"]


def test_a_note_uses_the_biggest_tier_among_its_requests(env):
    write(env.vault, "Agent/Skills/format.md", "---\nmodel: haiku\n---\nFix formatting.")
    write(env.vault, "a.md", "@agent /format\n\n@agent opus: and plan it\n")
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert models_used(env) == ["m-opus"]


def test_failure_escalates_one_tier(env):
    write(env.vault, "a.md", "@agent sonnet: do it\n")
    env.fake.fail_models = {"m-sonnet": "something broke"}
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert models_used(env) == ["m-sonnet", "m-opus"]
    assert "retry on a bigger model" in (env.vault / "Agent/Activity.md").read_text()


@pytest.mark.parametrize("err", ["usage limit reached", "authentication failed: bad key", "rate limited: slow down"])
def test_no_escalation_on_limits_or_auth(env, err):
    write(env.vault, "a.md", "@agent sonnet: do it\n")
    env.fake.fail_models = {"m-sonnet": err}
    agent.main(["poll"])
    assert models_used(env) == ["m-sonnet"]


def test_big_day_uses_the_big_model(env):
    for i in range(5):                                        # routine_big_after_notes = 3 in the test config
        write(env.vault, f"n{i}.md", "x")
    agent.main(["daily"])
    assert models_used(env) == ["m-opus"]


def test_provider_without_tiers_uses_its_one_model(env):
    write(env.vault, "a.md", "@agent opus: do it\n")
    env.fake.script = answer_requests
    agent.main(["--provider", "flat", "poll"])
    assert models_used(env) == ["only-model"]


def test_system_prompt_includes_the_vault_rules(env):
    write(env.vault, "CLAUDE.md", "RULE: never use the word banana")
    write(env.vault, "a.md", "@agent hi\n")
    env.fake.script = answer_requests
    agent.main(["poll"])
    assert "RULE: never use the word banana" in env.fake.calls[0]["system"]


def fake_claude_auth(tmp_path, expires_in_days, logged_in=True):
    import datetime as dt
    exp = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=expires_in_days)).isoformat().replace("+00:00", "Z")
    f = tmp_path / "claude-auth"
    f.write_text("#!/bin/sh\n[ \"$1 $2\" = \"auth status\" ] || exit 3\n"
                 f"echo '{{\"loggedIn\": {'true' if logged_in else 'false'}, \"loginExpiresAt\": \"{exp}\"}}'\n")
    f.chmod(0o755)
    return f


def with_claude_provider(env, exe):
    cfg = env.config / "config.toml"
    cfg.write_text(cfg.read_text().replace('provider = "fake"', 'provider = "cc"', 1)
                   + f'\n[providers.cc]\ntype = "claude-code"\ncommand = "{exe}"\n')


def test_status_shows_when_the_claude_sign_in_ends(env, tmp_path, capsys):
    with_claude_provider(env, fake_claude_auth(tmp_path, 27))
    agent.main(["status"])
    out = capsys.readouterr().out
    assert "signed in until" in out and "(27 days)" in out and "!!" not in out


def test_daily_warns_in_activity_when_the_sign_in_is_about_to_end(env, tmp_path):
    with_claude_provider(env, fake_claude_auth(tmp_path, 3))
    root = env.vault
    agent.warn_sign_ins(agent.load_config(), root, None)
    act = (root / "Agent/Activity.md").read_text()
    assert "⚠️ **cc**: Claude Code is signed in until" in act and "Sign in again" in act


def test_no_warning_with_plenty_of_time(env, tmp_path):
    with_claude_provider(env, fake_claude_auth(tmp_path, 40))
    agent.warn_sign_ins(agent.load_config(), env.vault, None)
    assert not (env.vault / "Agent/Activity.md").exists()


def test_signed_out_is_flagged(env, tmp_path, capsys):
    with_claude_provider(env, fake_claude_auth(tmp_path, 10, logged_in=False))
    agent.main(["status"])
    assert "!! NOT signed in" in capsys.readouterr().out
