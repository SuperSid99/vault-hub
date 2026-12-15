#!/bin/bash
# The vault MCP service: one long-running server, as you, that is the only way the isolated agent CLIs can reach
# the vault (run as your normal user, after sudo hub/isolate.sh). Listens on 127.0.0.1 only and accepts only
# requests that carry a live run token. Then turns isolation on in the agent's config.
#   hub/mcp-service.sh [RUNNER] [PORT]          defaults: vault-runner 8765
#   hub/mcp-service.sh --service-only [PORT]    just the service (for hub/remote-mcp.sh), no isolation
#   hub/mcp-service.sh --off                    stop the service and turn isolation off
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
load_env
VENV="$HOME/.local/share/vault-hub/venv"
UNIT="$HOME/.config/systemd/user/vault-mcp.service"
CFG="${VAULT_AGENT_CONFIG:-$HOME/.config/vault-agent}/config.toml"

if [ "${1:-}" = "--off" ]; then
  systemctl --user disable --now vault-mcp.service 2>/dev/null || true
  if [ -f "$CFG" ] && grep -q '^\[isolation\]' "$CFG"; then
    cp "$CFG" "$CFG.bak.$(date +%Y%m%d-%H%M%S)"
    python3 - "$CFG" <<'EOF'
import re, sys
p = sys.argv[1]; s = open(p).read()
s = re.sub(r"(?ms)^# >>> isolation.*?^# <<< isolation\n?", "", s)
open(p, "w").write(s)
EOF
  fi
  say "Isolation off: the agent CLIs run as $USER again"
  exit 0
fi

ONLY=0
if [ "${1:-}" = "--service-only" ]; then ONLY=1; shift; PORT="${1:-${MCP_PORT:-8765}}"; RUNNER=""
else RUNNER="${1:-vault-runner}"; PORT="${2:-${MCP_PORT:-8765}}"; fi
set_env MCP_PORT "$PORT"
vault_present || die "vault not found at '$VAULT_DIR'"
[ -x "$VENV/bin/python" ] || die "vault-agent isn't installed: run hub/agent.sh first"
if [ "$ONLY" = 0 ]; then
  id "$RUNNER" >/dev/null 2>&1 || die "no user $RUNNER: run sudo hub/isolate.sh $USER first"
  sudo -n -u "$RUNNER" true 2>/dev/null || die "can't start programs as $RUNNER without a password: run sudo hub/isolate.sh $USER"
fi
ALLOW=""
for h in ${MCP_ALLOW_HOSTS:-}; do ALLOW+=" --allow-host $h"; done

say "vault-mcp service (127.0.0.1:$PORT)"
mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<EOF
[Unit]
Description=vault-hub: vault tools for the agent CLIs (MCP, local only, run tokens required)
After=network.target

[Service]
# wait for the vault (it may be on a drive that mounts late)
ExecStartPre=/bin/sh -c 'for i in \$(seq 90); do [ -e "$VAULT_DIR/.stfolder" ] && exit 0; sleep 2; done; exit 1'
ExecStart=$VENV/bin/python -m vault_agent.mcp_server --http --host 127.0.0.1 --port $PORT --vault $VAULT_DIR$ALLOW
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now vault-mcp.service
systemctl --user restart vault-mcp.service
for _ in $(seq 30); do
  code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:$PORT/mcp" -d '{}' || true)"
  [ "$code" = 401 ] && break
  sleep 1
done
[ "${code:-}" = 401 ] || die "the service didn't come up (journalctl --user -u vault-mcp)"
info "up, and refusing requests without a token"
[ "$ONLY" = 1 ] && exit 0

say "Turning isolation on in $CFG"
[ -f "$CFG" ] || die "no $CFG: run hub/agent.sh first"
if grep -q '^\[isolation\]' "$CFG"; then
  info "already has an [isolation] section; leaving it as it is"
else
  cp "$CFG" "$CFG.bak.$(date +%Y%m%d-%H%M%S)"
  cat >> "$CFG" <<EOF

# >>> isolation (added by hub/mcp-service.sh; remove with hub/mcp-service.sh --off)
# Claude Code, Codex and Gemini CLI run as $RUNNER and reach the vault only through the vault MCP service.
[isolation]
user = "$RUNNER"
url = "http://127.0.0.1:$PORT/mcp"
# <<< isolation
EOF
  info "added [isolation]: user = $RUNNER"
fi
"$VENV/bin/vault-agent" status | sed -n '1,3p' | sed 's/^/   /'
info "each CLI must be installed and signed in for $RUNNER: hub/runner-cli.sh"
