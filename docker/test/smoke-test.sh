#!/bin/bash
# Start the image and check each part works: docker/test/smoke-test.sh IMAGE
set -euo pipefail
IMG="${1:-vault-hub:test}"; C=vault-hub-smoke
cd "$(dirname "$0")"
pass() { printf 'ok    %s\n' "$*"; }
fail() {
  printf 'FAIL  %s\n' "$*"
  local logs
  logs="$( { docker logs "$C" 2>&1 | tail -40; docker exec "$C" sh -c 'tail -n 20 ~/.cache/vault-hub/*.log' 2>&1; } | tail -80)"
  printf '%s\n' "$logs"
  # in GitHub Actions, also as an annotation on the run
  if [ -n "${GITHUB_ACTIONS:-}" ]; then
    logs="${logs//'%'/'%25'}"; logs="${logs//$'\n'/'%0A'}"
    printf '::error title=smoke test: %s::%s\n' "$*" "$logs"
  fi
  exit 1
}
x() { docker exec "$C" "$@"; }
docker rm -f "$C" >/dev/null 2>&1 || true
trap 'docker rm -f "$C" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$C" -e START_EMPTY=1 -e TZ=Etc/UTC -p 127.0.0.1:18384:8384 -p 127.0.0.1:18765:8765 "$IMG" >/dev/null

for _ in $(seq 90); do docker logs "$C" 2>&1 | grep -q "running: poll every" && break; sleep 2; done
docker logs "$C" 2>&1 | grep -q "running: poll every" || fail "container didn't finish starting"
pass "started: $(docker logs "$C" 2>&1 | grep -c .) log lines"

docker logs "$C" 2>&1 | grep -q "Syncthing device ID: [A-Z0-9-]\{20,\}" && pass "Syncthing up, device ID shown" || fail "Syncthing"
[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18384/)" = 200 ] && pass "Syncthing GUI reachable on the published port" || fail "Syncthing GUI"
[ "$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:18765/mcp -H 'Content-Type: application/json' -d '{}')" = 401 ] \
  && pass "vault MCP service refuses requests without a token" || fail "MCP service"
x test -d /vault/.git && x test -f /vault/Agent/README.md && pass "vault: git history and agent files" || fail "vault setup"
x grep -q '^\[isolation\]' /home/hub/.config/vault-agent/config.toml && pass "isolation on in config" || fail "isolation config"
x test -s /home/hub/.config/restic/password && x sh -c 'RESTIC_PASSWORD_FILE=~/.config/restic/password restic -r ~/backups/restic-vault cat config >/dev/null' \
  && pass "restic repository ready" || fail "restic"
[ "$(x sudo -n -u runner id -un)" = runner ] && pass "hub can run programs as runner" || fail "sudo to runner"
x sudo -n -u runner test -w /vault && fail "runner can write the vault" || pass "runner can't write the vault"
x sudo -n -u runner cat /home/hub/.config/vault-agent/config.toml >/dev/null 2>&1 && fail "runner can read hub's config" || pass "runner can't read hub's files"
x sudo -n true 2>/dev/null && fail "hub can become root" || pass "hub can't become root"

docker cp fake-claude "$C:/tmp/claude"
docker exec -u root "$C" sh -c 'install -d -o runner -g runner /home/runner/.local/bin && install -o runner -m 755 /tmp/claude /home/runner/.local/bin/claude'
x sh -c 'printf "# Hello\n\n@agent hi\n" > /vault/Hello.md && touch -d "-10 min" /vault/Hello.md'
x vault-agent poll
x grep -q "hello from the container" /vault/Hello.md && pass "a request answered by an isolated agent CLI through the service" \
  || fail "request not answered"
x vault-agent status | grep -q "signed in until 2099" && pass "status shows the CLI sign-in" || fail "status"
x sh -c 'cd /vault && git log --oneline | grep -q "agent(request in Hello.md)"' && pass "the run was committed" || fail "commit"
x sh -c 'ls ~/.local/state/vault-agent/runs/*.json' >/dev/null 2>&1 && fail "a run token was left behind" || pass "no run tokens left"
docker restart "$C" >/dev/null
for _ in $(seq 60); do [ "$(docker logs "$C" 2>&1 | grep -c "running: poll every")" -ge 2 ] && break; sleep 2; done
[ "$(docker logs "$C" 2>&1 | grep -c "running: poll every")" -ge 2 ] && x grep -q "hello from the container" /vault/Hello.md \
  && pass "restarts cleanly, nothing lost" || fail "restart"
echo "all checks passed"
