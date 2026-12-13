"""The agent loop, with a Sentry span around the run, every model call and every tool call."""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field

import sentry_sdk

from . import telemetry as tel
from .tools import TOOL_DEFS, TOOL_DESCRIPTIONS, run_tool

SYSTEM_BASE = """You are Side-Hustle Radar, an agent that looks for small, legitimate opportunities a single person with zero budget could act on this week.
Use the tools to gather public signals (Hacker News, DEV Community, new GitHub repositories). You may use read_page at most twice for a closer look.
Then reply with ONLY a JSON object, no prose, in exactly this shape:
{"opportunities":[{"title":str,"source":str,"url":str,"score":number 0-10,"why":str,"first_step":str,"risk":str}],"notes":str}
Rules: return at most 5 opportunities. The score is your judgement of 'doable alone in <=2 days, costs nothing, shows real demand, low compliance risk'.
Never promise income. Do not suggest spam, fake accounts, scraping behind logins, or anything against a platform's rules."""

SYSTEM_FIXED_EXTRA = """
Each tool call is budgeted (8 per run). Do not repeat an identical call. Prefer one call per source, then answer."""

MAX_STEPS = {"naive": 10, "fixed": 8}
TOOL_BUDGET_FIXED = 8


@dataclass
class Stats:
    llm_calls: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    cache_hits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_payload_chars: int = 0
    llm_seconds: float = 0.0
    tool_seconds: float = 0.0
    repaired: bool = False
    parsed_ok: bool = False
    steps: int = 0
    seconds: float = 0.0
    usage_estimated: bool = False
    failed: str = ""
    errors: list = field(default_factory=list)
    trimmed_chars: int = 0


def extract_json(text: str | None):
    if not text:
        return None
    s, e = text.find("{"), text.rfind("}")
    if s < 0 or e <= s:
        return None
    try:
        return json.loads(text[s:e + 1])
    except ValueError:
        return None


def _valid(obj) -> bool:
    return isinstance(obj, dict) and isinstance(obj.get("opportunities"), list) and all(
        isinstance(o, dict) and "title" in o and "url" in o and "score" in o for o in obj["opportunities"])


def run_agent(goal: str, mode: str, llm, history: list[dict] | None = None,
              conversation_id: str | None = None, cache: dict | None = None) -> dict:
    """Run one agent turn. Returns {answer, parsed, stats, messages}."""
    system = SYSTEM_BASE + (SYSTEM_FIXED_EXTRA if mode == "fixed" else "")
    if conversation_id:
        tel.set_conversation(conversation_id)
    messages = [{"role": "system", "content": system}] + list(history or []) + [{"role": "user", "content": goal}]
    stats = Stats()
    cache = {} if cache is None else cache  # fixed mode: shared by all turns of a conversation
    t0 = time.perf_counter()
    final_text = None
    failure = None

    with tel.agent_span(goal, mode, system, TOOL_DEFS) as agent:
        failure = None
        try:
            final_text = _loop(llm, mode, system, messages, cache, stats, agent)
        except Exception as exc:  # already reported to Sentry by _chat; keep the run's result structured
            failure = exc
            agent.status = "error"
            agent.set_attribute("error.type", type(exc).__name__)
            agent.set_attribute("sentry.status.message", str(exc)[:300])
            stats.failed = f"{type(exc).__name__}: {exc}"[:200]

        parsed = extract_json(final_text)
        if mode == "fixed" and failure is None and not _valid(parsed):
            stats.repaired = True
            messages.append({"role": "assistant", "content": final_text or ""})
            messages.append({"role": "user", "content": "That was not valid JSON in the required shape. Reply with ONLY the JSON object."})
            res = _chat(llm, messages, system, None, stats.steps + 1, mode, stats, repair=True)
            final_text = res.content
            parsed = extract_json(final_text)
        stats.parsed_ok = _valid(parsed)
        if not stats.parsed_ok and failure is None and agent.status != "error":
            agent.status = "error"
            agent.set_attribute("error.type", "InvalidAnswer")
            agent.set_attribute("sentry.status.message", "final answer was not the required JSON")

        stats.seconds = round(time.perf_counter() - t0, 2)
        stats.llm_seconds, stats.tool_seconds = round(stats.llm_seconds, 2), round(stats.tool_seconds, 2)
        agent.set_attribute("gen_ai.output.messages", json.dumps(
            [{"role": "assistant", "parts": [{"type": "text", "content": (final_text or "")[:3000]}]}]))
        agent.set_attribute("gen_ai.usage.input_tokens", stats.input_tokens)
        agent.set_attribute("gen_ai.usage.output_tokens", stats.output_tokens)
        agent.set_attribute("gen_ai.usage.total_tokens", stats.input_tokens + stats.output_tokens)
        for k in ("llm_calls", "tool_calls", "tool_errors", "cache_hits", "tool_payload_chars",
                  "llm_seconds", "tool_seconds", "repaired", "parsed_ok", "steps", "failed", "trimmed_chars"):
            agent.set_attribute(f"radar.{k}", getattr(stats, k))

    messages.append({"role": "assistant", "content": final_text or ""})
    return {"answer": final_text, "parsed": parsed, "stats": stats, "messages": messages}


def _loop(llm, mode, system, messages, cache, stats, agent):
    final_text = None
    for step in range(1, MAX_STEPS[mode] + 1):
        stats.steps = step
        res = _chat(llm, messages, system, TOOL_DEFS, step, mode, stats)
        if not res.tool_calls:
            final_text = res.content
            break
        messages.append({"role": "assistant", "content": res.content, "tool_calls": [
            {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
            for c in res.tool_calls]})
        for c in res.tool_calls:  # model span is already closed: tool time is not counted as model time
            content = _exec_tool(c, mode, cache, stats)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": content})
    else:
        if mode == "fixed":  # budget/steps exhausted: force a final answer without tools
            messages.append({"role": "user", "content": "Tool budget exhausted. Answer now with the JSON object only."})
            res = _chat(llm, messages, system, None, stats.steps + 1, mode, stats)
            final_text = res.content
        else:
            agent.status = "error"
            agent.set_attribute("error.type", "MaxStepsExceeded")
            agent.set_attribute("sentry.status.message", f"no final answer after {MAX_STEPS[mode]} steps")

    return final_text


def fit_messages(messages: list[dict], limit: int, extra_chars: int = 0):
    """Shrink the largest tool results until the request fits the provider's prompt budget."""
    total = len(json.dumps(messages)) + extra_chars
    if limit <= 0 or total <= limit:
        return messages, 0
    msgs, trimmed = [dict(m) for m in messages], 0
    for m in sorted((m for m in msgs if m["role"] == "tool"), key=lambda m: -len(m.get("content") or "")):
        if total <= limit:
            break
        c = m["content"] or ""
        keep = max(400, len(c) - (total - limit))
        if keep >= len(c):
            continue
        m["content"] = c[:keep] + " ...[truncated to fit prompt budget]"
        total -= len(c) - keep
        trimmed += len(c) - keep
    return msgs, trimmed


def _chat(llm, messages, system, tools, step, mode, stats: Stats, repair: bool = False):
    trimmed = 0
    if mode == "fixed":
        extra = len(json.dumps([{"type": "function", "function": t} for t in tools])) if tools else 0
        messages, trimmed = fit_messages(messages, llm.max_prompt_chars, extra)
    with tel.chat_span(llm, messages, system, tools, step, mode) as span:
        if repair:
            span.set_attribute("radar.repair", True)
        span.set_attribute("radar.prompt_chars", len(json.dumps(messages)))
        span.set_attribute("radar.trimmed_chars", trimmed)
        t = time.perf_counter()
        try:
            res = llm.chat(messages, tools)
        except Exception as exc:
            tel.tool_failed(span, exc)
            sentry_sdk.capture_exception(exc)
            raise
        finally:
            stats.llm_seconds += time.perf_counter() - t
        tel.record_chat_result(span, res)
    stats.llm_calls += 1
    stats.trimmed_chars += trimmed
    stats.input_tokens += res.input_tokens
    stats.output_tokens += res.output_tokens
    stats.usage_estimated |= res.usage_estimated
    return res


def _exec_tool(call: dict, mode: str, cache: dict, stats: Stats) -> str:
    name = call["name"]
    try:
        args = json.loads(call["arguments"] or "{}")
        if not isinstance(args, dict):
            raise ValueError("arguments must be a JSON object")
    except ValueError as exc:
        args, parse_error = {}, exc
    else:
        parse_error = None
    key = name + json.dumps(args, sort_keys=True)
    stats.tool_calls += 1
    with tel.tool_span(name, TOOL_DESCRIPTIONS.get(name, ""), args, mode) as span:
        t = time.perf_counter()
        try:
            if parse_error:
                raise parse_error
            if mode == "fixed" and stats.tool_calls > TOOL_BUDGET_FIXED:
                span.set_attribute("radar.budget_blocked", True)
                return json.dumps({"error": "tool budget exhausted; answer now with what you have"})
            if mode == "fixed" and key in cache:
                stats.cache_hits += 1
                span.set_attribute("radar.cache_hit", True)
                content = cache[key]
            else:
                content = json.dumps(run_tool(name, args, mode))
                if mode == "fixed":
                    cache[key] = content
            span.set_attribute("gen_ai.tool.call.result", content[:3000])
            span.set_attribute("radar.result_chars", len(content))
            stats.tool_payload_chars += len(content)
            return content
        except Exception as exc:  # the model gets the error text; the run keeps going
            stats.tool_errors += 1
            stats.errors.append({"tool": name, "error": f"{type(exc).__name__}: {exc}"[:200]})
            tel.tool_failed(span, exc)
            sentry_sdk.capture_exception(exc)
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"[:300]})
        finally:
            stats.tool_seconds += time.perf_counter() - t
