"""Evals for Park Ahead (window math, ParkWhiz/SpotHero links, garage filtering, API halt).

No API keys, no network.
"""

from datetime import datetime, timezone
from typing import Any
import io
import json
import unittest
import urllib.error
import urllib.parse

from agent.tools.park_ahead import (
    MapsApiError,
    ParkAheadMapsClient,
    build_drive_url,
    build_parkwhiz_url,
    build_spothero_url,
    compute_booking_window,
    filter_car_parking,
    plan_parking,
)


class _Resp(io.BytesIO):
    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _http_error(url: str, code: int, message: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url, code, "err", {}, io.BytesIO(json.dumps({"error": {"message": message}}).encode())
    )


def _lot(pid: str, name: str, lat: float, lng: float, rating: float | None = 4.2, open_now: bool | None = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": pid,
        "displayName": {"text": name},
        "formattedAddress": f"{name}, San Francisco, CA 94108, USA",
        "location": {"latitude": lat, "longitude": lng},
        "googleMapsUri": f"https://maps.google.com/?cid={pid}",
    }
    if rating is not None:
        out["rating"] = rating
        out["userRatingCount"] = 120
    if open_now is not None:
        out["currentOpeningHours"] = {"openNow": open_now}
    return out


class FakeParkingMaps:
    def __init__(self, fail: dict[str, int] | None = None) -> None:
        self.fail = fail or {}
        self.count: dict[str, int] = {}

    def __call__(self, req: Any, timeout: int = 0) -> _Resp:
        url = req.full_url
        if "searchText" in url:
            kind = "dest"
        elif "computeRoutes" in url:
            kind = "drive"
        elif "searchNearby" in url:
            kind = "nearby"
        else:
            kind = "matrix"
        self.count[kind] = self.count.get(kind, 0) + 1
        if kind in self.fail:
            raise _http_error(url, self.fail[kind], f"{kind} failed")

        if kind == "dest":
            data: Any = {
                "places": [
                    {
                        "id": "dest1",
                        "displayName": {"text": "Chase Center"},
                        "formattedAddress": "1 Warriors Wy, San Francisco, CA 94158, USA",
                        "location": {"latitude": 37.7680, "longitude": -122.3879},
                        "googleMapsUri": "https://maps.google.com/?cid=dest1",
                    }
                ]
            }
        elif kind == "drive":
            data = {"routes": [{"duration": "1800s", "distanceMeters": 16093}]}  # 30 min, 10 mi
        elif kind == "nearby":
            data = {
                "places": [
                    _lot("m1", "Motorcycle Parking Metered Spots 12", 37.7681, -122.3878),
                    _lot("b1", "BikeLink: Garage Lockers", 37.7682, -122.3877),
                    _lot("g1", "Warriors Way Garage", 37.7690, -122.3880, rating=4.7),
                    _lot("g2", "MBG Garage", 37.7685, -122.3875, rating=3.8),
                    _lot("g3", "Third Street Garage", 37.7660, -122.3895, rating=4.1, open_now=False),
                ]
            }
        else:
            data = [
                {"originIndex": 0, "destinationIndex": 0, "duration": "300s", "distanceMeters": 400, "condition": "ROUTE_EXISTS"},
                {"originIndex": 1, "destinationIndex": 0, "duration": "120s", "distanceMeters": 150, "condition": "ROUTE_EXISTS"},
                {"originIndex": 2, "destinationIndex": 0, "duration": "480s", "distanceMeters": 650, "condition": "ROUTE_EXISTS"},
            ]
        return _Resp(json.dumps(data).encode())


class ParkAheadEvals(unittest.TestCase):
    NOW = datetime(2026, 12, 24, 23, 20, tzinfo=timezone.utc)  # 3:20 PM PST (-08:00)

    def test_pa1_booking_window_leave_now(self) -> None:
        w = compute_booking_window(
            now_utc=self.NOW,
            mode="leave_now",
            duration_minutes=180,
            tz_offset_minutes=-480,
            drive_seconds=25 * 60,  # ETA 3:45 PM PST
        )
        self.assertEqual(w["eta_display"], "3:45 PM")
        self.assertEqual(w["start_local"], "2026-12-24T15:45")
        self.assertEqual(w["end_local"], "2026-12-24T18:45")
        self.assertTrue(w["start_iso"].endswith("-08:00"))

    def test_pa2_booking_window_arrive_by_with_buffer_and_leave_by(self) -> None:
        w = compute_booking_window(
            now_utc=self.NOW,
            mode="arrive_by",
            duration_minutes=180,
            tz_offset_minutes=-480,
            drive_seconds=30 * 60,
            target_arrival_local="2026-12-24T19:00",
            buffer_minutes=15,
        )
        self.assertEqual(w["start_local"], "2026-12-24T18:45")
        self.assertEqual(w["end_local"], "2026-12-24T22:00")
        self.assertEqual(w["leave_by_time"], "6:15 PM")
        self.assertFalse(w["leave_by_past"])

    def test_pa3_parkwhiz_slug_is_capitalized_and_spothero_has_coords(self) -> None:
        pw = build_parkwhiz_url(
            "sfmta union square garage", 37.7879, -122.4075,
            "2026-12-24T18:45:00-08:00", "2026-12-24T21:45:00-08:00",
        )
        parsed = urllib.parse.urlparse(pw)
        self.assertEqual(parsed.path, "/destination/Sfmta-Union-Square-Garage/")
        q = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(q["start"], ["2026-12-24T18:45:00-08:00"])
        self.assertEqual(q["lat"], ["37.787900"])

        sh = build_spothero_url(
            "333 Post St, San Francisco, CA", 37.7879, -122.4075,
            "2026-12-24T18:45", "2026-12-24T21:45",
        )
        sq = urllib.parse.parse_qs(urllib.parse.urlparse(sh).query)
        self.assertEqual(sq["kind"], ["address"])
        self.assertEqual(sq["starts"], ["2026-12-24T18:45"])

        du = build_drive_url("Home", "MBG Garage", "99 Warriors Wy", "g2")
        dq = urllib.parse.parse_qs(urllib.parse.urlparse(du).query)
        self.assertEqual(dq["destination_place_id"], ["g2"])

    def test_pa4_filters_out_motorcycles_and_bike_lockers(self) -> None:
        filtered = filter_car_parking([
            _lot("m", "Motorcycle Parking 1", 0, 0),
            _lot("b", "BikeLink: Lockers", 0, 0),
            _lot("p", "Parking", 0, 0),
            _lot("g1", "Alpha Garage", 0, 0),
            _lot("g2", "Beta Garage", 0, 0),
            _lot("g3", "Gamma Garage", 0, 0),
        ])
        names = [p["displayName"]["text"] for p in filtered]
        self.assertEqual(names, ["Alpha Garage", "Beta Garage", "Gamma Garage"])

    def test_pa5_plan_parking_end_to_end_and_walk_ranking(self) -> None:
        fake = FakeParkingMaps()
        res = plan_parking(
            destination="Chase Center",
            origin="Home",
            maps=ParkAheadMapsClient("k", opener=fake),
            mode="arrive_by",
            duration_minutes=180,
            tz_offset_minutes=-480,
            target_arrival_local="2026-12-24T19:00",
            now_utc=self.NOW,
        )
        self.assertEqual(fake.count, {"dest": 1, "drive": 1, "nearby": 1, "matrix": 1})
        self.assertEqual(res["drive"]["minutes"], 30)
        self.assertEqual(res["drive"]["leave_by_time"], "6:15 PM")
        # Ranked by real walk duration from Route Matrix (MBG 2 min < Warriors 5 min < Third 8 min)
        self.assertEqual([g["name"] for g in res["garages"]], ["MBG Garage", "Warriors Way Garage", "Third Street Garage"])
        self.assertEqual(res["garages"][0]["walk_minutes"], 2)
        self.assertFalse(res["garages"][0]["walk_estimated"])
        self.assertIn("parkwhiz.com/destination/", res["links"]["parkwhiz"])
        self.assertIn("spothero.com/search?", res["links"]["spothero"])
        self.assertEqual(res["warnings"], [])

    def test_pa6_walk_matrix_failure_falls_back_gracefully_and_403_latches(self) -> None:
        fake = FakeParkingMaps(fail={"matrix": 500})
        res = plan_parking("Chase Center", "Home", ParkAheadMapsClient("k", opener=fake), now_utc=self.NOW)
        self.assertTrue(all(g["walk_estimated"] for g in res["garages"]))
        self.assertEqual(len(res["warnings"]), 1)

        fake403 = FakeParkingMaps(fail={"nearby": 403})
        client = ParkAheadMapsClient("k", opener=fake403)
        with self.assertRaises(MapsApiError):
            plan_parking("Chase Center", "Home", client, now_utc=self.NOW)
        with self.assertRaises(MapsApiError):
            client.resolve_destination("Union Square")
        self.assertEqual(fake403.count, {"dest": 1, "drive": 1, "nearby": 1})
