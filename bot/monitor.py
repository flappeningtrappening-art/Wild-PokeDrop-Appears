"""Pokémon TCG monitor for the four core retailers.

Discord alerts and live-hit pins are limited to Target, Walmart, Best Buy and
GameStop. Niche shops remain map-only.

Alert policy:
  1. IN STOCK — verified availability signal on an already-known listing.
  2. NEW LISTING — handled separately, but only notified when stock is verified.
  3. AVAILABILITY UNKNOWN — tracked internally for accuracy, never sent to Discord.

A 403/429/timeout is UNKNOWN, never IN STOCK. UNKNOWN states are deliberately
separated from the verified-stock cooldown so a blocked check can never suppress
a later real restock alert.
"""
from __future__ import annotations

import html
import time
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus, unquote, urljoin, urlparse, urlsplit, urlunsplit

import requests
import advisor
import bestbuy_api
import walmart_api
import gamestop_discovery
import sellers
from notify import alert, send_card

ROOT = Path(__file__).resolve().parents[1]  # repo root (this file lives in bot/)
STATE_FILE = ROOT / "data" / "state.json"
CONFIG_FILE = ROOT / "config" / "search_config.json"
ALERTS_FILE = ROOT / "docs/alerts.json"
MARKET_FILE = ROOT / "docs/market.json"
PIDS_FILE = ROOT / "data" / "gamestop_pids.json"
BROWSER = None  # a browser_reader.BrowserReader, set by the watcher loop when Playwright is available
BROWSER_BACKOFF_SECONDS = 300  # after repeated failures a browser-read store is left alone this long (hammering it only gets the bot blocked)
_BACKOFF_UNTIL = {}
CONFIRM_DELAY = 2.0  # seconds between the first in-stock reading and the confirming one

SEARCH_URLS = {
    "target": "https://www.target.com/s?searchTerm={q}",
    "walmart": "https://www.walmart.com/search?q={q}",
    "bestbuy": "https://www.bestbuy.com/site/searchpage.jsp?st={q}",
    "gamestop": "https://www.gamestop.com/search/?q={q}&lang=default",
}
BASE_URLS = {
    "target": "https://www.target.com",
    "walmart": "https://www.walmart.com",
    "bestbuy": "https://www.bestbuy.com",
    "gamestop": "https://www.gamestop.com",
}
DOMAINS = {
    "target": "target.com",
    "walmart": "walmart.com",
    "bestbuy": "bestbuy.com",
    "gamestop": "gamestop.com",
}
POKEMON_WORDS = (
    "pokemon", "pokémon", "etb", "elite trainer", "booster", "trading card", "tcg",
    "151", "prismatic evolutions", "destined rivals", "phantasmal flames", "white flare",
    "black bolt", "ascended heroes", "perfect order", "pitch black", "30th celebration",
    "30th anniversary",
)
IN_STOCK_HINTS = (
    "add to cart", "add to bag", "add to basket", "ship it", "shipping available",
    "available for shipping", "pickup today", "pick up today", "available for pickup", "low stock",
)
OUT_OF_STOCK_HINTS = ("out of stock", "sold out", "currently unavailable", "pre-order closed")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/151 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default
    except Exception as exc:
        print(f"JSON load failed {path}: {exc}")
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def is_pokemon(text):
    return any(word in text.lower() for word in POKEMON_WORDS)


def clean_result_url(url):
    url = html.unescape(url)
    if url.startswith("//"):
        url = "https:" + url
    for param in ("uddg", "url"):
        m = re.search(rf"[?&]{param}=([^&]+)", url)
        if m:
            candidate = unquote(m.group(1))
            if candidate.startswith("http"):
                return candidate
    return url


def canonical_url(url):
    """One listing, one URL: drop the fragment and query (#tabbed-customerreviews, ?skuId=, tracking) and a trailing slash.

    Best Buy search results linked the same product with several fragments, which the bot counted as 130 separate listings.
    """
    parts = urlsplit((url or "").strip())
    if not parts.scheme or not parts.netloc:
        return url
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/") or "/", "", ""))


def retailer_url_is_valid(retailer, url):
    p = urlparse(url)
    host = p.netloc.lower().split(":")[0]
    if host != DOMAINS[retailer] and not host.endswith("." + DOMAINS[retailer]):
        return False
    path = p.path.lower()
    if retailer == "target":
        return bool(re.match(r"^/p/-/a-\d+", path))
    if retailer == "walmart":
        return bool(re.match(r"^/ip/\d+", path)) or bool(re.match(r"^/ip/[^/]+/\d+", path))
    if retailer == "bestbuy":
        return path.startswith("/product/") or bool(re.match(r"^/site/.+/.+\.p", path))
    if retailer == "gamestop":
        return path.startswith("/toys-games/trading-cards/products/")
    return False


def extract_retailer_urls(retailer, text, limit=20):
    candidates = re.findall(r'href=[\"\']([^\"\']+)', text, flags=re.I) + re.findall(r'https?://[^\"\'<>\\ ]+', text)
    patterns = {
        "walmart": r"/ip/(?:[^\"\'<>\\ ]+/)?\d+",
        "target": r"/p/-/A-\d+",
        "bestbuy": r"/(?:site|product)/[^\"\'<>\\ ]+",
        "gamestop": r"/toys-games/trading-cards/products/[^\"\'<>\\ ]+",
    }
    candidates += [BASE_URLS[retailer] + x for x in re.findall(patterns[retailer], text, flags=re.I)]
    links, seen = [], set()
    for href in candidates:
        full = canonical_url(clean_result_url(urljoin(BASE_URLS[retailer], href)).split('"')[0].split("'")[0])
        if retailer_url_is_valid(retailer, full) and full not in seen:
            seen.add(full)
            links.append(full)
    return links[:limit]


# A search engine that refuses or fails is left alone for a while. From a GitHub runner DuckDuckGo failed every single time and each failure cost a
# 7 s timeout, so one discovery pass (about 40 searches per store) burned minutes doing nothing while the stock checks waited.
ENGINE_COOLDOWN_SECONDS = 1800
_ENGINE_DOWN_UNTIL = {}


def fallback_search(http, retailer, keyword):
    query = f'site:{DOMAINS[retailer]} "{keyword}"'
    for engine, endpoint in (
        ("DuckDuckGo", f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"),
        ("Bing", f"https://www.bing.com/search?q={quote_plus(query)}&setlang=en-US"),
    ):
        if time.monotonic() < _ENGINE_DOWN_UNTIL.get(engine, 0):
            continue  # failed recently: not asked again until the cool-down ends
        try:
            response = http.get(endpoint, timeout=7)
            print(f"  fallback {engine} -> HTTP {response.status_code} ({len(response.text)} bytes)")
            if response.status_code >= 400:
                _ENGINE_DOWN_UNTIL[engine] = time.monotonic() + ENGINE_COOLDOWN_SECONDS
                continue
            links = extract_retailer_urls(retailer, response.text)
            if links:
                return links[:8]
        except Exception as exc:
            _ENGINE_DOWN_UNTIL[engine] = time.monotonic() + ENGINE_COOLDOWN_SECONDS
            print(f"  fallback {engine} failed: {exc}; not asked again for {ENGINE_COOLDOWN_SECONDS // 60} minutes")
    return []


def discover_products(http, retailer, keyword, timeout):
    try:
        response = http.get(SEARCH_URLS[retailer].format(q=quote_plus(keyword)), timeout=timeout)
        print(f"  search {retailer} '{keyword}' -> HTTP {response.status_code} ({len(response.text)} bytes)")
        if response.status_code < 400:
            links = extract_retailer_urls(retailer, response.text)
            if links:
                return links
    except Exception as exc:
        print(f"  direct search failed {retailer} / {keyword}: {exc}")
    print(f"  no usable direct links from {retailer}; using public-search fallback")
    return fallback_search(http, retailer, keyword)


def parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return None


def extract_posted_time(text):
    patterns = [
        r'"datePublished"\s*:\s*"([^"]+)"',
        r'"publishedAt"\s*:\s*"([^"]+)"',
        r'<meta[^>]+(?:property|name)=[\"\'](?:article:published_time|datePublished|publishdate)[\"\'][^>]+content=[\"\']([^\"\']+)',
        r'<time[^>]+datetime=[\"\']([^\"\']+)',
    ]
    for pattern in patterns:
        m = re.search(pattern, text, flags=re.I)
        if m:
            parsed = parse_iso(html.unescape(m.group(1)))
            if parsed:
                return parsed
    return None


def extract_title(text, retailer):
    for pattern in (
        r'<meta[^>]+property=[\"\']og:title[\"\'][^>]+content=[\"\']([^\"\']+)',
        r'<title[^>]*>(.*?)</title>',
    ):
        m = re.search(pattern, text, flags=re.I | re.S)
        if m:
            title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
            if title:
                return title[:180]
    return f"{retailer.title()} Pokémon product"


def extract_structured_availability(text):
    compact = re.sub(r"\s+", " ", text, flags=re.S)
    values = re.findall(r'"availability"\s*:\s*"(?:https?://schema.org/)?([A-Za-z]+)"', compact, flags=re.I)
    if values:
        vals = [v.lower() for v in values]
        if any(v in ("instock", "limitedavailability") for v in vals):
            return True
        if any(v in ("outofstock", "soldout", "discontinued", "preorder") for v in vals):
            return False
    return None


CART_BUTTON = re.compile(r"<button\b([^>]*)>\s*add to (?:cart|bag|basket)\s*</button>", re.I | re.S)
# GameStop marks the real state on the page ("data-available") while its JSON-LD says InStock even when the item is
# unavailable (captured 2026-10-04: 30th Celebration ETB had data-available="false", no cart button, JSON-LD InStock).
AVAILABILITY_FLAG = re.compile(r'\bdata-available\s*=\s*"(true|false)"', re.I)
PRICE_PATTERN = re.compile(r'"price"\s*:\s*"?([0-9]{1,5}(?:\.[0-9]{1,2})?)"?')
BOT_WALL_MARKERS = ("robot or human", "px-captcha", "captcha.px-cdn", "press & hold", "access denied", "are you a human")


def classify_response(status, final_url, text):
    """Decide what a retailer response can tell us. Pure, so it is testable.

    Returns (stock, reason, signal): stock is True/False/None (None = UNKNOWN),
    reason says why (ok, blocked, http_<code>, no_signal), signal says how strong
    an in-stock reading is ("structured" data, weak "text" wording, or None).
    A bot wall often answers HTTP 200 after a redirect (Walmart sends /blocked), so the
    status code alone is never trusted.
    """
    if status is None:
        return None, "error", None
    path = urlparse(final_url or "").path.lower()
    if status >= 400:
        reason = "blocked" if status in (403, 429, 435) else f"http_{status}"
        return None, reason, None
    low = (text or "").lower()
    if path.startswith("/blocked") or any(marker in low for marker in BOT_WALL_MARKERS):
        return None, "blocked", None
    flags = {v.lower() for v in AVAILABILITY_FLAG.findall(text or "")}
    if len(flags) == 1:  # the page's own flag beats JSON-LD; mixed flags (e.g. related products) are ambiguous, so fall through
        available = flags == {"true"}
        return available, "ok", "page" if available else None
    structured = extract_structured_availability(text or "")
    if structured is not None:
        return structured, "ok", "structured" if structured else None
    if any(h in low for h in OUT_OF_STOCK_HINTS):
        return False, "ok", None
    if any(h in low for h in IN_STOCK_HINTS):
        # Target's server-rendered page ships a *disabled* "Add to cart" placeholder and fills in real stock later from an
        # API behind a captcha. A disabled cart button is a loading state, never evidence of stock.
        carts = CART_BUTTON.findall(text or "")
        if carts and all("disabled" in attrs.lower() for attrs in carts):
            return None, "cart_disabled", None
        return True, "ok", "text"
    return None, "no_signal", None


def extract_price(text):
    """The first listed price on the page (JSON-LD offer) that is a real price, or None.

    Walmart's page carries `"price":0` in its embedded state before the real offer, so the first match is often zero. A page that only says
    zero has told us nothing: a $0.00 price on an alert is always wrong, so a zero is skipped here and dropped again by usable_price().
    """
    for m in PRICE_PATTERN.finditer(text or ""):
        value = float(m.group(1))
        if value > 0:
            return value
    return None


def usable_price(value):
    """A price worth showing on an alert: a positive number, or None. A 0, "0.00" or $0 placeholder from any reader never reaches a card."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def msrp_for(config, url):
    """Retail price for a listing from the config rules (first rule whose text appears in the URL), or None."""
    low = (url or "").lower()
    for rule in config.get("msrp_rules", []):
        if rule["match"].lower() in low:
            return float(rule["msrp"])
    return None


def check_product_page(http, retailer, url, timeout):
    fallback_title = f"{retailer.title()} Pokémon product"
    try:
        response = http.get(url, timeout=timeout, allow_redirects=True)
    except Exception as exc:
        print(f"  product check unavailable: {exc}")
        return {"stock": None, "title": fallback_title, "posted_at": None, "http_status": None, "reason": "error", "signal": None}
    stock, reason, signal = classify_response(response.status_code, response.url, response.text)
    if reason not in ("ok", "no_signal"):
        print(f"  product page {reason} (HTTP {response.status_code}): {url}")
        return {"stock": None, "title": fallback_title, "posted_at": None, "http_status": response.status_code, "reason": reason, "signal": None}
    text = response.text
    named = sellers.json_sellers(text)
    if stock is True and sellers.marketplace_only(response.url, named):
        stock, reason, signal = False, "marketplace_only", None   # in stock only from a third-party seller: the store itself has none
    return {"stock": stock, "title": extract_title(text, retailer), "posted_at": extract_posted_time(text), "http_status": response.status_code, "reason": reason, "signal": signal, "price": extract_price(text), "seller": named[0] if named else None}


HEALTH_FILE = ROOT / "docs/health.json"
BLIND_AFTER_HOURS = 24.0
PRUNE_AFTER_DAYS = 7
BLOCKED_STREAK_LIMIT = 3


def update_health(health, retailer, counts, now):
    """Fold one run's per-retailer counts into the health record; returns notices to send.

    counts = {"checked": n, "readable": n, "blocked": n, "errors": n}. A retailer is *blind*
    when a run checked pages but could read none of them. A blind spot is announced once after
    BLIND_AFTER_HOURS and again when reading recovers, so silence never means "nothing in stock".
    """
    entry = health.setdefault(retailer, {})
    entry.update(counts)
    entry["last_run"] = now.isoformat()
    notices = []
    if counts["checked"] and counts["readable"] == 0:
        entry.setdefault("blind_since", now.isoformat())
        since = datetime.fromisoformat(entry["blind_since"])
        if now - since >= timedelta(hours=BLIND_AFTER_HOURS) and not entry.get("blind_notified"):
            entry["blind_notified"] = True
            hours = int((now - since).total_seconds() // 3600)
            notices.append(("blind", retailer, f"{retailer.title()} has not been readable for {hours} h. Every check was blocked or empty, so this bot cannot see {retailer.title()} stock right now. Check it by hand."))
    elif counts["readable"]:
        entry["last_readable_at"] = now.isoformat()
        if entry.get("blind_notified"):
            notices.append(("recovered", retailer, f"{retailer.title()} is readable again."))
        entry.pop("blind_since", None)
        entry.pop("blind_notified", None)
    return notices


WATCHER_GAP_HOURS = 2.0


def forgive_downtime(health, now):
    """Restart the blind-spot clocks after the watcher itself was down; returns the retailers restarted.

    "Unreadable for N hours" only means something while the watcher was looking. A run follows the last one by seconds (a hand-over by
    minutes); when a record's last_run is older than WATCHER_GAP_HOURS the watcher was stopped, and a blind_since from before the gap would
    announce "unreadable for 14 days" (with an @everyone ping) the moment it restarts. Dropping blind_since starts the clock again at the first
    blind reading. blind_notified is kept, so a store that was already announced is not announced twice. Never raises on a damaged record."""
    restarted = []
    for retailer, entry in list(health.items()):
        try:
            if now - datetime.fromisoformat(entry["last_run"]) >= timedelta(hours=WATCHER_GAP_HOURS) and entry.pop("blind_since", None) is not None:
                restarted.append(retailer)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return restarted


def should_prune(entry, seed, now):
    """Drop discovered listings that have never been readable for PRUNE_AFTER_DAYS (seed URLs stay)."""
    if seed:
        return False
    try:
        last_ok = entry.get("last_ok") or (entry["last_seen"] if entry.get("in_stock") is not None else None)  # legacy entries have no last_ok
        newest = datetime.fromisoformat(last_ok or entry.get("first_seen") or entry["last_seen"])
    except Exception:
        return False
    return now - newest > timedelta(days=PRUNE_AFTER_DAYS)


def clean_state(state):
    """Drop junk entries and merge URL variants of one listing into its canonical key (newest readable reading wins)."""
    cleaned = {"schema_version": 4}
    for key, value in state.items():
        if key == "schema_version" or not isinstance(value, dict) or "::" not in key:
            continue
        source, url = key.split("::", 1)
        url = canonical_url(url)
        if source in SEARCH_URLS and retailer_url_is_valid(source, url) and (value.get("pokemon") is True or is_pokemon(url + " " + value.get("title", ""))):
            canonical_key = f"{source}::{url}"
            existing = cleaned.get(canonical_key)
            if existing is None or (value.get("last_ok") or "") > (existing.get("last_ok") or ""):
                cleaned[canonical_key] = value
    return cleaned


def rearm_state(previous, in_stock, now, rearm_minutes):
    """(armed, out_since) after this reading. Armed = the next move to in stock may alert. Disarmed by an alert (see the caller),
    re-armed only by confirmed out-of-stock readings that have lasted rearm_minutes; unknown readings change nothing."""
    previous = previous or {}
    armed = previous.get("armed", True)
    out_since = previous.get("out_since")
    if in_stock is False:
        out_since = out_since or now.isoformat()
        try:
            if now - datetime.fromisoformat(out_since) >= timedelta(minutes=rearm_minutes):
                armed = True
        except Exception:
            out_since = now.isoformat()
    elif in_stock is True:
        out_since = None   # back in stock: the out-of-stock streak is over
    return armed, out_since


def recently_stock_alerted(entry, now, hours):
    if not entry or not entry.get("last_stock_alert"):
        return False
    try:
        return now - datetime.fromisoformat(entry["last_stock_alert"].replace("Z", "+00:00")) < timedelta(hours=hours)
    except Exception:
        return False


def record_alert(alerts, retailer, kind, title, url, verified, posted_at, detected_at, stock=None):
    now = datetime.now(timezone.utc)
    alerts.insert(0, {
        "ts": detected_at,
        "detected_at": detected_at,
        "posted_at": posted_at,
        "expires_at": (now + timedelta(minutes=15)).isoformat(),
        "kind": kind,
        "retailer": retailer,
        "title": title,
        "url": url,
        "verified": verified,
        "stock": stock,
        "online": True,
        "stores": [],
    })


def known_urls(state, retailer, exclude, now, cap=30):
    """Previously discovered listings worth re-checking every fast cycle: readable recently, newest first."""
    rows = []
    for key, entry in state.items():
        if not isinstance(entry, dict) or not key.startswith(retailer + "::"):
            continue
        url = key.split("::", 1)[1]
        if url in exclude or not entry.get("last_ok"):
            continue
        try:
            if now - datetime.fromisoformat(entry["last_ok"]) <= timedelta(days=PRUNE_AFTER_DAYS):
                rows.append((entry["last_ok"], url))
        except Exception:
            continue
    return [url for _, url in sorted(rows, reverse=True)[:cap]]


def main(discover=True, cycle=0):
    """One monitoring pass. discover=False is the fast pass: only seed + known listings, no searches.

    Hot listings (config hot_matches: the 30th products) are checked every cycle; the rest every slow_every-th cycle.
    Before a listing is reported in stock it is read a second time a moment later, and both readings must agree."""
    config = load_json(CONFIG_FILE, {})
    state = clean_state(load_json(STATE_FILE, {}))
    alerts = load_json(ALERTS_FILE, [])
    keywords = config.get("keywords", [])
    retailers = [r for r in config.get("retailers", []) if r in SEARCH_URLS]
    cooldown = float(config.get("alert_cooldown_hours", 1))
    rearm_minutes = float(config.get("rearm_minutes", 20))
    timeout = int(config.get("search_timeout_seconds", 8))
    browser_retailers = set(config.get("browser_retailers", []))
    hot = [h.lower() for h in config.get("hot_matches", [])]
    slow_every = max(1, int(config.get("slow_every", 3))) if hot else 1  # the slow rhythm only exists when something is hot
    browser_hot_every = max(1, int(config.get("browser_hot_every", 4)))    # a browser read is heavy: hot pages every ~2 minutes,
    browser_slow_every = max(1, int(config.get("browser_slow_every", 20)))  # the rest every ~10 minutes (30 s cycles)
    budget = float(config.get("cycle_budget_seconds", 75))
    discovery_budget = float(config.get("discovery_budget_seconds", 120))   # stock checks come first; keyword discovery gets what is left
    started = time.monotonic()
    is_hot = lambda url: any(h in url.lower() for h in hot)
    def hot_listing(url, previous):
        """Hot = a tracked release, whatever the URL looks like. Target's links carry no product name (…/p/-/A-1010892076), so matching the
        URL alone put the 30th Celebration ETB on the calm 10-minute rhythm while the same product at Best Buy was read every 2 minutes."""
        return is_hot(url) or any(h in (previous.get("title") or "").lower() for h in hot)
    by_hot = lambda urls: sorted(urls, key=lambda u: not is_hot(u))  # hot listings first, so a slow cycle never starves them
    ping = os.environ.get("DISCORD_PING", "").lower() in ("1", "true", "yes")
    map_url = config.get("map_url", "")
    http = requests.Session()
    http.headers.update(HEADERS)
    now = datetime.now(timezone.utc)
    sent = {"stock": 0, "unknown": 0}
    print(f"Retailers this run: {retailers}")
    print("Discord/live hits: BIG 4 ONLY (Target, Walmart, Best Buy, GameStop)")
    print("UNKNOWN Discord alerts: OFF (hard safety rule)")
    print("403/429/timeout: UNKNOWN internally, never IN STOCK")
    print("Niche shops: MAP ONLY — no Discord alerts")

    health = load_json(HEALTH_FILE, {})
    for retailer in forgive_downtime(health, now):
        print(f"  {retailer}: the watcher was stopped for a while, so its blind-spot clock starts again now")
    market_cache = load_json(MARKET_FILE, {})
    pid_cache = load_json(PIDS_FILE, {})
    notices = []

    for retailer in retailers:
        seeds = list(dict.fromkeys(canonical_url(u) for u in config.get("seed_urls", {}).get(retailer, [])))
        counts = {"checked": 0, "readable": 0, "blocked": 0, "errors": 0}
        browser_run = {"failures": 0}
        streak = 0
        # The stores' official APIs, when they are set up: one request answers for every product id we know (no browser, no bot wall). A
        # product an API does not cover, or any failure, falls back to the browser reader below.
        api_readings, api_fetch = {}, None
        if retailer == "bestbuy" and os.environ.get("BESTBUY_API_KEY"):
            wanted = {advisor.sku_for(config, u, state.get(f"bestbuy::{u}", {}).get("sku")) for u in set(seeds) | {k.split("::", 1)[1] for k in state if k.startswith("bestbuy::")}}
            api_fetch = lambda ids: bestbuy_api.fetch(ids, os.environ["BESTBUY_API_KEY"], http, timeout)
        elif retailer == "walmart" and walmart_api.credentials():
            wanted = {walmart_api.item_id(u) for u in set(seeds) | {k.split("::", 1)[1] for k in state if k.startswith("walmart::")}}
            api_fetch = lambda ids: walmart_api.fetch(ids, http, timeout)
        if api_fetch:
            api_readings = api_fetch({w for w in wanted if w})
            print(f"  {retailer.title()} API: {len(api_readings)} product(s) answered")

        def product_id(url, previous):
            """The id the official API knows this listing by (Best Buy SKU, Walmart item id), or None."""
            if retailer == "bestbuy":
                return advisor.sku_for(config, url, previous.get("sku"))
            if retailer == "walmart":
                return walmart_api.item_id(url)
            return None

        def check_url(url):
            nonlocal streak
            key = f"{retailer}::{url}"
            previous = state.get(key, {})
            api_sku = product_id(url, previous)
            via_api = bool(api_sku and api_sku in api_readings)
            via_browser = (BROWSER is not None and retailer in browser_retailers) and not via_api
            # Something in stock is "hot" whatever it is: it must be re-read often so it stays on Live online (hidden after 5 minutes without a
            # check) and so a sell-out shows quickly. Calm out-of-stock pages keep the slow rhythm.
            hot_now = hot_listing(url, previous) or previous.get("in_stock") is True
            period = (browser_hot_every if hot_now else browser_slow_every) if via_browser else (1 if hot_now else slow_every)
            if cycle % period != 0:
                return  # a calmer listing, or a browser-read page: checked on its own rhythm
            if time.monotonic() - started > budget:
                return  # this cycle has used its time; the rest waits for the next one
            if via_browser and time.monotonic() < _BACKOFF_UNTIL.get(retailer, 0):
                return  # the store has been failing: leave it alone for a few minutes
            if via_api:
                fresh = {"first": True}
                def read():   # the first read uses the batch already fetched this cycle; the confirming read asks the API again
                    if fresh.pop("first", False):
                        return dict(api_readings[api_sku])
                    again = api_fetch({api_sku})
                    return dict(again.get(api_sku) or {"stock": None, "title": "", "posted_at": None, "http_status": None, "reason": "error", "signal": None, "price": None, "sku": api_sku, "seller": None})
            else:
                def read():
                    row = BROWSER.check(url) if via_browser else check_product_page(http, retailer, url, timeout)
                    # A browser that cannot read a page is not the end: the plain page sometimes answers where the browser gets an empty stub
                    # or a JavaScript-only skeleton (Target's disabled Add to cart), and the other way round. Walmart is the strong case for
                    # keeping this: its wall is per listing and not just per runner - measured 2026-12-08 the browser got /blocked every time
                    # while a plain request returned the real 1 MB page (an in-stock reading) for the same listing three times running. Only a
                    # definite reading from the second try is used, so a wall on both sides still counts as blocked, never as out of stock.
                    if via_browser and row["stock"] is None:
                        plain = check_product_page(http, retailer, url, timeout)
                        if plain["stock"] is not None:
                            print(f"  {retailer}: the browser could not read it ({row['reason']}); the plain page could")
                            return plain
                    return row
            result = read()
            if via_browser:
                failures = browser_run["failures"] + 1 if result["reason"] in ("error", "blocked") else 0
                browser_run["failures"] = failures
                if failures >= 2:
                    _BACKOFF_UNTIL[retailer] = time.monotonic() + BROWSER_BACKOFF_SECONDS
                    print(f"  {retailer}: {failures} failed reads in a row; backing off {BROWSER_BACKOFF_SECONDS // 60} minutes")
            confirmed = previous.get("confirmed") if previous.get("in_stock") is True else None
            if result["stock"] is True and previous.get("in_stock") is not True:
                # Coming into stock: read it again a moment later. An alert that is out of stock by the time you click is worse than none.
                time.sleep(CONFIRM_DELAY)
                again = read()
                if again["stock"] is True:
                    confirmed = True
                else:
                    print(f"  not confirmed by a second reading ({again['stock']}, {again['reason']}): {url}")
                    result, confirmed = again, None
            in_stock = result["stock"]
            reason = result["reason"]
            counts["checked"] += 1
            if in_stock is not None:
                counts["readable"] += 1
                streak = 0
            else:
                # "Unreadable" is one thing whatever the shape of it: a wall, an HTTP error, Target's JavaScript-only placeholder
                # (the disabled Add to cart) or a page with no buy button yet. Counting the last two as "errors" hid the fact that the
                # store was simply out of sight.
                if reason == "blocked" or reason.startswith("http_") or reason in ("cart_disabled", "no_signal"):
                    counts["blocked"] += 1
                else:
                    counts["errors"] += 1
                streak += 1
            title = result["title"] if is_pokemon(result["title"] + " " + url) else f"{retailer.title()} Pokémon product"
            posted_at = result.get("posted_at")
            kind = None
            price = usable_price(result.get("price"))
            msrp = msrp_for(config, url)
            sku = advisor.sku_for(config, url, result.get("sku") or previous.get("sku"))   # remembered once seen: a half-loaded page must not lose it
            # When this stay in stock began: kept while it stays in stock, cleared when it is not. Older entries without the
            # field fall back to when we first saw them, so a long-standing in-stock item is never mistaken for a fresh hit.
            if in_stock is True:
                in_stock_since = previous.get("in_stock_since") or (previous.get("first_seen") or previous.get("last_seen") if previous.get("in_stock") is True else None) or now.isoformat()
            else:
                in_stock_since = None
            # Listings from before first_seen existed are not "new": never announce them.
            first_seen = previous.get("first_seen") or (previous.get("last_seen") if previous else now.isoformat())
            new_announced = previous.get("new_announced", True) if previous else False

            # ONE alert per stay in stock. After an alert the item is disarmed; it is armed again only by confirmed out-of-stock readings
            # lasting rearm_minutes. An unknown reading (a blocked or half-loaded page) neither arms nor disarms it, so a flickering
            # in stock / unknown / in stock page cannot ping again while the item never actually left.
            armed, out_since = rearm_state(previous, in_stock, now, rearm_minutes)
            if previous and in_stock is True and previous.get("in_stock") is not True and armed and ("armed" in previous or not recently_stock_alerted(previous, now, cooldown)):   # the old cooldown only guards entries from before the arm rule
                kind = "stock"
            elif previous and in_stock is None:
                sent["unknown"] += 1

            if kind == "stock":
                armed, out_since = False, None
                detected_at = now.isoformat()
                record_alert(alerts, retailer, kind, title, url, True, posted_at, detected_at, True)
                market = advisor.market_for(config, market_cache, title, url)
                send_card(advisor.build_card(retailer, kind, title, url, map_url, detected_at, result.get("signal"), price, msrp, market, ping, confirmed=bool(confirmed), sku=sku))
                sent["stock"] += 1
                last_stock_alert = detected_at
            else:
                last_stock_alert = previous.get("last_stock_alert")

            state[key] = {
                "pokemon": True,
                "title": title,
                "in_stock": in_stock,
                "in_stock_since": in_stock_since,
                "confirmed": confirmed,
                "posted_at": posted_at,
                "first_seen": first_seen,
                "new_announced": new_announced,
                "last_seen": now.isoformat(),
                "last_ok": now.isoformat() if in_stock is not None else previous.get("last_ok"),
                "last_stock_alert": last_stock_alert,
                "http_status": result.get("http_status"),
                "reason": reason,
                "signal": result.get("signal"),
                "price": price,
                "msrp": msrp,
                "sku": sku,
                "seller": result.get("seller"),
                "armed": armed,
                "out_since": out_since,
            }

        for url in by_hot(seeds):
            if retailer_url_is_valid(retailer, url):
                check_url(url)
            else:
                print(f"  skipped invalid {retailer} URL: {url}")

        if counts["checked"] and streak >= BLOCKED_STREAK_LIMIT:
            print(f"  {retailer}: {streak} checks in a row unreadable; skipping discovery and extra checks this run")
        else:
            seen = set(seeds)
            extra = known_urls(state, retailer, seen, now)
            seen.update(extra)
            for keyword in (keywords if discover else []):
                if time.monotonic() - started > discovery_budget:
                    print(f"  discovery has used its {discovery_budget:.0f} s this cycle; the remaining keywords wait for the next discovery pass")
                    break
                print(f"Checking {retailer} / {keyword}")
                for url in discover_products(http, retailer, keyword, timeout):
                    if retailer_url_is_valid(retailer, url) and url not in seen:
                        extra.append(url)
                        seen.add(url)
            if retailer == "gamestop" and discover:
                try:
                    found = gamestop_discovery.discover(http, config, pid_cache, canonical_url)
                except Exception as exc:  # discovery is a bonus: never let it stop the checks
                    print(f"  gamestop discovery failed: {exc}")
                    found = []
                for url in found:
                    if retailer_url_is_valid(retailer, url) and url not in seen:
                        extra.append(url)
                        seen.add(url)
            for url in by_hot(extra):
                if streak >= BLOCKED_STREAK_LIMIT:
                    print(f"  {retailer}: {streak} checks in a row unreadable; skipping the rest this run")
                    break
                check_url(url)

        notices += update_health(health, retailer, counts, now)
        print(f"  {retailer} health: {counts}")
        # Save as we go: a slow store later in the run must not keep the earlier stores' fresh readings off the site.
        save_json(STATE_FILE, state)
        save_json(HEALTH_FILE, health)

    for kind, retailer, message in notices:
        alert(f"{'⚠️ BLIND SPOT' if kind == 'blind' else '✅ RECOVERED'} · {retailer.title()}", message, ping=ping if kind == "blind" else False, tone="blind" if kind == "blind" else "ok")
    save_json(HEALTH_FILE, health)
    save_json(MARKET_FILE, market_cache)
    save_json(PIDS_FILE, pid_cache)

    seed_keys = {f"{r}::{u}" for r, urls in config.get("seed_urls", {}).items() for u in urls}
    before = len(state)
    state = {k: v for k, v in state.items() if k == "schema_version" or not should_prune(v, k in seed_keys, now)}
    if len(state) != before:
        print(f"Pruned {before - len(state)} listings never readable for {PRUNE_AFTER_DAYS} days")

    alerts = [a for a in alerts if a.get("retailer", "").lower() in retailers]
    alerts = [a for a in alerts if not a.get("expires_at") or a.get("expires_at") > now.isoformat()]
    save_json(STATE_FILE, state)
    save_json(ALERTS_FILE, alerts[:100])
    print(f"Done. Verified Discord alerts sent this run: {sent['stock']}. UNKNOWN checks tracked silently: {sent['unknown']}. Tracked items: {len(state)-1}")


if __name__ == "__main__":
    main()
