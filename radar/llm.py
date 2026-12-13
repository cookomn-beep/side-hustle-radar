"""LLM providers. All speak the OpenAI chat-completions shape.

  mock          deterministic, offline "model" that reads the tool results with simple heuristics
  pollinations  free keyless OpenAI-compatible endpoint (default)
  openai_compat any OpenAI-compatible endpoint (LLM_BASE_URL / LLM_API_KEY / LLM_MODEL)
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field

import httpx


class LLMError(RuntimeError):
    """Model call failed; the message carries status and request size for the trace."""


@dataclass
class LLMResult:
    content: str | None
    tool_calls: list[dict] = field(default_factory=list)  # {id, name, arguments(str)}
    input_tokens: int = 0
    output_tokens: int = 0
    usage_estimated: bool = False
    model: str = ""
    response_id: str = ""
    finish_reason: str = "stop"


def est_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class OpenAICompatLLM:
    def __init__(self, provider: str, base_url: str, api_key: str | None, model: str, retries: int = 0):
        self.provider, self.base_url, self.api_key, self.model = provider, base_url.rstrip("/"), api_key, model
        self.retries = retries
        # the free keyless endpoint rejects prompts over 16,000 characters (HTTP 413); 0 = no limit
        self.max_prompt_chars = int(os.getenv("RADAR_MAX_PROMPT_CHARS", "14000" if provider == "pollinations" else "0"))

    def chat(self, messages: list[dict], tools: list[dict] | None) -> LLMResult:
        body = {"model": self.model, "messages": messages, "temperature": 0.2}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        attempt = 0
        while True:
            try:
                r = httpx.post(f"{self.base_url}/chat/completions", json=body, headers=headers, timeout=120)
                if r.status_code in (429, 500, 502, 503, 504):
                    r.raise_for_status()
                r.raise_for_status()
                break
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                attempt += 1
                if attempt > self.retries:
                    status = getattr(getattr(exc, "response", None), "status_code", "transport")
                    detail = getattr(getattr(exc, "response", None), "text", "")[:160].replace("\n", " ")
                    raise LLMError(f"{self.provider} {type(exc).__name__} (HTTP {status}) after {attempt} attempt(s); "
                                   f"request_bytes={len(json.dumps(body))}; {detail}") from exc
                time.sleep(min(2 ** attempt, 8))
        data = r.json()
        choice = data["choices"][0]
        msg = choice["message"]
        calls = [
            {"id": c.get("id") or f"call_{uuid.uuid4().hex[:8]}", "name": c["function"]["name"],
             "arguments": c["function"].get("arguments") or "{}"}
            for c in (msg.get("tool_calls") or [])
        ]
        usage = data.get("usage") or {}
        est = not usage.get("prompt_tokens")
        in_t = usage.get("prompt_tokens") or est_tokens(json.dumps(messages))
        out_t = usage.get("completion_tokens") or est_tokens((msg.get("content") or "") + json.dumps(calls))
        return LLMResult(msg.get("content"), calls, in_t, out_t, est, data.get("model", self.model),
                         data.get("id", ""), choice.get("finish_reason") or "stop")


class MockLLM:
    """Offline stand-in. Step 1 asks for the three list tools; step 2 scores what came back.

    It exists so the agent, the tools and the tracing can be exercised with no network LLM
    and no key. Token counts are estimates (chars/4) and are flagged as such on the spans.
    """
    provider = "mock"
    model = "mock-heuristic-1"
    max_prompt_chars = 0

    def chat(self, messages: list[dict], tools: list[dict] | None) -> LLMResult:
        results = [m for m in messages if m["role"] == "tool"]
        in_t = est_tokens(json.dumps(messages))
        if not results and tools:
            calls = [
                {"id": "call_hn", "name": "fetch_hn_top", "arguments": json.dumps({"limit": 15, "kind": "show"})},
                {"id": "call_dev", "name": "fetch_devto_top", "arguments": json.dumps({"limit": 10, "days": 7})},
                {"id": "call_gh", "name": "fetch_github_new_repos", "arguments": json.dumps({"days": 14, "limit": 10})},
            ]
            return LLMResult(None, calls, in_t, est_tokens(json.dumps(calls)), True, self.model,
                             "mock-1", "tool_calls")
        items = []
        for m in results:
            try:
                data = json.loads(m["content"])
            except ValueError:
                continue
            if isinstance(data, dict):
                continue
            for it in data:
                if not isinstance(it, dict):
                    continue
                title = it.get("title") or it.get("full_name") or it.get("name")
                url = it.get("url") or it.get("html_url")
                pop = it.get("points") or it.get("score") or it.get("reactions") or it.get("public_reactions_count") \
                    or it.get("stars") or it.get("stargazers_count") or 0
                disc = it.get("comments") or it.get("descendants") or it.get("comments_count") or 0
                text = " ".join(str(x) for x in (title, it.get("description"), it.get("tags") or it.get("tag_list")))
                if title and url:
                    items.append((title, url, pop, disc, text))
        def score(row):
            title, url, pop, disc, text = row
            s = min(6.0, pop / 60) + min(2.0, disc / 60)
            if re.search(r"\b(cli|tool|template|plugin|extension|api|automation|agent)\b", text, re.I):
                s += 1.5  # small shippable things
            if re.search(r"\b(crypto|token|nft|casino|betting)\b", text, re.I):
                s -= 4  # not something we recommend
            return round(max(0.0, min(10.0, s)), 1)
        ranked = sorted(items, key=score, reverse=True)[:5]
        out = {"opportunities": [
            {"title": t, "source": url.split("/")[2], "url": url, "score": score((t, url, p, d, x)),
             "why": f"Signal: {p} points/stars/reactions and {d} comments (heuristic score, not a prediction).",
             "first_step": "Read it, then write down one narrow variant you could ship in a weekend.",
             "risk": "Demand signal is attention, not purchases; validate before building."}
            for (t, url, p, d, x) in ranked],
            "notes": "mock heuristic provider"}
        text = json.dumps(out)
        return LLMResult(text, [], in_t, est_tokens(text), True, self.model, "mock-2", "stop")


def make_llm(mode: str):
    provider = os.getenv("RADAR_LLM", "pollinations").lower()
    retries = 2 if mode == "fixed" else 0
    if provider == "mock":
        return MockLLM()
    if provider == "pollinations":
        return OpenAICompatLLM("pollinations", "https://text.pollinations.ai/openai", None,
                               os.getenv("LLM_MODEL") or "openai", retries)
    if provider == "openai_compat":
        base, model = os.getenv("LLM_BASE_URL"), os.getenv("LLM_MODEL")
        if not base or not model:
            raise SystemExit("RADAR_LLM=openai_compat needs LLM_BASE_URL and LLM_MODEL (and usually LLM_API_KEY)")
        return OpenAICompatLLM("openai_compat", base, os.getenv("LLM_API_KEY"), model, retries)
    raise SystemExit(f"unknown RADAR_LLM={provider!r}")
