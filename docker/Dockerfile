# vault-hub in one container: Syncthing, the vault agent (scheduled), git history, restic backups and the vault
# MCP service. Agent CLIs (Claude Code, Codex, Gemini CLI) run as a second, low-permission user, `runner`.
# See docker/README.md.
FROM python:3.13-slim-trixie

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg git openssh-client restic sudo tini \
        nodejs npm procps util-linux \
 && mkdir -p /etc/apt/keyrings \
 && curl -fsSL -o /etc/apt/keyrings/syncthing-archive-keyring.gpg https://syncthing.net/release-key.gpg \
 && echo "deb [signed-by=/etc/apt/keyrings/syncthing-archive-keyring.gpg] https://apt.syncthing.net/ syncthing stable-v2" \
        > /etc/apt/sources.list.d/syncthing.list \
 && apt-get update && apt-get install -y --no-install-recommends syncthing \
 && rm -rf /var/lib/apt/lists/*

# hub owns the vault and runs everything; runner runs the agent CLIs and can only reach the vault through the
# vault MCP service. hub may start programs as runner, nothing else.
RUN groupadd -g 1000 hub && useradd -m -u 1000 -g hub -s /bin/bash hub \
 && useradd -m -u 1001 -U -d /home/runner -s /bin/bash runner && chmod 700 /home/runner /home/hub \
 && printf 'hub ALL=(runner) NOPASSWD: ALL\n' > /etc/sudoers.d/vault-hub && chmod 440 /etc/sudoers.d/vault-hub \
 && mkdir -p /vault && chown hub:hub /vault

COPY agent /opt/vault-hub/agent
RUN pip install --no-cache-dir "/opt/vault-hub/agent[all]" && rm -rf /opt/vault-hub/agent/build
COPY hub /opt/vault-hub/hub
COPY docker/entrypoint.sh /opt/vault-hub/entrypoint.sh
RUN install -m 755 /opt/vault-hub/hub/bin/vault-autocommit /opt/vault-hub/hub/bin/vault-backup /usr/local/bin/ \
 && ln -s /opt/vault-hub/hub/runner-cli.sh /usr/local/bin/runner-cli

USER hub
WORKDIR /home/hub
ENV RUNNER=runner \
    VAULT_DIR=/vault \
    PROVIDER=claude-login \
    AGENT_DAILY_TIME=07:00 \
    SYNCTHING=1
VOLUME ["/vault", "/home/hub", "/home/runner"]
EXPOSE 8384 22000/tcp 22000/udp 21027/udp 8765
HEALTHCHECK --interval=60s --timeout=5s CMD curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8765/mcp | grep -q 401
ENTRYPOINT ["tini", "--", "/opt/vault-hub/entrypoint.sh"]
