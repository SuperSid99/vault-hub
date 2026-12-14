"""Model backends. Each runs one agent task: system prompt + task + vault tools -> final text.

- anthropic          Claude via the Anthropic API (API key, or an `ant auth login` profile)
- openai-compatible  Ollama, LM Studio, OpenAI, OpenRouter, Groq, Mistral... anything with /v1/chat/completions
- claude-code        Claude Code CLI (`claude -p`), so a Claude subscription login can be used;
                     the vault tools are served to it over MCP so the same rules apply
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .tools import Vault, call_tool, tool_specs

MAX_TURNS = 40


@dataclass
class RunResult:
    text: str = ""
    ok: bool = True
    model: str = ""
    usage: dict = field(default_factory=dict)
    error: str = ""


def _log(msg: str):
    print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- Anthropic

def run_anthropic(cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    import anthropic

    client = anthropic.Anthropic(max_retries=4, timeout=600)
    model = cfg.get("model", "claude-opus-5-5")
    tools = [{"name": n, "description": d, "input_schema": s} for n, (d, s) in tool_specs(vault.mode).items()]
    extra: dict = {}
    if cfg.get("thinking", "adaptive") == "adaptive":
        extra["thinking"] = {"type": "adaptive"}
    if cfg.get("effort"):
        extra["output_config"] = {"effort": cfg["effort"]}
    if cfg.get("fallbacks"):                       # server-side refusal fallback (Opus 5.5 / Fable / Sonnet 5.5)
        extra["betas"] = ["server-side-fallback-2026-07-01"]
        extra["fallbacks"] = cfg["fallbacks"]
    messages: list = [{"role": "user", "content": task}]
    usage = {"input": 0, "output": 0, "cache_read": 0}
    res = RunResult(model=model)
    for _ in range(MAX_TURNS):
        try:
            resp = client.beta.messages.create(
                model=model, max_tokens=int(cfg.get("max_tokens", 16000)), system=system,
                tools=tools, messages=messages, cache_control={"type": "ephemeral"}, **extra)
        except anthropic.AuthenticationError as e:
            return RunResult(ok=False, model=model, error=f"authentication failed: {e}")
        except anthropic.RateLimitError as e:
            return RunResult(ok=False, model=model, error=f"rate limited: {e}")
        except anthropic.APIStatusError as e:
            return RunResult(ok=False, model=model, error=f"API error {e.status_code}: {e.message}")
        except anthropic.APIConnectionError as e:
            return RunResult(ok=False, model=model, error=f"connection error: {e}")
        u = resp.usage
        usage["input"] += u.input_tokens or 0
        usage["output"] += u.output_tokens or 0
        usage["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
        res.model = resp.model
        if resp.stop_reason == "refusal":
            res.ok, res.error = False, "the model declined this task"
            break
        messages.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason == "pause_turn":
            continue
        texts = [b.text for b in resp.content if b.type == "text"]
        if texts:
            res.text = "\n".join(texts).strip()
        uses = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason == "max_tokens" and not uses:
            res.ok, res.error = False, "response hit max_tokens"
            break
        if not uses:
            break
        results = []
        for b in uses:
            out, err = call_tool(vault, b.name, b.input)
            _log(f"  tool {b.name}: {out[:120]!r}")
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": out, "is_error": err})
        messages.append({"role": "user", "content": results})
    else:
        res.ok, res.error = False, f"stopped after {MAX_TURNS} turns"
    res.usage = usage
    return res


# --------------------------------------------------------------------------- OpenAI-compatible (Ollama etc.)

def run_openai_compatible(cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    from openai import OpenAI, APIError

    key = os.environ.get(cfg.get("api_key_env", ""), "") or "not-needed"
    client = OpenAI(base_url=cfg["base_url"], api_key=key, timeout=float(cfg.get("timeout", 900)))
    model = cfg["model"]
    tools = [{"type": "function", "function": {"name": n, "description": d, "parameters": s}}
             for n, (d, s) in tool_specs(vault.mode).items()]
    messages: list = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    usage = {"input": 0, "output": 0}
    res = RunResult(model=model)
    for _ in range(MAX_TURNS):
        try:
            r = client.chat.completions.create(model=model, messages=messages, tools=tools)
        except APIError as e:
            return RunResult(ok=False, model=model, error=f"API error: {e}")
        except Exception as e:  # connection refused etc. (e.g. Ollama not running)
            return RunResult(ok=False, model=model, error=f"{type(e).__name__}: {e}")
        if r.usage:
            usage["input"] += r.usage.prompt_tokens or 0
            usage["output"] += r.usage.completion_tokens or 0
        msg = r.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))
        if msg.content:
            res.text = msg.content.strip()
        if not msg.tool_calls:
            break
        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
                out, err = call_tool(vault, tc.function.name, args)
            except json.JSONDecodeError:
                out, err = "tool arguments were not valid JSON", True
            _log(f"  tool {tc.function.name}: {out[:120]!r}")
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": ("ERROR: " if err else "") + out})
    else:
        res.ok, res.error = False, f"stopped after {MAX_TURNS} turns"
    res.usage = usage
    return res


# --------------------------------------------------------------------------- Claude Code (subscription login)

def _claude_exe(cfg: dict) -> str:
    return cfg.get("command") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")


def _claude_env() -> dict:
    # use the Claude subscription login, never an API key that happens to be in the environment
    return {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}


def run_claude_code(cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    exe = _claude_exe(cfg)
    if not Path(exe).exists():
        return RunResult(ok=False, error="Claude Code is not installed on this machine")
    run_file = vault.state_dir / "mcp-run.json"
    run_file.write_text("{}")
    mcp_cfg = vault.state_dir / "mcp-config.json"
    mcp_cfg.write_text(json.dumps({"mcpServers": {"vault": {
        "command": sys.executable, "args": ["-m", "vault_agent.mcp_server"],
        "env": {"VAULT_ROOT": str(vault.root), "VAULT_AGENT_STATE": str(vault.state_dir),
                "VAULT_AGENT_MODE": vault.mode, "VAULT_AGENT_APPROVED": json.dumps(sorted(vault.approved_paths)),
                "VAULT_AGENT_RUNFILE": str(run_file), "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
    }}}))
    # no built-in tools at all (no shell, files or web): only the vault tools over MCP
    cmd = [exe, "-p", "--output-format", "json", "--append-system-prompt", system,
           "--tools", "", "--strict-mcp-config", "--mcp-config", str(mcp_cfg),
           "--allowedTools", "mcp__vault", "--permission-mode", "dontAsk"]
    if cfg.get("model"):
        cmd += ["--model", cfg["model"]]
    if cfg.get("effort"):
        cmd += ["--effort", cfg["effort"]]
    try:
        p = subprocess.run(cmd, input=task, cwd=vault.state_dir, env=_claude_env(), capture_output=True,
                           text=True, timeout=int(cfg.get("timeout", 1800)))
    except subprocess.TimeoutExpired:
        return RunResult(ok=False, error="Claude Code timed out")
    # fold what the MCP server did back into this process's view of the run
    try:
        done = json.loads(run_file.read_text() or "{}")
        vault.edited.update(done.get("edited", []))
        vault.created.update(done.get("created", []))
        vault.suggested += done.get("suggested", [])
        vault.blocks += done.get("blocks", 0)
    except (OSError, json.JSONDecodeError):
        pass
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError:
        return RunResult(ok=False, error=f"claude exited {p.returncode}: {(p.stderr or p.stdout)[-500:]}")
    u = out.get("usage", {})
    return RunResult(ok=not out.get("is_error", False), text=str(out.get("result", "")).strip(),
                     model=cfg.get("model", "claude-code"),
                     usage={"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
                            "cost_usd": out.get("total_cost_usd")},
                     error=str(out.get("result", ""))[:500] if out.get("is_error") else "")


# --------------------------------------------------------------------------- one-shot question (model triage)

def ask(cfg: dict, model: str | None, prompt: str) -> str:
    """Single short completion with no tools. Returns "" on any failure (callers fall back to a default)."""
    kind = cfg.get("type", "anthropic")
    try:
        if kind == "claude-code":
            cmd = [_claude_exe(cfg), "-p", "--output-format", "json", "--tools", "", "--strict-mcp-config"]
            if model:
                cmd += ["--model", model]
            p = subprocess.run(cmd, input=prompt, cwd=Path.home(), env=_claude_env(), capture_output=True,
                               text=True, timeout=120)
            out = json.loads(p.stdout)
            return "" if out.get("is_error") else str(out.get("result", ""))
        if kind == "anthropic":
            import anthropic
            r = anthropic.Anthropic(max_retries=2, timeout=60).messages.create(
                model=model or cfg.get("model", "claude-haiku-5-5"), max_tokens=200,
                output_config={"effort": "low"}, messages=[{"role": "user", "content": prompt}])
            if r.stop_reason == "refusal":
                return ""
            return "".join(b.text for b in r.content if b.type == "text")
        from openai import OpenAI
        key = os.environ.get(cfg.get("api_key_env", ""), "") or "not-needed"
        r = OpenAI(base_url=cfg["base_url"], api_key=key, timeout=120).chat.completions.create(
            model=model or cfg["model"], messages=[{"role": "user", "content": prompt}])
        return r.choices[0].message.content or ""
    except Exception as e:  # noqa: BLE001 - triage is best-effort
        _log(f"  triage failed: {type(e).__name__}: {e}")
        return ""


BACKENDS = {"anthropic": run_anthropic, "openai-compatible": run_openai_compatible, "claude-code": run_claude_code}


def run(provider_cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    kind = provider_cfg.get("type", "anthropic")
    if kind not in BACKENDS:
        return RunResult(ok=False, error=f"unknown provider type {kind!r}")
    return BACKENDS[kind](provider_cfg, system, task, vault)
