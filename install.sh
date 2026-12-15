#!/bin/bash
# vault-hub installer: turns a Debian-family Linux machine (Raspberry Pi OS, Debian, Ubuntu) into an always-on
# hub for an Obsidian vault. Run it as your normal user; it asks for your sudo password for the system steps.
#
#   ./install.sh                 asks a few questions, then sets everything up
#   ./install.sh --yes [...]     no questions: the options below, or what's already set up, or the defaults
#
#   --folder PATH                keep the vault in a folder (default ~/vaults/main)
#   --drive UUID [--size GB]     keep it on an existing USB drive (never formatted; see hub/storage.sh)
#   --tailscale | --no-tailscale reach the hub from your devices anywhere (default: yes)
#   --git-remote URL | --no-git-remote   push the vault's history to a private repo (git@github.com:you/vault.git)
#   --backup-repo REPO           where restic keeps the backups (default ~/backups/restic-vault)
#   --provider NAME              the agent's model provider: claude-login (default), codex, gemini, claude, ollama,
#                                openai, openrouter
#   --no-agent                   skip the vault agent
#   --isolate | --no-isolate     run the agent CLIs as a separate low-permission user (default: yes)
#
# Safe to run again: whatever is already set up (a mounted vault, a Syncthing folder, a git remote, backups, the
# agent's config, scheduled jobs from an earlier setup) is found and kept. hub/*.sh run the steps one by one.
set -euo pipefail
. "$(dirname "$0")/hub/lib.sh"
need_nonroot
load_env

YES=0; FOLDER=""; DRIVE=""; SIZE=""; TS=""; REMOTE=""; NOREMOTE=0; BREPO=""; PROVIDER=""; AGENT=1; ISO=""
while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y)        YES=1 ;;
    --folder)        FOLDER="$2"; shift ;;
    --drive)         DRIVE="$2"; shift ;;
    --size)          SIZE="$2"; shift ;;
    --tailscale)     TS=1 ;;
    --no-tailscale)  TS=0 ;;
    --git-remote)    REMOTE="$2"; shift ;;
    --no-git-remote) NOREMOTE=1 ;;
    --backup-repo)   BREPO="$2"; shift ;;
    --provider)      PROVIDER="$2"; shift ;;
    --no-agent)      AGENT=0 ;;
    --isolate)       ISO=1 ;;
    --no-isolate)    ISO=0 ;;
    -h|--help)       sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
  shift
done
[ "$YES" = 1 ] && exec </dev/null           # no questions: ask() takes defaults, confirm() says no
yesno() {                                    # yesno "Question" default(1/0) -> 1 or 0
  local a; a="$(ask "$1 (y/n)" "$([ "$2" = 1 ] && echo y || echo n)")"
  [[ "$a" =~ ^[Yy] ]] && echo 1 || echo 0
}

say "vault-hub installer"
have apt-get && have systemctl || die "this needs a Debian-family Linux with systemd (Raspberry Pi OS, Debian, Ubuntu)"
have sudo || die "sudo isn't installed"
info "user: $USER   machine: $(hostname)   $(. /etc/os-release && echo "$PRETTY_NAME")"

# ------------------------------------------------------------------ questions (skipped for what's already set up)
if vault_present; then
  info "vault: $VAULT_DIR (already set up, kept)"
  WHERE=keep
elif [ -n "$DRIVE" ]; then WHERE=drive
elif [ -n "$FOLDER" ]; then WHERE=folder
else
  say "Where should the vault live?"
  info "1) a folder on this machine (fine for an SD card or SSD)"
  info "2) an existing USB drive, kept as it is: your other files on it are not touched"
  if [ "$(ask "1 or 2" 1)" = 2 ]; then
    WHERE=drive
    lsblk -pno NAME,SIZE,FSTYPE,LABEL,UUID,TRAN | awk '$NF == "usb" || $0 ~ /^[├└│ ]/' | sed 's/^/     /'
    DRIVE="$(ask "UUID of the partition to use (from the list above)" "")"
    [ -n "$DRIVE" ] || die "no drive chosen"
  else
    WHERE=folder
    FOLDER="$(ask "Folder" "$HOME/vaults/main")"
  fi
fi
FOLDER="${FOLDER:-$HOME/vaults/main}"

if [ -z "$TS" ]; then
  if have tailscale && tailscale status >/dev/null 2>&1; then TS=1; info "Tailscale: already connected, kept"
  else
    say "Reach the hub from your phone and laptop anywhere?"
    info "Tailscale makes a private network of your own devices (free for personal use)."
    TS="$(yesno "Set up Tailscale" 1)"
  fi
fi

CUR_REMOTE="$( [ -n "$VAULT_DIR" ] && git -C "$VAULT_DIR" remote get-url origin 2>/dev/null || true)"
if [ "$NOREMOTE" = 1 ]; then REMOTE=""
elif [ -z "$REMOTE" ] && [ -n "$CUR_REMOTE" ]; then info "git remote: $CUR_REMOTE (kept)"
elif [ -z "$REMOTE" ]; then
  say "Version history"
  info "Every change is committed to git on the hub, hourly. Optionally, it's also pushed to a private repo"
  info "(create an empty private repo on GitHub first). Leave empty to keep history on the hub only."
  REMOTE="$(ask "Private repo, e.g. git@github.com:you/my-vault.git" "")"
fi

if [ "$AGENT" = 1 ] && [ -z "$PROVIDER" ]; then
  if [ -f "$HOME/.config/vault-agent/config.toml" ]; then
    info "agent: existing config kept (~/.config/vault-agent/config.toml)"
    PROVIDER="$(sed -n 's/^provider *= *"\([^"]*\)".*/\1/p' "$HOME/.config/vault-agent/config.toml" | head -1)"
  else
    say "The vault agent: who does the thinking?"
    info "claude-login  Claude Code with your Claude subscription (sign in once)"
    info "codex         Codex CLI with your ChatGPT subscription"
    info "gemini        Gemini CLI with your Google account (has a free tier)"
    info "claude        the Anthropic API (an API key, pay per use)"
    info "ollama        a model running locally or on your network (free, slower)"
    info "openai / openrouter   those APIs with a key"
    info "none          no agent: just sync, history and backups"
    PROVIDER="$(ask "Provider" claude-login)"
    [ "$PROVIDER" = none ] && AGENT=0
  fi
fi
PROVIDER="${PROVIDER:-claude-login}"
case "$PROVIDER" in claude-login) CLI=claude ;; codex) CLI=codex ;; gemini) CLI=gemini ;; *) CLI="" ;; esac

if [ "$AGENT" = 1 ] && [ -n "$CLI" ] && [ -z "$ISO" ]; then
  if id vault-runner >/dev/null 2>&1; then ISO=1; info "isolation: vault-runner exists, kept"
  else
    say "Run $CLI as a separate user?"
    info "Recommended: the agent CLI then can't change the vault except through the guarded vault tools,"
    info "and can't read your files or keys. You sign it in once more, for that user."
    ISO="$(yesno "Isolate" 1)"
  fi
fi
[ -n "$CLI" ] || ISO=0

# ------------------------------------------------------------------ the steps
H="$HUB_DIR"
say "Setting up (sudo will ask for your password)"
TSARG=(); [ "$TS" = 1 ] && TSARG=(--tailscale)
sudo "$H/system.sh" "$USER" "${TSARG[@]}"
case "$WHERE" in
  drive)  sudo "$H/storage.sh" "$USER" drive "$DRIVE" ${SIZE:+"$SIZE"} ;;
  folder) sudo "$H/storage.sh" "$USER" folder "$FOLDER" ;;
esac
load_env
"$H/syncthing.sh"
[ "$TS" = 1 ] && "$H/tailscale.sh"
"$H/git.sh" ${REMOTE:+"$REMOTE"}
"$H/backup.sh" ${BREPO:+"$BREPO"}
if [ "$AGENT" = 1 ]; then
  "$H/agent.sh" "$PROVIDER"
  if [ "$ISO" = 1 ]; then
    sudo "$H/isolate.sh" "$USER"
    "$H/mcp-service.sh"
    if ! "$H/runner-cli.sh" check | grep -q "$CLI: installed"; then
      "$H/runner-cli.sh" install "$CLI"
    fi
  fi
fi
"$H/cron.sh"

# ------------------------------------------------------------------ what's left for you
say "Done. What's left:"
n=1
step() { info "$n. $*"; n=$((n + 1)); }
[ "$TS" = 1 ] && step "Open the Syncthing GUI from a device on your tailnet: $(tailscale serve status 2>/dev/null | awk '/^https/ {print $1; exit}')"
step "Add your devices in Syncthing and share the \"$FOLDER_ID\" folder with them (docs/devices.md)"
if [ "$AGENT" = 1 ] && [ -n "$CLI" ]; then
  if [ "$ISO" = 1 ]; then
    "$H/runner-cli.sh" check | grep -q "$CLI: installed.*signed in: yes" || step "Sign $CLI in for the agent: hub/runner-cli.sh login $CLI"
  else
    step "Sign $CLI in, if you haven't: run \`$CLI\` once"
  fi
elif [ "$AGENT" = 1 ]; then
  step "Put your API key in ~/.config/vault-agent/secrets.env"
fi
[ "$AGENT" = 1 ] && step "Check it: vault-agent status   then write \"@agent hello\" in any note"
step "Save the backup password somewhere safe: ~/.config/restic/password"
