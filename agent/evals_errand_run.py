"""Evals for Errand Run (planner, Best Buy matching, sign-in checks). No keys, no network.

Every external call goes through a fake opener, so these tests prove the guardrails:
- detours come from API numbers, verified stock outranks unverified, out-of-stock is never picked
- a Maps 400/403/429 stops further Maps calls (no retry storms)
- a parking-detail failure doesn't block the route
- Firebase ID tokens are checked for signature, audience, issuer, expiry, verified email, allowlist
"""

from typing import Any
import base64
import hashlib
import io
import json
import random
import unittest
import urllib.error
import urllib.parse

from agent.tools.bestbuy import BestBuyClient, match_store, postal_code_from_address
from agent.tools.errand_run import (
    MAX_DETOUR_MINUTES,
    MapsApiError,
    MapsClient,
    build_maps_url,
    plan_errands,
    rank_candidates,
)
from web.auth import _SHA256_PREFIX, AuthError, GoogleKeyCache, rsa_sha256_verify, verify_firebase_token
from web.server import DailyLimiter


# ---------------------------------------------------------------- fakes
class _Resp(io.BytesIO):
    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _http_error(url: str, code: int, message: str) -> urllib.error.HTTPError:
    body = json.dumps({"error": {"message": message}}).encode()
    return urllib.error.HTTPError(url, code, "error", {}, io.BytesIO(body))


def _place(pid: str, name: str, address: str) -> dict[str, Any]:
    return {
        "id": pid,
        "displayName": {"text": name},
        "formattedAddress": address,
        "googleMapsUri": f"https://maps.google.com/?cid={pid}",
    }


def _summary(to_store: int, to_dest: int) -> dict[str, Any]:
    return {"legs": [{"duration": f"{to_store}s"}, {"duration": f"{to_dest}s"}]}


BASE_STATIC = 3000  # 50 min with no traffic
PLACES = {
    "pharmacy": (
        [_place("pharmA", "Corner Pharmacy", "1 Main St, Townville, CA 94000, USA"),
         _place("pharmB", "Far Pharmacy", "9 Edge Rd, Townville, CA 94000, USA")],
        [_summary(600, 2520), _summary(1500, 3300)],  # +2 min, +30 min (too far)
    ),
    "Best Buy": (
        [_place("bbNear", "Best Buy", "100 Near Blvd, Townville, CA 94001, USA"),
         _place("bbStock", "Best Buy", "200 Stock Ave, Townville, CA 94002, USA")],
        [_summary(700, 2420), _summary(1200, 2400)],  # +2 min (no stock), +10 min (in stock)
    ),
}


class FakeMaps:
    """Routes + Places responses keyed by request; optional forced failures."""

    def __init__(self, fail: dict[str, int] | None = None) -> None:
        self.fail = fail or {}
        self.count: dict[str, int] = {}

    def __call__(self, req: Any, timeout: int = 0) -> _Resp:
        url = req.full_url
        kind = "routes" if "routes.googleapis" in url else "details" if "/places/" in url else "search"
        self.count[kind] = self.count.get(kind, 0) + 1
        if kind in self.fail:
            raise _http_error(url, self.fail[kind], f"{kind} failed")
        body = json.loads(req.data or b"{}")
        if kind == "routes":
            n = len(body.get("intermediates", []))
            route = {"duration": f"{3300 + 300 * n}s", "staticDuration": f"{BASE_STATIC}s",
                     "distanceMeters": 50000 + 1000 * n, "polyline": {"encodedPolyline": "abc"}}
            if body.get("optimizeWaypointOrder"):
                route["optimizedIntermediateWaypointIndex"] = list(reversed(range(n)))
            data: dict[str, Any] = {"routes": [route]}
        elif kind == "search":
            places, summaries = PLACES.get(body["textQuery"], ([], []))
            data = {"places": places, "routingSummaries": summaries}
        else:
            data = {"parkingOptions": {"freeParkingLot": True}}
        return _Resp(json.dumps(data).encode())


class FakeBestBuy:
    def __init__(self, in_stock_addresses: list[tuple[str, str]], status: int | None = None) -> None:
        self.stores = in_stock_addresses
        self.status = status
        self.urls: list[str] = []

    def __call__(self, req: Any, timeout: int = 0) -> _Resp:
        self.urls.append(req.full_url)
        if self.status:
            raise _http_error(req.full_url, self.status, "nope")
        if "/stores.json" in req.full_url:
            stores = [{"storeID": str(i), "name": "Store", "address": a, "postalCode": z, "lowStock": i == 0}
                      for i, (a, z) in enumerate(self.stores)]
            return _Resp(json.dumps({"ispuEligible": True, "stores": stores}).encode())
        product = {"sku": 6501234, "name": "4ft HDMI Cable", "salePrice": 19.99, "url": "https://www.bestbuy.com/x"}
        return _Resp(json.dumps({"products": [product]}).encode())


# ---------------------------------------------------------------- tiny RSA for token tests
def _is_probable_prime(n: int, rng: random.Random) -> bool:
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(16):
        x = pow(rng.randrange(2, n - 1), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int, rng: random.Random) -> int:
    while True:
        c = rng.getrandbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(c, rng):
            return c


def _test_keypair() -> tuple[int, int, int]:
    rng = random.Random(20261223)  # deterministic test key; never used outside tests
    e = 65537
    while True:
        p, q = _prime(512, rng), _prime(512, rng)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            return p * q, e, pow(e, -1, phi)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _sign(claims: dict[str, Any], n: int, d: int, kid: str = "k1") -> str:
    head = _b64(json.dumps({"alg": "RS256", "kid": kid}).encode())
    body = _b64(json.dumps(claims).encode())
    k = (n.bit_length() + 7) // 8
    t = _SHA256_PREFIX + hashlib.sha256(f"{head}.{body}".encode()).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    return f"{head}.{body}.{_b64(sig)}"


# ---------------------------------------------------------------- tests
class ErrandRunEvals(unittest.TestCase):
    NOW = 1_800_000_000

    @classmethod
    def setUpClass(cls) -> None:
        cls.n, cls.e, cls.d = _test_keypair()
        jwk = {"kty": "RSA", "kid": "k1",
               "n": _b64(cls.n.to_bytes((cls.n.bit_length() + 7) // 8, "big")), "e": _b64(cls.e.to_bytes(3, "big"))}
        cls.keys = GoogleKeyCache(fetch=lambda: ({"keys": [jwk]}, 3600))

    def _claims(self, **over: Any) -> dict[str, Any]:
        c = {"aud": "proj", "iss": "https://securetoken.google.com/proj", "sub": "u1",
             "email": "me@example.com", "email_verified": True,
             "iat": self.NOW - 60, "auth_time": self.NOW - 60, "exp": self.NOW + 3000}
        c.update(over)
        return c

    def _verify(self, token: str) -> dict[str, Any]:
        return verify_firebase_token(token, "proj", {"me@example.com"}, self.keys, now=self.NOW)

    def test_er1_ranking_prefers_verified_stock_and_skips_out_of_stock(self) -> None:
        def c(name: str, mins: int, status: str) -> dict[str, Any]:
            return {"name": name, "detour_minutes": mins, "stock": {"status": status}}

        pick = rank_candidates([c("near", 2, "not_verified"), c("stocked", 9, "in_stock")])
        self.assertEqual(pick["name"], "stocked")
        pick = rank_candidates([c("gone", 1, "out_of_stock"), c("maybe", 6, "not_verified")])
        self.assertEqual(pick["name"], "maybe")
        self.assertIsNone(rank_candidates([c("gone", 1, "out_of_stock")]))
        self.assertIsNone(rank_candidates([c("far", MAX_DETOUR_MINUTES + 1, "in_stock")]))

    def test_er2_best_buy_store_matching(self) -> None:
        self.assertEqual(postal_code_from_address("789 Mission St, San Francisco, CA 94103, USA"), "94103")
        self.assertEqual(postal_code_from_address("No zip here"), "")
        stores = [{"address": "1717 Harrison St", "postal_code": "94103"}]
        self.assertIsNotNone(match_store("1717 Harrison St, San Francisco, CA 94103, USA", stores))
        self.assertIsNone(match_store("1718 Harrison St, San Francisco, CA 94103, USA", stores))
        self.assertIsNone(match_store("1717 Harrison St, Oakland, CA 94612, USA", stores))

    def test_er3_maps_link_keeps_stop_order_and_place_ids(self) -> None:
        url = build_maps_url({"lat": 37.1, "lng": -122.2}, "Work",
                             [{"name": "A", "address": "1 St", "place_id": "p1"},
                              {"name": "B", "address": "2 St", "place_id": "p2"}])
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(q["origin"], ["37.1,-122.2"])
        self.assertEqual(q["waypoint_place_ids"], ["p1|p2"])
        self.assertEqual(q["waypoints"], ["A, 1 St|B, 2 St"])

    def test_er4_plan_with_verified_stock_end_to_end(self) -> None:
        maps_fake = FakeMaps()
        bb_fake = FakeBestBuy([("200 Stock Ave", "94002")])
        result = plan_errands(
            "Home", "Work",
            [{"query": "pharmacy"}, {"query": "HDMI cable", "bestbuy": True}],
            MapsClient("k", opener=maps_fake), BestBuyClient("bbkey123", opener=bb_fake),
        )
        by_errand = {s["errand"]: s for s in result["stops"]}
        self.assertEqual(by_errand["pharmacy"]["place_id"], "pharmA")
        self.assertEqual(by_errand["pharmacy"]["detour_minutes"], 2)
        self.assertEqual(by_errand["pharmacy"]["stock"]["status"], "not_verified")
        # The nearer Best Buy has no stock, so the verified one 10 minutes out wins.
        self.assertEqual(by_errand["HDMI cable"]["place_id"], "bbStock")
        self.assertEqual(by_errand["HDMI cable"]["stock"]["status"], "in_stock")
        self.assertEqual(by_errand["HDMI cable"]["product"]["sku"], "6501234")
        self.assertEqual(by_errand["HDMI cable"]["parking"]["labels"], ["Free lot"])
        # Optimized order from the Routes API is applied (fake reverses it).
        self.assertEqual([s["errand"] for s in result["stops"]], ["HDMI cable", "pharmacy"])
        self.assertEqual(result["total"]["added_minutes"], 10)
        self.assertEqual(maps_fake.count, {"routes": 2, "search": 2, "details": 2})
        self.assertTrue(any("postalCode=94001" in u or "postalCode=94002" in u for u in bb_fake.urls))
        self.assertEqual(result["warnings"], [])

    def test_er5_no_key_or_bad_key_never_claims_stock(self) -> None:
        errands = [{"query": "HDMI cable", "bestbuy": True}]
        result = plan_errands("Home", "Work", errands, MapsClient("k", opener=FakeMaps()))
        self.assertEqual(result["stops"], [])  # searched "HDMI cable" literally: fake has no such places
        self.assertIn("Best Buy API key", result["warnings"][0])

        result = plan_errands("Home", "Work", errands, MapsClient("k", opener=FakeMaps()),
                              BestBuyClient("badkey123", opener=FakeBestBuy([], status=403)))
        self.assertEqual(result["stops"][0]["stock"]["status"], "not_verified")
        self.assertIn("rejected the API key", result["warnings"][0])

    def test_er6_maps_403_halts_and_parking_failure_does_not(self) -> None:
        fake = FakeMaps(fail={"search": 403})
        client = MapsClient("k", opener=fake)
        with self.assertRaises(MapsApiError):
            plan_errands("Home", "Work", [{"query": "pharmacy"}], client)
        with self.assertRaises(MapsApiError):
            client.compute_route({"address": "a"}, {"address": "b"})
        self.assertEqual(fake.count, {"routes": 1, "search": 1})  # latched: no further network calls

        fake = FakeMaps(fail={"details": 403})
        result = plan_errands("Home", "Work", [{"query": "pharmacy"}], MapsClient("k", opener=fake))
        self.assertEqual(len(result["stops"]), 1)
        self.assertFalse(result["stops"][0]["parking"]["known"])
        self.assertEqual(fake.count["routes"], 2)

    def test_er7_plan_rejects_bad_input(self) -> None:
        client = MapsClient("k", opener=FakeMaps())
        with self.assertRaises(ValueError):
            plan_errands("", "Work", [{"query": "x"}], client)
        with self.assertRaises(ValueError):
            plan_errands("Home", "Work", [{"query": "  "}], client)
        with self.assertRaises(ValueError):
            plan_errands({"lat": 200, "lng": 0}, "Work", [{"query": "x"}], client)

    def test_er8_firebase_token_checks(self) -> None:
        self.assertEqual(self._verify(_sign(self._claims(), self.n, self.d))["sub"], "u1")
        bad = {
            "expired": self._claims(exp=self.NOW - 3600),
            "wrong audience": self._claims(aud="other"),
            "wrong issuer": self._claims(iss="https://evil.example/proj"),
            "not allowlisted": self._claims(email="someone@example.com"),
            "unverified email": self._claims(email_verified=False),
            "future iat": self._claims(iat=self.NOW + 3600),
            "no sub": self._claims(sub=""),
        }
        for label, claims in bad.items():
            with self.subTest(label), self.assertRaises(AuthError):
                self._verify(_sign(claims, self.n, self.d))
        good = _sign(self._claims(), self.n, self.d)
        head, body, sig = good.split(".")
        forged_body = _b64(json.dumps(self._claims(email="me@example.com", sub="attacker")).encode())
        for label, token in {
            "tampered body": f"{head}.{forged_body}.{sig}",
            "unknown kid": _sign(self._claims(), self.n, self.d, kid="nope"),
            "empty": "",
            "garbage": "a.b.c",
        }.items():
            with self.subTest(label), self.assertRaises(AuthError):
                self._verify(token)
        self.assertFalse(rsa_sha256_verify(b"x", b"\x00" * 3, self.n, self.e))

    def test_er9_daily_limiter(self) -> None:
        limiter = DailyLimiter(2)
        self.assertTrue(limiter.allow("a"))
        self.assertTrue(limiter.allow("a"))
        self.assertFalse(limiter.allow("a"))
        self.assertTrue(limiter.allow("b"))
