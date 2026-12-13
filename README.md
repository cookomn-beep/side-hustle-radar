# Side-Hustle Radar — a small tool-using agent traced with Sentry Agent Tracing

Built for the DEV × Sentry Agent Tracing Challenge. The agent looks at public "what is people paying attention to" lists
(Hacker News, DEV Community, brand-new GitHub repos) and proposes up to five small, legitimate things a solo builder with
**zero budget** could ship this week, each with a 0–10 score, a first step and a risk note. The scores are the model's judgement
of *attention*, not a prediction of income.

It runs in two modes so the traces can be compared:

| mode | what it does |
| --- | --- |
| `naive` | my first version: tools return the raw API payloads, HN items are fetched one by one, no cache, no retries, no prompt budget |
| `fixed` | tools return only the fields the model needs, HN items are fetched concurrently, retries with backoff, a conversation-scoped tool cache, a tool-call budget, a prompt-size budget, and one JSON-repair retry |

## Quick start

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then put your Sentry DSN in .env (it is git-ignored)
python -m radar --mode fixed
python -m radar --mode naive
python -m radar --compare --followup "Which one of these could I ship in one weekend with no budget?"
```

Without `SENTRY_DSN` the app still runs and prints a local summary; it just sends nothing.

### LLM providers (no money needed)

Set `RADAR_LLM` in `.env`:

- `pollinations` (default): free, keyless, OpenAI-compatible endpoint (`https://text.pollinations.ai/openai`). Only public data is sent to it. Its free tier rejects prompts over **16,000 characters** with HTTP 413, which matters for the traces below.
- `mock`: offline deterministic stand-in (no LLM call). Token counts are estimates and flagged `radar.usage_estimated=true`. Mock runs use the Sentry environment `mock`.
- `openai_compat`: any OpenAI-compatible endpoint (OpenRouter free models, Ollama, vLLM …): `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`. Set `RADAR_MAX_PROMPT_CHARS` if your model has a small context.

### Offline mode

`RADAR_OFFLINE=1` replays public-API responses from `fixtures/` (recorded with `RADAR_RECORD=1`). With `RADAR_LLM=mock` the whole thing runs with no network.

## What is traced

Spans are created by hand following Sentry's [manual instrumentation guide](https://docs.sentry.io/platforms/python/agent-tracing/manual-instrumentation/) (Python SDK 3.x). See `radar/telemetry.py`.

| span op | one per | notable attributes |
| --- | --- | --- |
| `gen_ai.invoke_agent` | agent turn | agent name, system instructions, tool definitions, total tokens, `radar.*` summary (tool calls, errors, cache hits, trimmed chars, …) |
| `gen_ai.chat` | model call | provider, request/response model, input/output messages, input/output tokens, finish reason, `radar.prompt_chars`, `radar.trimmed_chars` |
| `gen_ai.execute_tool` | tool call | tool name, arguments, result (clipped), `radar.result_chars`, `radar.cache_hit`, error status/type on failure |
| `http.client` | outgoing request | added automatically by the SDK's httpx integration |

Other Sentry features used: **Conversations** (`set_conversation_id`, the optional `--followup` turn shares the conversation of the first turn), error status on failed tool/model spans plus `capture_exception`, `user_info` collection off, trace headers not propagated to third-party hosts.

## Where to look in Sentry

Dashboards → AI Agents (Overview, Models, Tools); Traces → "AI Spans" view; Explore → Conversations. Filter by `environment:challenge` and `radar.mode`.

## Checking the instrumentation without a Sentry account

```bash
python tests/capture_server.py     # runs the mock agent against a local fake ingest endpoint and counts span ops
```

## Files

- `radar/agent.py` agent loop, tool budget/cache, prompt budget, JSON repair
- `radar/tools.py` four tools (`fetch_hn_top`, `fetch_devto_top`, `fetch_github_new_repos`, `read_page`), naive vs fixed behaviour
- `radar/llm.py` providers (mock, pollinations, OpenAI-compatible)
- `radar/telemetry.py` Sentry init and span helpers
- `radar/http.py` HTTP with retries and fixture record/replay
- `examples/sample-run-2026-12-13.json` the local summary of one real run (the app's own numbers; Sentry is the source of truth)

## Limits and honesty notes

- Scores are LLM opinions about public attention signals. They do not predict income and nothing here promises any.
- Only public, unauthenticated APIs are used; no scraping behind logins.
- The free LLM endpoint is shared and sometimes slow or flaky; that shows up in the traces rather than being hidden.
- Written with the help of an AI assistant. Public APIs: Hacker News Firebase API, DEV Community API, GitHub Search API. No third-party agent code was copied; the span layout follows Sentry's documentation.
