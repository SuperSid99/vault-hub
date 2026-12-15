#!/bin/bash
# Syncthing as your user service, sharing the vault folder (run as your normal user).
# The web GUI listens only on this machine (127.0.0.1:8384); use hub/tailscale.sh to reach it from your devices.
#   hub/syncthing.sh
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
load_env
[ -n "$VAULT_DIR" ] && [ -d "$VAULT_DIR" ] || die "no vault folder yet: run hub/storage.sh first"
have syncthing || die "Syncthing isn't installed: run sudo hub/system.sh $USER first"

say "Syncthing service"
systemctl --user enable --now syncthing.service
API=http://127.0.0.1:8384
key() { syncthing cli config gui apikey get 2>/dev/null; }
for _ in $(seq 30); do [ -n "$(key)" ] && curl -fsS -o /dev/null -H "X-API-Key: $(key)" "$API/rest/system/ping" && break; sleep 1; done
KEY="$(key)"; [ -n "$KEY" ] || die "Syncthing didn't start (journalctl --user -u syncthing)"
st() { curl -fsS -H "X-API-Key: $KEY" -H "Content-Type: application/json" "$@"; }

say "Sharing $VAULT_DIR as folder \"$FOLDER_ID\""
if st "$API/rest/config/folders/$FOLDER_ID" >/dev/null 2>&1; then
  info "folder already set up"
else
  st -X POST "$API/rest/config/folders" -d "$(printf '{"id":"%s","label":"%s","path":"%s","type":"sendreceive","fsWatcherEnabled":true}' \
     "$FOLDER_ID" "Obsidian vault" "$VAULT_DIR")"
fi
# Keep old versions of changed and deleted files for a year (thinning out over time), unless you chose otherwise.
if st "$API/rest/config/folders/$FOLDER_ID" | grep -q '"versioning":{"type":""'; then
  st -X PATCH "$API/rest/config/folders/$FOLDER_ID" \
     -d '{"versioning":{"type":"staggered","params":{"maxAge":"31536000","cleanInterval":"3600"},"cleanupIntervalS":3600}}'
  info "file versioning on: old versions kept for a year"
fi

IGN="$VAULT_DIR/.stignore"
if [ ! -e "$IGN" ]; then
  cat > "$IGN" <<'EOF'
// Syncthing ignore patterns (local to this device)
.git
.obsidian/workspace.json
.obsidian/workspace-mobile.json
EOF
  info "wrote .stignore (git history and per-device window layout stay on each device)"
fi

if [ -z "$(st "$API/rest/config/gui" | grep -o '"user": *"[^"]\+"' || true)" ]; then
  say "Web GUI login"
  GUI_USER="$(ask 'GUI user name' "$USER")"
  if [ -t 0 ]; then
    read -r -s -p "   GUI password (not shown): " GUI_PW; echo
    [ -n "$GUI_PW" ] || die "empty password"
    # Syncthing stores a bcrypt hash of a plain-text password set this way.
    st -X PATCH "$API/rest/config/gui" -d "$(python3 -c 'import json,sys; print(json.dumps({"user":sys.argv[1],"password":sys.argv[2]}))' "$GUI_USER" "$GUI_PW")"
    unset GUI_PW
  else
    warn "not interactive: set a GUI user and password later in the web GUI"
  fi
fi

say "This machine's device ID (add it on your other devices):"
syncthing cli show system | python3 -c 'import json,sys; print("   " + json.load(sys.stdin)["myID"])'
