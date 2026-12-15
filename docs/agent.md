# vault-agent

A personal assistant for an Obsidian vault. It runs on an always-on machine, from cron:

| Command | When | What |
|---|---|---|
| `vault-agent poll` | every 2 minutes | Handles new `@agent` requests (once a note has been still for a minute; notes in `Agent/`, the agent's own folder, are never read as requests) and suggestions you approved. Costs nothing when there's nothing to do. |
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
  edit it, or add a new note to create a new `/command`. Properties: `model:` (small / medium / large) and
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
fallback = ["codex", "ollama"]   # used in turn when the one before can't run
cooldown_minutes = 30            # how long a provider that hit a limit is left alone
require_marker = ".stfolder"     # refuse to run if the vault's drive isn't mounted
```

### Providers

| Type | For | Sign-in |
|---|---|---|
| `claude-code` | Claude with a **Claude plan**, through Claude Code | Install Claude Code, run `claude` once. |
| `codex` | OpenAI models with a **ChatGPT plan**, through Codex CLI | `npm install -g @openai/codex`, then `codex login`. |
| `gemini-cli` | Gemini with a **Google account**, through Gemini CLI | `npm install -g @google/gemini-cli`, run `gemini` once and choose *Sign in with Google*. |
| `anthropic` | Claude through the **Anthropic API** | `ant auth login`, or `ANTHROPIC_API_KEY` in `secrets.env` |
| `openai-compatible` | **Ollama**, LM Studio, OpenAI, OpenRouter, Groq, Mistral, … | `api_key_env` names the variable in `secrets.env`; none for local models |

More types can be added by other Python packages: register a function
`run(cfg, system, task, vault) -> RunResult` under the `vault_agent.backends` entry point group.

**What the coding-agent CLIs can do.** They get the vault tools from vault-agent's MCP server, and as little
else as each CLI allows:

| CLI | Its own tools | Notes |
|---|---|---|
| Claude Code | all switched off (`--tools ""`) | Only the vault tools exist in the session. |
| Gemini CLI | denied by a policy file that allows only the vault server's tools | Passed as an admin policy, so it outranks your own Gemini settings. |
| Codex CLI | its shell stays, inside Codex's **read-only sandbox** | Commands it runs can read files but can't write anything or use the network, so changes to the vault still only happen through the vault tools. Run it isolated (below) so it can't read your other files either. |

The CLIs run in an empty working folder with your own CLI settings ignored where the CLI allows it, and API
keys in the environment are hidden from them so they always use your plan's sign-in. Set `keep_api_keys = true`
on a provider to let it use a key instead.

Local models must support tool calling. Small ones (3–8B) handle simple requests but struggle with the daily
routine; when a small model writes a tool call as text instead of calling it, vault-agent runs it anyway.

### Running the CLIs as a separate user (isolation)

On a hub, the CLIs can run as their own low-permission user instead of as you:

```
sudo hub/isolate.sh $USER            # creates vault-runner; lets only you start programs as it
hub/mcp-service.sh                   # starts the vault MCP service and adds [isolation] to config.toml
hub/runner-cli.sh install claude     # install a CLI for vault-runner (claude, codex or gemini) ...
hub/runner-cli.sh login claude       # ... and sign it in
hub/runner-cli.sh check              # what's installed and signed in
```

How it works:

- **`vault-runner`** has no password and can't log in. It can read the vault but not change it, and it can't
  read your home folder (API keys, agent config, SSH keys, the backup password).
- **The vault MCP service** runs as you, listens only on `127.0.0.1`, and is the only thing that writes to the
  vault, through the same guarded tools.
- **Run tokens:** for every run, vault-agent makes a fresh random token that carries that run's rules
  (normal, or carrying out a suggestion you approved) and collects what it did. The service refuses any
  request without a live token, and the token is deleted when the run ends.
- **The CLI** is started with `sudo -n -u vault-runner` and an empty environment, in a working folder in
  `vault-runner`'s home. It gets only the service's address and the token.

`vault-agent status` shows whether isolation is on and the service is up. `hub/mcp-service.sh --off` turns it
off again.

```toml
[isolation]
user = "vault-runner"
url = "http://127.0.0.1:8765/mcp"
```

### Other apps using the vault tools

`hub/remote-mcp.sh` publishes the vault MCP service on your tailnet (never the internet) at
`https://<hub>.<tailnet>.ts.net:8443/mcp`. Each app needs its own device token: `vault-agent client add NAME`
prints it once, with the setup for Claude Code, Claude Desktop (through `mcp-remote`, needs Node.js) and Cursor.
Apps get the same rules as the agent: no deletions, edits outside the vault refused, new notes only in `Agent/`,
moves only through suggestions you approve. `--read-only` limits an app to listing, reading and searching.
`vault-agent client list` shows when each was last used; every call is logged in `clients.log` in the agent's
state folder; `vault-agent client remove NAME` stops a token working at once.

### Staying signed in

A CLI's sign-in doesn't last forever (Claude Code's, about a month), and on a hub nobody sees it run out.
`vault-agent status` shows when each Claude Code sign-in ends, and from a week before, the daily run adds a
⚠️ line to `Agent/Activity.md`. To sign in again: `hub/runner-cli.sh login claude` (isolated) or
`claude auth login` (as you). `hub/runner-cli.sh check` shows the same dates.

### Model sizes

Every provider can offer three sizes: `small`, `medium` and `large` (the Claude names `haiku`, `sonnet` and
`opus` work too). A size can be a model, a reasoning effort, or both:

```toml
models = { small = "claude-haiku-5-5", medium = "claude-sonnet-5-5", large = "claude-opus-5-5" }
models = { small = { effort = "low" }, medium = { effort = "medium" }, large = { effort = "high" } }   # Codex
```

- **Skills** use the `model:` in their properties.
- **Free-form requests** are triaged by one short call to the small model ("small - formatting only").
- **The daily routine** uses `routing.routine`, or `large` when more than `routing.routine_big_after_notes`
  notes changed.
- **You choose:** `@agent large: …` (or `small:`, `medium:`, `opus:`, …). The colon matters: "@agent large
  list of books" is an ordinary request.
- **If a run fails** it's retried once on the next size up.

A note with several requests is handled in one run, on the biggest size any of them needs. Providers without
`models` always use their `model`.

### Falling back to another provider

When a provider can't run at all (usage or rate limit, signed out, not installed, unreachable), the task moves
to the next provider in `fallback`, at the same size, and the one that failed is skipped for
`cooldown_minutes`. `vault-agent status` shows the chain and which providers are resting; Activity.md records
each switch. Ordinary failures (a confused model, a refused edit) don't switch providers.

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
