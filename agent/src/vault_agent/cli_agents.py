"""Coding-agent CLIs as model backends: Claude Code, Codex CLI and Gemini CLI.

Each one runs unattended with the vault tools served to it over MCP (see mcp_server.py), so the same rules apply
as for every other backend, and with its own tools taken away as far as that CLI allows:

  claude-code  `--tools ""`: no built-in tools at all; only the vault MCP tools are allowed.
  gemini-cli   a policy that allows the vault MCP tools and denies every other tool.
  codex        Codex can't drop its shell, so it runs in Codex's read-only sandbox: commands it runs can read
               files but can't write anything or reach the network.

Two ways to run them:

  as you       (default) The CLI starts its own vault MCP server for the run.
  isolated     With an [isolation] section in config.toml, the CLI runs as a separate, low-permission user
               (through `sudo -n -u USER`) that can't write the vault or read your home folder. It reaches the
               vault only through the vault MCP service (running as you), with a token that is valid for that
               one run. Each CLI must be installed and signed in for that user.

Each uses the CLI's own sign-in (a Claude, ChatGPT or Google account) and, unless `keep_api_keys = true`, ignores
API keys in the environment so a subscription is never silently swapped for pay-per-use billing.
"""
from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import runs
from .backends import RunResult, classify_error
from .tools import Vault

# environment variables that would make a CLI bill an API key instead of using its sign-in
API_KEY_VARS = {
    "claude-code": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY"),
    "gemini-cli": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI"),
}
DEFAULT_EXE = {"claude-code": "claude", "codex": "codex", "gemini-cli": "gemini"}
NAMES = {"claude-code": "Claude Code", "codex": "Codex CLI", "gemini-cli": "Gemini CLI"}
TOKEN_ENV = "VAULT_MCP_TOKEN"

GEMINI_POLICY = """\
# Written by vault-agent: Gemini may use the vault tools and nothing else.
# (Gemini CLI requires toolName in every rule; "*" with mcpName means every tool of that server.)
[[rule]]
toolName = "*"
mcpName = "vault"
decision = "allow"
priority = 999

[[rule]]
toolName = "*"
decision = "deny"
priority = 998
denyMessage = "Only the vault tools are available in this run."
"""
GEMINI_POLICY_NO_TOOLS = """\
[[rule]]
toolName = "*"
decision = "deny"
priority = 999
"""


# --------------------------------------------------------------------------- where and as whom a CLI runs

@dataclass
class Launcher:
    """Runs one CLI, either as the current user or as the isolation user, in a private working folder."""
    kind: str
    cfg: dict
    workname: str                                   # folder name for this CLI's working directory
    state_dir: Path
    iso: dict = field(default_factory=dict)         # the [isolation] settings, empty when not isolated
    extra_env: dict = field(default_factory=dict)

    @classmethod
    def for_run(cls, kind: str, cfg: dict, workname: str, state_dir: Path) -> "Launcher":
        return cls(kind, cfg, workname, Path(state_dir), dict(cfg.get("isolation") or {}))

    # -- identity
    @property
    def isolated(self) -> bool:
        return bool(self.iso.get("user"))

    @property
    def home(self) -> Path:
        if "home" in self.iso:
            return Path(self.iso["home"])
        return Path(pwd.getpwnam(self.iso["user"]).pw_dir)

    @property
    def workdir(self) -> Path:
        if self.isolated:
            return self.home / "work" / self.workname
        d = self.state_dir / self.workname
        d.mkdir(parents=True, exist_ok=True)
        return d

    # -- the executable
    def exe(self) -> str | None:
        if self.cfg.get("command"):
            if self.isolated or Path(self.cfg["command"]).exists():
                return self.cfg["command"]
            return None
        name = DEFAULT_EXE[self.kind]
        if self.isolated:
            return name                             # found on the isolation user's PATH
        found = shutil.which(name)
        if found:
            return found
        for d in (Path.home() / ".local/bin", Path("/usr/local/bin"), Path("/opt/homebrew/bin")):
            if (d / name).exists():
                return str(d / name)
        return None

    # -- environment
    def env(self) -> dict:
        if self.isolated:
            home = str(self.home)
            env = {"HOME": home, "USER": self.iso["user"], "LOGNAME": self.iso["user"], "LANG": "C.UTF-8",
                   "PATH": f"{home}/.local/bin:{home}/.npm-global/bin:/usr/local/bin:/usr/bin:/bin"}
        else:
            env = dict(os.environ)
            if not self.cfg.get("keep_api_keys"):
                for k in API_KEY_VARS.get(self.kind, ()):
                    env.pop(k, None)
        env.update(self.extra_env)
        return env

    def _wrap(self, cmd: list[str], cwd: Path) -> tuple[list[str], dict | None, Path | None]:
        """The full command, its environment and the folder to start in."""
        if not self.isolated:
            return cmd, self.env(), cwd
        sudo = self.iso.get("sudo", "sudo")
        envs = [f"{k}={v}" for k, v in self.env().items()]
        # sudo -n: never prompt for a password (fails instead); env -i: nothing of ours leaks through
        return ([sudo, "-n", "-u", self.iso["user"], "--", "env", "-i", *envs,
                 "sh", "-c", 'mkdir -p "$0" && cd "$0" && exec "$@"', str(cwd), *cmd], None, None)

    def run(self, cmd: list[str], stdin: str, timeout: int, cwd: Path | None = None):
        """Returns (returncode, stdout, stderr), or None on timeout."""
        full, env, start_in = self._wrap(cmd, cwd or self.workdir)
        try:
            p = subprocess.run(full, input=stdin, cwd=start_in, env=env, capture_output=True, text=True,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        except FileNotFoundError as e:
            return 127, "", f"not installed: {e}"
        return p.returncode, p.stdout, p.stderr

    # -- files in the working folder (owned by whoever runs the CLI)
    def write(self, rel: str, text: str):
        path = self.workdir / rel
        if not self.isolated:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            return
        out = self.run(["sh", "-c", 'mkdir -p "$(dirname "$0")" && cat > "$0"', str(path)], text, 30)
        if not out or out[0] != 0:
            raise OSError(f"could not write {path} as {self.iso['user']}: {out and out[2]}")

    def read(self, rel: str) -> str:
        path = self.workdir / rel
        if not self.isolated:
            return path.read_text(encoding="utf-8") if path.exists() else ""
        out = self.run(["sh", "-c", 'cat "$0" 2>/dev/null; true', str(path)], "", 30)
        return out[1] if out and out[0] == 0 else ""

    def remove(self, rel: str):
        if not self.isolated:
            (self.workdir / rel).unlink(missing_ok=True)
        else:
            self.run(["rm", "-f", str(self.workdir / rel)], "", 30)


# --------------------------------------------------------------------------- how a CLI reaches the vault

@dataclass
class Endpoint:
    """The vault MCP server for one run: a server the CLI starts itself (stdio), or the service plus a token."""
    vault: Vault
    url: str = ""
    token: str = ""
    spec: dict = field(default_factory=dict)
    run_file: Path | None = None

    @classmethod
    def open(cls, vault: Vault, cfg: dict) -> "Endpoint":
        iso = cfg.get("isolation") or {}
        if iso.get("user"):
            url = iso.get("url", "http://127.0.0.1:8765/mcp")
            return cls(vault, url=url, token=runs.start(vault.state_dir, vault.mode, sorted(vault.approved_paths)))
        run_file = vault.state_dir / "mcp-run.json"
        run_file.write_text("{}")
        spec = {"command": sys.executable, "args": ["-m", "vault_agent.mcp_server"], "env": {
            "VAULT_ROOT": str(vault.root), "VAULT_AGENT_STATE": str(vault.state_dir),
            "VAULT_AGENT_MODE": vault.mode, "VAULT_AGENT_APPROVED": json.dumps(sorted(vault.approved_paths)),
            "VAULT_AGENT_RUNFILE": str(run_file), "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}}
        return cls(vault, spec=spec, run_file=run_file)

    @property
    def http(self) -> bool:
        return bool(self.url)

    def close(self):
        """End the run (its token stops working) and fold what the server did into this run's Vault."""
        v = self.vault
        if self.http:
            done = runs.finish(v.state_dir, self.token)
            edited, created = done.get("edited", []), done.get("created_notes", [])
        else:
            try:
                done = json.loads(self.run_file.read_text() or "{}")
            except (OSError, json.JSONDecodeError):
                done = {}
            edited, created = done.get("edited", []), done.get("created", [])
        v.edited.update(edited)
        v.created.update(created)
        v.suggested += [s for s in done.get("suggested", []) if s not in v.suggested]
        v.blocks += done.get("blocks", 0)


# --------------------------------------------------------------------------- shared helpers

def failed(model: str, msg: str) -> RunResult:
    return RunResult(ok=False, model=model, error=msg[-500:].strip(), kind=classify_error(msg))


def not_installed(kind: str, model: str, launcher: Launcher) -> RunResult:
    who = f" for {launcher.iso['user']}" if launcher.isolated else " on this machine"
    return RunResult(ok=False, model=model, error=f"{NAMES[kind]} is not installed{who}", kind="unavailable")


def process_failed(kind: str, model: str, rc: int, stdout: str, stderr: str, launcher: Launcher) -> RunResult:
    text = (stderr or stdout or f"exited {rc}").strip()
    if launcher.isolated and ("a password is required" in text or "not allowed to execute" in text
                              or "may not run sudo" in text):
        return RunResult(ok=False, model=model, kind="unavailable",
                         error=f"can't run as {launcher.iso['user']}: {text[:200]} (see hub/isolate.sh)")
    if rc == 127:                                   # sh/env: command not found
        return not_installed(kind, model, launcher)
    return failed(model, f"{NAMES[kind]} exited {rc}: {text}")


def combined_prompt(system: str, task: str) -> str:
    """For CLIs without a system-prompt flag: the instructions go first in the prompt."""
    return f"# Your instructions\n\n{system}\n\n# Your task\n\n{task}"


def toml_str(s: str) -> str:
    return json.dumps(s)          # a JSON string literal is a valid TOML basic string


def cli_env(kind: str, cfg: dict) -> dict:
    """The environment a CLI gets when it runs as you (API keys hidden unless keep_api_keys)."""
    return Launcher(kind, cfg, "-", Path(tempfile.gettempdir())).env()


# --------------------------------------------------------------------------- Claude Code

def run_claude_code(cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    model = cfg.get("model", "")
    L = Launcher.for_run("claude-code", cfg, "claude-work", vault.state_dir)
    exe = L.exe()
    if not exe:
        return not_installed("claude-code", model, L)
    ep = Endpoint.open(vault, cfg)
    if ep.http:
        server = {"type": "http", "url": ep.url, "headers": {"Authorization": f"Bearer {ep.token}"}}
    else:
        server = ep.spec
    cmd = [exe, "-p", "--output-format", "json", "--append-system-prompt", system,
           "--tools", "", "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {"vault": server}}),
           "--allowedTools", "mcp__vault", "--permission-mode", "dontAsk"]
    if model:
        cmd += ["--model", model]
    if cfg.get("effort"):
        cmd += ["--effort", cfg["effort"]]
    try:
        out = L.run(cmd, task, int(cfg.get("timeout", 1800)))
    finally:
        ep.close()
    if out is None:
        return RunResult(ok=False, model=model, error="Claude Code timed out")
    rc, stdout, stderr = out
    try:
        res = json.loads(stdout)
    except json.JSONDecodeError:
        return process_failed("claude-code", model, rc, stdout, stderr, L)
    u = res.get("usage", {})
    text = str(res.get("result", "")).strip()
    if res.get("is_error"):
        return failed(model, text or f"claude exited {rc}")
    return RunResult(ok=True, text=text, model=model or "claude-code",
                     usage={"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
                            "cost_usd": res.get("total_cost_usd")})


def ask_claude_code(cfg: dict, model: str | None, prompt: str, state_dir: Path) -> str:
    L = Launcher.for_run("claude-code", cfg, "claude-ask", state_dir)
    exe = L.exe()
    if not exe:
        return ""
    cmd = [exe, "-p", "--output-format", "json", "--tools", "", "--strict-mcp-config"]
    if model:
        cmd += ["--model", model]
    out = L.run(cmd, prompt, 120)
    try:
        res = json.loads(out[1]) if out else {}
    except json.JSONDecodeError:
        return ""
    return "" if res.get("is_error") else str(res.get("result", ""))


def claude_sign_in(cfg: dict, state_dir: Path) -> dict | None:
    """Claude Code's sign-in, as the user it runs as: {"signed_in": bool, "expires": epoch seconds or None}.
    None when it can't be checked (not installed, or no answer)."""
    import datetime as dt
    L = Launcher.for_run("claude-code", cfg, "claude-ask", state_dir)
    exe = L.exe()
    if not exe:
        return None
    out = L.run([exe, "auth", "status"], "", 30)
    if not out:
        return None
    try:
        st = json.loads(out[1])
    except json.JSONDecodeError:
        return None
    exp = st.get("loginExpiresAt")
    try:
        exp = dt.datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp() if exp else None
    except ValueError:
        exp = None
    return {"signed_in": bool(st.get("loggedIn")), "expires": exp}


# --------------------------------------------------------------------------- Codex CLI

def codex_cmd(exe: str, cfg: dict, L: Launcher, last_msg: str, ep: Endpoint | None) -> list[str]:
    cmd = [exe, "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
           "--ignore-rules", "--sandbox", "read-only", "-C", str(L.workdir), "-o", str(L.workdir / last_msg)]
    if ep and ep.http:
        cmd += ["-c", f"mcp_servers.vault.url={toml_str(ep.url)}",
                "-c", f"mcp_servers.vault.bearer_token_env_var={toml_str(TOKEN_ENV)}"]
    elif ep:
        env = "{" + ", ".join(f"{k} = {toml_str(v)}" for k, v in ep.spec["env"].items()) + "}"
        cmd += ["-c", f"mcp_servers.vault.command={toml_str(ep.spec['command'])}",
                "-c", f"mcp_servers.vault.args={json.dumps(ep.spec['args'])}",
                "-c", f"mcp_servers.vault.env={env}"]
    if ep:
        cmd += ["-c", 'mcp_servers.vault.default_tools_approval_mode="approve"',
                "-c", "mcp_servers.vault.startup_timeout_sec=60",
                "-c", "mcp_servers.vault.tool_timeout_sec=120"]
    if cfg.get("model"):
        cmd += ["-m", cfg["model"]]
    if cfg.get("effort"):
        cmd += ["-c", f"model_reasoning_effort={toml_str(cfg['effort'])}"]
    return cmd + ["-"]                                     # the prompt comes on stdin


def parse_codex_events(stdout: str) -> tuple[dict, list[str], str]:
    """Token usage, error messages and the last agent message from `codex exec --json` events."""
    usage = {"input": 0, "output": 0}
    errors: list[str] = []
    last = ""
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        u = ev.get("usage")
        if isinstance(u, dict):
            usage["input"] += int(u.get("input_tokens", 0) or 0)
            usage["output"] += int(u.get("output_tokens", 0) or 0)
        item = ev.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
            last = str(item["text"])
        t = str(ev.get("type", ""))
        if t in ("error", "turn.failed") or t.endswith(".failed"):
            err = ev.get("error") or ev.get("message") or ev
            errors.append(err.get("message", json.dumps(err)) if isinstance(err, dict) else str(err))
    return usage, list(dict.fromkeys(errors)), last


def run_codex(cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    model = cfg.get("model", "") or "codex"
    L = Launcher.for_run("codex", cfg, "codex-work", vault.state_dir)
    exe = L.exe()
    if not exe:
        return not_installed("codex", model, L)
    ep = Endpoint.open(vault, cfg)
    if ep.http:
        L.extra_env[TOKEN_ENV] = ep.token
    L.remove("last-message.txt")
    try:
        out = L.run(codex_cmd(exe, cfg, L, "last-message.txt", ep), combined_prompt(system, task),
                    int(cfg.get("timeout", 1800)))
        text = L.read("last-message.txt").strip() if out else ""
    finally:
        ep.close()
    if out is None:
        return RunResult(ok=False, model=model, error="Codex timed out")
    rc, stdout, stderr = out
    usage, errors, last = parse_codex_events(stdout)
    text = text or last.strip()
    if errors:
        return failed(model, "; ".join(errors))
    if rc != 0 or not text:
        return process_failed("codex", model, rc, stdout if not text else "", stderr, L)
    return RunResult(ok=True, text=text, model=model, usage=usage)


def ask_codex(cfg: dict, model: str | None, prompt: str, state_dir: Path) -> str:
    L = Launcher.for_run("codex", cfg, "codex-ask", state_dir)
    exe = L.exe()
    if not exe:
        return ""
    out = L.run(codex_cmd(exe, {**cfg, "model": model or cfg.get("model", "")}, L, "last-message.txt", None),
                prompt, 120)
    if not out or out[0] != 0:
        return ""
    return L.read("last-message.txt") or parse_codex_events(out[1])[2]


# --------------------------------------------------------------------------- Gemini CLI

def gemini_cmd(exe: str, cfg: dict, L: Launcher, with_vault: bool) -> list[str]:
    policy = str(L.workdir / "vault-policy.toml")
    cmd = [exe, "-o", "json", "--skip-trust", "--admin-policy", policy, "--policy", policy,
           "--allowed-mcp-server-names", "vault" if with_vault else "none"]
    if cfg.get("model"):
        cmd += ["-m", cfg["model"]]
    # -p switches to headless mode; its text is appended to the prompt read from stdin
    return cmd + ["-p", "Carry out the task above."]


def gemini_server(ep: Endpoint) -> dict:
    if ep.http:
        server = {"httpUrl": ep.url, "headers": {"Authorization": f"Bearer {ep.token}"}}
    else:
        server = dict(ep.spec)
    return {**server, "trust": True, "timeout": 120000}


def parse_gemini(stdout: str) -> dict:
    try:
        return json.loads(stdout[stdout.index("{"):]) if "{" in stdout else {}
    except json.JSONDecodeError:
        return {}


def gemini_usage(stats: dict) -> dict:
    """Sum prompt/candidate token counts wherever they appear in Gemini's stats."""
    usage = {"input": 0, "output": 0}

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("prompt", "input", "promptTokenCount") and isinstance(v, int):
                    usage["input"] += v
                elif k in ("candidates", "output", "candidatesTokenCount") and isinstance(v, int):
                    usage["output"] += v
                else:
                    walk(v)
    walk(stats or {})
    return usage


def run_gemini(cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    model = cfg.get("model", "") or "gemini"
    L = Launcher.for_run("gemini-cli", cfg, "gemini-work", vault.state_dir)
    exe = L.exe()
    if not exe:
        return not_installed("gemini-cli", model, L)
    ep = Endpoint.open(vault, cfg)
    try:
        L.write(".gemini/settings.json", json.dumps({"mcpServers": {"vault": gemini_server(ep)}}, indent=2))
        L.write("vault-policy.toml", GEMINI_POLICY)
        out = L.run(gemini_cmd(exe, cfg, L, True), combined_prompt(system, task), int(cfg.get("timeout", 1800)))
        if ep.http:
            L.write(".gemini/settings.json", "{}")          # don't leave the (now dead) token lying around
    finally:
        ep.close()
    if out is None:
        return RunResult(ok=False, model=model, error="Gemini CLI timed out")
    rc, stdout, stderr = out
    res = parse_gemini(stdout)
    err = res.get("error")
    text = str(res.get("response") or "").strip()
    if err:
        return failed(model, (err.get("message") if isinstance(err, dict) else str(err)) or f"gemini exited {rc}")
    if rc != 0 or not text:
        return process_failed("gemini-cli", model, rc, stdout, stderr, L)
    return RunResult(ok=True, text=text, model=model, usage=gemini_usage(res.get("stats", {})))


def ask_gemini(cfg: dict, model: str | None, prompt: str, state_dir: Path) -> str:
    L = Launcher.for_run("gemini-cli", cfg, "gemini-ask", state_dir)
    exe = L.exe()
    if not exe:
        return ""
    try:
        L.write(".gemini/settings.json", "{}")
        L.write("vault-policy.toml", GEMINI_POLICY_NO_TOOLS)
    except OSError:
        return ""
    out = L.run(gemini_cmd(exe, {**cfg, "model": model or cfg.get("model", "")}, L, False), prompt, 120)
    if not out or out[0] != 0:
        return ""
    return str(parse_gemini(out[1]).get("response") or "")
