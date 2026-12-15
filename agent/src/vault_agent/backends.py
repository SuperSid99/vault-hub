"""Model backends. Each runs one agent task: system prompt + task + vault tools -> final text.

- anthropic          Claude via the Anthropic API (API key, or an `ant auth login` profile)
- openai-compatible  Ollama, LM Studio, OpenAI, OpenRouter, Groq, Mistral... anything with /v1/chat/completions
- claude-code        Claude Code CLI, with a Claude subscription      } coding-agent CLIs, see cli_agents.py;
- codex              Codex CLI, with a ChatGPT plan                   } the vault tools are served to them over
- gemini-cli         Gemini CLI, with a Google account                } MCP so the same rules apply

More backends can be added by other packages through the `vault_agent.backends` entry point group: each entry
point names a function run(cfg, system, task, vault) -> RunResult.
"""
from __future__ import annotations

import json
import os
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
    # "unavailable": this provider can't run anything right now (usage or rate limit, sign-in, not installed,
    # unreachable), so the task moves to the next provider. "" for any other failure.
    kind: str = ""


UNAVAILABLE_SIGNS = ("usage limit", "rate limit", "rate-limit", "rate_limit", "ratelimit", "quota",
                     "resource_exhausted", "resource exhausted", "too many requests", " 429", "(429)", "429 ",
                     "credit balance", "billing", "insufficient_quota", "out of credits", "limit reached",
                     "authentication", "unauthorized", "unauthenticated", " 401", "(401)", "not logged in",
                     "please log in", "please login", "/login", "sign in", "api key", "api_key",
                     "not installed", "connection error", "connection refused", "could not connect",
                     "failed to connect", "name or service not known", "network is unreachable",
                     "overloaded", " 529", "(529)", "service unavailable", " 503", "(503)")


def classify_error(text: str) -> str:
    t = f" {text.lower()} "
    return "unavailable" if any(s in t for s in UNAVAILABLE_SIGNS) else ""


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
            return RunResult(ok=False, model=model, error=f"authentication failed: {e}", kind="unavailable")
        except anthropic.RateLimitError as e:
            return RunResult(ok=False, model=model, error=f"rate limited: {e}", kind="unavailable")
        except anthropic.APIStatusError as e:
            kind = "unavailable" if e.status_code in (401, 402, 403, 429, 503, 529) else classify_error(str(e.message))
            return RunResult(ok=False, model=model, error=f"API error {e.status_code}: {e.message}", kind=kind)
        except anthropic.APIConnectionError as e:
            return RunResult(ok=False, model=model, error=f"connection error: {e}", kind="unavailable")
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

def text_tool_calls(content: str, names) -> list[tuple[str, dict]]:
    """Small local models often write a tool call as text instead of using the tool-calling format:
    {"name": "read_note", "arguments": {...}}, possibly in a ```json fence or <tool_call> tags, possibly several.
    Returns the calls found, only for real tool names."""
    import re
    calls = []
    text = re.sub(r"<think>.*?</think>", "", content or "", flags=re.S)
    dec = json.JSONDecoder()
    i = 0
    while (i := text.find("{", i)) != -1:
        try:
            obj, end = dec.raw_decode(text, i)
        except json.JSONDecodeError:
            i += 1
            continue
        i = end
        if isinstance(obj, dict) and obj.get("name") in names:
            args = obj.get("arguments", obj.get("parameters", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    continue
            if isinstance(args, dict):
                calls.append((obj["name"], args))
    return calls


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
            status = getattr(e, "status_code", None)
            kind = "unavailable" if status in (401, 402, 403, 429, 503) else classify_error(str(e))
            return RunResult(ok=False, model=model, error=f"API error: {e}", kind=kind)
        except Exception as e:  # noqa: BLE001 - connection refused etc. (e.g. Ollama not running)
            return RunResult(ok=False, model=model, error=f"{type(e).__name__}: {e}", kind="unavailable")
        if r.usage:
            usage["input"] += r.usage.prompt_tokens or 0
            usage["output"] += r.usage.completion_tokens or 0
        msg = r.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))
        if msg.content:
            res.text = msg.content.strip()
        if not msg.tool_calls:
            written = text_tool_calls(msg.content or "", {t["function"]["name"] for t in tools})
            if not written:
                break
            results = []
            for name, args in written:
                out, err = call_tool(vault, name, args)
                _log(f"  tool {name} (written as text): {out[:120]!r}")
                results.append(f"Result of {name}:\n" + ("ERROR: " if err else "") + out)
            res.text = ""
            messages.append({"role": "user", "content": "\n\n".join(results) + "\n\nContinue. Call tools with "
                             "the tool-calling format; when you are done, reply with a short summary."})
            continue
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


# --------------------------------------------------------------------------- one-shot question (model triage)

def ask(cfg: dict, model: str | None, prompt: str, state_dir: Path | None = None) -> str:
    """Single short completion with no tools. Returns "" on any failure (callers fall back to a default)."""
    from . import cli_agents
    kind = cfg.get("type", "anthropic")
    try:
        sd = state_dir or Path.home() / ".cache/vault-agent"
        if kind == "claude-code":
            return cli_agents.ask_claude_code(cfg, model, prompt, sd)
        if kind == "codex":
            return cli_agents.ask_codex(cfg, model, prompt, sd)
        if kind == "gemini-cli":
            return cli_agents.ask_gemini(cfg, model, prompt, sd)
        if kind == "anthropic":
            import anthropic
            extra = {"output_config": {"effort": "low"}}
            r = anthropic.Anthropic(max_retries=2, timeout=60).messages.create(
                model=model or cfg.get("model", "claude-haiku-5-5"), max_tokens=200,
                messages=[{"role": "user", "content": prompt}], **extra)
            if r.stop_reason == "refusal":
                return ""
            return "".join(b.text for b in r.content if b.type == "text")
        if kind == "openai-compatible":
            from openai import OpenAI
            key = os.environ.get(cfg.get("api_key_env", ""), "") or "not-needed"
            r = OpenAI(base_url=cfg["base_url"], api_key=key, timeout=120).chat.completions.create(
                model=model or cfg["model"], messages=[{"role": "user", "content": prompt}])
            return r.choices[0].message.content or ""
        return ""
    except Exception as e:  # noqa: BLE001 - triage is best-effort
        _log(f"  triage failed: {type(e).__name__}: {e}")
        return ""


# --------------------------------------------------------------------------- registry

def _builtin_backends() -> dict:
    from . import cli_agents
    return {"anthropic": run_anthropic, "openai-compatible": run_openai_compatible,
            "claude-code": cli_agents.run_claude_code, "codex": cli_agents.run_codex,
            "gemini-cli": cli_agents.run_gemini}


BACKENDS: dict = {}          # type name -> run function; filled on first use
_loaded = False


def registry() -> dict:
    """Built-in backends plus any installed plug-ins (entry point group `vault_agent.backends`)."""
    global _loaded
    if not _loaded:
        _loaded = True
        for name, fn in _builtin_backends().items():
            BACKENDS.setdefault(name, fn)
        try:
            from importlib.metadata import entry_points
            for ep in entry_points(group="vault_agent.backends"):
                try:
                    BACKENDS.setdefault(ep.name, ep.load())
                except Exception as e:  # noqa: BLE001 - a broken plug-in mustn't stop the agent
                    _log(f"  backend plug-in {ep.name!r} failed to load: {e}")
        except Exception:  # noqa: BLE001
            pass
    return BACKENDS


def run(provider_cfg: dict, system: str, task: str, vault: Vault) -> RunResult:
    kind = provider_cfg.get("type", "anthropic")
    fn = registry().get(kind)
    if fn is None:
        return RunResult(ok=False, error=f"unknown provider type {kind!r} (have: {', '.join(sorted(registry()))})")
    return fn(provider_cfg, system, task, vault)
