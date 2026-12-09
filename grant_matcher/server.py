"""HTTP API of grant-matcher, standard library only.

  python -m grant_matcher.server        listens on GRANT_MATCHER_HOST:GRANT_MATCHER_PORT (default 127.0.0.1:8080)

  GET  /health          {"ok": true, "grants": N}
  POST /api/match       body: company profile JSON  ->  {"count": N, "results": [...]}

Set GRANT_MATCHER_API_KEY to require "Authorization: Bearer <key>" on /api/match. Registration, payments
and access periods belong to the platform in front of this API; it calls /api/match for a paying user.
"""
from __future__ import annotations

import hmac
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from grant_matcher import collector, matcher

MAX_BODY_BYTES = 16_384


def make_handler(db_path: Path, api_key: str | None) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "grant-matcher/0.1"

        def send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path != "/health":
                self.send_json(404, {"error": "not found"})
                return
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                count = db.execute("SELECT COUNT(*) FROM grants").fetchone()[0]
            finally:
                db.close()
            self.send_json(200, {"ok": True, "grants": count})

        def do_POST(self) -> None:
            if self.path != "/api/match":
                self.send_json(404, {"error": "not found"})
                return
            if api_key:
                sent = self.headers.get("Authorization", "")
                if not hmac.compare_digest(sent.encode(), f"Bearer {api_key}".encode()):
                    self.send_json(401, {"error": "missing or wrong API key"})
                    return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= MAX_BODY_BYTES:
                self.send_json(413 if length > MAX_BODY_BYTES else 400, {"error": f"body must be 1-{MAX_BODY_BYTES} bytes of JSON"})
                return
            try:
                results = matcher.run(db_path, json.loads(self.rfile.read(length).decode("utf-8")))
            except (matcher.ProfileError, json.JSONDecodeError, UnicodeDecodeError) as error:
                self.send_json(400, {"error": str(error)})
                return
            self.send_json(200, {"count": len(results), "results": results})

        def log_message(self, fmt: str, *args: Any) -> None:  # no request bodies in logs, only the request line
            collector.log(f"{self.address_string()} {fmt % args}")

    return Handler


def main() -> int:
    db_path = collector.default_db_path()
    if not db_path.exists():
        collector.log(f"database holds {collector.load_seed(db_path, collector.SEED_FILE)} grants (loaded from seed)")
    host = os.environ.get("GRANT_MATCHER_HOST") or "127.0.0.1"
    port = int(os.environ.get("GRANT_MATCHER_PORT") or 8080)
    api_key = os.environ.get("GRANT_MATCHER_API_KEY") or None
    if host not in ("127.0.0.1", "localhost", "::1") and not api_key:
        collector.log("refusing to listen on a public address without GRANT_MATCHER_API_KEY")
        return 1
    server = ThreadingHTTPServer((host, port), make_handler(db_path, api_key))
    collector.log(f"listening on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
