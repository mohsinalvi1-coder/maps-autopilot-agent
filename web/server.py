#!/usr/bin/env python3
"""Park Ahead web server (Python standard library only).

Routes:
  GET  /                 phone-first web app
  GET  /static/<file>    app assets (fixed allowlist)
  GET  /api/config       public Firebase web config for Google Sign-In
  POST /api/parking      compute arrival window, nearby garages, and booking links
                         (requires sign-in by an allowlisted email)

Run locally:  python3 -m web.server   (reads .env via config.py)
"""

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
import json
import os
import sys
import threading
import time

import config  # noqa: F401  (loads the local, gitignored .env)
from agent.tools.park_ahead import MapsApiError, ParkAheadMapsClient, plan_parking
from web.auth import AuthError, GoogleKeyCache, verify_firebase_token

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "app.js": "text/javascript; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "icon.svg": "image/svg+xml",
    "manifest.webmanifest": "application/manifest+json",
}
MAX_BODY_BYTES = 4_000
DAILY_PLAN_LIMIT = int(os.getenv("DAILY_PLAN_LIMIT", "40"))


def _load_firebase_config() -> dict[str, str]:
    path = ROOT / "firebase-applet-config.json"
    data: dict[str, Any] = {}
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
    return {
        k: str(data.get(k) or os.getenv(f"FIREBASE_{k.upper()}", ""))
        for k in ("apiKey", "authDomain", "projectId", "appId")
    }


FIREBASE_CONFIG = _load_firebase_config()
ALLOWED_EMAILS = {
    e.strip().lower() for e in os.getenv("ALLOWED_EMAILS", "").split(",") if e.strip()
}
KEY_CACHE = GoogleKeyCache()


class DailyLimiter:
    """In-memory per-user daily cap (the service runs as a single instance)."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._counts: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()

    def allow(self, user: str) -> bool:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            self._counts = {k: v for k, v in self._counts.items() if k[1] == day}
            n = self._counts.get((user, day), 0)
            if n >= self.limit:
                return False
            self._counts[(user, day)] = n + 1
            return True


LIMITER = DailyLimiter(DAILY_PLAN_LIMIT)


def log(event: str, **data: Any) -> None:
    """Structured JSON line on stdout (Cloud Logging parses these)."""
    print(json.dumps({"event": event, "ts": time.time(), **data}), flush=True)


def _csp() -> str:
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self' https://www.gstatic.com https://apis.google.com",
            "connect-src 'self' https://*.googleapis.com",
            "frame-src https://*.firebaseapp.com https://accounts.google.com",
            "img-src 'self' data: https://*.googleusercontent.com",
            "style-src 'self'",
            "base-uri 'none'",
            "form-action 'self'",
        ]
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "ParkAhead"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet default access log
        pass

    def _send(self, status: int, body: bytes, content_type: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Content-Security-Policy", _csp())
        self.send_header("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, (STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path.startswith("/static/") and path[len("/static/"):] in STATIC_FILES:
            name = path[len("/static/"):]
            self._send(200, (STATIC_DIR / name).read_bytes(), STATIC_FILES[name], "public, max-age=300")
        elif path == "/api/config":
            self._json(200, {"firebase": FIREBASE_CONFIG})
        elif path == "/healthz":
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/api/parking":
            self._json(404, {"error": "Not found."})
            return
        started = time.time()
        auth_header = self.headers.get("Authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else ""
        try:
            claims = verify_firebase_token(
                token, FIREBASE_CONFIG["projectId"], ALLOWED_EMAILS, KEY_CACHE
            )
        except AuthError as exc:
            log("auth_denied", reason=str(exc))
            self._json(401, {"error": str(exc)})
            return
        except OSError:
            self._json(503, {"error": "Couldn't check your sign-in right now. Try again."})
            return

        user = claims["email"].lower()
        if not LIMITER.allow(user):
            self._json(429, {"error": f"Daily limit of {DAILY_PLAN_LIMIT} searches reached. It resets at midnight UTC."})
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY_BYTES:
            self._json(400, {"error": "Request is empty or too large."})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": "Request body must be a JSON object."})
            return

        run_id = f"{int(started * 1000)}"
        try:
            maps = ParkAheadMapsClient(os.getenv("GOOGLE_MAPS_API_KEY", ""))
            result = plan_parking(
                destination=body.get("destination"),
                origin=body.get("origin"),
                maps=maps,
                mode=str(body.get("mode") or "leave_now"),
                duration_minutes=int(body.get("duration_minutes") or 180),
                tz_offset_minutes=int(body.get("tz_offset_minutes", -480)),
                target_arrival_local=body.get("target_arrival"),
                buffer_minutes=int(body.get("buffer_minutes", 15)),
            )
        except (ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
            return
        except MapsApiError as exc:
            log("parking.maps_error", run_id=run_id, status=exc.status, error=str(exc))
            self._json(502, {"error": str(exc)})
            return

        log(
            "parking.done",
            run_id=run_id,
            ms=round((time.time() - started) * 1000),
            garages=len(result["garages"]),
            maps_calls=len(maps.calls),
        )
        self._json(200, result)


def main() -> int:
    port = int(os.getenv("PORT", "8080"))
    host = "0.0.0.0" if os.getenv("K_SERVICE") else "127.0.0.1"
    if not ALLOWED_EMAILS:
        print("ALLOWED_EMAILS is empty: every parking request will be refused.", file=sys.stderr)
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"Park Ahead listening on http://localhost:{port}", flush=True)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
