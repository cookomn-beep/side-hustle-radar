"""Minimal fake Sentry ingest endpoint: collects envelopes so we can check the span tree offline.

usage:  python tests/capture_server.py   (runs a mock-LLM, offline radar against it and prints the span tree)
"""
import gzip
import json
import os
import subprocess
import sys
import threading
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ENVELOPES: list[dict] = []


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        enc = self.headers.get("Content-Encoding")
        if enc == "gzip":
            body = gzip.decompress(body)
        elif enc == "br":
            pass
        elif body[:2] == b"x\x9c":
            body = zlib.decompress(body)
        ENVELOPES.append({"path": self.path, "raw": body})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def parse(raw: bytes):
    items = []
    lines = raw.split(b"\n")
    i = 1  # skip envelope header
    while i < len(lines) - 1:
        try:
            hdr = json.loads(lines[i])
            payload = json.loads(lines[i + 1])
        except ValueError:
            break
        items.append((hdr, payload))
        i += 2
    return items


def main():
    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = dict(os.environ, SENTRY_DSN=f"http://abc123@127.0.0.1:{port}/1", RADAR_OFFLINE="1",
               RADAR_LLM="mock", SENTRY_AGENT_HINTS="0", SENTRY_DEBUG="0")
    root = Path(__file__).resolve().parent.parent
    subprocess.run([sys.executable, "-m", "radar", "--mode", os.getenv("MODE", "fixed"), "--followup", "Which is smallest?"],
                   cwd=root, env=env, check=True, capture_output=True)
    spans = []
    for e in ENVELOPES:
        for hdr, payload in parse(e["raw"]):
            if hdr.get("type") == "span":
                spans.extend(payload.get("items", [payload]) if isinstance(payload, dict) else [])
            elif hdr.get("type") == "transaction":
                spans.append({"_txn": payload.get("transaction")})
                spans.extend(payload.get("spans", []))
    ops = {}
    for s in spans:
        op = s.get("op") or (s.get("attributes", {}).get("sentry.op", {}) or {}).get("value") or "?"
        ops[op] = ops.get(op, 0) + 1
    print("envelopes:", len(ENVELOPES), "item types:", sorted({h.get("type") for e in ENVELOPES for h, _ in parse(e["raw"])}))
    print("span ops:", ops)
    return ops


if __name__ == "__main__":
    main()
