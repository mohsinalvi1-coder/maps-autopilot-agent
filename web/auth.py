"""Verify Firebase Auth ID tokens with only the Python standard library.

Checks, per https://firebase.google.com/docs/auth/admin/verify-id-tokens:
- RS256 signature against Google's published securetoken keys (PKCS#1 v1.5 + SHA-256),
- `aud` is the Firebase project ID and `iss` is https://securetoken.google.com/<project>,
- `exp` is in the future, `iat`/`auth_time` are not in the future, `sub` is set,
- the email is verified and on the allowlist.
"""

from typing import Any, Callable
import base64
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.request

JWKS_URL = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
# ASN.1 DigestInfo prefix for SHA-256 (RFC 8017 section 9.2).
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
CLOCK_SKEW_SECONDS = 60


class AuthError(Exception):
    """The request isn't signed in, or the token isn't valid for this app."""


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _b64url_int(segment: str) -> int:
    return int.from_bytes(_b64url_decode(segment), "big")


def rsa_sha256_verify(message: bytes, signature: bytes, n: int, e: int) -> bool:
    """RSASSA-PKCS1-v1_5 verification with SHA-256."""
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _SHA256_PREFIX + hashlib.sha256(message).digest()
    if k < len(t) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


class GoogleKeyCache:
    """Caches Google's token-signing public keys for as long as Google says to."""

    def __init__(self, fetch: Callable[[], tuple[dict[str, Any], int]] | None = None) -> None:
        self._fetch = fetch or self._fetch_from_google
        self._keys: dict[str, tuple[int, int]] = {}
        self._expires = 0.0
        self._lock = threading.Lock()

    @staticmethod
    def _fetch_from_google() -> tuple[dict[str, Any], int]:
        with urllib.request.urlopen(JWKS_URL, timeout=10) as resp:
            cache_control = resp.headers.get("Cache-Control", "")
            m = re.search(r"max-age=(\d+)", cache_control)
            return json.loads(resp.read().decode("utf-8")), int(m.group(1)) if m else 3600

    def get(self, kid: str) -> tuple[int, int] | None:
        with self._lock:
            if time.time() >= self._expires or kid not in self._keys:
                jwks, max_age = self._fetch()
                self._keys = {
                    k["kid"]: (_b64url_int(k["n"]), _b64url_int(k["e"]))
                    for k in jwks.get("keys", [])
                    if k.get("kty") == "RSA" and k.get("kid")
                }
                self._expires = time.time() + max(60, min(max_age, 24 * 3600))
            return self._keys.get(kid)


def verify_firebase_token(
    token: str,
    project_id: str,
    allowed_emails: set[str],
    keys: GoogleKeyCache,
    now: float | None = None,
) -> dict[str, Any]:
    if not token or token.count(".") != 2:
        raise AuthError("Please sign in.")
    if not project_id:
        raise AuthError("Sign-in isn't configured on this server.")
    head_b64, body_b64, sig_b64 = token.split(".")
    try:
        header = json.loads(_b64url_decode(head_b64))
        claims = json.loads(_b64url_decode(body_b64))
        signature = _b64url_decode(sig_b64)
    except (ValueError, TypeError) as exc:
        raise AuthError("Malformed sign-in token.") from exc

    if header.get("alg") != "RS256" or not header.get("kid"):
        raise AuthError("Unexpected token algorithm.")
    key = keys.get(str(header["kid"]))
    if key is None:
        raise AuthError("Token was signed by an unknown key.")
    if not rsa_sha256_verify(f"{head_b64}.{body_b64}".encode("ascii"), signature, *key):
        raise AuthError("Token signature is invalid.")

    t = time.time() if now is None else now
    if claims.get("aud") != project_id:
        raise AuthError("Token is for a different app.")
    if claims.get("iss") != f"https://securetoken.google.com/{project_id}":
        raise AuthError("Token issuer is wrong.")
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= t - CLOCK_SKEW_SECONDS:
        raise AuthError("Your sign-in expired. Please sign in again.")
    for field in ("iat", "auth_time"):
        if not isinstance(claims.get(field), (int, float)) or claims[field] > t + CLOCK_SKEW_SECONDS:
            raise AuthError("Token time claims are invalid.")
    if not claims.get("sub"):
        raise AuthError("Token has no user.")

    email = str(claims.get("email", "")).lower()
    if not claims.get("email_verified") or not email:
        raise AuthError("Your Google account email isn't verified.")
    if email not in allowed_emails:
        raise AuthError("This account isn't allowed to use this app.")
    return claims
