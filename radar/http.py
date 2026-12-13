"""Tiny HTTP layer with optional fixture record/replay so the demo can run offline."""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import httpx

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
UA = {"User-Agent": "side-hustle-radar/0.1 (+dev.to sentry challenge demo)"}


def _key(url: str, params: dict | None) -> str:
    raw = url + "?" + json.dumps(params or {}, sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _fixture_path(url: str, params: dict | None) -> Path:
    return FIXTURES / f"{_key(url, params)}.json"


def fetch(url: str, params: dict | None = None, *, timeout: float = 15.0,
          retries: int = 0, as_text: bool = False):
    """GET a URL. Returns parsed JSON (or text if as_text=True).

    retries > 0 retries on 429/403-rate-limit/5xx/timeouts with exponential backoff.
    """
    path = _fixture_path(url, params)
    if os.getenv("RADAR_OFFLINE") == "1":
        if not path.exists():
            raise FileNotFoundError(f"offline mode: no fixture for {url} {params}")
        data = json.loads(path.read_text())
        return data["body"] if as_text else data["json"]

    attempt = 0
    while True:
        try:
            r = httpx.get(url, params=params, timeout=timeout, headers=UA, follow_redirects=True)
            if r.status_code in (429, 500, 502, 503, 504) or (
                r.status_code == 403 and "rate limit" in r.text.lower()
            ):
                r.raise_for_status()
            r.raise_for_status()
            break
        except (httpx.HTTPStatusError, httpx.TransportError):
            attempt += 1
            if attempt > retries:
                raise
            time.sleep(min(2 ** attempt, 8))

    if os.getenv("RADAR_RECORD") == "1":
        FIXTURES.mkdir(exist_ok=True)
        payload = {"url": url, "params": params}
        if as_text:
            payload["body"] = r.text[:200_000]
        else:
            payload["json"] = r.json()
        path.write_text(json.dumps(payload))
    return r.text if as_text else r.json()
