#!/bin/bash
# Let other apps use the vault tools: Claude Desktop, Claude Code or Cursor on your laptop, and any other MCP
# client, from your own devices on your tailnet (run as your normal user, after hub/agent.sh and hub/tailscale.sh).
#
#   hub/remote-mcp.sh [HTTPS_PORT]      default 8443: https://<this hub>.<tailnet>.ts.net:8443/mcp
#   hub/remote-mcp.sh --off             stop publishing it (device tokens stay until you remove them)
#
# Not on the internet: `tailscale serve` only answers devices on your tailnet. Every request also needs a device
# token, one per app, made with `vault-agent client add NAME [--read-only]` and removed with
# `vault-agent client remove NAME`. Apps get the same guarded tools as the agent: no deletions, no edits outside
# the vault, new notes only in Agent/, moves only through suggestions you approve.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
load_env
CFG="${VAULT_AGENT_CONFIG:-$HOME/.config/vault-agent}/config.toml"
have tailscale && tailscale status >/dev/null 2>&1 || die "Tailscale isn't connected: run hub/tailscale.sh first"
[ -f "$CFG" ] || die "vault-agent isn't set up: run hub/agent.sh first"
strip_remote() {
  python3 - "$CFG" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read()
open(p, "w").write(re.sub(r"(?ms)^# >>> remote.*?^# <<< remote\n?", "", s))
PY
}

if [ "${1:-}" = "--off" ]; then
  [ -n "${MCP_REMOTE_PORT:-}" ] && tailscale serve --https="$MCP_REMOTE_PORT" off 2>/dev/null || true
  set_env MCP_REMOTE_PORT ""
  strip_remote
  say "The vault tools are no longer published on your tailnet"
  exit 0
fi

HPORT="${1:-${MCP_REMOTE_PORT:-8443}}"
[ "$HPORT" != 443 ] || die "443 is the Syncthing GUI's port; pick another (e.g. 8443)"
DNS="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
URL="https://$DNS:$HPORT/mcp"

say "Vault MCP service"
set_env MCP_ALLOW_HOSTS "$DNS"
set_env MCP_REMOTE_PORT "$HPORT"
load_env
if grep -q '^\[isolation\]' "$CFG"; then
  "$HUB_DIR/mcp-service.sh" "$(sed -n 's/^user *= *"\(.*\)"/\1/p' "$CFG" | head -1)" "${MCP_PORT:-8765}" | sed -n '1,4p'
else
  "$HUB_DIR/mcp-service.sh" --service-only "${MCP_PORT:-8765}"
fi
load_env

say "Publishing it on your tailnet"
tailscale serve --bg --https="$HPORT" "http://127.0.0.1:${MCP_PORT:-8765}" >/dev/null
for _ in $(seq 20); do
  code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$URL" -H 'Content-Type: application/json' -d '{}' || true)"
  [ "$code" = 401 ] && break
  sleep 1
done
[ "${code:-}" = 401 ] || die "$URL answered $code instead of asking for a token; check 'tailscale serve status' and that your tailnet has HTTPS certificates turned on"
info "$URL (your tailnet only; a token is required)"

strip_remote
cat >> "$CFG" <<CONF

# >>> remote (added by hub/remote-mcp.sh; remove with hub/remote-mcp.sh --off)
[remote]
url = "$URL"
# <<< remote
CONF

say "Next: one token per app"
info "vault-agent client add laptop-claude              read and (carefully) edit"
info "vault-agent client add phone --read-only          only list, read and search"
info "It prints the token once, with the setup for Claude Code, Claude Desktop and Cursor."
