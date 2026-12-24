"""Errand Run: plan errands along a drive using live Google Maps Platform data.

Flow (every number comes from a live API call; nothing is estimated by hand):
1. Routes API: base route from origin to destination (polyline, traffic and no-traffic times).
2. Places API Text Search along that route, open now, with routingSummaries, so each
   candidate has a real "origin -> store -> destination" time. Detour = that minus the
   no-traffic base time (routing summaries don't include live traffic).
3. Optional Best Buy check: only stores Best Buy reports in stock count as "verified".
4. Place Details parkingOptions for the chosen stops only (the most expensive field tier).
5. Routes API: final multi-stop route with optimized stop order and live traffic.
"""

from typing import Any, Callable
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from agent.tools.bestbuy import BestBuyClient, BestBuyError, match_store, postal_code_from_address

ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACE_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"
SOLUTION_ID = "gmp_git_agentskills_v1"

MAX_ERRANDS = 5
CANDIDATES_PER_ERRAND = 5
# A verified-in-stock store wins over an unverified one, but never by sending you more
# than this many extra minutes out of your way.
MAX_DETOUR_MINUTES = 25
_PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

PARKING_LABELS = {
    "freeParkingLot": "Free lot",
    "paidParkingLot": "Paid lot",
    "freeStreetParking": "Free street",
    "paidStreetParking": "Paid street",
    "freeGarageParking": "Free garage",
    "paidGarageParking": "Paid garage",
    "valetParking": "Valet",
}


class MapsApiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _seconds(duration: str | None) -> int:
    """Parse Google's "1234s" duration strings."""
    try:
        return int(float(str(duration or "0s").rstrip("s")))
    except ValueError:
        return 0


def to_waypoint(value: Any) -> dict[str, Any] | None:
    """Accept {"lat","lng"} (phone GPS), {"placeId"}, or an address string."""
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
    return str(value)


class MapsClient:
    """Minimal Places + Routes REST client. Stops calling after a 400/403/429 (no retries)."""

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

    def _request(
        self, url: str, field_mask: str, body: dict[str, Any] | None = None, halt: bool = True
    ) -> Any:
        if self._halted:
            raise self._halted
        headers = {
            "X-Goog-Api-Key": self.api_key,
            "X-Goog-FieldMask": field_mask,
            "X-Goog-Maps-Solution-ID": SOLUTION_ID,
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if body else "GET")
        self.calls.append(url.split("?")[0])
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

    def compute_route(
        self,
        origin: dict[str, Any],
        destination: dict[str, Any],
        intermediates: list[dict[str, Any]] | None = None,
        optimize: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "origin": origin,
            "destination": destination,
            "travelMode": "DRIVE",
            "routingPreference": "TRAFFIC_AWARE",
        }
        if intermediates:
            body["intermediates"] = intermediates
            body["optimizeWaypointOrder"] = optimize
        mask = "routes.duration,routes.staticDuration,routes.distanceMeters,routes.polyline.encodedPolyline"
        if optimize:
            mask += ",routes.optimizedIntermediateWaypointIndex"
        data = self._request(ROUTES_URL, mask, body)
        routes = data.get("routes") or []
        if not routes:
            raise MapsApiError("Google Maps found no driving route between those places.")
        r = routes[0]
        return {
            "seconds": _seconds(r.get("duration")),
            "static_seconds": _seconds(r.get("staticDuration") or r.get("duration")),
            "meters": int(r.get("distanceMeters", 0)),
            "polyline": (r.get("polyline") or {}).get("encodedPolyline", ""),
            "order": r.get("optimizedIntermediateWaypointIndex")
            or list(range(len(intermediates or []))),
        }

    def search_along_route(self, query: str, polyline: str, max_results: int) -> list[dict[str, Any]]:
        body = {
            "textQuery": query,
            "openNow": True,
            "pageSize": max_results,
            "searchAlongRouteParameters": {"polyline": {"encodedPolyline": polyline}},
            "routingParameters": {"travelMode": "DRIVE"},
        }
        mask = (
            "places.id,places.displayName,places.formattedAddress,places.googleMapsUri,"
            "routingSummaries"
        )
        data = self._request(PLACES_SEARCH_URL, mask, body)
        places = data.get("places") or []
        summaries = data.get("routingSummaries") or []
        results = []
        for i, p in enumerate(places):
            legs = (summaries[i] if i < len(summaries) else {}).get("legs") or []
            if len(legs) < 2:
                continue  # No routing summary means no honest detour number: skip it.
            results.append(
                {
                    "place_id": p.get("id", ""),
                    "name": (p.get("displayName") or {}).get("text", "Unnamed place"),
                    "address": p.get("formattedAddress", ""),
                    "maps_uri": p.get("googleMapsUri", ""),
                    "via_seconds": _seconds(legs[0].get("duration")) + _seconds(legs[1].get("duration")),
                }
            )
        return results

    def parking(self, place_id: str) -> dict[str, Any]:
        if not _PLACE_ID_RE.match(place_id or ""):
            return {}
        url = PLACE_DETAILS_URL.format(place_id=urllib.parse.quote(place_id))
        # Parking is optional extra detail: a failure here must not block the route itself.
        return self._request(url, "parkingOptions", halt=False).get("parkingOptions") or {}


def summarize_parking(options: dict[str, Any]) -> dict[str, Any]:
    labels = [label for key, label in PARKING_LABELS.items() if options.get(key)]
    return {"labels": labels, "known": bool(options)}


def rank_candidates(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Prefer verified stock; then fewest detour minutes. Skip anything too far out of the way."""
    usable = [c for c in candidates if c["detour_minutes"] <= MAX_DETOUR_MINUTES]
    if not usable:
        return None
    verified = [c for c in usable if c["stock"]["status"] == "in_stock"]
    pool = verified or [c for c in usable if c["stock"]["status"] != "out_of_stock"]
    if not pool:
        return None
    return min(pool, key=lambda c: (c["detour_minutes"], c["name"]))


def build_maps_url(origin: Any, destination: Any, stops: list[dict[str, Any]]) -> str:
    """One link that opens the whole trip, stops in order, in the Google Maps app."""
    params = {
        "api": "1",
        "origin": _waypoint_text(origin),
        "destination": _waypoint_text(destination),
        "travelmode": "driving",
    }
    if stops:
        params["waypoints"] = "|".join(s["name"] + ", " + s["address"] for s in stops)
        params["waypoint_place_ids"] = "|".join(s["place_id"] for s in stops)
    return "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(params)


def _minutes(seconds: int) -> int:
    return max(0, round(seconds / 60))


def plan_errands(
    origin: Any,
    destination: Any,
    errands: list[dict[str, Any]],
    maps: MapsClient,
    bestbuy: BestBuyClient | None = None,
    trace: Callable[[str, dict[str, Any]], None] = lambda event, data: None,
) -> dict[str, Any]:
    o_wp, d_wp = to_waypoint(origin), to_waypoint(destination)
    if not o_wp or not d_wp:
        raise ValueError("A valid starting point and destination are required.")
    clean = []
    for e in errands[:MAX_ERRANDS]:
        query = str(e.get("query", "")).strip()[:80]
        if query:
            clean.append({"query": query, "bestbuy": bool(e.get("bestbuy"))})
    if not clean:
        raise ValueError("Add at least one errand.")

    warnings: list[str] = []
    base = maps.compute_route(o_wp, d_wp)
    trace("base_route", {"minutes": _minutes(base["seconds"]), "meters": base["meters"]})

    chosen: list[dict[str, Any]] = []
    unresolved: list[dict[str, str]] = []
    for errand in clean:
        wants_bestbuy = errand["bestbuy"]
        if wants_bestbuy and bestbuy is None:
            warnings.append(
                f"\u201c{errand['query']}\u201d: add your Best Buy API key in Settings to verify stock."
            )
            wants_bestbuy = False
        search_query = "Best Buy" if wants_bestbuy else errand["query"]
        candidates = maps.search_along_route(search_query, base["polyline"], CANDIDATES_PER_ERRAND)
        for c in candidates:
            c["detour_minutes"] = _minutes(max(0, c["via_seconds"] - base["static_seconds"]))
            c["stock"] = {"status": "not_verified", "label": "Stock not verified"}

        product = None
        if wants_bestbuy and candidates:
            try:
                product = bestbuy.find_product(errand["query"])
                if product is None:
                    unresolved.append({"errand": errand["query"], "reason": "Best Buy doesn't list a matching product sold in stores."})
                    continue
                zip_code = next((postal_code_from_address(c["address"]) for c in candidates if postal_code_from_address(c["address"])), "")
                stores = bestbuy.stores_with_stock(product["sku"], zip_code)
                for c in candidates:
                    store = match_store(c["address"], stores)
                    if store:
                        low = " (low stock)" if store["low_stock"] else ""
                        c["stock"] = {"status": "in_stock", "label": f"In stock at Best Buy{low}"}
                    else:
                        c["stock"] = {"status": "out_of_stock", "label": "Not in stock here"}
            except BestBuyError as exc:
                warnings.append(f"\u201c{errand['query']}\u201d: {exc} Showing stores without a stock check.")
                for c in candidates:
                    c["stock"] = {"status": "not_verified", "label": "Stock not verified"}

        trace("candidates", {"errand": errand["query"], "count": len(candidates)})
        pick = rank_candidates(candidates)
        if pick is None:
            reason = (
                "No Best Buy along your route has it in stock right now."
                if wants_bestbuy and candidates
                else f"Nothing open along your route within {MAX_DETOUR_MINUTES} extra minutes."
            )
            unresolved.append({"errand": errand["query"], "reason": reason})
            continue
        if product:
            pick["product"] = product
        pick["errand"] = errand["query"]
        if any(s["place_id"] == pick["place_id"] for s in chosen):
            existing = next(s for s in chosen if s["place_id"] == pick["place_id"])
            existing["errand"] += f" + {errand['query']}"
            continue
        chosen.append(pick)

    for stop in chosen:
        try:
            stop["parking"] = summarize_parking(maps.parking(stop["place_id"]))
        except MapsApiError as exc:
            stop["parking"] = {"labels": [], "known": False}
            warnings.append(f"Parking info unavailable: {exc}")
            break

    final = base
    ordered = chosen
    if chosen:
        final = maps.compute_route(
            o_wp, d_wp, [{"placeId": s["place_id"]} for s in chosen], optimize=len(chosen) > 1
        )
        ordered = [chosen[i] for i in final["order"]] if len(final["order"]) == len(chosen) else chosen
    trace("final_route", {"stops": len(ordered), "minutes": _minutes(final["seconds"])})

    return {
        "base": {"minutes": _minutes(base["seconds"]), "miles": round(base["meters"] / 1609.344, 1)},
        "total": {
            "minutes": _minutes(final["seconds"]),
            "added_minutes": _minutes(max(0, final["seconds"] - base["seconds"])),
            "miles": round(final["meters"] / 1609.344, 1),
        },
        "stops": [
            {
                "errand": s["errand"],
                "name": s["name"],
                "address": s["address"],
                "place_id": s["place_id"],
                "maps_uri": s["maps_uri"],
                "detour_minutes": s["detour_minutes"],
                "stock": s["stock"],
                "product": s.get("product"),
                "parking": s.get("parking", {"labels": [], "known": False}),
            }
            for s in ordered
        ],
        "unresolved": unresolved,
        "warnings": warnings,
        "maps_url": build_maps_url(origin, destination, ordered),
    }
