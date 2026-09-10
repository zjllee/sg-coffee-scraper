#!/usr/bin/env python3
"""
Deterministic (zero-LLM) coffee extraction for coffee_agent.py.

Tier ladder — the first tier that yields at least one coffee wins, and the
winning tier's name is recorded as the roaster's "method":

  1. Platform JSON APIs (highest fidelity, all public, no keys):
     shopify_json      {base}/products.json
     woocommerce_api   {base}/wp-json/wc/store/v1/products
     squarespace_json  {collection}?format=json
  2. jsonld        <script type="application/ld+json"> schema.org Products
  3. microdata_og  schema.org microdata scopes / OpenGraph product meta
  4. css_platform  platform-specific CSS selectors (Woo/Squarespace/Wix/generic)
  5. line_scan     crude text line scan (last resort)

Every tier funnels through _make_record() so all records carry the identical
8-key schema the HTML report consumes.
"""

import json
import re

from bs4 import BeautifulSoup

from coffee_parsing import (
    extract_shopify_coffees,
    extract_tasting_notes,
    guess_origin,
    guess_process,
    guess_roast_level,
    is_coffee_product,
    parse_price,
    parse_weight,
    sanitize_price_fields,
    shopify_products_endpoint,
)
from http_cache import HttpCache, cached_get

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
TIMEOUT = 20
MAX_HTML_PAGES = 5

PRICE_RE = re.compile(r'(?:S?\$|SGD\s*)\s*(\d[\d,]*\.?\d*)')


def _get_base_url(url: str) -> str:
    from urllib.parse import urlparse
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _make_record(name: str, price_raw, weight_raw, context_text: str, *,
                 product_type=None, tags="", strict_beans: bool = True
                 ) -> dict | None:
    """Normalize one product into the 8-key report schema.

    This is the single coffee gate for every non-Shopify tier: a product that
    is not roasted coffee (per is_coffee_product) is dropped here, so tiers
    just build a record and discard None.
    """
    name = (name or "").strip()
    if not name:
        return None
    if not is_coffee_product(name, context_text, product_type=product_type,
                             tags=tags, strict_beans=strict_beans):
        return None
    price = parse_price(str(price_raw)) if price_raw not in (None, "") else None
    weight = parse_weight(str(weight_raw)) if weight_raw else None
    if not weight:
        weight = parse_weight(name) or parse_weight(context_text)
    price, per100 = sanitize_price_fields(price, weight)
    search_text = f"{name} {context_text}"
    return {
        "name": name[:150],
        "origin": guess_origin(search_text),
        "process": guess_process(search_text),
        "tasting_notes": extract_tasting_notes(search_text),
        "roast_level": guess_roast_level(search_text),
        "price": price,
        "weight": weight,
        "price_per_100g": per100,
    }


def build_summary(coffees: list[dict]) -> str | None:
    """Deterministic one-line summary replacing the LLM's per-roaster sentence."""
    from collections import Counter
    if not coffees:
        return None
    parts = [f"{len(coffees)} coffee{'s' if len(coffees) != 1 else ''}"]

    per100 = []
    for c in coffees:
        m = re.search(r'([\d.]+)', c.get("price_per_100g") or "")
        if m:
            per100.append(float(m.group(1)))
    if per100:
        lo, hi = min(per100), max(per100)
        parts.append(f"S${lo:.2f}–S${hi:.2f} per 100g" if lo != hi else f"S${lo:.2f} per 100g")

    origins = Counter(c["origin"] for c in coffees if c.get("origin"))
    if origins:
        parts.append("origins: " + ", ".join(o for o, _ in origins.most_common(3)))

    processes = Counter(c["process"] for c in coffees if c.get("process"))
    if processes:
        top, n = processes.most_common(1)[0]
        if n >= max(2, len(coffees) // 2):
            parts.append(f"mostly {top}")

    roasts = Counter(c["roast_level"] for c in coffees if c.get("roast_level"))
    if roasts:
        parts.append("roasts: " + ", ".join(r for r, _ in roasts.most_common(3)))

    return " · ".join(parts)


# ---------- Tier 1a: Shopify ----------

def fetch_shopify_products(shop_url: str, session, cache=None) -> list[dict]:
    """Fetch Shopify products, preserving a collection URL's scope."""
    products = []
    endpoint = shopify_products_endpoint(shop_url)
    for page in range(1, 11):
        url = f"{endpoint}?limit=250&page={page}"
        body = cached_get(session, url, cache, HEADERS, TIMEOUT)
        if body is None:
            break
        try:
            batch = json.loads(body).get("products", [])
        except (json.JSONDecodeError, AttributeError):
            break
        if not batch:
            break
        products.extend(batch)
    return products


def _tier_shopify(name, url, session, cache, strict_beans=True) -> list[dict]:
    products = fetch_shopify_products(url, session, cache)
    if not products:
        return []
    return extract_shopify_coffees(products, per_variant=True,
                                   strict_beans=strict_beans)


# ---------- Tier 1b: WooCommerce Store API ----------

def _tier_woocommerce(name, url, session, cache, strict_beans=True) -> list[dict]:
    base = _get_base_url(url)
    for endpoint in ("/wp-json/wc/store/v1/products", "/wp-json/wc/store/products"):
        body = cached_get(session, f"{base}{endpoint}?per_page=100", cache, HEADERS, TIMEOUT)
        if body is None:
            continue
        try:
            items = json.loads(body)
        except json.JSONDecodeError:
            continue
        if not isinstance(items, list):
            continue

        # Resolve child variation records in bulk. Parent product responses
        # contain IDs/attributes only; child records contain the real price,
        # stock and purchasability fields. WooCommerce excludes variations
        # from collection responses unless type=variation is requested.
        variation_ids = [
            variation.get("id")
            for item in items
            for variation in (item.get("variations") or [])
            if variation.get("id")
        ]
        variation_details = {}
        for start in range(0, len(variation_ids), 100):
            ids = ",".join(str(value) for value in variation_ids[start:start + 100])
            details_body = cached_get(
                session,
                f"{base}{endpoint}?include={ids}&type=variation&per_page=100",
                cache,
                HEADERS,
                TIMEOUT,
            )
            if not details_body:
                continue
            try:
                details = json.loads(details_body)
                if isinstance(details, list):
                    variation_details.update(
                        (detail["id"], detail) for detail in details
                        if isinstance(detail, dict) and detail.get("id")
                    )
            except json.JSONDecodeError:
                continue

        coffees = []
        for item in items:
            try:
                title = item.get("name", "")
                desc_html = f"{item.get('short_description', '')} {item.get('description', '')}"
                desc = BeautifulSoup(desc_html, "lxml").get_text(" ", strip=True)
                cats = " ".join(c.get("name", "") for c in (item.get("categories") or [])
                                if isinstance(c, dict))
                # Variable WooCommerce products expose the selectable sizes
                # as variations. The parent `prices.price` is only one/default
                # price (or a range), so use every variation when available.
                variations = item.get("variations") or []
                if not variations:
                    variations = [item]

                for variation_stub in variations:
                    variation_id = variation_stub.get("id")
                    variation = variation_details.get(variation_id, variation_stub)

                    if (variation.get("is_in_stock") is False
                            or variation.get("is_purchasable") is False):
                        continue

                    prices = variation.get("prices") or {}
                    minor_unit = int(prices.get("currency_minor_unit", 2))
                    raw = prices.get("price")
                    price = None
                    if raw not in (None, ""):
                        price = f"${int(raw) / (10 ** minor_unit):.2f}"

                    attrs = (variation.get("attributes")
                             or variation_stub.get("attributes") or [])
                    attr_text = " ".join(
                        str(a.get("value", a.get("name", "")))
                        if isinstance(a, dict) else str(a)
                        for a in attrs
                    )
                    variation_label = (variation.get("variation")
                                       or variation.get("name", ""))
                    weight_hint = f"{attr_text} {variation_label}"
                    rec = _make_record(title, price, weight_hint, desc,
                                       tags=cats, strict_beans=strict_beans)
                    if rec:
                        roast_match = re.search(
                            r"(?:^|[,|])\s*Roast\s*:\s*([^,|]+)",
                            variation_label,
                            re.I,
                        )
                        if not roast_match:
                            for attr in attrs:
                                if (isinstance(attr, dict)
                                        and str(attr.get("name", "")).lower() == "roast"):
                                    roast_match = re.match(r"(.+)", str(attr.get("value", "")))
                                    break
                        if roast_match:
                            rec["roast_level"] = roast_match.group(1).strip().title()

                        duplicate = any(
                            existing["name"] == rec["name"]
                            and existing["price"] == rec["price"]
                            and existing["weight"] == rec["weight"]
                            and existing["roast_level"] == rec["roast_level"]
                            for existing in coffees
                        )
                        if not duplicate:
                            coffees.append(rec)
            except Exception:
                continue
        if coffees:
            return coffees
    return []


# ---------- Tier 1c: Squarespace collection JSON ----------

def _squarespace_variant_price(variant: dict) -> str | None:
    for key in ("priceMoney", "salePriceMoney"):
        money = variant.get(key)
        if isinstance(money, dict) and money.get("value") not in (None, ""):
            return f"${float(money['value']):.2f}"
    # Legacy integer cents fields
    for key in ("price", "salePrice"):
        val = variant.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return f"${val / 100:.2f}"
    return None


def _tier_squarespace(name, url, session, cache, strict_beans=True) -> list[dict]:
    sep = "&" if "?" in url else "?"
    body = cached_get(session, f"{url}{sep}format=json", cache, HEADERS, TIMEOUT)
    if body is None:
        return []
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return []
    items = data.get("items") or []
    coffees = []
    for item in items:
        try:
            title = item.get("title", "")
            excerpt = BeautifulSoup(item.get("excerpt", "") or "", "lxml").get_text(" ", strip=True)
            body_text = BeautifulSoup(item.get("body", "") or "", "lxml").get_text(" ", strip=True)
            context = f"{excerpt} {body_text}"[:2000]
            cats = " ".join((item.get("categories") or []) + (item.get("tags") or []))
            variants = (item.get("structuredContent") or {}).get("variants") or []
            emitted = False
            seen = set()
            for v in variants:
                price = _squarespace_variant_price(v)
                attrs = v.get("attributes") or {}
                weight_hint = " ".join(str(x) for x in attrs.values())
                rec = _make_record(title, price, weight_hint, context,
                                   tags=cats, strict_beans=strict_beans)
                if rec and (rec["price"], rec["weight"]) not in seen:
                    seen.add((rec["price"], rec["weight"]))
                    coffees.append(rec)
                    emitted = True
            if not emitted:
                rec = _make_record(title, None, None, context,
                                   tags=cats, strict_beans=strict_beans)
                if rec:
                    coffees.append(rec)
        except Exception:
            continue
    return coffees


# ---------- Raw HTML fetching (Tiers 2-5) ----------

def fetch_raw_pages(url: str, session, cache=None, max_pages: int = MAX_HTML_PAGES) -> list[str]:
    """Fetch collection page(s) keeping RAW html (scripts intact for JSON-LD)."""
    pages = []
    prev = None
    for page_num in range(1, max_pages + 1):
        if page_num == 1:
            page_url = url
        else:
            sep = "&" if "?" in url else "?"
            page_url = f"{url}{sep}page={page_num}"
        body = cached_get(session, page_url, cache, HEADERS, TIMEOUT)
        if body is None or len(body.strip()) < 100:
            break
        if prev is not None and body == prev:
            break
        pages.append(body)
        prev = body
    return pages


# ---------- Tier 2: JSON-LD ----------

def _iter_jsonld_products(data):
    """Yield every schema.org Product dict inside a parsed JSON-LD blob."""
    if isinstance(data, list):
        for entry in data:
            yield from _iter_jsonld_products(entry)
        return
    if not isinstance(data, dict):
        return
    types = data.get("@type", "")
    if isinstance(types, str):
        types = [types]
    if "Product" in types:
        yield data
    for key in ("@graph", "itemListElement", "hasVariant"):
        if key in data:
            yield from _iter_jsonld_products(data[key])
    if "item" in data and isinstance(data["item"], dict):
        yield from _iter_jsonld_products(data["item"])


def _jsonld_offer_price(product: dict) -> str | None:
    offers = product.get("offers")
    if isinstance(offers, list):
        offers = offers[0] if offers else None
    if not isinstance(offers, dict):
        return None
    for key in ("price", "lowPrice", "highPrice"):
        val = offers.get(key)
        if val not in (None, ""):
            try:
                return f"${float(str(val).replace(',', '')):.2f}"
            except ValueError:
                continue
    return None


def _tier_jsonld(pages: list[str], strict_beans=True) -> list[dict]:
    coffees = []
    seen = set()
    for html in pages:
        soup = BeautifulSoup(html, "lxml")
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except (json.JSONDecodeError, TypeError):
                continue
            for prod in _iter_jsonld_products(data):
                title = prod.get("name", "")
                desc = prod.get("description", "") or ""
                weight = prod.get("weight")
                if isinstance(weight, dict):
                    weight = f"{weight.get('value', '')}{weight.get('unitText', weight.get('unitCode', ''))}"
                rec = _make_record(title, _jsonld_offer_price(prod), weight,
                                   str(desc)[:2000], strict_beans=strict_beans)
                if rec:
                    key = (rec["name"], rec["price"], rec["weight"])
                    if key not in seen:
                        seen.add(key)
                        coffees.append(rec)
    return coffees


# ---------- Tier 3: microdata / OpenGraph ----------

def _tier_microdata_og(pages: list[str], strict_beans=True) -> list[dict]:
    coffees = []
    seen = set()
    for html in pages:
        soup = BeautifulSoup(html, "lxml")
        # Microdata Product scopes
        for scope in soup.find_all(itemtype=re.compile(r"schema\.org/Product", re.I)):
            name_el = scope.find(itemprop="name")
            title = name_el.get_text(" ", strip=True) if name_el else ""
            price_el = scope.find(itemprop="price")
            price = None
            if price_el is not None:
                price = price_el.get("content") or price_el.get_text(" ", strip=True)
            context = scope.get_text(" ", strip=True)[:1000]
            rec = _make_record(title, price, None, context, strict_beans=strict_beans)
            if rec:
                key = (rec["name"], rec["price"])
                if key not in seen:
                    seen.add(key)
                    coffees.append(rec)
        # OpenGraph (single-product pages)
        og_type = soup.find("meta", property="og:type")
        if og_type is not None and "product" in (og_type.get("content") or "").lower():
            title_el = soup.find("meta", property="og:title")
            price_el = soup.find("meta", property="product:price:amount")
            desc_el = soup.find("meta", property="og:description")
            title = title_el.get("content", "") if title_el else ""
            context = desc_el.get("content", "") if desc_el else ""
            rec = _make_record(title, price_el.get("content") if price_el else None,
                               None, context, strict_beans=strict_beans)
            if rec and (rec["name"], rec["price"]) not in seen:
                seen.add((rec["name"], rec["price"]))
                coffees.append(rec)
    return coffees


# ---------- Tier 4: platform CSS selectors ----------

def _extract_wix_warmup(html: str) -> list[dict]:
    """Pull product name/price pairs out of Wix's embedded warmup-data JSON."""
    soup = BeautifulSoup(html, "lxml")
    script = soup.find("script", id="wix-warmup-data")
    if script is None or not script.string:
        return []
    try:
        data = json.loads(script.string)
    except json.JSONDecodeError:
        return []
    found = []

    def walk(node):
        if isinstance(node, dict):
            name = node.get("name")
            price = node.get("formattedPrice") or node.get("price")
            if isinstance(name, str) and name and price not in (None, "", 0):
                found.append((name, str(price), json.dumps(node)[:1500]))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return found


_CSS_PACKS = [
    # (platform marker in html, container selector, title selector, price selector)
    ("wp-content", "ul.products li.product", ".woocommerce-loop-product__title", ".price"),
    ("static1.squarespace.com", ".ProductList-item", ".ProductList-title", ".product-price"),
    ("squarespace", ".grid-item", ".grid-title", ".product-price"),
]


def _tier_css_platform(pages: list[str], strict_beans=True) -> list[dict]:
    coffees = []
    seen = set()
    for html in pages:
        # Wix: embedded warmup-data JSON beats CSS guessing
        if "parastorage.com" in html or "wix.com" in html:
            for title, price, context in _extract_wix_warmup(html):
                rec = _make_record(title, price, None, context, strict_beans=strict_beans)
                if rec and (rec["name"], rec["price"]) not in seen:
                    seen.add((rec["name"], rec["price"]))
                    coffees.append(rec)
            if coffees:
                continue

        soup = BeautifulSoup(html, "lxml")
        for marker, container_sel, title_sel, price_sel in _CSS_PACKS:
            if marker not in html:
                continue
            for container in soup.select(container_sel):
                title_el = container.select_one(title_sel) or container.find(["h2", "h3", "a"])
                if title_el is None:
                    continue
                title = title_el.get_text(" ", strip=True)
                price_el = container.select_one(price_sel)
                price_text = price_el.get_text(" ", strip=True) if price_el else ""
                m = PRICE_RE.search(price_text) or PRICE_RE.search(container.get_text(" ", strip=True))
                context = container.get_text(" ", strip=True)[:800]
                rec = _make_record(title, m.group(1) if m else None, None, context,
                                   strict_beans=strict_beans)
                if rec and (rec["name"], rec["price"]) not in seen:
                    seen.add((rec["name"], rec["price"]))
                    coffees.append(rec)
            if coffees:
                break
    return coffees


# ---------- Tier 5: line scan (last resort) ----------

def _tier_line_scan(pages: list[str], strict_beans=True) -> list[dict]:
    coffees = []
    seen = set()
    for html in pages:
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
            tag.decompose()
        text = soup.get_text("\n", strip=True)
        for line in text.split("\n"):
            prices = re.findall(r'\$\s*\d+\.?\d*', line)
            if not prices or len(line) >= 500:
                continue
            rec = _make_record(line[:100], prices[0], None, line,
                               strict_beans=strict_beans)
            if rec and (rec["name"], rec["price"]) not in seen:
                seen.add((rec["name"], rec["price"]))
                coffees.append(rec)
    return coffees


# ---------- Entry point ----------

def extract_roaster_local(name: str, url: str, session,
                          cache: HttpCache | None = None, *,
                          strict_beans: bool = True
                          ) -> tuple[list[dict], str | None, str | None, str]:
    """
    Deterministic replacement for the fetch + LLM-extract pair in
    coffee_agent.py. Returns (coffees, summary, error, method).

    strict_beans=True (default) keeps only whole-bean/ground roasted coffee;
    pass False to also admit drip bags, capsules and instant coffee.
    """
    # Tier 1: platform JSON APIs (each does its own fetching)
    for method, tier in (("shopify_json", _tier_shopify),
                         ("woocommerce_api", _tier_woocommerce),
                         ("squarespace_json", _tier_squarespace)):
        try:
            coffees = tier(name, url, session, cache, strict_beans)
        except Exception:
            coffees = []
        if coffees:
            return coffees, build_summary(coffees), None, method

    # Tiers 2-5 share the same raw HTML pages
    pages = fetch_raw_pages(url, session, cache)
    if not pages:
        return [], None, "No content could be fetched from the site.", "none"

    for method, tier in (("jsonld", _tier_jsonld),
                         ("microdata_og", _tier_microdata_og),
                         ("css_platform", _tier_css_platform),
                         ("line_scan", _tier_line_scan)):
        try:
            coffees = tier(pages, strict_beans)
        except Exception:
            coffees = []
        if coffees:
            return coffees, build_summary(coffees), None, method

    return [], None, None, "none"
