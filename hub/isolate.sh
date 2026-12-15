#!/bin/bash
# Run the coding-agent CLIs (Claude Code, Codex, Gemini CLI) as a separate, low-permission user (run with sudo).
#
#   sudo hub/isolate.sh OWNER [RUNNER]        RUNNER defaults to vault-runner
#
# Creates RUNNER (no password, can't log in over the network) and lets OWNER, and only OWNER, start programs as
# RUNNER without a password. RUNNER can read the vault but not change it, and can't read OWNER's home folder
# (API keys, config, SSH keys). The agent CLIs then reach the vault only through the vault MCP service, which
# runs as OWNER (hub/mcp-service.sh). Nothing about OWNER's own permissions changes.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_root
OWNER="${1:-${SUDO_USER:-}}"; RUNNER="${2:-vault-runner}"
id "$OWNER" >/dev/null 2>&1 || die "usage: sudo $0 OWNER [RUNNER]"
[ "$OWNER" != "$RUNNER" ] || die "OWNER and RUNNER must be different users"
OWNER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)"
# shellcheck disable=SC2034  # read by load_env
HUB_ENV="$OWNER_HOME/.config/vault-hub/hub.env"
load_env

say "User $RUNNER"
if id "$RUNNER" >/dev/null 2>&1; then
  info "already exists"
else
  useradd --system --create-home --home-dir "/var/lib/$RUNNER" --shell /bin/bash \
          --comment "vault-hub agent CLIs" "$RUNNER"
  passwd -l "$RUNNER" >/dev/null                 # no password: nobody can log in as it, only sudo from OWNER
  info "created, home /var/lib/$RUNNER, no password"
fi
RUNNER_HOME="$(getent passwd "$RUNNER" | cut -d: -f6)"
chmod 700 "$RUNNER_HOME"
install -d -o "$RUNNER" -g "$(id -gn "$RUNNER")" -m 700 "$RUNNER_HOME/work"

say "Permission for $OWNER to run programs as $RUNNER"
RULE="/etc/sudoers.d/vault-hub-$RUNNER"
TMP="$(mktemp)"
printf '# vault-hub: %s may start the agent CLIs as %s (a user with fewer rights than %s)\n%s ALL=(%s) NOPASSWD: ALL\n' \
  "$OWNER" "$RUNNER" "$OWNER" "$OWNER" "$RUNNER" > "$TMP"
visudo -cqf "$TMP" || { rm -f "$TMP"; die "sudoers rule failed validation; nothing changed"; }
install -m 440 -o root -g root "$TMP" "$RULE"
rm -f "$TMP"
info "$RULE"

say "Checking what $RUNNER can reach"
ok=1
home_mode="$(stat -c %a "$OWNER_HOME")"
if [ "${home_mode: -1}" != 0 ] || [ "${home_mode: -2:1}" != 0 ]; then
  warn "$OWNER_HOME is $home_mode: other users can look inside it. Make it private with: chmod 700 $OWNER_HOME"
  ok=0
fi
if [ -n "$VAULT_DIR" ] && [ -d "$VAULT_DIR" ]; then
  if sudo -u "$RUNNER" test -w "$VAULT_DIR"; then
    warn "$RUNNER can write to $VAULT_DIR; it should only be able to read it"
    ok=0
  else
    info "vault $VAULT_DIR: $RUNNER can't write to it"
  fi
fi
for f in "$OWNER_HOME/.config/vault-agent/secrets.env" "$OWNER_HOME/.ssh"; do
  if [ -e "$f" ] && sudo -u "$RUNNER" test -r "$f"; then
    warn "$RUNNER can read $f"
    ok=0
  fi
done
[ "$ok" = 1 ] && info "$RUNNER can't read $OWNER's home folder or change the vault"

say "Next (as $OWNER, no sudo):"
info "hub/mcp-service.sh                  start the vault MCP service and turn isolation on"
info "hub/runner-cli.sh install claude    install a CLI for $RUNNER (claude, codex or gemini)"
info "hub/runner-cli.sh login claude      sign it in"
