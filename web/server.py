#!/usr/bin/env python3
"""Curb Pay web server (Python standard library only).

Provider-agnostic street & lot parking helper:
  GET  /                  phone-first web app
  GET  /static/<file>     app assets (fixed allowlist)
  GET  /api/config        public Firebase web config + optional GSI client ID
  POST /api/curb/meters   GPS -> live DataSF meters + cap-color warnings (auth required)
  POST /api/curb/parse    1 photo or 1-4 video frames -> Gemini Vision sign reader
                          cross-checked with DataSF when GPS is in SF (auth required)
  POST /api/curb/resolve  manual/edited provider URL + zone -> safe links + local
                          Playwright actuation command (auth required)
  GET  /healthz           liveness check

Run locally:  python3 -m web.server   (reads .env via config.py)
"""

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
import json
import os
import re
import sys
import threading
import time

import config  # noqa: F401  (loads local gitignored .env)
from agent.tools.curb_pay import (
    CurbPayError,
    build_actuation_command,
    cross_check_sf_zone,
    is_in_sf,
    lookup_sf_meters,
    parse_parking_sign,
    resolve_payment_portal,
)
from web.auth import AuthError, GoogleKeyCache, verify_firebase_token

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "app.js": "text/javascript; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "icon.svg": "image/svg+xml",
    "manifest.webmanifest": "application/manifest+json",
}
MAX_SMALL_BODY = 16_000
MAX_MEDIA_BODY = 8_000_000  # up to 4 resized JPEG frames
DAILY_LIMIT = int(os.getenv("DAILY_PLAN_LIMIT", "60"))
_GEMINI_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{20,120}$")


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
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
ALLOWED_EMAILS = {
    e.strip().lower() for e in os.getenv("ALLOWED_EMAILS", "").split(",") if e.strip()
}
KEY_CACHE = GoogleKeyCache()


class DailyLimiter:
    """In-memory per-user daily cap (service runs as a single instance)."""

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


LIMITER = DailyLimiter(DAILY_LIMIT)


def log(event: str, **data: Any) -> None:
    print(json.dumps({"event": event, "ts": time.time(), **data}), flush=True)


def _csp() -> str:
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self' https://www.gstatic.com https://apis.google.com https://accounts.google.com",
            "connect-src 'self' https://*.googleapis.com",
            "frame-src https://*.firebaseapp.com https://accounts.google.com",
            "img-src 'self' data: blob: https://*.googleusercontent.com",
            "media-src 'self' blob:",
            "style-src 'self'",
            "base-uri 'none'",
            "form-action 'self'",
        ]
    )


def _parse_lat_lng(body: dict[str, Any]) -> tuple[float, float] | None:
    lat, lng = body.get("lat"), body.get("lng")
    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
        if -90 <= lat <= 90 and -180 <= lng <= 180:
            return float(lat), float(lng)
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "CurbPay"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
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

    def _require_auth(self) -> str | None:
        auth_header = self.headers.get("Authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else ""
        try:
            claims = verify_firebase_token(
                token, FIREBASE_CONFIG["projectId"], ALLOWED_EMAILS, KEY_CACHE
            )
        except AuthError as exc:
            log("auth_denied", reason=str(exc))
            self._json(401, {"error": str(exc)})
            return None
        except OSError:
            self._json(503, {"error": "Couldn't check your sign-in right now. Try again."})
            return None
        user = claims["email"].lower()
        if not LIMITER.allow(user):
            self._json(429, {"error": f"Daily limit of {DAILY_LIMIT} requests reached."})
            return None
        return user

    def _read_json(self, max_bytes: int) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > max_bytes:
            self._json(400, {"error": "Request is empty or too large."})
            return None
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": "Request body must be a JSON object."})
            return None

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, (STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path.startswith("/static/") and path[len("/static/"):] in STATIC_FILES:
            name = path[len("/static/"):]
            self._send(200, (STATIC_DIR / name).read_bytes(), STATIC_FILES[name], "public, max-age=300")
        elif path == "/api/config":
            self._json(
                200,
                {
                    "firebase": FIREBASE_CONFIG,
                    "googleClientId": GOOGLE_CLIENT_ID,
                    "serverGeminiConfigured": bool(os.getenv("GEMINI_API_KEY")),
                },
            )
        elif path == "/healthz":
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path not in ("/api/curb/meters", "/api/curb/parse", "/api/curb/resolve"):
            self._json(404, {"error": "Not found."})
            return
        if not self._require_auth():
            return

        if path == "/api/curb/meters":
            body = self._read_json(MAX_SMALL_BODY)
            if body is None:
                return
            coords = _parse_lat_lng(body)
            if not coords:
                self._json(400, {"error": "Valid GPS lat and lng are required."})
                return
            try:
                sf = lookup_sf_meters(coords[0], coords[1])
            except CurbPayError as exc:
                self._json(502, {"error": str(exc)})
                return
            portal = resolve_payment_portal(None, None, None, in_sf=sf["in_sf"])
            first_zone = sf["meters"][0]["zone_digits"] if sf["meters"] else None
            self._json(
                200,
                {
                    **sf,
                    "portal": portal,
                    "actuate_command": build_actuation_command(portal["primary_url"], first_zone, 60),
                },
            )
            return

        if path == "/api/curb/parse":
            body = self._read_json(MAX_MEDIA_BODY)
            if body is None:
                return
            hdr_key = self.headers.get("X-Gemini-Key", "").strip()
            api_key = hdr_key if _GEMINI_KEY_RE.match(hdr_key) else os.getenv("GEMINI_API_KEY", "").strip()
            images = body.get("images") if isinstance(body.get("images"), list) else []
            minutes = int(body.get("minutes") or 60)
            try:
                sign = parse_parking_sign(images, api_key)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except CurbPayError as exc:
                self._json(exc.status if exc.status in (400, 401, 403, 429) else 502, {"error": str(exc)})
                return

            coords = _parse_lat_lng(body)
            sf_data: dict[str, Any] = {"in_sf": False, "meters": []}
            cross_warning = None
            if coords and is_in_sf(coords[0], coords[1]):
                try:
                    sf_data = lookup_sf_meters(coords[0], coords[1])
                    cross_warning = cross_check_sf_zone(sign.get("zone_id"), sf_data["meters"])
                except CurbPayError:
                    pass

            portal = resolve_payment_portal(
                sign.get("provider_name"), sign.get("provider_url"), sign.get("zone_id"), in_sf=sf_data["in_sf"]
            )
            zone_for_cmd = sign.get("zone_id") or (sf_data["meters"][0]["zone_digits"] if sf_data["meters"] else None)
            log("curb.parse", frames=sign["frames_used"], has_zone=bool(sign.get("zone_id")), in_sf=sf_data["in_sf"])
            self._json(
                200,
                {
                    "sign": sign,
                    "sf": sf_data,
                    "cross_check_warning": cross_warning,
                    "portal": portal,
                    "actuate_command": build_actuation_command(portal["primary_url"], zone_for_cmd, minutes),
                },
            )
            return

        # /api/curb/resolve
        body = self._read_json(MAX_SMALL_BODY)
        if body is None:
            return
        minutes = max(15, min(int(body.get("minutes") or 60), 720))
        zone_id = str(body.get("zone_id") or "").strip()[:24]
        portal = resolve_payment_portal(
            body.get("provider_name"), body.get("provider_url"), zone_id, in_sf=bool(body.get("in_sf"))
        )
        self._json(
            200,
            {
                "portal": portal,
                "zone_id": zone_id,
                "actuate_command": build_actuation_command(portal["primary_url"], zone_id, minutes),
            },
        )


def main() -> int:
    port = int(os.getenv("PORT", "8080"))
    host = "0.0.0.0" if os.getenv("K_SERVICE") else "127.0.0.1"
    if not ALLOWED_EMAILS:
        print("ALLOWED_EMAILS is empty: every Curb Pay request will be refused.", file=sys.stderr)
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"Curb Pay listening on http://localhost:{port}", flush=True)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
