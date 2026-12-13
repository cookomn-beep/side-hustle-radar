"""CLI:  python -m radar --mode naive|fixed [--followup "question"] [--compare]"""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from dataclasses import asdict
from pathlib import Path

import sentry_sdk

from . import telemetry
from .agent import run_agent
from .llm import make_llm

GOAL = ("Find up to 5 small opportunities for a solo builder with zero budget to act on this week. "
        "Look at Hacker News (Show HN), DEV Community and new GitHub repos, then score them.")
RUNS = Path(__file__).resolve().parent.parent / "runs"


def load_dotenv():
    p = Path(__file__).resolve().parent.parent / ".env"
    if p.exists():
        for line in p.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def one_run(mode: str, followup: str | None) -> dict:
    llm = make_llm(mode)
    conv = f"radar-{uuid.uuid4().hex[:10]}"
    out = {"mode": mode, "provider": llm.provider, "model": llm.model, "conversation_id": conv, "turns": []}
    cache: dict = {}  # tool-result cache, scoped to the conversation (only used in fixed mode)
    first = run_agent(GOAL, mode, llm, conversation_id=conv, cache=cache)
    out["turns"].append(_turn("radar", first))
    if followup:
        # naive keeps the whole transcript (raw tool payloads included); fixed keeps only the dialogue
        hist = first["messages"][1:]
        if mode == "fixed":
            hist = [m for m in hist if m["role"] in ("user", "assistant") and not m.get("tool_calls")]
        second = run_agent(followup, mode, llm, history=hist, conversation_id=conv, cache=cache)
        out["turns"].append(_turn("followup", second))
    return out


def _turn(name: str, r: dict) -> dict:
    return {"turn": name, "stats": asdict(r["stats"]), "answer": r["parsed"] or r["answer"]}


def print_run(run: dict):
    print(f"\n=== mode={run['mode']} provider={run['provider']} model={run['model']} conversation={run['conversation_id']}")
    for t in run["turns"]:
        s = t["stats"]
        est = " (token counts estimated)" if s["usage_estimated"] else ""
        print(f"[{t['turn']}] {s['seconds']}s  llm_calls={s['llm_calls']} tool_calls={s['tool_calls']} "
              f"tool_errors={s['tool_errors']} cache_hits={s['cache_hits']} "
              f"tokens in/out={s['input_tokens']}/{s['output_tokens']}{est} "
              f"payload_chars={s['tool_payload_chars']} parsed_ok={s['parsed_ok']} repaired={s['repaired']}")
        for e in s.get("errors", []):
            print("   tool error:", e)
        if s.get("failed"):
            print("   FAILED:", s["failed"])
        ans = t["answer"]
        if isinstance(ans, dict):
            for o in ans.get("opportunities", [])[:5]:
                print(f"   {o.get('score')!s:>4}  {o.get('title')}  <{o.get('url')}>")
        else:
            print("   (no valid answer)", str(ans)[:200])


def main():
    load_dotenv()
    ap = argparse.ArgumentParser(prog="radar")
    ap.add_argument("--mode", choices=["naive", "fixed"], default="fixed")
    ap.add_argument("--compare", action="store_true", help="run naive then fixed")
    ap.add_argument("--followup", help="second turn in the same Sentry conversation")
    args = ap.parse_args()

    live = telemetry.init()
    print("Sentry:", "sending traces" if live else "SENTRY_DSN not set - running without sending traces")
    runs = []
    for mode in (["naive", "fixed"] if args.compare else [args.mode]):
        run = one_run(mode, args.followup)
        runs.append(run)
        print_run(run)
    RUNS.mkdir(exist_ok=True)
    path = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(runs, indent=2))
    print("\nsaved", path)
    sentry_sdk.flush(timeout=10)


if __name__ == "__main__":
    main()
