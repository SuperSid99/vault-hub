# shellcheck shell=bash
# Shared helpers for the vault-hub setup scripts. Source this; don't run it.

HUB_ENV="${HUB_ENV:-$HOME/.config/vault-hub/hub.env}"
HUB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC2034  # used by the scripts that source this file
REPO_DIR="$(dirname "$HUB_DIR")"

say()  { printf '\033[1m== %s\033[0m\n' "$*"; }
info() { printf '   %s\n' "$*"; }
warn() { printf '\033[33m!! %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31mxx %s\033[0m\n' "$*" >&2; exit 1; }

# ask "Question" default -> prints the answer (default when empty or non-interactive)
ask() {
  local q="$1" def="${2:-}" a=""
  if [ -t 0 ]; then
    read -r -p "   $q${def:+ [$def]}: " a
  fi
  printf '%s' "${a:-$def}"
}

# confirm "Question" -> 0 for yes. Non-interactive runs answer no, so nothing risky happens unattended.
confirm() {
  local a=""
  [ -t 0 ] || return 1
  read -r -p "   $1 [y/N]: " a
  [[ "$a" =~ ^[Yy] ]]
}

need_root()    { [ "$(id -u)" = 0 ] || die "run this with sudo"; }
need_nonroot() { [ "$(id -u)" != 0 ] || die "run this as your normal user, not with sudo"; }
have()         { command -v "$1" >/dev/null 2>&1; }

# Settings shared by every script live in hub.env (plain KEY=value lines).
load_env() {
  # shellcheck disable=SC1090
  [ -f "$HUB_ENV" ] && . "$HUB_ENV"
  : "${VAULT_DIR:=}"
  : "${FOLDER_ID:=obsidian-vault}"
  : "${BACKUP_REPO:=$HOME/backups/restic-vault}"
  : "${AGENT_DAILY_TIME:=07:00}"
}

# set_env KEY value: add or replace one line in hub.env
set_env() {
  mkdir -p "$(dirname "$HUB_ENV")"
  touch "$HUB_ENV"
  local tmp
  tmp="$(mktemp)"
  grep -v "^$1=" "$HUB_ENV" > "$tmp" || true
  printf '%s=%q\n' "$1" "$2" >> "$tmp"
  mv "$tmp" "$HUB_ENV"
}

# The vault is "present" only if Syncthing's marker is there: an unmounted drive leaves an empty folder.
vault_present() { [ -n "$VAULT_DIR" ] && [ -e "$VAULT_DIR/.stfolder" ]; }
