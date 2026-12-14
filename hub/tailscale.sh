#!/bin/bash
# Join your tailnet and publish the Syncthing GUI on it, over HTTPS, to your own devices only
# (run as your normal user; needs `sudo hub/system.sh USER --tailscale` first).
#   hub/tailscale.sh
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
have tailscale || die "Tailscale isn't installed: run sudo hub/system.sh $USER --tailscale"

if ! tailscale status >/dev/null 2>&1; then
  say "Sign in to Tailscale: open the link below in a browser"
  tailscale up
fi
IP="$(tailscale ip -4 | head -1)"
DNS="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
say "Tailscale IP: $IP"

# Syncthing refuses requests whose Host header isn't localhost unless this is off; the GUI still only
# listens on 127.0.0.1 and `tailscale serve` only answers devices on your tailnet.
syncthing cli config gui insecure-skip-host-check set true
tailscale serve --bg --https=443 http://127.0.0.1:8384 >/dev/null
say "Syncthing GUI on your tailnet: https://$DNS"
info "(not reachable from the internet; turn on HTTPS certificates for your tailnet if the page won't load)"
