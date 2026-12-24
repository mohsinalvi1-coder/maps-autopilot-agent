"""Evals for Curb Pay + generic browser actuation guardrails. No keys, no network."""

from typing import Any
import base64
import io
import json
import unittest
import urllib.error

from agent.tools.curb_pay import (
    CurbPayError,
    build_actuation_command,
    cap_color_note,
    cross_check_sf_zone,
    extract_car_from_emails,
    lookup_sf_meters,
    parse_parking_sign,
    resolve_payment_portal,
)
from agent.tools.park_actuate import detect_hard_stop, is_payment_commit_element, validate_action


class _Resp(io.BytesIO):
    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class CurbPayEvals(unittest.TestCase):
    def test_cp1_datasf_lookup_outside_sf_and_cap_warnings(self) -> None:
        out = lookup_sf_meters(37.4419, -122.1711)  # Palo Alto
        self.assertFalse(out["in_sf"])
        self.assertEqual(out["meters"], [])

        def fake_sf(req: Any, timeout: int = 0) -> _Resp:
            rows = [
                {
                    "post_id": "440-01250",
                    "ms_pay_station_id": "-",
                    "street_num": "125",
                    "street_name": "GEARY ST",
                    "cap_color": "Yellow",
                    "latitude": "37.7875",
                    "longitude": "-122.4066",
                },
                {
                    "post_id": "440-01240",
                    "ms_pay_station_id": "440-01001",
                    "street_num": "124",
                    "street_name": "GEARY ST",
                    "cap_color": "Grey",
                    "latitude": "37.7876",
                    "longitude": "-122.4066",
                },
            ]
            return _Resp(json.dumps(rows).encode())

        res = lookup_sf_meters(37.7875, -122.4066, opener=fake_sf)
        self.assertTrue(res["in_sf"])
        self.assertEqual(res["meters"][0]["zone_digits"], "44001250")
        self.assertEqual(res["meters"][0]["cap"]["level"], "warn")
        self.assertIn("commercial", res["meters"][0]["cap"]["warning"].lower())
        self.assertEqual(cap_color_note("Red")["level"], "bad")

    def test_cp2_resolve_portal_supports_any_operator_and_rejects_unsafe_urls(self) -> None:
        direct = resolve_payment_portal("City Lot 9", "https://pay.citylot9.example/zone/42", "42")
        self.assertEqual(direct["primary_url"], "https://pay.citylot9.example/zone/42")

        unsafe = resolve_payment_portal("Custom Lot", "javascript:alert(1)", "99")
        self.assertTrue(unsafe["primary_url"].startswith("https://www.google.com/search?"))
        self.assertIn("Custom", unsafe["primary_url"])

        sf = resolve_payment_portal(None, None, None, in_sf=True)
        urls = [l["url"] for l in sf["links"]]
        self.assertTrue(any("hotspotparking" in u for u in urls))
        self.assertTrue(any("parkmobile" in u for u in urls))

    def test_cp3_parse_parking_sign_multi_frame_and_bad_key(self) -> None:
        b64 = base64.b64encode(b"fake-jpeg").decode()

        def fake_gemini(req: Any, timeout: int = 0) -> _Resp:
            body = json.loads(req.data.decode())
            # 1 text prompt + 3 video frames
            self.assertEqual(len(body["contents"][0]["parts"]), 4)
            out = {
                "provider_name": "Passport Parking",
                "provider_url": "https://ppprk.com/park",
                "zone_id": "88421",
                "rate_text": "$3.00/hr",
                "max_stay_minutes": 120,
                "rules": ["2 hr max", "9 AM-6 PM Mon-Sat"],
                "zone_color": "standard",
                "warning": None,
                "confidence": "high",
                "notes": "",
            }
            return _Resp(json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(out)}]}}]}).encode())

        frames = [{"mime_type": "image/jpeg", "data": b64}] * 3
        parsed = parse_parking_sign(frames, "test-gemini-key-1234567890", opener=fake_gemini)
        self.assertEqual(parsed["provider_name"], "Passport Parking")
        self.assertEqual(parsed["provider_url"], "https://ppprk.com/park")
        self.assertEqual(parsed["zone_id"], "88421")
        self.assertEqual(parsed["frames_used"], 3)

        with self.assertRaises(CurbPayError):
            parse_parking_sign(frames[:1], "")

    def test_cp4_cross_check_sf_zone(self) -> None:
        meters = [{"post_id": "440-01250", "zone_digits": "44001250", "pay_station_id": "", "street_address": "125 Geary St"}]
        self.assertIsNone(cross_check_sf_zone("440-01250", meters))
        self.assertIsNotNone(cross_check_sf_zone("99900011", meters))

    def test_cp5_extract_car_from_emails(self) -> None:
        emails = [
            {"subject": "FastTrak account update", "body": "Your license plate: 8ABC123 CA has been updated for your 2023 Honda Civic."},
            {"subject": "ParkMobile Receipt", "body": "Parking started. Plate #8ABC123. Total paid: $4.35. Plate info attached."},
        ]
        found = extract_car_from_emails(emails)
        self.assertEqual(found["suggested_plate"], "8ABC123")
        self.assertEqual(found["suggested_state"], "CA")
        self.assertIn("2023 Honda Civic", found["vehicles"])

    def test_cp6_actuation_guardrails_block_pay_card_and_bot_gates(self) -> None:
        for text in ("Pay Now", "Submit Payment", "Confirm & Pay $4.35", "Complete Purchase", "Start Parking", "Book Now"):
            self.assertTrue(is_payment_commit_element({"label": text}), f"should block {text}")
        for safe_text in ("Continue as Guest", "Next", "Look up zone"):
            self.assertFalse(is_payment_commit_element({"label": safe_text}), f"should allow {safe_text}")

        snap_pay = {
            "title": "Checkout",
            "text": "Review your total",
            "frames": [],
            "elements": [
                {"id": 0, "tag": "input", "label": "License plate"},
                {"id": 1, "tag": "button", "label": "Pay $4.35"},
                {"id": 2, "tag": "input", "label": "Card number"},
            ],
        }
        self.assertTrue(validate_action({"action": "fill", "element_id": 0, "value": "8ABC123"}, snap_pay)[0])
        self.assertFalse(validate_action({"action": "click", "element_id": 1}, snap_pay)[0])
        self.assertFalse(validate_action({"action": "fill", "element_id": 2, "value": "4242"}, snap_pay)[0])

        self.assertIsNotNone(detect_hard_stop({"frames": ["https://js.stripe.com/v3/"], "title": "", "text": "", "elements": []}))
        self.assertIsNotNone(detect_hard_stop({"frames": [], "title": "Security check", "text": "Verify you are human", "elements": []}))

        cmd = build_actuation_command("https://example.com/park", "12345", 90)
        self.assertIn("agent.tools.park_actuate", cmd)
        self.assertIn("--minutes 90", cmd)
