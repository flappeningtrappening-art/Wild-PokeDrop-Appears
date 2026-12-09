"""Check Walmart's Affiliate Marketing API with the WALMART_* secrets: prints whether the private key signs a request, what HTTP status Walmart
answers, and what the API says about every item id PokePing knows, so the keys can be proved before the watcher relies on them.

Run from the walmart-api-check workflow. The private key and the signature are never printed. Exit code 1 when the API cannot be used (secrets
missing, the key cannot be read, no answer), so a broken setup is loud instead of silent.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bot"))
import walmart_api  # noqa: E402


def known_ids(config, state):
    """Every Walmart item id the bot knows: the seed URLs plus the listings already tracked in the state file."""
    urls = list(config.get("seed_urls", {}).get("walmart", []))
    urls += [key.split("::", 1)[1] for key in state if key.startswith("walmart::")]
    return sorted({i for i in (walmart_api.item_id(u) for u in urls) if i})


def main() -> int:
    auth = walmart_api.credentials()
    if not auth:
        print("WALMART_CONSUMER_ID and WALMART_PRIVATE_KEY are not both set: add them as repository secrets (see the README).")
        return 1
    consumer, private, version = auth
    print(f"consumer id: set ({len(consumer)} characters), key version: {version}, publisher id: "
          f"{'set' if os.environ.get('WALMART_PUBLISHER_ID') else 'not set (optional)'}")
    headers = walmart_api.signature_headers(consumer, private, version)
    if headers is None:
        print("The private key cannot be read. WALMART_PRIVATE_KEY must be the whole private key ('BEGIN PRIVATE KEY' ... 'END PRIVATE KEY'), "
              "not the public key and not a file path.")
        return 1
    print(f"signature: OK ({', '.join(sorted(headers))})")
    config = json.loads((ROOT / "config" / "search_config.json").read_text(encoding="utf-8"))
    state = json.loads((ROOT / "data" / "state.json").read_text(encoding="utf-8")) if (ROOT / "data" / "state.json").exists() else {}
    ids = known_ids(config, state)
    if not ids:
        print("No Walmart item ids are known: config/search_config.json has no walmart seed URLs.")
        return 1
    statuses = []
    found = walmart_api.fetch(ids, requests.Session(), statuses=statuses)
    requests_made = max(1, -(-len(ids) // walmart_api.BATCH))
    print(f"ids asked: {len(ids)} in {requests_made} request(s); HTTP answers: {statuses or 'none'}")
    if not found:
        print("The API gave no answer. HTTP 401/403 means the consumer id, the key version or the uploaded public key is wrong; "
              "a timeout means the network. Nothing was changed.")
        return 1
    print("KNOWN ITEMS")
    for item_id in ids:
        r = found.get(item_id)
        if not r:
            print(f"  {item_id}  no answer from the API")
            continue
        verdict = {True: "IN STOCK", False: "not available", None: "unknown"}[r["stock"]]
        price = f"${r['price']:,.2f}" if r["price"] else "no price"
        print(f"  {item_id}  {verdict:14} {price:10}  {r['title']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
