"""Tools the agent can call. Every tool has two behaviours:

  naive : returns the raw API payload, fetches sequentially, no cache, no retries
  fixed : returns only the fields the model needs, fetches concurrently, retries, run-level cache

The difference is deliberate: it gives the Sentry traces something real to show.
All sources are public, unauthenticated APIs.
"""
from __future__ import annotations

import contextvars
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import http

TOOL_DEFS = [
    {
        "name": "fetch_hn_top",
        "description": "Fetch current Hacker News stories (title, url, points, comments).",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "How many stories (1-30)"},
                "kind": {"type": "string", "enum": ["top", "show", "ask"]},
            },
            "required": ["limit"],
        },
    },
    {
        "name": "fetch_devto_top",
        "description": "Fetch top DEV Community articles of the last N days (title, url, reactions, comments, tags).",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "How many articles (1-30)"},
                "days": {"type": "integer", "description": "Look-back window in days (1-30)"},
                "tag": {"type": "string", "description": "Optional tag filter, e.g. ai"},
            },
            "required": ["limit"],
        },
    },
    {
        "name": "fetch_github_new_repos",
        "description": "Fetch recently created GitHub repositories sorted by stars, optionally for one topic.",
        "parameters": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "Created within the last N days (1-60)"},
                "topic": {"type": "string", "description": "Optional GitHub topic, e.g. cli"},
                "limit": {"type": "integer", "description": "How many repos (1-30)"},
            },
            "required": ["days"],
        },
    },
    {
        "name": "read_page",
        "description": "Download one public web page and return its visible text (for a closer look at one item).",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
]
TOOL_DESCRIPTIONS = {t["name"]: t["description"] for t in TOOL_DEFS}

HN = "https://hacker-news.firebaseio.com/v0"


def _clamp(v, lo, hi, default):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _age_hours(ts):
    if not ts:
        return None
    return round((time.time() - ts) / 3600, 1)


def fetch_hn_top(args: dict, mode: str) -> list[dict]:
    limit = _clamp(args.get("limit"), 1, 30, 15)
    kind = args.get("kind") if args.get("kind") in ("top", "show", "ask") else "top"
    retries = 2 if mode == "fixed" else 0
    ids = http.fetch(f"{HN}/{kind}stories.json", retries=retries)[:limit]

    def one(i):
        return http.fetch(f"{HN}/item/{i}.json", retries=retries)

    if mode == "naive":
        items = [one(i) for i in ids]  # N+1 requests, one after another
    else:
        # copy the contextvars so the http.client spans stay under this tool span
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(contextvars.copy_context().run, one, i) for i in ids]
            items = [f.result() for f in futs]
    items = [i for i in items if i]
    if mode == "naive":
        return items  # raw: includes 'kids' arrays, 'by', 'time', 'type', ...
    return [
        {"title": i.get("title"), "url": i.get("url") or f"https://news.ycombinator.com/item?id={i['id']}",
         "points": i.get("score"), "comments": i.get("descendants"), "age_h": _age_hours(i.get("time"))}
        for i in items
    ]


def fetch_devto_top(args: dict, mode: str) -> list[dict]:
    limit = _clamp(args.get("limit"), 1, 30, 10)
    days = _clamp(args.get("days"), 1, 30, 7)
    params = {"top": days, "per_page": limit}
    if args.get("tag"):
        params["tag"] = str(args["tag"])[:30]
    data = http.fetch("https://dev.to/api/articles", params, retries=2 if mode == "fixed" else 0)
    if mode == "naive":
        return data  # raw: user objects, cover images, flare tags, ...
    return [
        {"title": a.get("title"), "url": a.get("url"), "reactions": a.get("public_reactions_count"),
         "comments": a.get("comments_count"), "tags": a.get("tag_list")}
        for a in data
    ]


def fetch_github_new_repos(args: dict, mode: str) -> list[dict]:
    days = _clamp(args.get("days"), 1, 60, 14)
    limit = _clamp(args.get("limit"), 1, 30, 10)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    q = f"created:>{since}"
    if args.get("topic"):
        q += " topic:" + re.sub(r"[^a-zA-Z0-9-]", "", str(args["topic"]))[:40]
    data = http.fetch("https://api.github.com/search/repositories",
                      {"q": q, "sort": "stars", "order": "desc", "per_page": limit},
                      retries=2 if mode == "fixed" else 0)
    items = data.get("items", [])
    if mode == "naive":
        return items  # raw: ~90 fields per repo
    return [
        {"name": r.get("full_name"), "url": r.get("html_url"), "stars": r.get("stargazers_count"),
         "language": r.get("language"), "description": (r.get("description") or "")[:200],
         "topics": (r.get("topics") or [])[:5]}
        for r in items
    ]


_TAG = re.compile(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", re.S | re.I)


def read_page(args: dict, mode: str) -> dict:
    url = str(args.get("url", ""))
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must start with http:// or https://")
    html = http.fetch(url, as_text=True, timeout=10, retries=1 if mode == "fixed" else 0)
    if mode == "naive":
        return {"url": url, "html": html[:20000]}  # raw HTML, mostly markup
    text = re.sub(r"\s+", " ", _TAG.sub(" ", html)).strip()
    return {"url": url, "text": text[:1200]}


REGISTRY = {
    "fetch_hn_top": fetch_hn_top,
    "fetch_devto_top": fetch_devto_top,
    "fetch_github_new_repos": fetch_github_new_repos,
    "read_page": read_page,
}


def run_tool(name: str, args: dict, mode: str):
    if name not in REGISTRY:
        raise KeyError(f"unknown tool: {name}")
    return REGISTRY[name](args, mode)
