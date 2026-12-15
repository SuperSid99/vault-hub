#!/bin/bash
# Install the scheduled jobs for whatever parts are set up (run as your normal user; safe to re-run).
# Jobs live between "# >>> vault-hub" and "# <<< vault-hub" in your crontab; other entries are kept.
#   hub/cron.sh              add or refresh the jobs
#   hub/cron.sh --remove     take them out again
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
load_env
BIN="$HOME/.local/bin"
LOGS="$HOME/.cache/vault-hub"
LOCK="$HOME/.local/state/vault-agent/lock"
mkdir -p "$LOGS" "$(dirname "$LOCK")"

block=""
if [ "${1:-}" != "--remove" ]; then
  HH="${AGENT_DAILY_TIME%%:*}"; MM="${AGENT_DAILY_TIME##*:}"
  HH=$((10#$HH)); MM=$((10#$MM))
  # the agent and the hourly commit share a lock so a commit never lands in the middle of an agent run
  [ -x "$BIN/vault-autocommit" ] && block+="7 * * * * flock -w 900 $LOCK $BIN/vault-autocommit >> $LOGS/autocommit.log 2>&1"$'\n'
  [ -x "$BIN/vault-backup" ]     && block+="30 3 * * * $BIN/vault-backup >> $LOGS/backup.log 2>&1"$'\n'
  if [ -x "$BIN/vault-agent" ]; then
    block+="*/2 * * * * $BIN/vault-agent poll >> $LOGS/agent.log 2>&1"$'\n'
    block+="$MM $HH * * * $BIN/vault-agent daily >> $LOGS/agent.log 2>&1"$'\n'
  fi
fi

current="$(crontab -l 2>/dev/null || true)"
kept="$(printf '%s\n' "$current" | sed '/^# >>> vault-hub/,/^# <<< vault-hub/d')"
# jobs from an earlier, hand-made setup would run twice next to the new ones
legacy="$(printf '%s\n' "$kept" | grep -E '^[^#].*(vault-agent|vault-autocommit|vault-backup)' || true)"
if [ -n "$legacy" ] && [ "${1:-}" != "--remove" ]; then
  warn "these jobs from an earlier setup do the same work as the new ones:"
  printf '%s\n' "$legacy" | sed 's/^/     /' >&2
  if [ "${VAULT_HUB_REPLACE_OLD_JOBS:-}" = yes ] || confirm "Replace them with the new jobs?"; then
    mkdir -p "$HOME/.config/vault-hub"
    printf '%s\n' "$current" > "$HOME/.config/vault-hub/crontab.bak.$(date +%Y%m%d-%H%M%S)"
    kept="$(printf '%s\n' "$kept" | grep -vxF -f <(printf '%s\n' "$legacy") || true)"
    info "old jobs taken out (your previous crontab is saved in ~/.config/vault-hub/)"
  else
    warn "keeping them: the work will be done twice until you remove them (crontab -e)"
  fi
fi
{
  printf '%s\n' "$kept" | sed '/^$/N;/^\n$/D'
  if [ -n "$block" ]; then
    printf '# >>> vault-hub (managed by vault-hub/hub/cron.sh)\nPATH=%s:/usr/local/bin:/usr/bin:/bin\n%s# <<< vault-hub\n' "$BIN" "$block"
  fi
} | crontab -
say "Scheduled jobs:"
crontab -l | sed -n '/^# >>> vault-hub/,/^# <<< vault-hub/p' | sed 's/^/   /'
