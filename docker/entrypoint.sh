#!/bin/bash
# Runs inside the container as `hub`: first-run setup, then Syncthing, the vault MCP service and the schedule.
set -uo pipefail
HUB=/opt/vault-hub/hub
. "$HUB/lib.sh"
CFG_DIR="$HOME/.config/vault-agent"; CFG="$CFG_DIR/config.toml"
STATE="$HOME/.local/state/vault-agent"; LOGS="$HOME/.cache/vault-hub"; SCHED="$HOME/.local/state/vault-hub"
mkdir -p "$LOGS" "$SCHED" "$STATE"
set_env VAULT_DIR "$VAULT_DIR"
set_env FOLDER_ID "${FOLDER_ID:-obsidian-vault}"
set_env BACKUP_REPO "${BACKUP_REPO:-$HOME/backups/restic-vault}"
load_env
log() { printf '%s %s\n' "$(date '+%F %T')" "$*"; }

# keep NAME CMD...: run a program, restart it if it stops
keep() { local name="$1"; shift; ( while true; do "$@" >> "$LOGS/$name.log" 2>&1; log "$name stopped ($?), restarting in 10s" >> "$LOGS/$name.log"; sleep 10; done ) & }

# ------------------------------------------------------------------ Syncthing
API=http://127.0.0.1:8384
st_key() { syncthing cli --home="$HOME/.local/state/syncthing" config gui apikey get 2>/dev/null; }
st() { curl -fsS -H "X-API-Key: $(st_key)" -H "Content-Type: application/json" "$@"; }
if [ "$SYNCTHING" = 1 ]; then
  keep syncthing syncthing serve --no-browser --no-upgrade --home="$HOME/.local/state/syncthing" \
       --gui-address="0.0.0.0:8384"
  for _ in $(seq 60); do st "$API/rest/system/ping" >/dev/null 2>&1 && break; sleep 1; done
  st "$API/rest/system/ping" >/dev/null || { log "Syncthing didn't start; see $LOGS/syncthing.log"; exit 1; }
  if ! st "$API/rest/config/folders/$FOLDER_ID" >/dev/null 2>&1; then
    st -X POST "$API/rest/config/folders" -d "$(printf '{"id":"%s","label":"Obsidian vault","path":"%s","type":"sendreceive","fsWatcherEnabled":true,"versioning":{"type":"staggered","params":{"maxAge":"31536000","cleanInterval":"3600"},"cleanupIntervalS":3600}}' "$FOLDER_ID" "$VAULT_DIR")" >/dev/null
    printf '// Syncthing ignore patterns (local to this device)\n.git\n.obsidian/workspace.json\n.obsidian/workspace-mobile.json\n' > "$VAULT_DIR/.stignore"
    log "Syncthing: sharing $VAULT_DIR as folder \"$FOLDER_ID\""
  fi
  log "Syncthing device ID: $(syncthing cli --home="$HOME/.local/state/syncthing" show system | python3 -c 'import json,sys; print(json.load(sys.stdin)["myID"])')"
  log "Syncthing GUI: http://localhost:8384 (add your devices there; see docs/devices.md)"
else
  log "Syncthing off: $VAULT_DIR must be kept in sync by something else"
fi

# ------------------------------------------------------------------ first run: wait for the vault
# Setting up the agent writes a few files into the vault; do that once the vault has arrived from your devices,
# so they don't collide with copies coming in.
vault_ready() {
  [ -e "$VAULT_DIR/.stfolder" ] || return 1
  [ "$SYNCTHING" = 1 ] || return 0
  local s; s="$(st "$API/rest/db/status?folder=$FOLDER_ID" 2>/dev/null)" || return 1
  python3 -c 'import json,sys; d=json.loads(sys.argv[1]); sys.exit(0 if d["state"]=="idle" and d["needTotalItems"]==0 and (d["globalFiles"]>0 or sys.argv[2]=="1") else 1)' \
    "$s" "${START_EMPTY:-0}"
}
if [ ! -f "$CFG" ]; then
  n=0
  until vault_ready; do
    [ $((n % 30)) = 0 ] && log "waiting for the vault: share it from a device in Syncthing (or set START_EMPTY=1 to begin with an empty one)"
    n=$((n + 1)); sleep 10
  done
  [ -e "$VAULT_DIR/.stfolder" ] || touch "$VAULT_DIR/.stfolder"
  vault-agent init --vault "$VAULT_DIR" --provider "$PROVIDER"
  grep -q '^require_marker' "$CFG" || sed -i '0,/^\[agent\]$/s//[agent]\nrequire_marker = ".stfolder"/' "$CFG"
  printf '\n# Claude Code, Codex and Gemini CLI run as runner and reach the vault only through the vault MCP service.\n[isolation]\nuser = "runner"\nurl = "http://127.0.0.1:8765/mcp"\n' >> "$CFG"
  log "agent set up: $CFG"
fi
if [ -n "${MCP_REMOTE_URL:-}" ] && ! grep -q '^\[remote\]' "$CFG"; then
  printf '\n[remote]\nurl = "%s"\n' "$MCP_REMOTE_URL" >> "$CFG"
fi

# ------------------------------------------------------------------ history and backups
"$HUB/git.sh" ${GIT_REMOTE:+"$GIT_REMOTE"} 2>&1 | sed 's/^/[git] /'
if [ "${BACKUP:-1}" = 1 ]; then "$HUB/backup.sh" 2>&1 | sed 's/^/[backup] /'; fi

# ------------------------------------------------------------------ the vault MCP service
ALLOW=(); for h in ${MCP_ALLOW_HOSTS:-}; do ALLOW+=(--allow-host "$h"); done
keep mcp python -m vault_agent.mcp_server --http --host 0.0.0.0 --port 8765 --vault "$VAULT_DIR" "${ALLOW[@]}"
for _ in $(seq 60); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8765/mcp -H 'Content-Type: application/json' -d '{}')" = 401 ] && break
  sleep 1
done
vault-agent status >/dev/null 2>&1 || log "the agent's config doesn't load: vault-agent status"

for c in claude codex gemini; do
  sudo -n -u "$RUNNER" -- env -i HOME=/home/runner PATH="/home/runner/.local/bin:/home/runner/.npm-global/bin:/usr/local/bin:/usr/bin:/bin" \
    sh -c 'command -v "$0"' "$c" >/dev/null 2>&1 && log "agent CLI for runner: $c installed"
done
case "$PROVIDER" in claude-login|codex|gemini)
  log "if the agent CLI isn't installed and signed in yet: docker compose exec -it vault-hub runner-cli install claude, then runner-cli login claude" ;;
esac

# ------------------------------------------------------------------ the schedule
# poll every 2 minutes; hourly commit at :07; the daily routine at AGENT_DAILY_TIME; backup at 03:30.
once() {      # once KEY PERIOD: true if KEY hasn't run in this period yet (remembered across restarts)
  local f="$SCHED/$1" p="$2"
  [ "$(cat "$f" 2>/dev/null)" = "$p" ] && return 1
  printf '%s' "$p" > "$f"
}
LOCK="$STATE/lock"
log "running: poll every 2 min, commit hourly, daily routine at $AGENT_DAILY_TIME, backup at 03:30"
while true; do
  now="$(date +%H:%M)"
  vault-agent poll >> "$LOGS/agent.log" 2>&1
  if [ "$(date +%M)" -ge 07 ] && once commit "$(date +%F-%H)"; then
    flock -w 900 "$LOCK" vault-autocommit >> "$LOGS/autocommit.log" 2>&1
  fi
  if [[ ! "$now" < "$AGENT_DAILY_TIME" ]] && once daily "$(date +%F)"; then
    vault-agent daily >> "$LOGS/agent.log" 2>&1
  fi
  if [ "${BACKUP:-1}" = 1 ] && [[ ! "$now" < "03:30" ]] && once backup "$(date +%F)"; then
    vault-backup >> "$LOGS/backup.log" 2>&1
  fi
  sleep 120
done
