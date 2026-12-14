"""The vault tools are the guardrails for every backend, so their rules are tested directly."""
import json

import pytest

from vault_agent.tools import ToolError, Vault, call_tool, set_frontmatter_key, tool_specs

from conftest import write


@pytest.fixture
def v(vault, tmp_path):
    return Vault(vault, tmp_path / "state")


def test_paths_are_confined_to_the_vault(v, vault):
    write(vault, "a.md", "hi")
    for bad in ["../outside.md", "/etc/passwd", ".obsidian/app.json", ".git/config", "x/.trash/y.md", ""]:
        with pytest.raises(ToolError):
            v.resolve(bad)
    assert v.read_note("/a.md") == "hi"


def test_symlink_out_of_the_vault_is_refused(v, vault, tmp_path):
    (tmp_path / "secret.md").write_text("s")
    (vault / "link.md").symlink_to(tmp_path / "secret.md")
    with pytest.raises(ToolError, match="outside"):
        v.read_note("link.md")


def test_hidden_folders_and_conflicts_are_not_listed(v, vault):
    write(vault, "a.md", "x")
    write(vault, ".obsidian/b.md", "x")
    write(vault, "a.sync-conflict-20260101-1.md", "x")
    assert [r for _, r in v.iter_notes()] == ["a.md"]


def test_edit_note_needs_a_unique_match_and_stamps_agent_edited(v, vault):
    write(vault, "n.md", "one two two\n")
    with pytest.raises(ToolError, match="found 2"):
        v.edit_note("n.md", "two", "2")
    with pytest.raises(ToolError, match="found 0"):
        v.edit_note("n.md", "three", "3")
    v.edit_note("n.md", "one", "1")
    text = (vault / "n.md").read_text()
    assert text.startswith("---\nagent_edited: ") and text.endswith("1 two two\n")
    assert v.edited == {"n.md"}


def test_edit_note_refuses_big_removals(v, vault):
    write(vault, "n.md", "keep this line\n" + "long paragraph " * 20 + "\n")
    with pytest.raises(ToolError, match="removes too much"):
        v.edit_note("n.md", "long paragraph " * 20, "short")


def test_big_removals_allowed_in_agent_notes_and_approved_paths(vault, tmp_path):
    write(vault, "Agent/x.md", "a" * 100)
    write(vault, "n.md", "b" * 100)
    v = Vault(vault, tmp_path / "s", mode="apply", approved_paths=["n.md"])
    v.edit_note("Agent/x.md", "a" * 100, "a")
    v.edit_note("n.md", "b" * 100, "b")
    assert "agent_edited" not in (vault / "Agent/x.md").read_text()      # its own notes aren't stamped


def test_edit_note_keeps_frontmatter_keys(v, vault):
    write(vault, "n.md", "---\ntitle: Trip\ntags: [x]\n---\n" + "body text " * 20 + "\n")
    with pytest.raises(ToolError, match="frontmatter"):
        v.edit_note("n.md", "title: Trip\n", "")
    v.edit_note("n.md", "tags: [x]", "tags: [x]\nstatus: draft")
    text = (vault / "n.md").read_text()
    assert "title: Trip" in text and "status: draft" in text and "agent_edited:" in text


def test_set_frontmatter_key_leaves_other_lines_alone():
    t = "---\nb: 2\na: 1\n---\nbody"
    assert set_frontmatter_key(t, "a", "9") == "---\nb: 2\na: 9\n---\nbody"
    assert set_frontmatter_key(t, "c", "3") == "---\nb: 2\na: 1\nc: 3\n---\nbody"
    assert set_frontmatter_key("body", "c", "3") == "---\nc: 3\n---\nbody"


def test_agent_block_goes_under_the_request_line(v, vault):
    write(vault, "n.md", "intro\n@agent summarize\nafter\n")
    v.add_agent_block("n.md", "summary", "Summary", "- point one\n\n- point two", after_text="@agent summarize")
    lines = (vault / "n.md").read_text().split("---\n", 2)[2].splitlines()
    assert lines[0] == "intro" and lines[1] == "@agent summarize"
    assert lines[2].startswith("> [!agent] Summary · Summary · ")
    assert lines[3:6] == ["> - point one", ">", "> - point two"]
    assert lines[6] == "after"
    with pytest.raises(ToolError):
        v.add_agent_block("n.md", "poem", "x", "y")
    with pytest.raises(ToolError, match="exactly one line"):
        v.add_agent_block("n.md", "note", "x", "y", after_text="nowhere")


def test_new_notes_only_inside_agent_folder(v, vault):
    with pytest.raises(ToolError, match="inside Agent/"):
        v.create_note("Projects/new.md", "x")
    v.create_note("Agent/Daily/2026-01-01", "# Briefing")
    text = (vault / "Agent/Daily/2026-01-01.md").read_text()
    assert "agent_created:" in text and "tags: [agent]" in text
    with pytest.raises(ToolError, match="already exists"):
        v.create_note("Agent/Daily/2026-01-01.md", "again")
    with pytest.raises(ToolError, match="filenames"):
        v.create_note("Agent/a:b.md", "x")


def test_append_only_inside_agent_folder(v, vault):
    write(vault, "n.md", "x")
    with pytest.raises(ToolError):
        v.append_to_note("n.md", "more")
    write(vault, "Agent/log.md", "x")
    v.append_to_note("Agent/log.md", "more")
    assert (vault / "Agent/log.md").read_text() == "x\n\nmore\n"


def test_suggestions_are_recorded_and_shown(v, vault, tmp_path):
    write(vault, "old.md", "x")
    out = v.add_suggestion("Rename it", "clearer", "rename", path="old.md", new_path="new.md")
    sid = out.split()[1]
    data = json.loads((tmp_path / "state/suggestions.json").read_text())
    assert data[sid]["status"] == "pending" and data[sid]["new_path"] == "new.md"
    note = (vault / "Agent/Suggestions.md").read_text()
    assert "> [!agent-suggestion] Rename it" in note and f"> - [ ] Approve {sid}" in note
    with pytest.raises(ToolError):
        v.add_suggestion("x", "y", "explode")


def test_move_note_updates_wikilinks(vault, tmp_path):
    write(vault, "Old name.md", "x")
    write(vault, "other.md", "see [[Old name]] and [[Old name|alias]] and [[Old name#h]] not [[Old names]]")
    v = Vault(vault, tmp_path / "s", mode="apply")
    assert "3 links updated" in v.move_note("Old name.md", "Folder/New name")
    assert (vault / "Folder/New name.md").exists()
    assert (vault / "other.md").read_text() == \
        "see [[New name]] and [[New name|alias]] and [[New name#h]] not [[Old names]]"


def test_trash_never_overwrites(vault, tmp_path):
    v = Vault(vault, tmp_path / "s", mode="apply")
    write(vault, "a.md", "1")
    v.trash_note("a.md")
    write(vault, "a.md", "2")
    v.trash_note("a.md")
    assert sorted(p.read_text() for p in (vault / ".trash").iterdir()) == ["1", "2"]


def test_call_tool_validates_and_hides_apply_only_tools(v, vault):
    write(vault, "a.md", "x")
    assert call_tool(v, "read_note", {"path": "a.md"}) == ("x", False)
    assert call_tool(v, "read_note", {})[1]
    assert call_tool(v, "read_note", {"path": "a.md", "extra": 1})[1]
    assert call_tool(v, "move_note", {"path": "a.md", "new_path": "b.md"}) == ("unknown tool move_note", True)
    assert call_tool(v, "read_note", "nope")[1]
    out, err = call_tool(v, "read_note", {"path": "../x"})
    assert err and out.startswith("refused:")
    assert "move_note" not in tool_specs("normal") and "move_note" in tool_specs("apply")
