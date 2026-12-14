"""Coding-agent CLIs as model backends: Claude Code, Codex CLI and Gemini CLI.

Each one runs unattended with the vault tools served to it over MCP (vault_agent.mcp_server), so the same rules
apply as for every other backend, and with its own tools taken away as far as that CLI allows:

  claude-code  `--tools ""`: no built-in tools at all; only the vault MCP tools are allowed.
  gemini-cli   a policy that allows the vault MCP tools and denies every other tool.
  codex        Codex can't drop its shell, so it runs in Codex's read-only sandbox: commands it runs can read
               files but can't write anything or reach the network. Changes to the vault can only go through
               the vault tools.

Each uses the CLI's own sign-in (a Claude, ChatGPT or Google account) and, unless `keep_api_keys = true`, ignores
API keys in the environment so a subscription is never silently swapped for pay-per-use billing.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .backends import RunResult, classify_error
from .tools import Vault

# environment variables that would make a CLI bill an API key instead of using its sign-in
API_KEY_VARS = {
    "claude-code": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY"),
    "gemini-cli": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI"),
}
DEFAULT_EXE = {"claude-code": "claude", "codex": "codex", "gemini-cli": "gemini"}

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


# --------------------------------------------------------------------------- shared plumbing

def find_exe(kind: str, cfg: dict) -> str | None:
    if cfg.get("command"):
        return cfg["command"] if Path(cfg["command"]).exists() else None
    name = DEFAULT_EXE[kind]
    found = shutil.which(name)
    if found:
        return found
    for d in (Path.home() / ".local/bin", Path("/usr/local/bin"), Path("/opt/homebrew/bin")):
        if (d / name).exists():
            return str(d / name)
    return None


def cli_env(kind: str, cfg: dict) -> dict:
    env = dict(os.environ)
    if not cfg.get("keep_api_keys"):
        for k in API_KEY_VARS.get(kind, ()):
            env.pop(k, None)
    return env


def mcp_server_spec(vault: Vault) -> tuple[dict, Path]:
    """How to start the vault MCP server for this run, and the file it reports its changes in."""
    run_file = vault.state_dir / "mcp-run.json"
    run_file.write_text("{}")
    spec = {"command": sys.executable, "args": ["-m", "vault_agent.mcp_server"], "env": {
        "VAULT_ROOT": str(vault.root), "VAULT_AGENT_STATE": str(vault.state_dir),
        "VAULT_AGENT_MODE": vault.mode, "VAULT_AGENT_APPROVED": json.dumps(sorted(vault.approved_paths)),
        "VAULT_AGENT_RUNFILE": str(run_file), "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}}
    return spec, run_file


def fold_run_file(vault: Vault, run_file: Path):
    """The MCP server runs in another process: fold what it did back into this process's view of the run."""
    try:
        done = json.loads(run_file.read_text() or "{}")
    except (OSError, json.JSONDecodeError):
        return
    vault.edited.update(done.get("edited", []))
    vault.created.update(done.get("created", []))
    vault.suggested += done.get("suggested", [])
    vault.blocks += done.get("blocks", 0)


def workdir(vault: Vault, name: str) -> Path:
    """An empty folder for the CLI to run in, so it never picks up project files or instructions."""
    d = vault.state_dir / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_proc(cmd: list[str], stdin: str, cwd: Path, env: dict, timeout: int):
    """Returns (returncode, stdout, stderr), or None on timeout."""
    try:
        p = subprocess.run(cmd, input=stdin, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    return p.returncode, p.stdout, p.stderr


def failed(model: str, msg: str) -> RunResult:
    return RunResult(ok=False, model=model, error=msg[-500:].strip(), kind=classify_error(msg))


def combined_prompt(system: str, task: str) -> str:
    """For CLIs without a system-prompt flag: the instructions go first in the prompt."""
    return f"# Your instructions\n\n{system}\n\n# Your task\n\n{task}"


def toml_str(s: str) -> str:
    return json.dumps(s)          # a JSON string literal is a valid TOML basic string


# --------------------------------------------------------------------------- Claude Code

def run_claude_code(cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    model = cfg.get("model", "")
    exe = find_exe("claude-code", cfg)
    if not exe:
        return RunResult(ok=False, model=model, error="Claude Code is not installed on this machine", kind="unavailable")
    spec, run_file = mcp_server_spec(vault)
    mcp_cfg = vault.state_dir / "mcp-config.json"
    mcp_cfg.write_text(json.dumps({"mcpServers": {"vault": spec}}))
    cmd = [exe, "-p", "--output-format", "json", "--append-system-prompt", system,
           "--tools", "", "--strict-mcp-config", "--mcp-config", str(mcp_cfg),
           "--allowedTools", "mcp__vault", "--permission-mode", "dontAsk"]
    if model:
        cmd += ["--model", model]
    if cfg.get("effort"):
        cmd += ["--effort", cfg["effort"]]
    out = run_proc(cmd, task, vault.state_dir, cli_env("claude-code", cfg), int(cfg.get("timeout", 1800)))
    fold_run_file(vault, run_file)
    if out is None:
        return RunResult(ok=False, model=model, error="Claude Code timed out")
    rc, stdout, stderr = out
    try:
        res = json.loads(stdout)
    except json.JSONDecodeError:
        return failed(model, f"claude exited {rc}: {stderr or stdout}")
    u = res.get("usage", {})
    text = str(res.get("result", "")).strip()
    if res.get("is_error"):
        return failed(model, text or f"claude exited {rc}")
    return RunResult(ok=True, text=text, model=model or "claude-code",
                     usage={"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
                            "cost_usd": res.get("total_cost_usd")})


def ask_claude_code(cfg: dict, model: str | None, prompt: str) -> str:
    exe = find_exe("claude-code", cfg)
    if not exe:
        return ""
    cmd = [exe, "-p", "--output-format", "json", "--tools", "", "--strict-mcp-config"]
    if model:
        cmd += ["--model", model]
    out = run_proc(cmd, prompt, Path.home(), cli_env("claude-code", cfg), 120)
    if not out:
        return ""
    try:
        res = json.loads(out[1])
    except json.JSONDecodeError:
        return ""
    return "" if res.get("is_error") else str(res.get("result", ""))


# --------------------------------------------------------------------------- Codex CLI

def codex_cmd(exe: str, cfg: dict, wd: Path, last_msg: Path, spec: dict | None) -> list[str]:
    cmd = [exe, "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
           "--ignore-rules", "--sandbox", "read-only", "-C", str(wd), "-o", str(last_msg)]
    if spec:
        env = "{" + ", ".join(f"{k} = {toml_str(v)}" for k, v in spec["env"].items()) + "}"
        cmd += ["-c", f"mcp_servers.vault.command={toml_str(spec['command'])}",
                "-c", f"mcp_servers.vault.args={json.dumps(spec['args'])}",
                "-c", f"mcp_servers.vault.env={env}",
                "-c", 'mcp_servers.vault.default_tools_approval_mode="approve"',
                "-c", "mcp_servers.vault.startup_timeout_sec=60",
                "-c", "mcp_servers.vault.tool_timeout_sec=120"]
    if cfg.get("model"):
        cmd += ["-m", cfg["model"]]
    if cfg.get("effort"):
        cmd += ["-c", f"model_reasoning_effort={toml_str(cfg['effort'])}"]
    return cmd + ["-"]                                     # the prompt comes on stdin


def parse_codex_events(stdout: str) -> tuple[dict, list[str]]:
    """Token usage and error messages from `codex exec --json` events (one JSON object per line)."""
    usage = {"input": 0, "output": 0}
    errors: list[str] = []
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
        t = str(ev.get("type", ""))
        if t in ("error", "turn.failed") or t.endswith(".failed"):
            err = ev.get("error") or ev.get("message") or ev
            errors.append(err.get("message", json.dumps(err)) if isinstance(err, dict) else str(err))
    return usage, errors


def run_codex(cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    model = cfg.get("model", "") or "codex"
    exe = find_exe("codex", cfg)
    if not exe:
        return RunResult(ok=False, model=model, error="Codex CLI is not installed on this machine", kind="unavailable")
    spec, run_file = mcp_server_spec(vault)
    wd = workdir(vault, "codex-work")
    last_msg = vault.state_dir / "codex-last-message.txt"
    last_msg.unlink(missing_ok=True)
    out = run_proc(codex_cmd(exe, cfg, wd, last_msg, spec), combined_prompt(system, task), wd,
                   cli_env("codex", cfg), int(cfg.get("timeout", 1800)))
    fold_run_file(vault, run_file)
    if out is None:
        return RunResult(ok=False, model=model, error="Codex timed out")
    rc, stdout, stderr = out
    usage, errors = parse_codex_events(stdout)
    text = last_msg.read_text(encoding="utf-8").strip() if last_msg.exists() else ""
    if rc != 0 or errors or not text:
        return failed(model, "; ".join(dict.fromkeys(errors)) or stderr or f"codex exited {rc} with no answer")
    return RunResult(ok=True, text=text, model=model, usage=usage)


def ask_codex(cfg: dict, model: str | None, prompt: str) -> str:
    exe = find_exe("codex", cfg)
    if not exe:
        return ""
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        last = Path(td) / "last.txt"
        out = run_proc(codex_cmd(exe, {**cfg, "model": model or cfg.get("model", "")}, Path(td), last, None),
                       prompt, Path(td), cli_env("codex", cfg), 120)
        return last.read_text(encoding="utf-8") if out and out[0] == 0 and last.exists() else ""


# --------------------------------------------------------------------------- Gemini CLI

def gemini_setup(vault: Vault, spec: dict | None) -> tuple[Path, Path]:
    wd = workdir(vault, "gemini-work" if spec else "gemini-ask")
    settings = {"mcpServers": {"vault": {**spec, "trust": True, "timeout": 120000}}} if spec else {}
    (wd / ".gemini").mkdir(exist_ok=True)
    (wd / ".gemini" / "settings.json").write_text(json.dumps(settings, indent=2))
    policy = vault.state_dir / ("gemini-policy.toml" if spec else "gemini-policy-no-tools.toml")
    policy.write_text(GEMINI_POLICY if spec else GEMINI_POLICY_NO_TOOLS)
    return wd, policy


def gemini_cmd(exe: str, cfg: dict, policy: Path, with_vault: bool) -> list[str]:
    cmd = [exe, "-o", "json", "--skip-trust", "--admin-policy", str(policy), "--policy", str(policy),
           "--allowed-mcp-server-names", "vault" if with_vault else "none"]
    if cfg.get("model"):
        cmd += ["-m", cfg["model"]]
    # -p switches to headless mode; its text is appended to the prompt read from stdin
    return cmd + ["-p", "Carry out the task above."]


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
    exe = find_exe("gemini-cli", cfg)
    if not exe:
        return RunResult(ok=False, model=model, error="Gemini CLI is not installed on this machine", kind="unavailable")
    spec, run_file = mcp_server_spec(vault)
    wd, policy = gemini_setup(vault, spec)
    out = run_proc(gemini_cmd(exe, cfg, policy, True), combined_prompt(system, task), wd,
                   cli_env("gemini-cli", cfg), int(cfg.get("timeout", 1800)))
    fold_run_file(vault, run_file)
    if out is None:
        return RunResult(ok=False, model=model, error="Gemini CLI timed out")
    rc, stdout, stderr = out
    try:
        res = json.loads(stdout[stdout.index("{"):]) if "{" in stdout else {}
    except json.JSONDecodeError:
        res = {}
    err = res.get("error")
    text = str(res.get("response") or "").strip()
    if rc != 0 or err or not text:
        msg = (err.get("message") if isinstance(err, dict) else str(err or "")) or stderr or f"gemini exited {rc}"
        return failed(model, msg)
    return RunResult(ok=True, text=text, model=model, usage=gemini_usage(res.get("stats", {})))


def ask_gemini(cfg: dict, model: str | None, prompt: str, state_dir: Path) -> str:
    exe = find_exe("gemini-cli", cfg)
    if not exe:
        return ""
    v = Vault.__new__(Vault)                       # only state_dir is needed for the scratch folders
    v.state_dir = state_dir
    wd, policy = gemini_setup(v, None)
    out = run_proc(gemini_cmd(exe, {**cfg, "model": model or cfg.get("model", "")}, policy, False),
                   prompt, wd, cli_env("gemini-cli", cfg), 120)
    if not out or out[0] != 0:
        return ""
    try:
        return str(json.loads(out[1][out[1].index("{"):]).get("response") or "")
    except (ValueError, json.JSONDecodeError):
        return ""
