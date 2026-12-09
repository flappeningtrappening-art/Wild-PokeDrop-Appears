"""Walmart's Affiliate Marketing API: real-time price and availability for an item id, with no browser and no bot wall.

A Walmart I/O application (walmart.io) gives you three things once you upload a public key: `WM_CONSUMER.ID`, a key version, and the private
key that matches the public one. Every request signs the three values, each on its own line, in this order:

    consumerId \n timestamp in milliseconds \n keyVersion \n

with RSA-SHA256, and sends the four `WM_*` headers. A signature lives 180 seconds, so one is made per request and never reused. The
optional `WALMART_PUBLISHER_ID` (your Impact Radius id) only tags the links the API returns with your affiliate id.

The API is used only when WALMART_CONSUMER_ID and WALMART_PRIVATE_KEY are set (GitHub secrets); without them the watcher keeps reading
Walmart pages. The private key and the signature are never printed and never put in a URL: an error prints an HTTP status or an exception
type only, because a log line would hand the key to anyone who can read the run.

Strictness is the same rule Best Buy's API gets: IN STOCK only when the API says the item can be bought online AND its stock is exactly
"Available". "Not available", a marketplace rival's offer, a missing field, an unreadable answer or an error is out of stock or UNKNOWN, and
UNKNOWN never alerts.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
from urllib.parse import urlparse

ENDPOINT = "https://developer.api.walmart.com/api-proxy/service/affil/product/v2/items"
BATCH = 20  # the documented maximum number of ids in one call
ITEM_ID = re.compile(r"\d{6,}")
OUT_OF_STOCK = {"not available", "not_available", "notavailable", "out of stock", "outofstock", "sold out", "soldout", "unavailable"}


def item_id(url):
    """The item id at the end of a Walmart product URL (/ip/<id> or /ip/<slug>/<id>), or None."""
    tail = urlparse(str(url or "")).path.rstrip("/").rsplit("/", 1)[-1]
    return tail if ITEM_ID.fullmatch(tail) else None


def credentials():
    """(consumer id, private key, key version) from the environment, or None when the API is not set up.

    A PEM pasted with literal \\n (as some secret stores keep it) is repaired: the key itself has real newlines once loaded.
    """
    consumer = (os.environ.get("WALMART_CONSUMER_ID") or "").strip()
    private = (os.environ.get("WALMART_PRIVATE_KEY") or "").strip()
    if not consumer or not private:
        return None
    version = (os.environ.get("WALMART_KEY_VERSION") or "1").strip() or "1"
    return consumer, private.replace("\\n", "\n"), version


def signature_headers(consumer_id, private_key, key_version="1", now_ms=None):
    """The four WM_* headers, or None when the key cannot be used (cryptography missing, a damaged key)."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        stamp = str(int(time.time() * 1000) if now_ms is None else int(now_ms))
        message = f"{consumer_id}\n{stamp}\n{key_version}\n".encode()
        signature = serialization.load_pem_private_key(private_key.encode(), password=None).sign(message, padding.PKCS1v15(), hashes.SHA256())
    except Exception as exc:  # noqa: BLE001 - a key that cannot be read must not stop the watcher
        print(f"  Walmart API: cannot sign a request ({type(exc).__name__}); falling back to the pages")
        return None
    return {"WM_SEC.KEY_VERSION": key_version, "WM_CONSUMER.ID": consumer_id, "WM_CONSUMER.INTIMESTAMP": stamp,
            "WM_SEC.AUTH_SIGNATURE": base64.b64encode(signature).decode()}


def reading(item):
    """One API item -> the same shape the page readers return."""
    online = item.get("availableOnline")
    status = str(item.get("stock") or "").strip().lower()
    if online is True and status == "available":
        stock, reason, signal = True, "ok", "api"
    elif online is False or status in OUT_OF_STOCK:
        stock, reason, signal = False, "ok", None
    else:
        stock, reason, signal = None, "no_signal", None
    price = item.get("salePrice")
    real_price = isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0   # a 0 is a placeholder, never a price
    return {"stock": stock, "title": item.get("name") or "", "posted_at": None, "http_status": 200, "reason": reason, "signal": signal,
            "price": float(price) if real_price else None, "sku": None,
            "seller": item.get("sellerInfo") if item.get("marketplace") else None,
            "add_url": item.get("addToCartUrl") or item.get("productUrl"), "item_id": str(item.get("itemId") or "") or None}


def fetch(ids, http, timeout=8, auth=None, statuses=None):
    """{item id: reading} for the given ids (20 per request), or {} when the API cannot be used (no key, bad status, bad JSON).

    `statuses` is an optional list that each HTTP status is appended to, so the API-check tool can print what Walmart answered.
    """
    auth = auth if auth is not None else credentials()
    wanted = sorted({str(i) for i in ids if ITEM_ID.fullmatch(str(i))})
    if not auth or not wanted:
        return {}
    consumer, private, version = auth
    publisher = (os.environ.get("WALMART_PUBLISHER_ID") or "").strip()
    found = {}
    for start in range(0, len(wanted), BATCH):
        headers = signature_headers(consumer, private, version)
        if headers is None:
            return found
        url = f"{ENDPOINT}?ids={','.join(wanted[start:start + BATCH])}" + (f"&publisherId={publisher}" if publisher else "")
        try:
            response = http.get(url, headers=headers, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - requests puts the URL in its message; only the type is ever printed
            print(f"  Walmart API unavailable ({type(exc).__name__}); falling back to the pages")
            return found
        if statuses is not None:
            statuses.append(response.status_code)
        if response.status_code != 200:
            print(f"  Walmart API answered HTTP {response.status_code}; falling back to the pages")
            return found
        try:
            items = response.json().get("items", [])
        except (ValueError, AttributeError):
            print("  Walmart API answered something that is not JSON; falling back to the pages")
            return found
        for item in items:
            r = reading(item)
            if r["item_id"]:
                found[r["item_id"]] = r
    return found
