#!/usr/bin/env python3
"""Find Singapore coffee sellers that are not in roasters.json. Run when wanted.

    python discover.py                       search Shopify's public catalogue
    python discover.py --check URL [URL..]   also vet shops found elsewhere

Writes candidates.json for review and never edits roasters.json. No key, no LLM.
"""

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).parent
CATALOG = "https://catalog.shopify.com/api/ucp/mcp"
# Shopify's published example profile; it only declares catalogue read access.
PROFILE = "https://shopify.dev/ucp/agent-profiles/examples/2026-08-25/valid-with-capabilities.json"
QUERIES = [
    "roasted coffee beans", "single origin coffee beans", "filter coffee beans 200g",
    "espresso blend beans 250g", "espresso blend 1kg", "specialty coffee whole beans",
    "ethiopia coffee beans", "colombia coffee beans", "kenya coffee beans", "brazil coffee beans",
    "panama gesha coffee", "decaf coffee beans", "indonesia sumatra coffee beans",
    "local roastery coffee", "omni roast coffee",
]
BUYER = {"address_country": "SG", "currency": "SGD"}
PAUSE = 1.2


def host(url):
    return (urlparse(url if "//" in url else f"https://{url}").hostname or "").removeprefix("www.")


def catalog_call(session, endpoint, catalog):
    """One search_catalog call to Shopify's documented agent endpoint."""
    r = session.post(endpoint, timeout=25, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "search_catalog", "arguments": {
            "meta": {"ucp-agent": {"profile": PROFILE}}, "catalog": catalog}}})
    time.sleep(PAUSE)
    r.raise_for_status()
    result = r.json().get("result") or {}
    if result.get("isError") or "products" not in (result.get("structuredContent") or {}):
        raise RuntimeError(str(result.get("content") or r.text)[:200])
    return result["structuredContent"]


def search(session, query, max_pages=5):
    """Yield catalogue products shipped from Singapore."""
    cursor = None
    for _ in range(max_pages):
        content = catalog_call(session, CATALOG, {
            "query": query, "context": BUYER,
            "filters": {"ships_to": {"country": "SG"}, "ships_from": [{"country": "SG"}]},
            "pagination": {"limit": 50, **({"cursor": cursor} if cursor else {})}})
        yield from content["products"]
        paging = content.get("pagination") or {}
        cursor = paging.get("cursor")
        if not paging.get("has_next_page") or not cursor:
            return


def offer_hosts(product):
    """Shop domains selling this product (a catalogue entry can cover several shops)."""
    urls = [product.get("url")]
    for v in product.get("variants") or []:
        urls += [v.get("url"), v.get("checkout_url"), (v.get("seller") or {}).get("url")]
    return {host(u) for u in urls if isinstance(u, str) and u.startswith("http")} - {"shop.app", ""}


def in_coffee_category(product):
    """Shopify taxonomy: Food & Beverages > Beverages > Coffee."""
    return any(str(c.get("value", "")).endswith("/fb-1-3") or "/fb-1-3-" in str(c.get("value", ""))
               for c in product.get("categories") or [])


def shop_country(session, shop):
    """Where the shop is based. SGD alone proves little: foreign shops convert prices."""
    r = session.get(f"https://{shop}/meta.json", timeout=15)
    time.sleep(PAUSE)
    return r.json().get("country") if r.ok else None


def vet(session, shop):
    """Look at the shop itself: platform, currency, country and how many products are beans."""
    from coffee_parsing import is_coffee_product
    info = {"host": shop, "platform": None, "currency": None, "country": None, "beans": None,
            "examples": [], "problem": None}
    try:
        products = catalog_call(session, f"https://{shop}/api/ucp/mcp",
                                {"query": "", "context": BUYER, "pagination": {"limit": 250}})["products"]
        prices = [v.get("price") or {} for p in products for v in p.get("variants") or []]
        beans = [p["title"] for p in products
                 if is_coffee_product(p.get("title", "")) or in_coffee_category(p)]
        info.update(platform="shopify", beans=len(beans), examples=beans[:5],
                    currency=next((p["currency"] for p in prices if p.get("currency")), None))
        if info["currency"] == "SGD" and beans:
            info["country"] = shop_country(session, shop)
            if not info["country"]:
                info["problem"] = "country unknown; check by hand"
    except requests.HTTPError as e:
        code = e.response.status_code
        info["problem"] = ("throttled; run again later" if code == 429
                           else f"no Shopify catalogue (HTTP {code}); check by hand")
    except (requests.RequestException, RuntimeError, ValueError) as e:
        info["problem"] = f"no Shopify catalogue ({type(e).__name__}); check by hand"
    return info


def verdict(info):
    if info["problem"]:
        return "unverified"
    if info["currency"] != "SGD" or info["country"] != "SG" or not info["beans"]:
        return "reject"
    return "candidate"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", nargs="*", default=[], metavar="URL", help="extra shops to vet")
    ap.add_argument("--no-search", action="store_true", help="only vet the --check shops")
    args = ap.parse_args()

    known = {host(r["url"]) for r in json.loads((ROOT / "roasters.json").read_text(encoding="utf-8"))}
    session = requests.Session()
    session.headers.update({"User-Agent": "sg-coffee-price-list/1.0",
                            "Accept": "application/json, text/event-stream"})
    seen = defaultdict(set)
    failed = 0
    for q in ([] if args.no_search else QUERIES):
        try:
            for product in search(session, q):
                for h in offer_hosts(product):
                    seen[h].add(product.get("title") or "")
        except (requests.RequestException, RuntimeError, ValueError) as e:
            failed += 1
            print(f"search failed: {q}: {e}")
    for url in args.check:
        seen[host(url)].add("(given)")

    results = []
    for shop in sorted(set(seen) - known):
        info = vet(session, shop)
        info["verdict"] = verdict(info)
        results.append(info)
        print(f"{info['verdict']:10} {shop:36} beans={info['beans']} "
              f"{info['currency'] or ''} {info['country'] or ''} {info['problem'] or ''}", flush=True)
    results.sort(key=lambda i: ("candidate", "unverified", "reject").index(i["verdict"]))
    (ROOT / "candidates.json").write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n",
                                          encoding="utf-8")
    print(f"\n{len(seen)} shops seen, {len(set(seen) & known)} already listed, "
          f"{sum(r['verdict'] == 'candidate' for r in results)} candidates in candidates.json")
    return 1 if failed and not results else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
