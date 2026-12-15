#!/bin/bash
# System packages and services (run with sudo): Syncthing (official apt repo), restic, git, Python venv,
# user lingering (so your services run without you logged in) and, optionally, Tailscale.
#   sudo hub/system.sh USER [--tailscale]
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_root
U="${1:-${SUDO_USER:-}}"
[ -n "$U" ] && id "$U" >/dev/null 2>&1 || die "usage: sudo $0 USER [--tailscale]"
TS=0; [ "${2:-}" = "--tailscale" ] && TS=1

say "Packages"
apt-get update -qq
apt-get install -y -qq curl ca-certificates gnupg git restic python3-venv exfatprogs >/dev/null

say "Syncthing (official repository, stable)"
if have syncthing && ! grep -qs "apt.syncthing.net" /etc/apt/sources.list.d/*.list; then
  # don't switch an existing Syncthing to another source (and possibly another major version) behind your back
  info "already installed from elsewhere, keeping it: $(syncthing --version | head -1)"
else
mkdir -p /etc/apt/keyrings
curl -fsSL -o /etc/apt/keyrings/syncthing-archive-keyring.gpg https://syncthing.net/release-key.gpg
echo "deb [signed-by=/etc/apt/keyrings/syncthing-archive-keyring.gpg] https://apt.syncthing.net/ syncthing stable-v2" \
  > /etc/apt/sources.list.d/syncthing.list
printf 'Package: *\nPin: origin apt.syncthing.net\nPin-Priority: 990\n' > /etc/apt/preferences.d/syncthing.pref
apt-get update -qq
apt-get install -y -qq syncthing >/dev/null
info "$(syncthing --version | head -1)"
fi

say "Lingering for $U (user services start at boot)"
loginctl enable-linger "$U"

if [ "$TS" = 1 ]; then
  say "Tailscale"
  have tailscale || curl -fsSL https://tailscale.com/install.sh | sh
  systemctl enable --now tailscaled
  tailscale set --operator="$U"          # lets $U run `tailscale up` and `tailscale serve` without sudo
  info "$(tailscale version | head -1)"
fi
say "Done"
