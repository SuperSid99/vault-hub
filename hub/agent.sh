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
mkdir -p ~/.local/bin
ln -sf "$VENV/bin/vault-agent" ~/.local/bin/vault-agent

say "Setting up the vault and config"
"$VENV/bin/vault-agent" init --vault "$VAULT_DIR" --provider "$PROVIDER"

if [ "$PROVIDER" = claude-login ] && ! have claude && [ ! -x "$HOME/.local/bin/claude" ]; then
  warn "Claude Code isn't installed. Install it (https://claude.com/claude-code), then run \`claude\` once to sign in."
fi
info "scheduled runs are installed by hub/cron.sh"
