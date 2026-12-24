"""Best Buy stock checks through Best Buy's official developer API.

Only stores that Best Buy's in-store availability endpoint returns are treated as
"in stock". Everything else is reported as unverified; nothing is guessed.
Docs: https://bestbuyapis.github.io/api-documentation/
"""

from typing import Any, Callable
import json
import re
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://api.bestbuy.com/v1"
_WORD_RE = re.compile(r"[A-Za-z0-9]+")


class BestBuyError(Exception):
    """Raised when the Best Buy API can't answer (bad key, quota, network)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _search_terms(query: str) -> list[str]:
    """Best Buy's search syntax only accepts plain words: drop punctuation."""
    return [w for w in _WORD_RE.findall(query)][:6]


def _get_json(url: str, opener: Callable[..., Any], timeout: int) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with opener(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise BestBuyError("Best Buy rejected the API key.", exc.code) from exc
        if exc.code == 429:
            raise BestBuyError("Best Buy rate limit reached. Try again in a minute.", 429) from exc
        raise BestBuyError(f"Best Buy API returned HTTP {exc.code}.", exc.code) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise BestBuyError(f"Couldn't reach Best Buy: {exc}") from exc


class BestBuyClient:
    def __init__(
        self,
        api_key: str,
        opener: Callable[..., Any] = urllib.request.urlopen,
        timeout: int = 10,
    ) -> None:
        self.api_key = api_key
        self._opener = opener
        self._timeout = timeout

    def find_product(self, query: str) -> dict[str, Any] | None:
        """Return the best-selling active product sold in stores that matches `query`."""
        terms = _search_terms(query)
        if not terms:
            return None
        search = "&".join(f"search={t}" for t in terms)
        params = urllib.parse.urlencode(
            {
                "apiKey": self.api_key,
                "format": "json",
                "show": "sku,name,salePrice,url",
                "pageSize": 1,
                "sort": "bestSellingRank.asc",
            }
        )
        url = f"{API_BASE}/products(({search})&active=true&inStoreAvailability=true)?{params}"
        data = _get_json(url, self._opener, self._timeout)
        products = data.get("products") or []
        if not products:
            return None
        p = products[0]
        return {
            "sku": str(p.get("sku", "")),
            "name": p.get("name", ""),
            "price": p.get("salePrice"),
            "url": p.get("url", ""),
        }

    def stores_with_stock(self, sku: str, postal_code: str) -> list[dict[str, Any]]:
        """Stores near `postal_code` where Best Buy reports the SKU available for pickup."""
        if not sku.isdigit() or not re.fullmatch(r"\d{5}", postal_code or ""):
            return []
        params = urllib.parse.urlencode({"apiKey": self.api_key, "postalCode": postal_code})
        url = f"{API_BASE}/products/{sku}/stores.json?{params}"
        data = _get_json(url, self._opener, self._timeout)
        stores = []
        for s in data.get("stores") or []:
            stores.append(
                {
                    "store_id": str(s.get("storeID") or s.get("storeId") or ""),
                    "name": s.get("name", ""),
                    "address": s.get("address", ""),
                    "postal_code": str(s.get("postalCode", ""))[:5],
                    "low_stock": bool(s.get("lowStock", False)),
                }
            )
        return stores


def _street_number(address: str) -> str:
    m = re.match(r"\s*(\d+)", address or "")
    return m.group(1) if m else ""


def postal_code_from_address(address: str) -> str:
    """Pull a US ZIP code out of a Google formatted address ("..., CA 94103, USA")."""
    m = re.search(r"\b[A-Z]{2}\s+(\d{5})(?:-\d{4})?\b", address or "")
    return m.group(1) if m else ""


def match_store(place_address: str, stores: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Match a Google Places Best Buy result to a Best Buy store by ZIP + street number."""
    zip_code = postal_code_from_address(place_address)
    number = _street_number(place_address)
    if not zip_code or not number:
        return None
    for store in stores:
        if store["postal_code"] == zip_code and _street_number(store["address"]) == number:
            return store
    return None
