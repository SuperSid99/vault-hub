# vault-hub

Turn a Raspberry Pi (or any always-on Linux box) into a home for your Obsidian vault:

- **Live sync** to your Mac, PC, iPhone, iPad and Android with [Syncthing](https://syncthing.net): no cloud account, no subscription.
- **History and backups:** every hour the vault is committed to git (optionally pushed to a private GitHub repo), and every night an encrypted [restic](https://restic.net) snapshot is taken.
- **Reach it from anywhere** with [Tailscale](https://tailscale.com), without opening ports.
- **A personal assistant inside your vault** (`vault-agent`): write `@agent …` in any note and the answer appears under it a couple of minutes later. Every morning it tidies up, summarises, collects todos, answers open questions and writes you a briefing. It works with your Claude, ChatGPT or Google plan (through Claude Code, Codex CLI or Gemini CLI), the Anthropic API, local models through Ollama, or any OpenAI-compatible provider, and falls back to the next one when a plan hits its usage limit.

The agent is built to be trusted in your notes:

| | |
|---|---|
| **Everything it does is marked** | Its writing is in purple `> [!agent]` callouts; notes it touched get an `agent_edited` property; its own notes live in `Agent/`. |
| **It asks before anything structural** | Moving, renaming, merging, trashing or rewriting your notes are *suggestions* you approve with a tick box. |
| **Rules enforced in code, not just the prompt** | It can only act through a small set of vault tools that refuse big deletions, edits outside the vault, hidden folders (`.obsidian`, `.git`, …) and new notes outside `Agent/`. Claude Code and Gemini CLI get no shell, file or web tools at all; Codex's shell runs read-only with no network. On a hub they can also run as a separate user that can't write the vault or read your files. |
| **Every run is a git commit** | Review or undo anything with git; `Agent/Activity.md` logs each run, the model used and why. |
| **It picks the right model** | Quick jobs go to a small model, hard ones to a large one; you can choose per request (`@agent large: …`). |

## How it fits together

```
 Mac / PC / iPhone / iPad / Android          the hub (Raspberry Pi or any Linux box)
 ┌──────────────────────────┐   Syncthing    ┌──────────────────────────────────────────┐
 │ Obsidian  ⇄  your vault  │ ◀────────────▶ │ vault folder ── git (hourly) ── GitHub   │
 └──────────────────────────┘ (LAN/Tailscale)│      │       └─ restic (nightly)         │
                                             │  vault-agent (cron: every 2 min + daily) │
                                             │      └─ Claude Code, Codex, Gemini CLI,  │
                                             │         Claude API, Ollama, OpenAI API   │
                                             └──────────────────────────────────────────┘
```

## Set up a hub

You need a Raspberry Pi 4/5 (or any machine running Raspberry Pi OS, Debian or Ubuntu) and SSH access to it.

```bash
git clone https://github.com/SuperSid99/vault-hub && cd vault-hub
./install.sh
```

It asks where the vault should live (a folder, or an existing USB drive whose files are kept), whether to use
Tailscale, an optional private repo for the history, and which model provider the agent uses. Then it sets up
Syncthing, git history, nightly backups, the agent and its schedule, and, for the CLI providers, runs them as a
separate user. It asks for your sudo password for the system steps, and ends with what's left for you to do
(connect your devices: see [docs/devices.md](docs/devices.md); sign the agent in).

`./install.sh --help` lists options for running it without questions. It's safe to re-run, and it takes over
an existing setup: a mounted vault, a Syncthing folder, a git remote, backups, an agent config, and even old
hand-made cron jobs (it asks before replacing those). It never formats a drive or deletes your files.
`./uninstall.sh` takes the services and jobs off again and leaves your vault, history and backups alone.

To update later: `cd vault-hub && git pull && ./install.sh`. It keeps your answers and settings, installs the
new code and restarts the services.

<details><summary>The steps it runs, if you'd rather run them yourself</summary>

```bash
sudo hub/system.sh $USER --tailscale              # Syncthing, restic, git, Tailscale (drop --tailscale to skip it)
sudo hub/storage.sh $USER folder ~/vaults/main    # where the vault lives; or, on a USB drive:
#   sudo hub/storage.sh $USER drive <UUID>        #   keeps the drive's files; see `lsblk -f` for the UUID
hub/syncthing.sh                                  # shares the vault; prints this hub's device ID
hub/tailscale.sh                                  # optional: Syncthing's web GUI on your tailnet
hub/git.sh git@github.com:you/your-vault.git      # hourly commits; the remote is optional
hub/backup.sh                                     # nightly encrypted backups
hub/agent.sh                                      # the vault agent (see below for providers)
sudo hub/isolate.sh $USER && hub/mcp-service.sh   # optional: agent CLIs as a separate user
hub/runner-cli.sh install claude && hub/runner-cli.sh login claude
hub/cron.sh                                       # schedules all of the above
```

</details>

## Use the vault from other apps

Claude Desktop, Claude Code or Cursor on your laptop can use the same guarded vault tools as the agent, from
your own devices on your tailnet:

```bash
hub/remote-mcp.sh                                  # publishes the vault MCP service on https://<hub>:8443/mcp
vault-agent client add laptop-claude               # a token per app; prints the setup for each app
vault-agent client add phone --read-only           # read-only: list, read and search
vault-agent client remove phone                    # take access away
```

## With Docker

On a NAS or server with Docker, one container runs the whole hub: see [docker/README.md](docker/README.md).

## Just the agent

Already syncing your vault some other way (Obsidian Sync, iCloud, Dropbox)? The agent works on any vault
folder on an always-on machine:

```bash
pip install "vault-agent[all] @ git+https://github.com/SuperSid99/vault-hub#subdirectory=agent"
vault-agent init --vault ~/path/to/vault          # adds Agent/, CLAUDE.md and the agent style; overwrites nothing
vault-agent status
crontab -e                                        # */2 * * * * vault-agent poll    and    0 7 * * * vault-agent daily
```

See [docs/agent.md](docs/agent.md) for providers, model routing, skills and routines.

## Repository layout

```
install.sh      the installer; uninstall.sh takes it off again
hub/            setup scripts for the hub (system, storage, Syncthing, Tailscale, git, backup, agent, cron,
                isolation: isolate, mcp-service, runner-cli)
hub/bin/        the hourly-commit and backup jobs
agent/          vault-agent, a Python package (tools, model backends, MCP server, CLI) with its tests
agent/src/vault_agent/templates/   what `vault-agent init` puts in a vault, and the starter config
docker/         the Docker image, compose file and its smoke test
docs/           device setup and agent guide
```

## License

MIT
