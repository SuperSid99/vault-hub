#!/bin/bash
# Install, sign in and check the agent CLIs for the isolation user (run as your normal user).
#   hub/runner-cli.sh install claude|codex|gemini
#   hub/runner-cli.sh login   claude|codex|gemini      interactive: follow the sign-in link it prints
#   hub/runner-cli.sh check                            which CLIs are installed and signed in
# RUNNER defaults to vault-runner; set RUNNER=name to change it.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
RUNNER="${RUNNER:-vault-runner}"
ACTION="${1:-check}"; CLI="${2:-}"
id "$RUNNER" >/dev/null 2>&1 || die "no user $RUNNER: run sudo hub/isolate.sh $USER first"
RHOME="$(getent passwd "$RUNNER" | cut -d: -f6)"
RPATH="$RHOME/.local/bin:$RHOME/.npm-global/bin:/usr/local/bin:/usr/bin:/bin"
as_runner() { sudo -n -u "$RUNNER" -- env -i HOME="$RHOME" USER="$RUNNER" PATH="$RPATH" LANG=C.UTF-8 TERM="${TERM:-xterm}" \
              sh -c 'cd "$HOME" && exec "$@"' sh "$@"; }
bin_of() { case "$1" in claude) echo claude;; codex) echo codex;; gemini) echo gemini;; *) die "unknown CLI '$1' (claude, codex or gemini)";; esac; }

npm_install() {
  have npm || die "Node.js isn't installed: sudo apt install nodejs npm (Node 20 or newer), then run this again"
  as_runner sh -c 'npm config set prefix "$HOME/.npm-global" && npm install -g --no-fund --no-audit "$0"' "$1"
}

case "$ACTION" in
install)
  [ -n "$CLI" ] || die "usage: $0 install claude|codex|gemini"
  say "Installing $CLI for $RUNNER"
  case "$CLI" in
    claude) as_runner bash -c 'curl -fsSL https://claude.ai/install.sh | bash' ;;
    codex)  npm_install @openai/codex ;;
    gemini) npm_install @google/gemini-cli ;;
    *) bin_of "$CLI" ;;
  esac
  as_runner "$(bin_of "$CLI")" --version
  info "now sign it in: $0 login $CLI"
  ;;
login)
  [ -n "$CLI" ] || die "usage: $0 login claude|codex|gemini"
  [ -t 0 ] || die "sign-in is interactive: run this in a terminal"
  say "Signing in $CLI for $RUNNER: follow the link it shows, then quit it (/exit or Ctrl-C)"
  case "$CLI" in
    codex)  as_runner codex login ;;
    *)      as_runner "$(bin_of "$CLI")" ;;
  esac
  ;;
check)
  say "Agent CLIs for $RUNNER"
  for c in claude codex gemini; do
    if as_runner sh -c 'command -v "$0" >/dev/null' "$c" 2>/dev/null; then
      v="$(as_runner "$c" --version 2>/dev/null | head -1)"
      case "$c" in
        claude) signed="$(as_runner claude auth status 2>/dev/null | python3 -c 'import json, sys
d = json.load(sys.stdin)
print(("yes, until " + str(d.get("loginExpiresAt") or "?")[:10]) if d.get("loggedIn") else "no")' 2>/dev/null || echo no)" ;;
        codex)  signed="$(as_runner sh -c 'test -s "$HOME/.codex/auth.json"' && echo yes || echo no)" ;;
        gemini) signed="$(as_runner sh -c 'test -s "$HOME/.gemini/oauth_creds.json"' && echo yes || echo no)" ;;
      esac
      info "$c: installed ($v), signed in: $signed"
    else
      info "$c: not installed"
    fi
  done
  ;;
*) die "usage: $0 install|login|check [claude|codex|gemini]" ;;
esac
