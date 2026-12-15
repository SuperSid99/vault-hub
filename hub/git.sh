#!/bin/bash
# Version history for the vault: a git repo, committed hourly when something changed, optionally pushed to
# a private GitHub repo with a deploy key that can only reach that one repo (run as your normal user).
#   hub/git.sh [git@github.com:you/your-vault.git]
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_nonroot
load_env
vault_present || die "vault not found at '$VAULT_DIR' (run hub/storage.sh and hub/syncthing.sh first)"
REMOTE="${1:-${GIT_REMOTE:-}}"

say "Git repository in $VAULT_DIR"
cd "$VAULT_DIR"
[ -d .git ] || git init -q -b main
[ -e .gitignore ] || cp "$REPO_DIR/agent/src/vault_agent/templates/vault/.gitignore" .gitignore
git config user.name >/dev/null || git config user.name "vault-hub"
git config user.email >/dev/null || git config user.email "vault-hub@$(hostname)"
git add -A
git diff --cached --quiet || git commit -qm "Initial commit"

CURRENT="$(git remote get-url origin 2>/dev/null || true)"
if [ -n "$CURRENT" ] && { [ -z "$REMOTE" ] || [ "$REMOTE" = "$CURRENT" ] || [[ "$CURRENT" == *"${REMOTE#git@github.com:}" ]]; }; then
  # already has a remote (e.g. from an earlier setup): keep it, and its key, if it works
  if GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15" git ls-remote -q origin >/dev/null 2>&1; then
    say "Keeping the existing remote $CURRENT (it works)"
    set_env GIT_REMOTE "$CURRENT"
    REMOTE=""
  else
    warn "the existing remote $CURRENT doesn't answer; setting it up again"
    REMOTE="${REMOTE:-$CURRENT}"
  fi
fi

if [ -n "$REMOTE" ]; then
  set_env GIT_REMOTE "$REMOTE"
  KEYF="$HOME/.ssh/vault_deploy_key"
  # an existing github-vault entry in ~/.ssh/config already names its key: keep using that one
  OLDKEY="$(awk '/^Host github-vault$/ {h=1; next} /^Host / {h=0} h && $1 == "IdentityFile" {print $2; exit}' ~/.ssh/config 2>/dev/null || true)"
  [ -n "$OLDKEY" ] && KEYF="${OLDKEY/#\~/$HOME}"
  if [[ "$REMOTE" == git@github.com:* ]]; then
    REPO_PATH="${REMOTE#git@github.com:}"
    mkdir -p ~/.ssh && chmod 700 ~/.ssh
    [ -e "$KEYF" ] || ssh-keygen -q -t ed25519 -N "" -C "vault-hub deploy key" -f "$KEYF"
    if ! grep -q "^Host github-vault$" ~/.ssh/config 2>/dev/null; then
      printf '\nHost github-vault\n  HostName github.com\n  User git\n  IdentityFile %s\n  IdentitiesOnly yes\n' "$KEYF" >> ~/.ssh/config
      chmod 600 ~/.ssh/config
    fi
    REMOTE="git@github-vault:$REPO_PATH"
    # trust GitHub's host key up front, so unattended pushes don't stop at the "are you sure" question
    ssh-keygen -F github.com >/dev/null 2>&1 || ssh-keyscan -t ed25519 github.com 2>/dev/null >> ~/.ssh/known_hosts
  fi
  git remote get-url origin >/dev/null 2>&1 && git remote set-url origin "$REMOTE" || git remote add origin "$REMOTE"
  if ! git push -q -u origin main 2>/dev/null; then
    say "Add this deploy key to the repo (GitHub: Settings > Deploy keys > Add, tick 'Allow write access'):"
    cat "$KEYF.pub"
    info "then run this script again."
    exit 0
  fi
  say "Pushed to $REMOTE"
fi

mkdir -p ~/.local/bin
install -m 755 "$HUB_DIR/bin/vault-autocommit" ~/.local/bin/vault-autocommit
info "hourly commits are installed by hub/cron.sh"
