"""Park Ahead: compute a realistic parking booking window from live traffic ETA,
find real car garages/lots near the destination, get walking times in one batch,
and build pre-filled ParkWhiz and SpotHero booking links.

Every place, drive time, and walk time comes from live Google Maps Platform APIs;
prices and spot availability are never guessed (they load live on the booking site).
Only 3-4 API calls per plan, avoiding the Enterprise+Atmosphere parkingOptions SKU.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Callable
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request

ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
ROUTE_MATRIX_URL = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"
PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
SOLUTION_ID = "gmp_git_agentskills_v1"

MAX_GARAGES = 6
DEFAULT_RADIUS_METERS = 1000
DEFAULT_BUFFER_MINUTES = 15
_PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_NON_CAR_RE = re.compile(
    r"\b(motorcycle|motorbike|scooter|bikelink|bike\s+locker|bicycle|bike\s+parking|rv\s+only|bus\s+only)\b",
    re.IGNORECASE,
)
_GENERIC_NAME_RE = re.compile(r"^(parking|parking\s+lot|public\s+parking|lot)$", re.IGNORECASE)


class MapsApiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _seconds(duration: str | None) -> int:
    try:
        return int(float(str(duration or "0s").rstrip("s")))
    except ValueError:
        return 0


def _minutes(seconds: int) -> int:
    return max(0, round(seconds / 60))


def _haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(round(2 * r * math.asin(min(1.0, math.sqrt(a)))))


def to_waypoint(value: Any) -> dict[str, Any] | None:
    """Accept {"lat","lng"}, {"placeId"}, or an address string."""
    if isinstance(value, dict):
        pid = str(value.get("placeId", ""))
        if pid and _PLACE_ID_RE.match(pid):
            return {"placeId": pid}
        lat, lng = value.get("lat"), value.get("lng")
        if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                return {"location": {"latLng": {"latitude": lat, "longitude": lng}}}
        return None
    if isinstance(value, str) and 0 < len(value.strip()) <= 300:
        return {"address": value.strip()}
    return None


def _waypoint_text(value: Any) -> str:
    if isinstance(value, dict):
        if "lat" in value and "lng" in value:
            return f"{value['lat']},{value['lng']}"
        return str(value.get("label") or value.get("placeId") or "")
    return str(value or "")


def _parkwhiz_slug(name: str) -> str:
    """ParkWhiz requires capitalized, hyphen-separated destination titles (all-lowercase 404s)."""
    words = [w for w in re.findall(r"[A-Za-z0-9]+", name or "") if w]
    if not words:
        return "Parking-Near-Destination"
    titled = [w[0].upper() + w[1:] if len(w) > 1 else w.upper() for w in words[:6]]
    return "-".join(titled)


def build_parkwhiz_url(name: str, lat: float, lng: float, start_iso: str, end_iso: str) -> str:
    slug = _parkwhiz_slug(name)
    params = urllib.parse.urlencode(
        {"start": start_iso, "end": end_iso, "lat": f"{lat:.6f}", "lng": f"{lng:.6f}"}
    )
    return f"https://www.parkwhiz.com/destination/{slug}/?{params}"


def build_spothero_url(address: str, lat: float, lng: float, start_local: str, end_local: str) -> str:
    params = urllib.parse.urlencode(
        {
            "kind": "address",
            "latitude": f"{lat:.6f}",
            "longitude": f"{lng:.6f}",
            "starts": start_local,
            "ends": end_local,
            "address": address,
        }
    )
    return f"https://spothero.com/search?{params}"


def build_drive_url(origin: Any, garage_name: str, garage_address: str, place_id: str) -> str:
    params: dict[str, str] = {
        "api": "1",
        "destination": f"{garage_name}, {garage_address}".strip(", "),
        "travelmode": "driving",
    }
    if place_id and _PLACE_ID_RE.match(place_id):
        params["destination_place_id"] = place_id
    origin_text = _waypoint_text(origin)
    if origin_text:
        params["origin"] = origin_text
    return "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(params)


def _floor_15(dt: datetime) -> datetime:
    discard = timedelta(minutes=dt.minute % 15, seconds=dt.second, microseconds=dt.microsecond)
    return dt - discard


def _ceil_15(dt: datetime) -> datetime:
    rem = (dt.minute % 15) * 60 + dt.second + dt.microsecond / 1_000_000
    if rem == 0:
        return dt.replace(second=0, microsecond=0)
    add_min = 15 - (dt.minute % 15)
    return dt.replace(second=0, microsecond=0) + timedelta(minutes=add_min)


def _fmt_time(dt: datetime) -> str:
    hour = dt.hour % 12 or 12
    suffix = "AM" if dt.hour < 12 else "PM"
    return f"{hour}:{dt.minute:02d} {suffix}"


def _fmt_day_time(dt: datetime) -> str:
    return f"{dt.strftime('%a, %b')} {dt.day} \u00b7 {_fmt_time(dt)}"


def compute_booking_window(
    now_utc: datetime,
    mode: str,
    duration_minutes: int,
    tz_offset_minutes: int,
    drive_seconds: int | None = None,
    target_arrival_local: str | None = None,
    buffer_minutes: int = DEFAULT_BUFFER_MINUTES,
) -> dict[str, Any]:
    """Compute a clean 15-min-aligned parking reservation window in the user's offset."""
    if not (-840 <= tz_offset_minutes <= 840):
        raise ValueError("Timezone offset is out of range.")
    if not (30 <= duration_minutes <= 1440):
        raise ValueError("Stay duration must be between 30 minutes and 24 hours.")
    if mode not in ("leave_now", "arrive_by"):
        raise ValueError("Mode must be 'leave_now' or 'arrive_by'.")

    # JavaScript's getTimezoneOffset() is minutes behind UTC (e.g. PST = +480).
    # We accept explicit signed UTC offset minutes (e.g. PST = -480) to avoid confusion.
    tz = timezone(timedelta(minutes=tz_offset_minutes))
    now_local = now_utc.astimezone(tz)

    eta_dt: datetime | None = None
    leave_by_dt: datetime | None = None
    leave_by_past = False

    if mode == "arrive_by":
        if not target_arrival_local:
            raise ValueError("Pick an arrival date and time.")
        try:
            naive = datetime.fromisoformat(target_arrival_local.strip()[:16])
        except ValueError as exc:
            raise ValueError("Arrival time must be a valid date and time.") from exc
        if naive.tzinfo is not None:
            arrival_local = naive.astimezone(tz)
        else:
            arrival_local = naive.replace(tzinfo=tz)
        start_dt = _floor_15(arrival_local - timedelta(minutes=max(0, buffer_minutes)))
        end_dt = _ceil_15(arrival_local + timedelta(minutes=duration_minutes))
        if drive_seconds is not None:
            leave_by_dt = start_dt - timedelta(seconds=drive_seconds)
            leave_by_past = leave_by_dt < now_local
    else:
        eta_dt = now_local + timedelta(seconds=drive_seconds or 0)
        start_dt = _floor_15(eta_dt)
        end_dt = _ceil_15(eta_dt + timedelta(minutes=duration_minutes))

    if end_dt <= start_dt:
        end_dt = start_dt + timedelta(minutes=60)

    same_day = start_dt.date() == end_dt.date()
    if same_day:
        display = f"{start_dt.strftime('%a, %b')} {start_dt.day} \u00b7 {_fmt_time(start_dt)} \u2013 {_fmt_time(end_dt)}"
        short_display = f"{_fmt_time(start_dt)} \u2013 {_fmt_time(end_dt)}"
    else:
        display = f"{_fmt_day_time(start_dt)} \u2013 {_fmt_day_time(end_dt)}"
        short_display = display

    return {
        "start_iso": start_dt.replace(second=0, microsecond=0).isoformat(),
        "end_iso": end_dt.replace(second=0, microsecond=0).isoformat(),
        "start_local": start_dt.strftime("%Y-%m-%dT%H:%M"),
        "end_local": end_dt.strftime("%Y-%m-%dT%H:%M"),
        "display": display,
        "short_display": short_display,
        "duration_minutes": duration_minutes,
        "eta_display": _fmt_time(eta_dt) if eta_dt else None,
        "leave_by_display": _fmt_day_time(leave_by_dt) if leave_by_dt else None,
        "leave_by_time": _fmt_time(leave_by_dt) if leave_by_dt else None,
        "leave_by_past": leave_by_past,
    }


def filter_car_parking(places: list[dict[str, Any]], limit: int = MAX_GARAGES) -> list[dict[str, Any]]:
    """Drop motorcycle/bicycle lockers and generic unnamed pins when real garages exist."""
    car_only = []
    for p in places:
        name = (p.get("displayName") or {}).get("text", "").strip()
        if not name or _NON_CAR_RE.search(name):
            continue
        car_only.append(p)
    named = [p for p in car_only if not _GENERIC_NAME_RE.match((p.get("displayName") or {}).get("text", "").strip())]
    chosen = named if len(named) >= 3 else car_only
    return chosen[:limit]


class ParkAheadMapsClient:
    """Minimal Places + Routes REST client. Latches 400/403/429 (no retries)."""

    def __init__(
        self,
        api_key: str,
        opener: Callable[..., Any] = urllib.request.urlopen,
        timeout: int = 12,
    ) -> None:
        if not api_key:
            raise MapsApiError("GOOGLE_MAPS_API_KEY is not set on the server.")
        self.api_key = api_key
        self._opener = opener
        self._timeout = timeout
        self._halted: MapsApiError | None = None
        self.calls: list[str] = []

    def _post(self, url: str, field_mask: str, body: dict[str, Any], halt: bool = True) -> Any:
        if self._halted:
            raise self._halted
        headers = {
            "X-Goog-Api-Key": self.api_key,
            "X-Goog-FieldMask": field_mask,
            "X-Goog-Maps-Solution-ID": SOLUTION_ID,
            "Content-Type": "application/json",
        }
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        self.calls.append(url)
        try:
            with self._opener(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                message = json.loads(detail)["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = detail[:200]
            err = MapsApiError(f"Google Maps returned HTTP {exc.code}: {message}", exc.code)
            if halt and exc.code in (400, 403, 429):
                self._halted = err
            raise err from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise MapsApiError(f"Couldn't reach Google Maps: {exc}") from exc

    def resolve_destination(self, query: str) -> dict[str, Any]:
        data = self._post(
            PLACES_SEARCH_URL,
            "places.id,places.displayName,places.formattedAddress,places.location,places.googleMapsUri",
            {"textQuery": query, "pageSize": 1},
        )
        places = data.get("places") or []
        if not places:
            raise ValueError("Couldn't find that destination on Google Maps.")
        p = places[0]
        loc = p.get("location") or {}
        if "latitude" not in loc or "longitude" not in loc:
            raise ValueError("Google Maps returned no coordinates for that destination.")
        return {
            "place_id": p.get("id", ""),
            "name": (p.get("displayName") or {}).get("text", query),
            "address": p.get("formattedAddress", query),
            "lat": float(loc["latitude"]),
            "lng": float(loc["longitude"]),
            "maps_uri": p.get("googleMapsUri", ""),
        }

    def compute_drive(self, origin: dict[str, Any], dest_lat: float, dest_lng: float) -> dict[str, Any]:
        data = self._post(
            ROUTES_URL,
            "routes.duration,routes.distanceMeters",
            {
                "origin": origin,
                "destination": {"location": {"latLng": {"latitude": dest_lat, "longitude": dest_lng}}},
                "travelMode": "DRIVE",
                "routingPreference": "TRAFFIC_AWARE",
            },
            halt=False,
        )
        routes = data.get("routes") or []
        if not routes:
            raise MapsApiError("No driving route found from that starting point.")
        r = routes[0]
        return {"seconds": _seconds(r.get("duration")), "meters": int(r.get("distanceMeters", 0))}

    def find_nearby_parking(self, lat: float, lng: float, radius_m: int = DEFAULT_RADIUS_METERS) -> list[dict[str, Any]]:
        data = self._post(
            PLACES_NEARBY_URL,
            "places.id,places.displayName,places.formattedAddress,places.location,"
            "places.rating,places.userRatingCount,places.googleMapsUri,places.currentOpeningHours.openNow",
            {
                "includedTypes": ["parking"],
                "maxResultCount": 15,
                "rankPreference": "DISTANCE",
                "locationRestriction": {"circle": {"center": {"latitude": lat, "longitude": lng}, "radius": radius_m}},
            },
        )
        return data.get("places") or []

    def walk_matrix(
        self, lots: list[dict[str, Any]], dest_lat: float, dest_lng: float
    ) -> dict[int, dict[str, int]]:
        body = {
            "origins": [{"waypoint": {"location": {"latLng": lot["location"]}}} for lot in lots],
            "destinations": [{"waypoint": {"location": {"latLng": {"latitude": dest_lat, "longitude": dest_lng}}}}],
            "travelMode": "WALK",
        }
        rows = self._post(
            ROUTE_MATRIX_URL,
            "originIndex,destinationIndex,duration,distanceMeters,condition",
            body,
            halt=False,
        )
        out: dict[int, dict[str, int]] = {}
        if not isinstance(rows, list):
            return out
        for row in rows:
            if row.get("condition") == "ROUTE_EXISTS" and "originIndex" in row:
                out[int(row["originIndex"])] = {
                    "seconds": _seconds(row.get("duration")),
                    "meters": int(row.get("distanceMeters", 0)),
                }
        return out


def plan_parking(
    destination: Any,
    origin: Any,
    maps: ParkAheadMapsClient,
    mode: str = "leave_now",
    duration_minutes: int = 180,
    tz_offset_minutes: int = -480,
    target_arrival_local: str | None = None,
    buffer_minutes: int = DEFAULT_BUFFER_MINUTES,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    dest_query = str(destination or "").strip()[:300]
    if not dest_query:
        raise ValueError("Enter a destination to find parking near.")

    warnings: list[str] = []
    dest = maps.resolve_destination(dest_query)

    drive_info: dict[str, Any] | None = None
    drive_seconds: int | None = None
    o_wp = to_waypoint(origin) if origin else None
    if o_wp:
        try:
            d = maps.compute_drive(o_wp, dest["lat"], dest["lng"])
            drive_seconds = d["seconds"]
            drive_info = {"minutes": _minutes(d["seconds"]), "miles": round(d["meters"] / 1609.344, 1)}
        except MapsApiError as exc:
            warnings.append(f"Live drive ETA unavailable ({exc}). Showing the booking window without traffic.")

    window = compute_booking_window(
        now_utc=now_utc or datetime.now(timezone.utc),
        mode=mode,
        duration_minutes=int(duration_minutes),
        tz_offset_minutes=int(tz_offset_minutes),
        drive_seconds=drive_seconds,
        target_arrival_local=target_arrival_local,
        buffer_minutes=buffer_minutes,
    )

    if drive_info is not None:
        drive_info["eta_display"] = window["eta_display"]
        drive_info["leave_by_display"] = window["leave_by_display"]
        drive_info["leave_by_time"] = window["leave_by_time"]
        drive_info["leave_by_past"] = window["leave_by_past"]

    raw_lots = maps.find_nearby_parking(dest["lat"], dest["lng"])
    lots = filter_car_parking(raw_lots, MAX_GARAGES)

    walk_by_idx: dict[int, dict[str, int]] = {}
    if lots:
        try:
            walk_by_idx = maps.walk_matrix(lots, dest["lat"], dest["lng"])
        except MapsApiError as exc:
            warnings.append(f"Exact walking times unavailable ({exc}); showing straight-line estimates.")

    garages = []
    for idx, lot in enumerate(lots):
        loc = lot.get("location") or {}
        g_lat, g_lng = float(loc.get("latitude", dest["lat"])), float(loc.get("longitude", dest["lng"]))
        g_name = (lot.get("displayName") or {}).get("text", "Parking garage")
        g_addr = lot.get("formattedAddress", "")
        g_pid = lot.get("id", "")
        walk = walk_by_idx.get(idx)
        if walk:
            walk_seconds = walk["seconds"]
            walk_meters = walk["meters"]
            walk_estimated = False
        else:
            walk_meters = _haversine_meters(g_lat, g_lng, dest["lat"], dest["lng"])
            walk_seconds = int(round(walk_meters / 1.35))  # ~3 mph walk fallback if matrix omitted
            walk_estimated = True

        hours = lot.get("currentOpeningHours") or {}
        garages.append(
            {
                "name": g_name,
                "address": g_addr,
                "place_id": g_pid,
                "lat": g_lat,
                "lng": g_lng,
                "rating": lot.get("rating"),
                "rating_count": lot.get("userRatingCount"),
                "open_now": hours.get("openNow") if isinstance(hours.get("openNow"), bool) else None,
                "walk_minutes": _minutes(walk_seconds),
                "walk_miles": round(walk_meters / 1609.344, 2),
                "walk_estimated": walk_estimated,
                "maps_uri": lot.get("googleMapsUri", ""),
                "drive_url": build_drive_url(origin, g_name, g_addr, g_pid),
                "parkwhiz_url": build_parkwhiz_url(
                    g_name, g_lat, g_lng, window["start_iso"], window["end_iso"]
                ),
                "spothero_url": build_spothero_url(
                    g_addr or g_name, g_lat, g_lng, window["start_local"], window["end_local"]
                ),
            }
        )

    garages.sort(key=lambda g: (g["walk_minutes"], -(g["rating"] or 0), g["walk_miles"]))

    return {
        "destination": dest,
        "mode": mode,
        "drive": drive_info,
        "window": window,
        "links": {
            "parkwhiz": build_parkwhiz_url(
                dest["name"], dest["lat"], dest["lng"], window["start_iso"], window["end_iso"]
            ),
            "spothero": build_spothero_url(
                dest["address"], dest["lat"], dest["lng"], window["start_local"], window["end_local"]
            ),
            "maps": dest["maps_uri"],
        },
        "garages": garages,
        "warnings": warnings,
    }
