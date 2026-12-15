#!/bin/bash
# Take vault-hub's services and scheduled jobs off this machine (run as your normal user).
#
#   ./uninstall.sh            stop the scheduled jobs, the vault MCP service and the agent; remove the agent's
#                             program files and (asks first) the vault-runner user
#
# Never touches your vault, its git history, your backups, the backup password, Syncthing's sharing, Tailscale,
# the agent's config or /etc/fstab: those are yours to keep or remove (shown at the end).
set -euo pipefail
. "$(dirname "$0")/hub/lib.sh"
need_nonroot
load_env

say "Scheduled jobs"
"$HUB_DIR/cron.sh" --remove >/dev/null
info "removed the vault-hub block from your crontab"

if [ -n "${MCP_REMOTE_PORT:-}" ]; then
  "$HUB_DIR/remote-mcp.sh" --off >/dev/null && info "stopped publishing the vault tools on your tailnet"
fi

say "Vault MCP service"
if [ -f "$HOME/.config/systemd/user/vault-mcp.service" ]; then
  "$HUB_DIR/mcp-service.sh" --off >/dev/null
  rm -f "$HOME/.config/systemd/user/vault-mcp.service"
  systemctl --user daemon-reload
  info "stopped and removed; isolation turned off in the agent config"
else
  info "not installed"
fi

say "Agent program files"
rm -rf "$HOME/.local/share/vault-hub/venv"
rm -f "$HOME/.local/bin/vault-agent" "$HOME/.local/bin/vault-autocommit" "$HOME/.local/bin/vault-backup"
info "removed the agent's Python environment and the vault-agent, vault-autocommit and vault-backup commands"

if id vault-runner >/dev/null 2>&1; then
  say "The vault-runner user"
  if confirm "Remove vault-runner, its home folder (with its CLI sign-ins) and its sudo rule? (asks for sudo)"; then
    sudo rm -f /etc/sudoers.d/vault-hub-vault-runner
    sudo userdel -r vault-runner 2>/dev/null || sudo userdel vault-runner
    info "removed"
  else
    info "kept"
  fi
fi

say "Kept (remove them yourself if you want):"
info "the vault:              ${VAULT_DIR:-?} (with its .git history)"
info "backups:                ${BACKUP_REPO} (password: ~/.config/restic/password)"
info "agent config and state: ~/.config/vault-agent  ~/.local/state/vault-agent"
info "hub settings:           ~/.config/vault-hub"
info "Syncthing:              systemctl --user disable --now syncthing   (devices keep their copies)"
info "Tailscale:              sudo tailscale serve reset; sudo tailscale down"
info "the drive mounts:       /etc/fstab lines for the vault (if you used a drive)"
