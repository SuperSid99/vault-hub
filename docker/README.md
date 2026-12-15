# vault-hub with Docker

Everything a hub runs, in one container: Syncthing, the vault agent on its schedule, hourly git history, nightly
restic backups and the vault MCP service. Use it on a NAS, a home server or any always-on machine with Docker
(amd64 or arm64). On a Raspberry Pi without Docker, use `./install.sh` instead.

## Start

```bash
curl -fsSLO https://raw.githubusercontent.com/SuperSid99/vault-hub/main/docker/compose.yaml
# edit compose.yaml: at least TZ and PROVIDER
docker compose up -d
docker compose logs -f          # shows this hub's Syncthing device ID
```

1. Open the Syncthing GUI at http://localhost:8384 (on the machine running Docker; over SSH:
   `ssh -L 8384:localhost:8384 that-machine`). Set a GUI password there. Add your devices, and share the
   **Obsidian vault** folder with them, or accept the folder from a device that already has your vault
   ([docs/devices.md](../docs/devices.md)).
2. Once the vault has arrived, the agent sets itself up: its config, `Agent/` in the vault, git history and
   backups. (With `START_EMPTY=1` it starts with an empty vault right away.)
3. For a CLI provider (claude-login, codex, gemini), install and sign in the CLI for the agent once:

   ```bash
   docker compose exec -it vault-hub runner-cli install claude
   docker compose exec -it vault-hub runner-cli login claude
   docker compose exec vault-hub vault-agent status
   ```

   For an API provider, put the key in the config volume instead:
   `docker compose exec -it vault-hub sh -c 'echo ANTHROPIC_API_KEY=... >> ~/.config/vault-agent/secrets.env'`.

Then write `@agent hello` in any note.

## What's where

| Volume | Holds |
|---|---|
| `vault` → `/vault` | the vault and its `.git` history. Use a folder instead (`./vault:/vault`, owned by uid 1000) to see it on the host. |
| `hub` → `/home/hub` | agent config and state, the backup repository and **its password** (`~/.config/restic/password`: keep a copy elsewhere), the deploy key, Syncthing's identity |
| `runner` → `/home/runner` | the agent CLIs and their sign-ins |

Backups are written inside the `hub` volume by default; point `BACKUP_REPO` at another disk (a mounted folder,
or any restic location such as `sftp:` or `s3:`) so they don't share the vault's fate.

## Inside the container

- `hub` (uid 1000) owns the vault and runs everything. `runner` (uid 1001) runs Claude Code, Codex or Gemini CLI.
  It can't write the vault or read `hub`'s files; it reaches the vault only through the vault MCP service, with a
  token that's valid for one run (the same isolation as `hub/isolate.sh` on a Pi). Neither user can become root.
- Schedule: poll every 2 minutes, commit hourly, the Daily routine at `AGENT_DAILY_TIME`, backup at 03:30, all in
  the container's `TZ`. Logs: `docker compose exec vault-hub ls ~/.cache/vault-hub`.
- Updating: `docker compose pull && docker compose up -d`. Everything in the volumes is kept.

## Other apps (Claude Desktop, Cursor, …)

The vault MCP service is published on `127.0.0.1:8765` of the Docker host. Make a token per app with
`docker compose exec vault-hub vault-agent client add NAME [--read-only]`. To reach it from your other devices,
put it on your tailnet from the host, e.g. `tailscale serve --bg --https=8443 http://127.0.0.1:8765`, and set
`MCP_ALLOW_HOSTS` (the host's tailnet name) and `MCP_REMOTE_URL` in `compose.yaml`.

## Settings

| Variable | Default | |
|---|---|---|
| `PROVIDER` | `claude-login` | the agent's model provider, written into a new config ([docs/agent.md](../docs/agent.md)) |
| `TZ` | UTC | time zone for the schedule |
| `AGENT_DAILY_TIME` | `07:00` | when the Daily routine runs |
| `GIT_REMOTE` | none | a private repo for the history (`git@github.com:you/vault.git`); the deploy key to add is in the logs |
| `BACKUP_REPO` | `/home/hub/backups/restic-vault` | where restic keeps snapshots |
| `BACKUP` | `1` | `0`: no backups in the container |
| `SYNCTHING` | `1` | `0`: something else keeps `/vault` in sync |
| `START_EMPTY` | `0` | `1`: don't wait for a vault from your devices |
| `MCP_ALLOW_HOSTS`, `MCP_REMOTE_URL` | none | for other apps over your tailnet (above) |
