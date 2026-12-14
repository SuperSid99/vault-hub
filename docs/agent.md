# vault-agent

A personal assistant for an Obsidian vault. It runs on an always-on machine, from cron:

| Command | When | What |
|---|---|---|
| `vault-agent poll` | every 2 minutes | Handles new `@agent` requests (once a note has been still for a minute) and suggestions you approved. Costs nothing when there's nothing to do. |
| `vault-agent daily` | every morning | Runs `Agent/Routines/Daily.md` on the notes that changed since the last run; skipped if nothing changed. |
| `vault-agent routine NAME [--force]` | when you like | Runs any routine in `Agent/Routines/`. |
| `vault-agent ask "…"` | from a terminal | One-off request. |
| `vault-agent status` | | Config, pending requests, last runs, suggestions. |
| `vault-agent init --vault DIR` | once | Adds the agent's files to a vault and writes a starter config. Overwrites nothing. |

Add `--provider NAME` to any command to use a different provider for that run.

## In the vault

`vault-agent init` adds:

- `Agent/README.md`: how to use it, written for you (the vault owner).
- `Agent/Skills/*.md`: `/summarize`, `/todos`, `/format`, `/answer`, `/plan`, `/cleanup`. A skill is a note:
  edit it, or add a new note to create a new `/command`. Properties: `model:` (haiku / sonnet / opus) and
  `provider:`.
- `Agent/Routines/Daily.md`: what the morning run does. Add more routines and schedule them with
  `vault-agent routine NAME`.
- `CLAUDE.md`: rules for any AI working in the vault (or just its agent-markings section, if you have one).
- `.obsidian/snippets/agent.css`: the purple/orange style for agent callouts, turned on for you.

The agent writes `Agent/Daily/` (briefings), `Agent/Suggestions.md` and `Agent/Activity.md`.

## Configuration

`~/.config/vault-agent/config.toml` (from `vault-agent init`). API keys go in `secrets.env` next to it.

```toml
[agent]
vault = "/home/you/vaults/main"
provider = "claude-login"
require_marker = ".stfolder"     # refuse to run if the vault's drive isn't mounted
```

### Providers

| Type | For | Credentials |
|---|---|---|
| `claude-code` | Claude with a **Claude subscription**, through the Claude Code CLI | Install Claude Code and run `claude` once to sign in. |
| `anthropic` | Claude through the **Anthropic API** | `ant auth login`, or `ANTHROPIC_API_KEY` in `secrets.env` |
| `openai-compatible` | **Ollama**, LM Studio, OpenAI, OpenRouter, Groq, Mistral, … | `api_key_env` names the variable in `secrets.env`; none for local models |

With `claude-code`, Claude Code runs with all of its own tools switched off (`--tools ""`) and only the vault
tools available, served to it by vault-agent's MCP server. It ignores any `ANTHROPIC_API_KEY`, so runs always
use your subscription.

Local models must support tool calling; small ones (3–8B) handle simple requests but struggle with the
daily routine.

### Model routing

Providers with a `models` table get the right size of model per task:

- **Skills** use the `model:` in their properties.
- **Free-form requests** are triaged by one short call to the small model ("haiku - formatting only").
- **The daily routine** uses `routing.routine`, or the big model when more than
  `routing.routine_big_after_notes` notes changed.
- **You choose:** `@agent opus: …` (or `haiku:`, `sonnet:`).
- **If a run fails** it's retried once on the next size up, except for sign-in, rate-limit and usage-limit
  errors.

A note with several requests is handled in one run, on the biggest model any of them needs.

## The rules it can't break

The model can only act through these tools, and the rules are checked in code:

| Tool | Rule |
|---|---|
| `list_notes`, `read_note`, `search_notes` | Inside the vault only; hidden folders (`.obsidian`, `.git`, `.trash`, …) are invisible and refused. |
| `edit_note` | Exact, unique match only. Can't remove more than 30% of one of your notes or drop frontmatter keys. Stamps `agent_edited`. |
| `add_agent_block` | Always a `> [!agent]` callout with a timestamp. |
| `create_note`, `append_to_note` | Only inside `Agent/`. |
| `add_suggestion` | Writes an `> [!agent-suggestion]` with an **Approve** box to `Agent/Suggestions.md`. |
| `move_note`, trash | Only for a suggestion you approved; moves update `[[wikilinks]]`, trash goes to Obsidian's `.trash/`. |

Each run is wrapped in two git commits (a snapshot before, the agent's changes after), and the hourly commit
waits for a running agent to finish. To undo a run: `git revert <commit>` in the vault.

## Development

```bash
cd agent
python3 -m venv .venv && .venv/bin/pip install -e '.[all,test]'
.venv/bin/pytest
```

The tests use a fake model backend (and a fake `claude` binary that drives the real MCP server), so they
need no network, keys or subscription.
