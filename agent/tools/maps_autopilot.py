"""Google Maps Autopilot tools: address auditing, deep links, multi-stop routes, and live Routes API v2."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote_plus
import json
import re
import urllib.error
import urllib.request

from config import AgentConfig


# In-process request deduplication and 400/403/429 halt-latch (no auto-retry)
_ROUTES_CACHE: dict[str, dict[str, Any]] = {}
_HALTED_ROUTE_KEYS: dict[str, dict[str, Any]] = {}


def reset_routes_runtime_state() -> None:
    """Clear in-memory deduplication cache and halt-latch (used in evals/tests)."""
    _ROUTES_CACHE.clear()
    _HALTED_ROUTE_KEYS.clear()


# Heuristic to distinguish a concrete street address from a fuzzy venue note
STREET_ADDRESS_RE = re.compile(
    r"\b\d{1,6}[A-Za-z]?\s+[A-Za-z0-9.\-'\s]+\b"
    r"(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Way|Dr|Drive|Ln|Lane|Ct|Court|Pl|Place|Pkwy|Parkway|Hwy|Highway)\b",
    re.IGNORECASE,
)
URL_RE = re.compile(r"^https?://", re.IGNORECASE)
VENUE_HINT_RE = re.compile(
    r"\b(at|in|@)\s+[A-Z0-9][A-Za-z0-9\s&'-]{2,}|k1\s*speed|dentist|breakfast|dinner|lunch|airport|masjid|center|restaurant\b",
    re.IGNORECASE,
)


def classify_event_location(summary: str, location: str | None) -> dict[str, Any]:
    """Classify an event's location quality so the agent catches missing/fuzzy addresses."""
    loc = (location or "").strip()
    if loc:
        if URL_RE.match(loc):
            return {
                "kind": "virtual_meeting",
                "needs_resolution": False,
                "maps_url": None,
                "note": "Virtual link (Zoom/Meet), no driving route needed.",
            }
        if STREET_ADDRESS_RE.search(loc):
            return {
                "kind": "structured_address",
                "needs_resolution": False,
                "maps_url": build_directions_url(loc),
                "note": "Concrete street address ready for navigation.",
            }
        return {
            "kind": "fuzzy_location",
            "needs_resolution": True,
            "maps_url": build_search_url(loc),
            "note": f"Location '{loc}' is not a full street address; verify exact pin.",
        }

    # No explicit location field — check if the event title implies an in-person stop
    if VENUE_HINT_RE.search(summary or ""):
        return {
            "kind": "missing_in_person_address",
            "needs_resolution": True,
            "maps_url": build_search_url(summary),
            "note": "Title suggests an in-person stop, but no address is set on the event.",
        }

    return {
        "kind": "no_location",
        "needs_resolution": False,
        "maps_url": None,
        "note": "No physical location detected.",
    }


def build_directions_url(destination: str, origin: str | None = None) -> str:
    """Build an official Google Maps Directions URL (universal deep link)."""
    params = f"api=1&destination={quote_plus(destination)}"
    if origin:
        params += f"&origin={quote_plus(origin)}"
    return f"https://www.google.com/maps/dir/?{params}"


def build_multi_stop_directions_url(
    addresses: list[str], origin: str | None = None
) -> str | None:
    """Build an official Google Maps multi-waypoint driving URL (`origin`, `waypoints`, `destination`)."""
    clean = [a.strip() for a in addresses if a and a.strip()]
    if not clean:
        return None

    if origin and origin.strip():
        route_origin = origin.strip()
        waypoints = clean[:-1]
        destination = clean[-1]
    else:
        if len(clean) < 2:
            return build_directions_url(clean[0])
        route_origin = clean[0]
        waypoints = clean[1:-1]
        destination = clean[-1]

    parts = [
        "api=1",
        f"origin={quote_plus(route_origin)}",
        f"destination={quote_plus(destination)}",
        "travelmode=driving",
    ]
    if waypoints:
        encoded_waypoints = "|".join(quote_plus(w) for w in waypoints)
        parts.append(f"waypoints={encoded_waypoints}")
    return f"https://www.google.com/maps/dir/?{'&'.join(parts)}"


def build_search_url(query: str) -> str:
    """Build an official Google Maps Search URL for fuzzy venue resolution."""
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(query)}"


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value or "T" not in value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def plan_multi_stop_day_routes(
    stops: list[dict[str, Any]],
    config: AgentConfig,
    min_gap_minutes: int = 45,
) -> dict[str, Any]:
    """Group same-day physical stops into multi-waypoint Google Maps routes and audit transition gaps.

    Design principles:
    - Only groups days with 2+ physical stops.
    - Computes exact gap minutes between stop[i].end and stop[i+1].start.
    - Flags 'schedule_overlap' (< 0 min) and 'tight_transition' (< min_gap_minutes).
    - Calls real Routes API v2 per leg ONLY when GOOGLE_MAPS_API_KEY is set; never mocks ETAs.
    """
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for stop in stops:
        start_raw = str(stop.get("start") or "")
        if len(start_raw) >= 10:
            by_day[start_raw[:10]].append(stop)

    day_routes: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []

    for day in sorted(by_day.keys()):
        day_stops = sorted(by_day[day], key=lambda s: str(s.get("start") or ""))
        if len(day_stops) < 2:
            continue

        concrete_addresses = [
            str(s["location"]).strip()
            for s in day_stops
            if s.get("kind") == "structured_address" and s.get("location")
        ]
        unpinned = [
            s.get("summary", "(Untitled)")
            for s in day_stops
            if s.get("needs_resolution") or not s.get("location")
        ]

        legs: list[dict[str, Any]] = []
        for prev_stop, next_stop in zip(day_stops, day_stops[1:]):
            prev_end = _parse_iso_dt(prev_stop.get("end")) or _parse_iso_dt(
                prev_stop.get("start")
            )
            next_start = _parse_iso_dt(next_stop.get("start"))
            gap_minutes: int | None = None
            status = "unknown_timing"

            if prev_end and next_start:
                gap_minutes = int((next_start - prev_end).total_seconds() // 60)
                if gap_minutes < 0:
                    status = "schedule_overlap"
                elif gap_minutes < min_gap_minutes:
                    status = "tight_transition"
                else:
                    status = "comfortable"

            leg: dict[str, Any] = {
                "from_summary": prev_stop.get("summary"),
                "from_location": prev_stop.get("location"),
                "to_summary": next_stop.get("summary"),
                "to_location": next_stop.get("location"),
                "gap_minutes": gap_minutes,
                "status": status,
            }

            if (
                prev_stop.get("kind") == "structured_address"
                and next_stop.get("kind") == "structured_address"
                and prev_stop.get("location")
                and next_stop.get("location")
            ):
                leg["routing"] = compute_live_drive_eta(
                    config=config,
                    destination=str(next_stop["location"]),
                    origin=str(prev_stop["location"]),
                )

            legs.append(leg)
            if status in ("schedule_overlap", "tight_transition"):
                alerts.append(
                    {
                        "date": day,
                        "status": status,
                        "gap_minutes": gap_minutes,
                        "from": prev_stop.get("summary"),
                        "to": next_stop.get("summary"),
                        "note": (
                            f"Events overlap by {abs(gap_minutes or 0)} min!"
                            if status == "schedule_overlap"
                            else f"Only {gap_minutes} min between stops (threshold: {min_gap_minutes} min)."
                        ),
                    }
                )

        route_url = (
            build_multi_stop_directions_url(
                concrete_addresses, origin=config.default_origin or None
            )
            if len(concrete_addresses) >= 2
            else None
        )

        day_routes.append(
            {
                "date": day,
                "stop_count": len(day_stops),
                "stops": [
                    {
                        "summary": s.get("summary"),
                        "start": s.get("start"),
                        "end": s.get("end"),
                        "location": s.get("location"),
                        "needs_resolution": bool(s.get("needs_resolution")),
                    }
                    for s in day_stops
                ],
                "legs": legs,
                "multi_stop_maps_url": route_url,
                "unpinned_stops": unpinned,
            }
        )

    return {
        "multi_stop_day_count": len(day_routes),
        "min_gap_threshold_minutes": min_gap_minutes,
        "day_routes": day_routes,
        "transition_alerts": alerts,
    }


def calculate_leave_by_window(
    event_start_iso: str,
    duration_seconds: int,
    arrival_buffer_minutes: int = 15,
) -> dict[str, Any] | None:
    """Compute an exact local leave-by timestamp from event start, drive duration, and parking/arrival buffer."""
    event_dt = _parse_iso_dt(event_start_iso)
    if event_dt is None:
        return None
    total_lead = timedelta(seconds=max(0, duration_seconds)) + timedelta(
        minutes=max(0, arrival_buffer_minutes)
    )
    leave_dt = event_dt - total_lead
    return {
        "leave_by_iso": leave_dt.isoformat(),
        "leave_by_display": leave_dt.strftime("%I:%M %p").lstrip("0"),
        "arrival_buffer_minutes": arrival_buffer_minutes,
    }


def _select_future_departure_utc(event_start_iso: str | None) -> str | None:
    """Return a future RFC 3339 UTC departureTime for Routes API TRAFFIC_AWARE prediction, or None for live now."""
    event_dt = _parse_iso_dt(event_start_iso)
    if event_dt is None or event_dt.tzinfo is None:
        return None
    now_utc = datetime.now(timezone.utc)
    # Estimate departure ~45 min before event start; Routes API requires strictly future timestamps
    candidate_utc = event_dt.astimezone(timezone.utc) - timedelta(minutes=45)
    if candidate_utc <= now_utc + timedelta(minutes=2):
        return None
    return candidate_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_live_drive_eta(
    config: AgentConfig,
    destination: str,
    origin: str | None = None,
    event_start_iso: str | None = None,
    arrival_buffer_minutes: int = 15,
    routing_preference: str = "TRAFFIC_AWARE",
) -> dict[str, Any]:
    """Call Google Maps Platform Routes API v2 (`computeRoutes`) when GOOGLE_MAPS_API_KEY is configured.

    Guardrails:
    - Never fabricates or guesses ETAs when key/origin is missing.
    - Deduplicates identical request payloads in-process to prevent duplicate billing.
    - Halts and latches HTTP 400, 403, or 429 errors without automatic retries.
    - Requests both `routes.duration` and `routes.staticDuration` to measure traffic delay.
    """
    resolved_origin = (origin or config.default_origin or "").strip()
    if not config.google_maps_api_key:
        return {
            "eta_available": False,
            "reason": "GOOGLE_MAPS_API_KEY not set; returning Google Maps deep link without mocked ETA.",
            "maps_url": build_directions_url(destination, resolved_origin or None),
        }
    if not resolved_origin:
        return {
            "eta_available": False,
            "reason": "HOME_ORIGIN not set; pass an origin address to compute live Routes API ETA.",
            "maps_url": build_directions_url(destination),
        }

    payload: dict[str, Any] = {
        "origin": {"address": resolved_origin},
        "destination": {"address": destination},
        "travelMode": "DRIVE",
        "routingPreference": routing_preference,
    }
    future_departure = _select_future_departure_utc(event_start_iso)
    if future_departure and routing_preference in ("TRAFFIC_AWARE", "TRAFFIC_AWARE_OPTIMAL"):
        payload["departureTime"] = future_departure

    request_key = json.dumps(payload, sort_keys=True)
    if request_key in _HALTED_ROUTE_KEYS:
        return _HALTED_ROUTE_KEYS[request_key]
    if request_key in _ROUTES_CACHE:
        cached = dict(_ROUTES_CACHE[request_key])
        if event_start_iso and cached.get("duration_seconds") is not None:
            leave_info = calculate_leave_by_window(
                event_start_iso, cached["duration_seconds"], arrival_buffer_minutes
            )
            if leave_info:
                cached.update(leave_info)
        return cached

    req = urllib.request.Request(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": config.google_maps_api_key,
            "X-Goog-FieldMask": "routes.duration,routes.staticDuration,routes.distanceMeters",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        routes = body.get("routes", [])
        if not routes:
            return {
                "eta_available": False,
                "reason": "Routes API returned no routes for this origin/destination pair.",
                "maps_url": build_directions_url(destination, resolved_origin),
            }
        seconds = int(routes[0].get("duration", "0s").rstrip("s"))
        static_seconds = int(
            routes[0].get("staticDuration", f"{seconds}s").rstrip("s")
        )
        delay_minutes = max(0, round((seconds - static_seconds) / 60))
        miles = round(routes[0].get("distanceMeters", 0) / 1609.344, 1)

        result: dict[str, Any] = {
            "eta_available": True,
            "duration_seconds": seconds,
            "duration_minutes": max(1, round(seconds / 60)),
            "static_duration_minutes": max(1, round(static_seconds / 60)),
            "traffic_delay_minutes": delay_minutes,
            "distance_miles": miles,
            "routing_preference": routing_preference,
            "departure_time_utc": future_departure or "live_now",
            "maps_url": build_directions_url(destination, resolved_origin),
        }
        _ROUTES_CACHE[request_key] = dict(result)
        if event_start_iso:
            leave_info = calculate_leave_by_window(
                event_start_iso, seconds, arrival_buffer_minutes
            )
            if leave_info:
                result.update(leave_info)
        return result
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        err_result = {
            "eta_available": False,
            "http_status": exc.code,
            "halted": exc.code in (400, 403, 429),
            "reason": f"Routes API HTTP {exc.code}: {detail}",
            "maps_url": build_directions_url(destination, resolved_origin),
        }
        if exc.code in (400, 403, 429):
            _HALTED_ROUTE_KEYS[request_key] = err_result
        return err_result
    except (urllib.error.URLError, ValueError, KeyError, OSError) as exc:
        return {
            "eta_available": False,
            "reason": f"Routes API error: {exc}",
            "maps_url": build_directions_url(destination, resolved_origin),
        }
