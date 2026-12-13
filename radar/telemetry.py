"""Sentry Agent Tracing setup + helpers that create the gen_ai.* spans by hand.

Follows https://docs.sentry.io/platforms/python/agent-tracing/manual-instrumentation/
(SDK 3.x): one gen_ai.invoke_agent span per agent run, one gen_ai.chat span per model call,
one gen_ai.execute_tool span per tool call. Model and tool spans are siblings.
"""
from __future__ import annotations

import contextlib
import json
import os

import sentry_sdk
import sentry_sdk.ai

from . import __version__

AGENT_NAME = "Side-Hustle Radar"
MAX_ATTR = 6000  # keep span attributes small; tool payloads can be huge


def init() -> bool:
    dsn = os.getenv("SENTRY_DSN") or None
    sentry_sdk.init(
        dsn=dsn,
        traces_sample_rate=1.0,
        # mock runs get their own environment so they never mix with real-model traces
        environment="mock" if os.getenv("RADAR_LLM") == "mock" else os.getenv("SENTRY_ENVIRONMENT", "local"),
        debug=os.getenv("SENTRY_DEBUG") == "1",
        # do not leak trace headers to third-party APIs (HN, DEV, GitHub, the LLM endpoint)
        trace_propagation_targets=[],
        release=f"side-hustle-radar@{__version__}",
        data_collection={"gen_ai": {"inputs": True, "outputs": True}, "user_info": False},
    )
    return dsn is not None


def _clip(s: str, n: int = MAX_ATTR) -> str:
    return s if len(s) <= n else s[:n] + f"...[+{len(s) - n} chars clipped]"


def to_sentry_messages(messages: list[dict]) -> str:
    """OpenAI-style messages -> Sentry {role, parts} messages (system prompt goes elsewhere)."""
    out = []
    for m in messages:
        role = m["role"]
        if role == "system":
            continue
        if role == "tool":
            out.append({"role": "tool", "parts": [{"type": "tool_call_response", "id": m.get("tool_call_id"),
                                                   "response": _clip(m.get("content") or "", 1500)}]})
        elif role == "assistant" and m.get("tool_calls"):
            parts = [{"type": "text", "content": m["content"]}] if m.get("content") else []
            for c in m["tool_calls"]:
                parts.append({"type": "tool_call", "id": c["id"], "name": c["function"]["name"],
                              "arguments": c["function"]["arguments"]})
            out.append({"role": "assistant", "parts": parts})
        else:
            out.append({"role": role, "parts": [{"type": "text", "content": _clip(m.get("content") or "", 2000)}]})
    return json.dumps(out)


def set_conversation(conv_id: str):
    sentry_sdk.ai.set_conversation_id(conv_id)


@contextlib.contextmanager
def agent_span(goal: str, mode: str, system: str, tool_defs: list[dict]):
    with sentry_sdk.start_span(
        name=f"invoke_agent {AGENT_NAME}",
        attributes={
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.system_instructions": _clip(system),
            "gen_ai.tool.definitions": json.dumps([{"name": t["name"], "description": t["description"]} for t in tool_defs]),
            "gen_ai.input.messages": json.dumps([{"role": "user", "parts": [{"type": "text", "content": goal}]}]),
            "radar.mode": mode,
        },
    ) as span:
        yield span


@contextlib.contextmanager
def chat_span(llm, messages: list[dict], system: str, tool_defs: list[dict] | None, step: int, mode: str):
    with sentry_sdk.start_span(
        name=f"chat {llm.model}",
        attributes={
            "sentry.op": "gen_ai.chat",
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": llm.provider,
            "gen_ai.request.model": llm.model,
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.system_instructions": _clip(system),
            "gen_ai.input.messages": to_sentry_messages(messages),
            "gen_ai.tool.definitions": json.dumps([{"name": t["name"]} for t in (tool_defs or [])]),
            "radar.step": step,
            "radar.mode": mode,
        },
    ) as span:
        yield span


def record_chat_result(span, res, output_text_chars: int | None = None):
    parts = []
    if res.content:
        parts.append({"type": "text", "content": _clip(res.content, 3000)})
    for c in res.tool_calls:
        parts.append({"type": "tool_call", "id": c["id"], "name": c["name"], "arguments": c["arguments"]})
    span.set_attribute("gen_ai.response.model", res.model)
    if res.response_id:
        span.set_attribute("gen_ai.response.id", res.response_id)
    span.set_attribute("gen_ai.output.messages", json.dumps([{"role": "assistant", "parts": parts}]))
    span.set_attribute("gen_ai.response.finish_reasons", json.dumps([res.finish_reason]))
    span.set_attribute("gen_ai.usage.input_tokens", res.input_tokens)
    span.set_attribute("gen_ai.usage.output_tokens", res.output_tokens)
    span.set_attribute("gen_ai.usage.total_tokens", res.input_tokens + res.output_tokens)
    span.set_attribute("radar.usage_estimated", res.usage_estimated)


@contextlib.contextmanager
def tool_span(name: str, description: str, args: dict, mode: str):
    with sentry_sdk.start_span(
        name=f"execute_tool {name}",
        attributes={
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.tool.name": name,
            "gen_ai.tool.description": description,
            "gen_ai.tool.call.arguments": json.dumps(args),
            "radar.mode": mode,
        },
    ) as span:
        yield span


def tool_failed(span, exc: BaseException):
    span.status = "error"
    span.set_attribute("sentry.status.message", repr(exc)[:300])
    span.set_attribute("error.type", type(exc).__name__)
