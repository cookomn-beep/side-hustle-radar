---
title: "My side-hustle radar agent choked on its own tool output: what Sentry Agent Tracing showed"
published: false
tags: devchallenge, sentrychallenge, ai, python
cover_image: {{OPTIONAL_COVER_IMAGE_URL}}
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

## What I Built

**Side-Hustle Radar** is a small Python agent that looks at public attention signals — Hacker News "Show HN", top DEV Community posts and brand-new GitHub repos — and proposes up to five small, legitimate things a solo builder with zero budget could ship this week. Each suggestion has a 0–10 score, a first step and a risk note. The score is the model's opinion about attention, not a prediction of income, and the prompt forbids spam, fake accounts and scraping behind logins.

- **Harness:** a plain Python tool-calling loop, no agent framework, talking to an OpenAI-compatible endpoint with `httpx`.
- **Model:** the free, keyless Pollinations endpoint (`RADAR_LLM=pollinations`). It reports its own model id in the response; the traces show it. There is also an offline `mock` provider and an `openai_compat` provider (OpenRouter free models, Ollama, vLLM, …). Total cost of everything in this post: $0.
- **Tools:** `fetch_hn_top`, `fetch_devto_top`, `fetch_github_new_repos`, `read_page` — all public, unauthenticated APIs.
- **Two modes:** `naive` is my first version, kept on purpose so the before/after is reproducible: tools return raw API payloads, Hacker News items are fetched one by one, no cache, no retries, no prompt budget. `fixed` is what the traces made me change.

## Demo

{{VIDEO_URL: 2–3 minute screen recording — terminal running `python -m radar --compare --followup ...` next to the Sentry AI Agents dashboard and one trace waterfall}}

Run it yourself (a free Sentry project is enough; no LLM key needed):

```bash
git clone https://github.com/cookomn-beep/side-hustle-radar && cd cookomn-beep/side-hustle-radar
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
export SENTRY_DSN=...        # your own free Sentry project (Python)
python -m radar --compare --followup "Which one of these could I ship in one weekend with no budget?"
```

`RADAR_LLM=mock RADAR_OFFLINE=1` runs the whole thing with no network, so you can see the span tree without any LLM.

## Code

https://github.com/cookomn-beep/side-hustle-radar — about 850 lines of Python. The Sentry part is `radar/telemetry.py` (init plus span helpers) and the three `with` blocks in `radar/agent.py`.

## How I Used Sentry Agent Tracing

I used the Python SDK 3.x and created the spans by hand, following Sentry's manual-instrumentation guide:

| span | one per | what I put on it |
| --- | --- | --- |
| `gen_ai.invoke_agent` | agent turn | agent name, system prompt, tool definitions, total tokens, plus my own `radar.*` summary (tool calls, tool errors, cache hits, trimmed chars, repair retry) |
| `gen_ai.chat` | model call | provider, request/response model, input/output messages, input/output tokens, finish reason, prompt size |
| `gen_ai.execute_tool` | tool call | tool name, arguments, clipped result, result size, cache hit, error status and type |
| `http.client` | request | automatic (httpx integration) — separates "the tool was slow" from "the model was slow" |

Model spans are closed before tools run, so model latency never includes tool time. A failed tool or model call sets the span to `error` (and `capture_exception` links an issue to the trace). The optional follow-up question runs in the same Sentry **conversation** (`set_conversation_id`). I turned user info off and disabled trace-header propagation so Sentry headers don't go to the third-party APIs.

## What the Traces Showed

Numbers below are from my own single runs on 2026-12-13 on a shared free endpoint, so treat them as one observation, not a benchmark. They come from the app's own per-run summary; the screenshots are the Sentry view of the same runs. {{CHECK: replace/confirm every number against the Sentry screenshots before publishing}}

### 1. How the agent performs

In `fixed` mode the first turn took about **13.4 s**: two model calls (about **9.8 s** of model time) and three tool calls (about **3.5 s**), **4,627 input / 773 output tokens**, 11,045 characters of tool output. The follow-up question (same conversation) took 10–20 s depending on whether the model decided to re-fetch sources. Cost is $0 on this endpoint, so tokens and latency are the numbers I could actually optimise. {{SCREENSHOT: AI Agents dashboard — Overview (runs, duration, tokens)}} {{SCREENSHOT: Models widget}} {{SCREENSHOT: Tools widget}}

### 2. What went wrong

**The naive version never got to answer.** Its three tools returned 132,568 characters of raw JSON (a GitHub repo object alone has ~90 fields; DEV articles carry whole user objects). The second model call was a ~144 KB request and the endpoint answered **HTTP 413: "Prompt too long for the free Classic API: 16,000 characters max"**. In Sentry the `invoke_agent` span is red, the `chat` span carries the error, and the tool spans right before it show where the bytes came from. The follow-up turn in the same conversation failed immediately in about 0.2 s, because the naive mode carries the raw tool output into the next turn. {{SCREENSHOT: naive trace waterfall with the failed chat span}} {{SCREENSHOT: AI Spans view of the naive run}}

**Even `fixed` was close to the limit.** In an earlier fixed run the follow-up also hit a 413 once the conversation history plus new tool output crossed 16,000 characters. That is why the prompt budget below exists; now every model span records its prompt size in `radar.prompt_chars`.

### 3. How I fixed it

- Tools return only the fields the model needs (title, url, points/reactions/stars, a clipped description) — tool output went from 132,568 to 11,045 characters.
- Hacker News items are fetched concurrently (with the context copied into worker threads so the `http.client` spans stay under the tool span) instead of 15 sequential requests.
- A prompt budget (`fit_messages`): before each model call the largest tool results are truncated to fit, and the number of trimmed characters is recorded on the span (`radar.trimmed_chars`). The first version of this budget only counted the messages, so a later run still hit the 413 once; the budget now counts the tool definitions too and leaves some headroom under the 16,000-character limit.
- Retries with backoff on 429/5xx/transport errors, a per-conversation tool cache, an 8-call tool budget, and one JSON-repair retry when the final answer isn't valid JSON. Failures now end the turn with a structured error instead of a traceback.

After the changes, the two fixed follow-up turns I ran did not hit the 413 again. That's two runs, not proof. {{SCREENSHOT: fixed trace waterfall, same query}}

## Traces and Screenshots

{{SCREENSHOT: naive vs fixed trace waterfalls side by side}}
{{SCREENSHOT: one gen_ai.chat span expanded — input/output messages, tokens, response model}}
{{SCREENSHOT: one gen_ai.execute_tool span expanded — arguments and result}}
{{SCREENSHOT: Conversations view of the two-turn conversation}}

## Bonus

**Broken tool call.** I asked the agent to `read_page` a URL that does not exist (`https://this-page-does-not-exist.invalid/post`). The `execute_tool read_page` span is flagged as failed with `ConnectError`, the AI Agents Tools widget counts one error, and the model received a short error message instead of the run crashing — its answer carried on without the page. {{SCREENSHOT: Tool errors widget / failed read_page span}}

**Conversations.** The follow-up question runs in the same conversation as the radar run, so the replay shows both turns, the tool calls in between and the (much smaller) history the `fixed` mode carries over. {{SCREENSHOT: Conversations replay}}

**Wasted tokens.** The same follow-up question cost me 3,522 input tokens in one run and 8,564 in another: in the bigger one the model made three tool calls and needed a JSON-repair call even though the first turn's answer was already in the conversation. The per-turn token totals on the `invoke_agent` spans made that visible; the next thing I'd try is giving the model the first turn's result explicitly so it doesn't feel the need to re-fetch.

## What I learned

Logs would have told me "request failed"; the trace told me *which* tool output made the request too big, how big, and that the same mistake would repeat in the next conversation turn. If I extend this, the next steps are an evaluation of the scores against what actually happens to these projects, and a smaller model for the repair retry.

*Written with the help of an AI assistant; I ran everything shown and the screenshots are from my own Sentry project. Data sources: Hacker News Firebase API, DEV Community API, GitHub Search API.*
