"""Curb Pay: provider-agnostic street & lot parking helper.

Works with ANY parking website or operator:
- GPS-only meter lookup in San Francisco via DataSF's public Parking Meters API
  (`8vzz-qzz9`, updated weekly, no key required), including curb cap_color warnings.
- Photo OR multi-frame video parsing via Gemini Vision to extract ANY operator name,
  printed URL, zone/location ID, posted rate, time limits, and restrictions.
- Deterministic vehicle/license-plate candidate extraction from Gmail receipts/emails.
- Safe portal resolution: prefers the exact https:// URL printed on the sign, then a
  small directory of common portals, then a search link for any unknown operator.
"""

from typing import Any, Callable
import base64
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request

DATASF_METERS_URL = "https://data.sf.gov/resource/8vzz-qzz9.json"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

# Approximate San Francisco bounding box so GPS lookups skip DataSF cleanly outside SF.
_SF_BOUNDS = (37.700, 37.840, -122.525, -122.345)

_CAP_WARNINGS: dict[str, tuple[str, str]] = {
    "yellow": ("warn", "Yellow cap — commercial loading zone; check posted hours."),
    "red": ("bad", "Red cap — no stopping / tow-away zone."),
    "green": ("warn", "Green cap — short-term limit (often 15–30 min)."),
    "white": ("warn", "White cap — passenger loading zone."),
    "blue": ("bad", "Blue cap — accessible space; placard required."),
    "purple": ("warn", "Purple cap — check special restriction sign."),
}

# Convenience homepages when a sign names a vendor without printing a full URL.
# Unknown operators fall through cleanly to a web search link so ANY company works.
KNOWN_PORTALS: dict[str, str] = {
    "hotspot": "https://hotspotparking.io/",
    "parkmobile": "https://parkmobile.io/",
    "paybyphone": "https://www.paybyphone.com/",
    "passport": "https://www.passportparking.com/",
    "honk": "https://www.honkmobile.com/",
    "honkmobile": "https://www.honkmobile.com/",
    "parksmarter": "https://www.parksmarter.com/",
    "flowbird": "https://www.flowbirdapp.com/",
    "parknyc": "https://parknyc.org/",
    "spothero": "https://spothero.com/",
    "parkwhiz": "https://www.parkwhiz.com/",
    "laz": "https://www.lazparking.com/",
    "ace": "https://www.aceparking.com/",
    "metropolis": "https://app.metropolis.io/",
    "premium parking": "https://www.premiumparking.com/",
    "airgarage": "https://www.airgarage.com/",
}

_PLATE_CONTEXT_RE = re.compile(
    r"(?:license\s*plate|plate(?:\s*(?:no|num|number|#))?|vehicle\s*plate|tag(?:\s*#)?)"
    r"[\s:#=\-]{1,6}([A-Z0-9]{2,8})\b",
    re.IGNORECASE,
)
_STATE_RE = re.compile(
    r"\b(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b"
)
_VEHICLE_RE = re.compile(
    r"\b(20\d{2}|199\d)\s+([A-Z][a-zA-Z]{2,15})\s+([A-Z0-9][a-zA-Z0-9\-]{1,18})\b"
)
_PLATE_STOPWORDS = {
    "NUMBER", "NO", "NUM", "STATE", "INFO", "DETAILS", "FEE", "FEES", "TAX",
    "PAID", "CARD", "VISA", "AMEX", "YOUR", "THIS", "NONE", "AUTO", "CAR",
    "TEXT", "EMAIL", "TOTAL", "ORDER", "ZONE", "PARK", "TIME", "FROM",
}
_SAFE_URL_RE = re.compile(r"^https://[^\s\"'<>]{4,500}$", re.IGNORECASE)


class CurbPayError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(round(2 * r * math.asin(min(1.0, math.sqrt(a)))))


def is_in_sf(lat: float, lng: float) -> bool:
    min_lat, max_lat, min_lng, max_lng = _SF_BOUNDS
    return min_lat <= lat <= max_lat and min_lng <= lng <= max_lng


def cap_color_note(cap_color: str | None) -> dict[str, str]:
    key = str(cap_color or "").strip().lower()
    for color, (level, text) in _CAP_WARNINGS.items():
        if color in key:
            return {"level": level, "label": cap_color.strip(), "warning": text}
    return {"level": "ok", "label": (cap_color or "Standard").strip() or "Standard", "warning": ""}


def _clean_street_address(row: dict[str, Any]) -> str:
    num = str(row.get("street_num") or "").strip()
    name = str(row.get("street_name") or "").strip().title()
    if num and name:
        return f"{num} {name}"
    return name or str(row.get("collection_route_desc") or "San Francisco curb")


def sanitize_https_url(url: str | None) -> str | None:
    s = str(url or "").strip()
    if not s:
        return None
    if _SAFE_URL_RE.match(s):
        return s
    return None


def resolve_payment_portal(
    provider_name: str | None,
    provider_url: str | None,
    zone_id: str | None,
    in_sf: bool = False,
) -> dict[str, Any]:
    """Return the best payment URL(s) for ANY parking company or municipality."""
    safe_direct = sanitize_https_url(provider_url)
    name = str(provider_name or "").strip()
    zone = str(zone_id or "").strip()
    links: list[dict[str, str]] = []

    if safe_direct:
        links.append({"label": name or "Open parking site", "url": safe_direct, "kind": "direct"})

    low_name = name.lower()
    for key, url in KNOWN_PORTALS.items():
        if key in low_name and url != safe_direct:
            links.append({"label": f"{name or key.title()}", "url": url, "kind": "directory"})
            break

    # When in SF without a specific vendor printed yet, surface both official SFMTA options.
    if in_sf and not links:
        links.append({"label": "HotSpot (SFMTA)", "url": KNOWN_PORTALS["hotspot"], "kind": "city"})
        links.append({"label": "ParkMobile (SFMTA)", "url": KNOWN_PORTALS["parkmobile"], "kind": "city"})

    if not links:
        terms = " ".join(p for p in ("pay parking", name, f"zone {zone}" if zone else "") if p)
        search_url = "https://www.google.com/search?" + urllib.parse.urlencode({"q": terms})
        links.append({"label": "Find payment page", "url": search_url, "kind": "search"})

    return {"primary_url": links[0]["url"], "links": links}


def lookup_sf_meters(
    lat: float,
    lng: float,
    radius_m: int = 90,
    limit: int = 5,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: int = 10,
) -> dict[str, Any]:
    """Find active SF curb meters near GPS coordinates via DataSF's public dataset."""
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError("Invalid GPS coordinates.")
    if not is_in_sf(lat, lng):
        return {"in_sf": False, "meters": [], "source": "outside_sf"}

    def _fetch(r_m: int) -> list[Any]:
        where = f"within_circle(shape,{lat:.6f},{lng:.6f},{r_m}) AND active_meter_flag='M'"
        query = urllib.parse.urlencode({"$where": where, "$limit": "25"})
        req = urllib.request.Request(f"{DATASF_METERS_URL}?{query}", headers={"Accept": "application/json"})
        with opener(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, list) else []

    radius_m = max(25, min(int(radius_m), 300))
    try:
        rows = _fetch(radius_m)
        if not rows and radius_m < 180:
            rows = _fetch(180)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CurbPayError(f"Couldn't reach DataSF meter lookup: {exc}") from exc

    meters = []
    for row in rows if isinstance(rows, list) else []:
        try:
            m_lat = float(row["latitude"])
            m_lng = float(row["longitude"])
        except (KeyError, ValueError, TypeError):
            continue
        post_id = str(row.get("post_id") or "").strip()
        raw_digits = re.sub(r"\D", "", post_id)
        pay_station = str(row.get("ms_pay_station_id") or "").strip()
        if pay_station == "-":
            pay_station = ""
        meters.append(
            {
                "post_id": post_id,
                "zone_digits": raw_digits,
                "pay_station_id": pay_station,
                "space_num": str(row.get("ms_space_num") or "").strip(),
                "street_address": _clean_street_address(row),
                "neighborhood": str(row.get("analysis_neighborhood") or "").strip(),
                "jurisdiction": str(row.get("jurisdiction") or "SFMTA").strip(),
                "cap": cap_color_note(row.get("cap_color")),
                "distance_meters": _haversine_meters(lat, lng, m_lat, m_lng),
                "lat": m_lat,
                "lng": m_lng,
            }
        )

    meters.sort(key=lambda m: (m["distance_meters"], m["post_id"]))
    return {"in_sf": True, "meters": meters[:limit], "source": "DataSF Parking Meters (8vzz-qzz9)"}


SIGN_PROMPT = """You are reading photo(s) or video frames of a street parking sign, meter sticker,
or lot payment kiosk. Extract ONLY what is clearly visible. Never guess missing digits.

Return strict JSON with these keys:
- "provider_name": string or null (any parking operator or city name, e.g. "HotSpot", "ParkMobile", "Passport", "PayByPhone", "Honk", "City of Palo Alto")
- "provider_url": string or null (exact https:// URL printed on the sign/sticker if visible, else null)
- "zone_id": string or null (exact zone/location/meter/space number, digits or alphanumeric, no extra text)
- "rate_text": string or null (e.g. "$4.00/hr")
- "max_stay_minutes": integer or null (e.g. 120 for "2 HR PARKING")
- "rules": array of short strings (enforcement hours, street cleaning, permit, loading, tow-away)
- "zone_color": string or null (one of "red", "yellow", "green", "white", "blue", "purple", "standard", or null)
- "warning": string or null (brief danger alert if no-parking / loading / street-cleaning risk is visible)
- "confidence": "high" | "medium" | "low"
- "notes": string (short note if blurry, glare, or multiple signs conflict)
"""


def parse_parking_sign(
    images: list[dict[str, str]],
    gemini_api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: int = 25,
) -> dict[str, Any]:
    """Read 1 photo or 1-4 video frames with Gemini Vision to extract ANY parking operator & zone."""
    if not gemini_api_key:
        raise CurbPayError("Add your Gemini API key in Settings to read parking signs and videos.", 401)
    if not images:
        raise ValueError("Provide at least one photo or video frame.")

    parts: list[dict[str, Any]] = [{"text": SIGN_PROMPT}]
    for img in images[:4]:
        raw_b64 = str(img.get("data") or "").strip()
        mime = str(img.get("mime_type") or "image/jpeg").strip()
        if mime not in ("image/jpeg", "image/png", "image/webp"):
            raise ValueError("Images must be JPEG, PNG, or WebP.")
        if not raw_b64 or len(raw_b64) > 2_800_000:
            raise ValueError("Image frame is empty or too large.")
        # Validate base64 cleanly without saving to disk.
        try:
            base64.b64decode(raw_b64[:64], validate=False)
        except ValueError as exc:
            raise ValueError("Invalid image encoding.") from exc
        parts.append({"inline_data": {"mime_type": mime, "data": raw_b64}})

    url = f"{GEMINI_API_BASE}/{urllib.parse.quote(model)}:generateContent"
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": gemini_api_key},
        method="POST",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403):
            raise CurbPayError("Gemini rejected the API key or request.", exc.code) from exc
        if exc.code == 429:
            raise CurbPayError("Gemini rate limit reached. Try again shortly.", 429) from exc
        raise CurbPayError(f"Gemini returned HTTP {exc.code}.", exc.code) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CurbPayError(f"Couldn't reach Gemini: {exc}") from exc

    text = ""
    try:
        text = body["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise CurbPayError("Gemini returned no readable result for that sign.") from exc

    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise CurbPayError("Couldn't parse the sign reading response.") from exc

    provider_url = sanitize_https_url(parsed.get("provider_url"))
    raw_zone = str(parsed.get("zone_id") or "").strip()[:24]
    if raw_zone.lower() == "null":
        raw_zone = ""
    rules = [str(r).strip()[:120] for r in (parsed.get("rules") or []) if str(r).strip()][:6]
    conf = str(parsed.get("confidence") or "low").lower()
    if conf not in ("high", "medium", "low"):
        conf = "low"

    return {
        "provider_name": (str(parsed.get("provider_name")).strip()[:60] if parsed.get("provider_name") else None),
        "provider_url": provider_url,
        "zone_id": raw_zone or None,
        "rate_text": (str(parsed.get("rate_text")).strip()[:40] if parsed.get("rate_text") else None),
        "max_stay_minutes": (
            int(parsed["max_stay_minutes"])
            if isinstance(parsed.get("max_stay_minutes"), (int, float)) and 5 <= parsed["max_stay_minutes"] <= 1440
            else None
        ),
        "rules": rules,
        "zone_color": (str(parsed.get("zone_color")).strip().lower() if parsed.get("zone_color") else None),
        "warning": (str(parsed.get("warning")).strip()[:200] if parsed.get("warning") else None),
        "confidence": conf,
        "notes": str(parsed.get("notes") or "").strip()[:240],
        "frames_used": len(images[:4]),
    }


def cross_check_sf_zone(sign_zone: str | None, sf_meters: list[dict[str, Any]]) -> str | None:
    """Flag when a sign-read zone number disagrees with the nearest GPS curb meter."""
    if not sign_zone or not sf_meters:
        return None
    sign_digits = re.sub(r"\D", "", sign_zone)
    if not sign_digits:
        return None
    for m in sf_meters:
        if sign_digits in (m["zone_digits"], re.sub(r"\D", "", m["pay_station_id"])):
            return None
    nearest = sf_meters[0]
    return (
        f"Sign zone {sign_zone} doesn't match the nearest GPS meter "
        f"({nearest['post_id']} on {nearest['street_address']}). Double-check before paying."
    )


def extract_car_from_emails(messages: list[dict[str, str]]) -> dict[str, Any]:
    """Deterministically pull candidate license plate, state, and vehicle from email text."""
    plate_counts: dict[str, int] = {}
    state_counts: dict[str, int] = {}
    vehicles: list[str] = []

    for msg in messages:
        text = f"{msg.get('subject', '')}\n{msg.get('body', '')}"
        for m in _PLATE_CONTEXT_RE.finditer(text):
            cand = m.group(1).upper()
            # Filter out ordinary words (plates normally contain at least one digit).
            if cand in _PLATE_STOPWORDS or len(cand) < 4 or not any(ch.isdigit() for ch in cand):
                continue
            plate_counts[cand] = plate_counts.get(cand, 0) + 1
            window = text[max(0, m.start() - 25): min(len(text), m.end() + 25)].upper()
            for st in _STATE_RE.findall(window):
                state_counts[st] = state_counts.get(st, 0) + 1
        for vm in _VEHICLE_RE.finditer(text):
            label = f"{vm.group(1)} {vm.group(2)} {vm.group(3)}"
            if label not in vehicles:
                vehicles.append(label)

    ranked_plates = [p for p, _ in sorted(plate_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    best_state = max(state_counts.items(), key=lambda kv: kv[1])[0] if state_counts else ""
    return {
        "plates": ranked_plates[:5],
        "suggested_plate": ranked_plates[0] if ranked_plates else "",
        "suggested_state": best_state,
        "vehicles": vehicles[:5],
        "suggested_vehicle": vehicles[0] if vehicles else "",
    }


def build_actuation_command(url: str, zone_id: str | None, minutes: int = 60) -> str:
    """Copy-paste command to run the local headed Playwright checkout stager."""
    parts = ["python3 -m agent.tools.park_actuate", f'--url "{url}"']
    if zone_id:
        parts.append(f'--zone "{zone_id}"')
    parts.append(f"--minutes {max(15, min(int(minutes), 720))}")
    return " ".join(parts)
