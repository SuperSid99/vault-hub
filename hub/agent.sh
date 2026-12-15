#!/bin/bash
# Install vault-agent into its own Python environment and set up the vault for it (run as your normal user).
#   hub/agent.sh [PROVIDER]       PROVIDER: claude-login (default), claude, ollama, openai, openrouter
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
load_env
vault_present || die "vault not found at '$VAULT_DIR' (run hub/storage.sh and hub/syncthing.sh first)"
PROVIDER="${1:-claude-login}"
VENV="$HOME/.local/share/vault-hub/venv"

say "Installing vault-agent"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q --upgrade "$REPO_DIR/agent[all]"
# the version number doesn't change with every commit: make sure this checkout's code is what's installed
"$VENV/bin/pip" install -q --force-reinstall --no-deps "$REPO_DIR/agent"
mkdir -p ~/.local/bin
ln -sf "$VENV/bin/vault-agent" ~/.local/bin/vault-agent

say "Setting up the vault and config"
"$VENV/bin/vault-agent" init --vault "$VAULT_DIR" --provider "$PROVIDER"
CFG="${VAULT_AGENT_CONFIG:-$HOME/.config/vault-agent}/config.toml"
if [ -e "$VAULT_DIR/.stfolder" ] && ! grep -q '^require_marker' "$CFG"; then
  # don't run against an empty mount point if the vault's drive isn't mounted
  cp "$CFG" "$CFG.bak.$(date +%Y%m%d-%H%M%S)"
  sed -i '0,/^\[agent\]$/s//[agent]\nrequire_marker = ".stfolder"   # refuse to run if the vault isn'"'"'t mounted/' "$CFG"
  info "config: added require_marker (your previous config is saved next to it)"
fi

if [ "$PROVIDER" = claude-login ] && ! have claude && [ ! -x "$HOME/.local/bin/claude" ]; then
  warn "Claude Code isn't installed. Install it (https://claude.com/claude-code), then run \`claude\` once to sign in."
fi
info "scheduled runs are installed by hub/cron.sh"
