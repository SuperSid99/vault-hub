#!/bin/bash
# Daily encrypted, deduplicated snapshots of the vault (and the agent's config) with restic
# (run as your normal user). Keeps 7 daily, 4 weekly and 6 monthly snapshots; checks the repo weekly.
#   hub/backup.sh [REPO]          REPO defaults to ~/backups/restic-vault; any restic location works
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
load_env
have restic || die "restic isn't installed: run sudo hub/system.sh $USER first"
REPO="${1:-$BACKUP_REPO}"
set_env BACKUP_REPO "$REPO"
PWF="$HOME/.config/restic/password"

if [ ! -s "$PWF" ]; then
  mkdir -p "$(dirname "$PWF")" && chmod 700 "$(dirname "$PWF")"
  (umask 077; head -c 32 /dev/urandom | base64 > "$PWF")
  say "Made a restic password at $PWF"
  warn "Save a copy of it somewhere safe (a password manager): without it the backups can't be restored."
fi
export RESTIC_REPOSITORY="$REPO" RESTIC_PASSWORD_FILE="$PWF"
if ! restic cat config >/dev/null 2>&1; then
  [[ "$REPO" == *:* ]] || mkdir -p "$REPO"
  restic init -q
  say "Created restic repository $REPO"
fi
mkdir -p ~/.local/bin
install -m 755 "$HUB_DIR/bin/vault-backup" ~/.local/bin/vault-backup
info "daily backups are installed by hub/cron.sh"
