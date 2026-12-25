#!/usr/bin/env python3
"""Read public shop catalogues and normalise their coffee products."""

from collections import Counter, defaultdict
from decimal import InvalidOperation
from html import unescape
import json
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from coffee_parsing import (
    CURRENCIES,
    TRADE_ONLY_RE,
    confirmed_beans,
    COFFEE_PRODUCT_TYPES, dedupe_variants, extract_shopify_coffees, has_bean_title,
    is_coffee_product, is_green_coffee, make_record, minor_amount, option_text,
    parse_weight, product_variant_label, tidy_size, weight_in_grams,
)
from fetcher import FetchStatus


_CATALOG_PROFILE = "https://shopify.dev/ucp/agent-profiles/examples/2026-08-25/valid-with-capabilities.json"
_WOO_PATH = "/wp-json/wc/store/v1/products"
_VARIANT_CAP = 10  # variants Shopify returns per product
_MAX_PAGES = 100
_HTML_ACCEPT = {"Accept": "text/html,application/xhtml+xml"}
_JSON_ACCEPT = {"Accept": "application/json"}
_PRICE_RE = re.compile(rf"(?:\b(?:{CURRENCIES})\s*\$?|(?:\b(?:S|US|AU?|HK|NZ|CA?))?\$|[€£])\s*\d[\d,]*\.?\d*")


class CatalogueError(Exception):
    pass


def _base(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _query(url, **params):
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key not in params]
    return urlunsplit(parts._replace(query=urlencode(query + list(params.items()))))


def _require(result):
    if result.status is not FetchStatus.OK:
        raise CatalogueError(f"{result.url}: {result.error or result.status.value}")
    return result


def _json(result):
    _require(result)
    try:
        return json.loads(result.body)
    except ValueError as exc:
        raise CatalogueError(f"{result.url}: invalid JSON") from exc


def _items(data, key=None):
    items = data if key is None else data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise CatalogueError(f"Invalid {key or 'product list'} in catalogue response")
    return items


def _text(value):
    if isinstance(value, dict):
        value = value.get("html") or value.get("text")
    return BeautifulSoup(value, "lxml").get_text("\n", strip=True) if value else ""


def _labels(entries):
    return [entry.get("name") or entry.get("title") or entry.get("label") or ""
            if isinstance(entry, dict) else entry for entry in entries or []]


def build_summary(coffees: list[dict]) -> str | None:
    if not coffees:
        return None
    parts = [f"{len(coffees)} coffee{'s' if len(coffees) != 1 else ''}"]
    per100 = [float(c["price_per_100g"].lstrip("$")) for c in coffees
              if c.get("currency") == "SGD" and c.get("price_per_100g")]
    if per100:
        lo, hi = min(per100), max(per100)
        parts.append(f"S${lo:.2f}–S${hi:.2f} per 100g" if lo != hi else f"S${lo:.2f} per 100g")

    origins = Counter(c["origin"] for c in coffees if c.get("origin"))
    if origins:
        parts.append("origins: " + ", ".join(o for o, _ in origins.most_common(3)))
    processes = Counter(c["process"] for c in coffees if c.get("process"))
    if processes:
        top, count = processes.most_common(1)[0]
        if count >= max(2, len(coffees) // 2):
            parts.append(f"mostly {top}")
    roasts = Counter(c["roast_level"] for c in coffees if c.get("roast_level"))
    if roasts:
        parts.append("roasts: " + ", ".join(r for r, _ in roasts.most_common(3)))
    return " · ".join(parts)


_GREEN_COLLECTION_RE = re.compile(
    r"\b(?:green|raw|unroasted)\s+(?:coffee(?: beans?)?|beans?)\b"
    r"|\bunroasted\b", re.I,
)
_BEAN_COLLECTION_RE = re.compile(
    r"^\s*(?:coffee beans|roasted (?:coffee|beans)|roasted coffee beans|single origins?)"
    r"(?:\s*[-–|]|\s*$)", re.I,
)
_GEAR_COLLECTION_RE = re.compile(
    r"^\s*(?:barista tools|brewing gear|brew wares|all equipment brands|"
    r"cups|drinkware|accessories|equipment|upcoming experiences)(?:[,|]|$)"
    r"|\s+-\s+non coffee\s*$", re.I,
)
_DRINK_COLLECTION_RE = re.compile(
    r"^\s*(?:cafe orders|drinks|coffee & beverages|catering|in.store)\s*$", re.I,
)
_SERVING_DESCRIPTION_RE = re.compile(
    r"\b(?:serves\s+\d+|batch brewed|espresso(?: shot)?\s*\+\s*(?:milk|water))\b", re.I,
)
_BAG_OPTION_RE = re.compile(r"\b(?:weight|size|pack(?:age)?)\b", re.I)
_PREP_OPTION_RE = re.compile(
    r"\b(?:heating|voltage|machine|power supply)\b", re.I,
)


def _size_options(options, variant_title):
    size_labels = [label for name, label in options.items()
                   if _BAG_OPTION_RE.search(name) and parse_weight(label)]
    if not size_labels:
        size_labels = [label for label in options.values() if label and has_bean_title(label)
                       and parse_weight(label)]
    if not size_labels:  # a bare "250g" under a generic option name
        size_labels = [label for label in options.values() if label and re.fullmatch(
            r"\s*(?:\d+\s*[x×]\s*)?\d+(?:\.\d+)?\s*(?:g|kg|gm|oz|lb)\s*", label, re.I)]
    if size_labels:
        return option_text(size_labels)
    return variant_title if re.fullmatch(
        r"\s*(?:\d+\s*[x×]\s*)?\d+(?:\.\d+)?\s*(?:g|kg|gm|oz|lb)\s*", variant_title, re.I,
    ) else ""


def _ucp_product_rows(products, base, strict_beans):
    bean_categories = {"fb-1-3", "fb-1-3-1"}
    allowed = bean_categories if strict_beans else bean_categories | {"fb-1-3-2", "fb-1-3-3"}
    for product in products:
        if product.get("gift_card"):
            continue
        taxonomy = {category.get("value", "").rsplit("/", 1)[-1]
                    for category in product.get("categories") or []
                    if category.get("taxonomy") == "shopify"} - {"", "na"}
        if taxonomy and not taxonomy.intersection(allowed | {"fb-1"}):
            continue
        collections = _labels(product.get("collections"))
        description = _text(product.get("description"))
        if (any(_GREEN_COLLECTION_RE.search(entry) for entry in collections)
                or is_green_coffee(description)):
            continue
        title = product.get("title", "")
        if title.strip().lower() == "single dose":
            continue
        product_type = (product.get("product_type") or "").strip()
        bean_collection = any(_BEAN_COLLECTION_RE.search(entry) for entry in collections)
        named_beans = has_bean_title(title)
        classified_coffee = bool(taxonomy & allowed) or product_type.lower() in COFFEE_PRODUCT_TYPES
        drink_menu = any(_DRINK_COLLECTION_RE.search(entry) for entry in collections)
        if not bean_collection and not taxonomy.intersection(bean_categories):
            if any(_GEAR_COLLECTION_RE.search(entry) for entry in collections):
                continue
        if drink_menu and _SERVING_DESCRIPTION_RE.search(description):
            continue

        link = product.get("url")
        if not link and product.get("handle"):
            link = f"/products/{product['handle']}"
        for variant in _items(product, "variants"):
            options = variant.get("options") or []
            option_pairs = {o.get("name") or "": tidy_size(o.get("name"), o.get("label") or o.get("value"))
                            for o in options}
            option_labels = option_text(option_pairs)
            option_names = option_text(list(option_pairs))
            variant_title = variant.get("title") or ""
            if (_PREP_OPTION_RE.search(option_names) or
                    any(re.fullmatch(r"\s*(?:raw|green|unroasted|hot|iced|single dose)\s*", label, re.I)
                        for label in option_pairs.values() if label)):
                continue
            size_options = _size_options(option_pairs, variant_title)
            pack_grams = weight_in_grams(parse_weight(size_options))
            # Small dose figures alone are ambiguous on unclassified listings.
            bag_option = bool(pack_grams and (pack_grams >= 50 or classified_coffee or bean_collection))
            explicit_bag = bag_option or bool(parse_weight(title) and named_beans)
            if drink_menu and not explicit_bag and not (bean_collection and named_beans):
                continue
            if not (classified_coffee or bean_collection or named_beans or bag_option):
                continue
            price = variant.get("price") or {}
            currency = price.get("currency")
            exponent = price.get("currency_minor_unit", {"JPY": 0, "KRW": 0, "VND": 0,
                                                         "BHD": 3, "KWD": 3}.get(currency, 2))
            amount = minor_amount(price.get("amount"), exponent)
            # The broad coffee taxonomy includes cafe servings with no useful
            # description or pack option. Use price only for those ambiguous entries.
            if not (explicit_bag or bean_collection or description) and amount is not None:
                if amount <= 0 or (not named_beans and currency == "SGD" and amount <= 13):
                    continue
            kind = product_type or ("coffee" if classified_coffee or bean_collection or bag_option else None)
            yield make_record(
                title, amount, option_labels or variant_title,
                description or _text(variant.get("description")),
                product_type=kind, tags=product.get("tags") or "",
                strict_beans=strict_beans, base=base, url=link,
                available=(variant.get("availability") or {}).get("available"),
                currency=currency, shipping_grams=variant.get("grams"),
                option_names=option_names, variant_label=product_variant_label(option_pairs),
                size_options=size_options,
            )


def _rpc_response(body):
    if not body.lstrip().startswith(("event:", "data:", "id:", ":")):
        return json.loads(body)
    for event in re.split(r"\r?\n\r?\n", body):
        lines = [line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")]
        if lines and lines != ["[DONE]"]:
            message = json.loads("\n".join(lines))
            if message.get("id") == 1:
                return message
    raise CatalogueError("Shopify Storefront Catalog returned no JSON-RPC response")


def _missing_choices(product):
    """Sizes and roasts that Shopify left out: it returns at most 10 variants a product."""
    variants = _items(product, "variants")
    if len(variants) < _VARIANT_CAP:
        return []
    shown = {(o.get("name"), o.get("label")) for v in variants for o in v.get("options") or []}
    return [{"name": option["name"], "label": value["label"]}
            for option in product.get("options") or [] for value in option.get("values") or []
            if (option.get("name"), value.get("label")) not in shown and value.get("label")
            and not TRADE_ONLY_RE.search(value["label"])
            and (parse_weight(value["label"]) or product_variant_label({option["name"]: value["label"]}))]


def _with_missing_variants(fetcher, url, product):
    """Ask for each missing size or roast, so a long grind list cannot hide the 1kg bag."""
    product = {**product, "variants": list(_items(product, "variants"))}
    while missing := _missing_choices(product):
        choice = missing[0]
        response = fetcher.fetch(url, method="POST", shopify=True, payload={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_product", "arguments": {
                "meta": {"ucp-agent": {"profile": _CATALOG_PROFILE}},
                "catalog": {"id": product["id"], "selected": [choice],
                            "context": {"address_country": "SG", "currency": "SGD"}},
            }},
        }, headers={"Accept": "application/json, text/event-stream"})
        _require(response)
        message = _rpc_response(response.body)
        result = message.get("result") or {}
        if message.get("error") or result.get("isError"):
            raise CatalogueError("Shopify Storefront Catalog could not return a product's other sizes")
        found = (result.get("structuredContent") or {}).get("product") or {}
        product["variants"] += [v for v in found.get("variants") or []
                                if {"name": choice["name"], "label": choice["label"]} in
                                [{"name": o.get("name"), "label": o.get("label")} for o in v.get("options") or []]]
        if choice in _missing_choices(product):  # not sold: stop asking for it
            product["options"] = [
                {**o, "values": [v for v in o.get("values") or []
                                 if (o.get("name"), v.get("label")) != (choice["name"], choice["label"])]}
                for o in product["options"]]
    return product


def _ucp(fetcher, base, strict_beans):
    url = f"{base}/api/ucp/mcp"
    pagination = {"limit": 250}
    seen = set()
    rows = []
    for index in range(_MAX_PAGES):
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_catalog", "arguments": {
                "meta": {"ucp-agent": {"profile": _CATALOG_PROFILE}},
                "catalog": {"context": {"address_country": "SG", "currency": "SGD"},
                            "pagination": dict(pagination), "query": ""},
            }},
        }
        response = fetcher.fetch(url, method="POST", shopify=True, payload=payload,
                                 headers={"Accept": "application/json, text/event-stream"})
        base = _base(response.url)
        if index == 0 and response.status is FetchStatus.MISSING:
            return None, base
        _require(response)
        data = _rpc_response(response.body)
        result = data.get("result") or {}
        if data.get("error") or result.get("isError"):
            if index == 0:
                return None, base
            raise CatalogueError("Shopify Storefront Catalog returned a tool error during pagination")
        data = result.get("structuredContent") or {}
        products = _items(data, "products")
        paging = data.get("pagination")
        if not isinstance(paging, dict) or not isinstance(paging.get("has_next_page"), bool):
            raise CatalogueError("Invalid Shopify Storefront Catalog pagination")
        if index == 0 and not products and not paging["has_next_page"]:
            return None, base
        if not products:
            raise CatalogueError("Shopify Storefront Catalog returned an empty page during pagination")
        for product in products:
            found = list(_ucp_product_rows([product], base, strict_beans))
            if any(found) and _missing_choices(product):
                product = _with_missing_variants(fetcher, url, product)
                found = list(_ucp_product_rows([product], base, strict_beans))
            rows.extend(found)
        if not paging["has_next_page"]:
            return dedupe_variants(rows), base
        cursor = paging.get("cursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise CatalogueError("Shopify Storefront Catalog omitted or repeated its next cursor")
        seen.add(cursor)
        pagination["cursor"] = cursor
    raise CatalogueError("Shopify Storefront Catalog exceeded the pagination limit")


def _shopify_legacy(fetcher, base, strict_beans):
    products = _numbered_pages(fetcher, f"{base}/products.json", limit=250,
                               shopify=True, key="products")
    if not products:
        return []
    metadata = fetcher.fetch(f"{base}/meta.json", shopify=True, headers=_JSON_ACCEPT)
    currency = None
    if metadata.status is FetchStatus.OK:
        try:
            currency = (json.loads(metadata.body) or {}).get("currency")
        except (ValueError, AttributeError):
            pass
    return extract_shopify_coffees(products, strict_beans=strict_beans,
                                   base=_base(metadata.url), currency=currency)


def _header(response, name):
    return next((value for key, value in response.headers.items()
                 if key.lower() == name.lower()), None)


def _numbered_pages(fetcher, url, *, limit, shopify=False, key=None):
    records, seen = [], set()
    total = None
    size_param = "limit" if shopify else "per_page"
    for page in range(1, _MAX_PAGES + 1):
        response = fetcher.fetch(_query(url, **{size_param: limit, "page": page}),
                                 shopify=shopify, headers=_JSON_ACCEPT)
        if page == 1 and response.status is FetchStatus.MISSING:
            return None
        batch = _items(_json(response), key)
        ids = tuple(item.get("id") for item in batch)
        if ids and None not in ids:
            if ids in seen:
                raise CatalogueError(f"{response.url}: repeated catalogue page")
            seen.add(ids)
        records.extend(batch)
        reported_total = _header(response, "X-WP-TotalPages")
        if reported_total is not None:
            total = max(total or 0, int(reported_total))
        if total is not None:
            if not batch and page <= total:
                raise CatalogueError(f"{response.url}: missing products during pagination")
            if page >= total:
                return records
        elif len(batch) < limit:
            return records
    raise CatalogueError(f"{url}: catalogue exceeded the pagination limit")


def _woo_fields(item):
    title = unescape(item.get("name") or "")
    context = _text(f"{item.get('short_description') or ''} {item.get('description') or ''}")
    categories = _labels(item.get("categories"))
    tags = _labels(item.get("tags"))
    if any(category.lower() in {"drinks", "bites", "equipment", "gears &amp; tools",
                                "drinking chocolates &amp; chai", "bottled brews"}
           for category in categories):
        kind = "equipment"  # These Store API categories exclude the item from the bean catalogue.
    else:
        kind = None
    return title, context, categories, tags, kind


def _woo_products(fetcher, base, strict_beans):
    endpoint = f"{base}{_WOO_PATH}"
    products = _numbered_pages(fetcher, endpoint, limit=100)
    if products is None:
        endpoint = f"{base}/wp-json/wc/store/products"
        products = _numbered_pages(fetcher, endpoint, limit=100)
    if products is None:
        return None
    candidates = []
    for item in products:
        title, context, categories, tags, kind = _woo_fields(item)
        if is_coffee_product(title, context, categories=categories, tags=tags,
                             product_type=kind, strict_beans=strict_beans):
            candidates.append(item)

    by_parent = defaultdict(list)
    if any(item.get("type") == "variable" for item in candidates):
        variations = _numbered_pages(fetcher, _query(endpoint, type="variation"), limit=100)
        if variations is None:
            raise CatalogueError("WooCommerce Store API variation endpoint is missing")
        for variant in variations:
            by_parent[variant.get("parent")].append(variant)

    rows = []
    for item in candidates:
        title, context, categories, tags, kind = _woo_fields(item)
        variants = [item]
        if item.get("type") == "variable":
            variants = by_parent[item.get("id")]
            expected = {v.get("id") for v in item.get("variations") or []}
            if not variants or not expected.issubset({v.get("id") for v in variants}):
                raise CatalogueError(f"WooCommerce variation data is incomplete for {title}")
        for variant in variants:
            variation = unescape(variant.get("variation") or "")
            pairs = dict(part.split(":", 1) for part in re.split(r",\s*(?=[^,:]+:)", variation) if ":" in part)
            prices = variant.get("prices") or {}
            sale = prices.get("sale_price") if variant.get("on_sale") else None
            price = sale if sale not in (None, "") else prices.get("price")
            rows.append(make_record(
                title, minor_amount(price, prices.get("currency_minor_unit", 2)),
                variation, context, tags=tags,
                variant_label=product_variant_label({k: v.strip() for k, v in pairs.items()}),
                categories=categories, product_type=kind, strict_beans=strict_beans, base=base,
                url=item.get("permalink") or variant.get("permalink"),
                available=variant.get("is_in_stock"), currency=prices.get("currency_code"),
            ))
    return dedupe_variants(rows)


def _sq_money(variant):
    fields = [("priceMoney", "price", "priceCents")]
    if variant.get("onSale"):
        fields.insert(0, ("salePriceMoney", "salePrice", "salePriceCents"))
    for money_key, legacy, cents in fields:
        money = variant.get(money_key) or {}
        currency = money.get("currency") or (variant.get("priceMoney") or {}).get("currency")
        if money.get("value") not in (None, ""):
            return money["value"], currency
        raw = variant.get(cents, variant.get(legacy))
        if raw not in (None, ""):
            return minor_amount(raw), currency
    return None, None


def _sq_rows(items, base, strict_beans):
    for item in items:
        content = item.get("structuredContent") or item
        title = item.get("title", "")
        context = _text(item.get("excerpt")) + " " + _text(item.get("body"))
        for variant in content.get("variants") or [content]:
            options = variant.get("attributes") or {
                option.get("optionName") or "": option.get("value")
                for option in variant.get("optionValues") or []
            }
            price, currency = _sq_money(variant)
            stock = variant.get("isInStock")
            if variant.get("unlimited") is True:
                stock = True
            elif isinstance(variant.get("qtyInStock"), (int, float)):
                stock = variant["qtyInStock"] > 0
            yield make_record(
                title, price, option_text(options),
                context, tags=item.get("tags") or [], categories=item.get("categories") or [],
                strict_beans=strict_beans, base=base, url=item.get("fullUrl") or item.get("url"),
                available=stock, currency=currency,
                option_names=option_text(list(options)), variant_label=product_variant_label(options),
            )


def _squarespace(fetcher, url, strict_beans):
    url = _query(url, format="json")
    seen, seen_items, rows = set(), set(), []
    for page in range(_MAX_PAGES):
        response = fetcher.fetch(url, headers=_JSON_ACCEPT)
        if page == 0 and response.status is FetchStatus.MISSING:
            return None
        data = _json(response)
        items = _items(data, "items")
        if page and not items:
            raise CatalogueError(f"{response.url}: empty Squarespace page during pagination")
        ids = tuple(item.get("id") for item in items)
        if ids and None not in ids:
            if ids in seen_items:
                raise CatalogueError(f"{response.url}: repeated Squarespace products")
            seen_items.add(ids)
        rows.extend(_sq_rows(items, response.url, strict_beans))
        pagination = data.get("pagination") or {}
        next_url = pagination.get("nextPageUrl")
        if not next_url and not pagination.get("nextPage"):
            return dedupe_variants(rows)
        if not next_url and pagination.get("nextPageOffset") is not None:
            next_url = _query(response.url, offset=pagination["nextPageOffset"])
        if not next_url:
            raise CatalogueError(f"{response.url}: Squarespace omitted its next page")
        seen.add(url)
        url = _query(urljoin(response.url, next_url), format="json")
        if url in seen:
            raise CatalogueError(f"{response.url}: repeated Squarespace page")
    raise CatalogueError("Squarespace exceeded the pagination limit")


def _fetch_html(fetcher, url, shopify=False, first=None):
    response = first or fetcher.fetch(url, headers=_HTML_ACCEPT, shopify=shopify)
    pages, seen, previous = [], set(), None
    for _ in range(_MAX_PAGES):
        _require(response)
        if response.url in seen or response.body == previous:
            return pages  # the shop repeats its last page
        seen.add(response.url)
        soup = BeautifulSoup(response.body, "lxml")
        title = soup.title.get_text(" ", strip=True).lower() if soup.title else ""
        if "checking your browser" in title or "just a moment" in title:
            raise CatalogueError(f"{response.url}: storefront returned a browser challenge")
        if not soup.body:
            raise CatalogueError(f"{response.url}: storefront returned no listing")
        pages.append((soup, response.url))
        next_page = soup.select_one('a[rel~="next"], link[rel~="next"], a.next.page-numbers')
        if not next_page or not next_page.get("href"):
            return pages
        url = urljoin(response.url, next_page["href"]).split("#")[0]
        if url in seen:
            return pages
        previous = response.body
        response = fetcher.fetch(url, headers=_HTML_ACCEPT, shopify=shopify)
    raise CatalogueError("HTML listing exceeded the pagination limit")


def _page(page):
    # Existing callers may pass an HTML string instead of a parsed page.
    return (BeautifulSoup(page, "lxml"), "") if isinstance(page, str) else page


def _iter_jsonld_products(data):
    if isinstance(data, list):
        for entry in data:
            yield from _iter_jsonld_products(entry)
    if isinstance(data, dict):
        types = data.get("@type") or []
        if types == "Product" or isinstance(types, list) and "Product" in types:
            yield data
        for key in ("@graph", "itemListElement", "hasVariant", "item"):
            if key in data:
                yield from _iter_jsonld_products(data[key])


def _tier_jsonld(pages, strict_beans=True):
    rows = []
    for page in pages:
        soup, base = _page(page)
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except ValueError:
                continue
            for product in _iter_jsonld_products(data):
                offers = product.get("offers") or {}
                if isinstance(offers, dict) and isinstance(offers.get("offers"), list):
                    offers = offers["offers"]
                if not isinstance(offers, list):
                    offers = [offers]
                for offer in offers:
                    if not isinstance(offer, dict):
                        continue
                    price = offer.get("price")
                    if not price and offer.get("lowPrice") == offer.get("highPrice"):
                        price = offer.get("lowPrice")  # otherwise a "from" price for an unknown size
                    rows.append(make_record(
                        product.get("name"), price,
                        product.get("size"), _text(product.get("description")),
                        strict_beans=strict_beans, base=base,
                        url=offer.get("url") or product.get("url"),
                        available=offer.get("availability"), currency=offer.get("priceCurrency"),
                    ))
    return dedupe_variants(rows)


def _attribute(node, attr, key):
    item = node.find(attrs={attr: key})
    return (item.get("content") or item.get("href") or item.get_text(" ", strip=True)) if item else None


def _tier_microdata_og(pages, strict_beans=True):
    rows = []
    for page in pages:
        soup, base = _page(page)
        for scope in soup.find_all(itemtype=re.compile(r"schema\.org/Product", re.I)):
            rows.append(make_record(
                _attribute(scope, "itemprop", "name"), _attribute(scope, "itemprop", "price"),
                _attribute(scope, "itemprop", "size"), scope.get_text(" ", strip=True)[:1000],
                strict_beans=strict_beans, base=base, url=_attribute(scope, "itemprop", "url"),
                available=_attribute(scope, "itemprop", "availability"),
                currency=_attribute(scope, "itemprop", "priceCurrency"),
            ))
        if "product" in (_attribute(soup, "property", "og:type") or "").lower():
            rows.append(make_record(
                _attribute(soup, "property", "og:title"), _attribute(soup, "property", "product:price:amount"),
                None, _attribute(soup, "property", "og:description"),
                strict_beans=strict_beans, base=base, url=_attribute(soup, "property", "og:url") or base,
                available=_attribute(soup, "property", "product:availability"),
                currency=_attribute(soup, "property", "product:price:currency"),
            ))
    return dedupe_variants(rows)


def _wix_products(node):
    if isinstance(node, dict):
        if isinstance(node.get("name"), str) and (node.get("urlPart") or node.get("productPageUrl")
                                                 or node.get("url")) and (
                node.get("price") is not None or node.get("formattedPrice")):
            yield node
        else:
            for child in node.values():
                yield from _wix_products(child)
    elif isinstance(node, list):
        for child in node:
            yield from _wix_products(child)


def _first(*values):
    return next((value for value in values if value not in (None, "")), None)


def _wix_options(product):
    base_price = _first(product.get("discountedPrice"), product.get("price"), product.get("formattedPrice"))
    base_stock = product.get("isInStock")
    variants = product.get("productItems") or product.get("variants") or []
    if variants:
        values = {s.get("id"): s.get("value") for o in product.get("options") or []
                  for s in o.get("selections") or []}
        for variant in variants:
            if variant.get("isVisible") is False:
                continue
            detail = variant.get("variant") or variant
            inventory = variant.get("inventory") or {}
            yield (option_text([values[i] for i in variant.get("optionsSelections") or [] if values.get(i)]
                               or variant.get("choices") or variant.get("options") or variant.get("name")),
                   _first(detail.get("discountedPrice"), detail.get("price"), detail.get("formattedPrice")),
                   _first(variant.get("isInStock"), variant.get("inStock"), detail.get("inStock"),
                          inventory.get("status")))
        return
    for option in product.get("options") or []:
        if re.search(r"\b(?:weight|size)\b", option.get("key") or option.get("title") or "", re.I):
            selections = [s for s in option.get("selections") or option.get("choices") or []
                          if s.get("visible") is not False]
            if not selections:
                continue
            surcharges = any(s.get("addedPrice") is not None for s in selections)
            for selection in selections:
                delta = _first(selection.get("addedPrice"), 0 if surcharges else None)
                price = selection.get("price")
                if price is None and delta is not None and isinstance(base_price, (int, float)):
                    price = base_price + delta
                if price is None and len(selections) == 1:
                    price = base_price
                yield (selection.get("value") or selection.get("description"), price,
                       selection.get("inStock", base_stock if len(selections) == 1 else None))
            return
    # A listing's "from" price cannot be assigned to a bag size without variant data.
    yield None, (None if product.get("priceRange") else base_price), base_stock


def _tier_wix(pages, strict_beans=True):
    rows = []
    for page in pages:
        soup, base = _page(page)
        script = soup.find("script", id="wix-warmup-data")
        if script is None or not script.string:
            continue
        try:
            data = json.loads(script.string)
        except ValueError as exc:
            raise CatalogueError(f"{base}: invalid Wix product data") from exc
        for product in _wix_products(data):
            link = product.get("productPageUrl") or product.get("url")
            if not link and product.get("urlPart"):
                link = "/product-page/" + product["urlPart"]
            context = _text(product.get("description"))
            for size, price, stock in _wix_options(product):
                rows.append(make_record(
                    product["name"], price, size, context, strict_beans=strict_beans,
                    base=base, url=link, available=stock, currency=product.get("currency"),
                ))
    return dedupe_variants(rows)


def _wix_prices(fetcher, rows, strict_beans):
    """Read product pages for coffees whose listing hides prices that vary by size."""
    result = []
    for link in dict.fromkeys(row["url"] for row in rows):
        own = [row for row in rows if row["url"] == link]
        if link and any(row["price"] is None for row in own):
            response = fetcher.fetch(link, headers=_HTML_ACCEPT)
            if response.status is FetchStatus.OK:
                page = (BeautifulSoup(response.body, "lxml"), response.url)
                detail = [row for row in _tier_wix([page], strict_beans) if row["price"]]
                own = [{**row, "url": link} for row in detail] or own
        result.extend(own)
    return result


_CSS_PACKS = [
    ("ul.products li.product", ".woocommerce-loop-product__title", ".price"),
    (".ProductList-item", ".ProductList-title", ".product-price"),
    (".grid-item", ".grid-title", ".product-price"),
]


def _tier_css_platform(pages, strict_beans=True):
    rows = []
    for page in pages:
        soup, base = _page(page)
        for container_sel, title_sel, price_sel in _CSS_PACKS:
            for container in soup.select(container_sel):
                name = container.select_one(title_sel) or container.find(["h2", "h3"])
                if name is None:
                    continue
                price = container.select_one(f"{price_sel} ins") or container.select_one(price_sel)
                for old in price.select("del, s, strike, .was") if price else []:
                    old.extract()
                amounts = _PRICE_RE.findall(price.get_text(" ", strip=True)) if price else []
                # A "$18 - $65" range cannot be matched to one bag size.
                amount = amounts[0] if len(set(amounts)) == 1 else None
                anchor = name.find_parent("a", href=True) or container.find("a", href=True)
                rows.append(make_record(
                    name.get_text(" ", strip=True), amount, None,
                    container.get_text(" ", strip=True)[:800], strict_beans=strict_beans,
                    base=base, url=anchor.get("href") if anchor else None,
                ))
    return dedupe_variants(rows)


def _tier_line_scan(pages, strict_beans=True):
    rows = []
    for page in pages:
        soup, base = _page(page)
        for node in soup.find_all(string=True):
            if node.parent.name in {"script", "style", "noscript", "template", "svg"}:
                continue
            text = node.strip()
            match = _PRICE_RE.search(text)
            if not match or len(text) >= 150:
                continue
            anchor = node.find_parent("a", href=True)
            title = text[:match.start()].strip()
            if not title:
                continue
            rows.append(make_record(
                title, match[0], None, title, strict_beans=strict_beans,
                base=base, url=anchor.get("href") if anchor else None,
            ))
    return dedupe_variants(rows)


def _detect_platform(html):
    html = html.lower()
    for platform, markers in (
        ("shopify", ("cdn.shopify.com", "shopify-payment-button", "shopify-section")),
        ("woocommerce", ("woocommerce", "wc-block", "wc/store")),
        ("squarespace", ("squarespace-cdn.com", "static1.squarespace.com")),
        ("wix", ("wix-warmup-data",)),
    ):
        if any(marker in html for marker in markers):
            return platform
    return None


def extract_roaster_local(name, url, fetcher, *, platform=None, strict_beans=True,
                          beans_only=False):
    """Return coffees, summary, error and the method used to read the catalogue."""
    method = "none"
    first_html = None
    try:
        if platform is None:
            shopify_path = urlsplit(url).path.startswith("/collections/")
            first_html = _require(fetcher.fetch(url, headers=_HTML_ACCEPT, shopify=shopify_path))
            platform = _detect_platform(first_html.body)
        base = _base(first_html.url if first_html else url)
        rows = None
        if platform == "shopify":
            method = "shopify_ucp"
            rows, base = _ucp(fetcher, base, strict_beans)
            if rows is None:
                method = "shopify_json"
                rows = _shopify_legacy(fetcher, base, strict_beans) or None
        elif platform == "woocommerce":
            method = "woocommerce_api"
            rows = _woo_products(fetcher, base, strict_beans)
        elif platform == "squarespace":
            method = "squarespace_json"
            rows = _squarespace(fetcher, url, strict_beans)

        if rows is not None:
            rows = confirmed_beans(rows, beans_only)
            if any(not row["url"] for row in rows):
                raise CatalogueError(f"{method}: a coffee product is missing its product URL")
            return rows, build_summary(rows), None, method

        method = "wix" if platform == "wix" else "html"
        pages = _fetch_html(fetcher, url, platform == "shopify", first=first_html)
        for tier_name, tier in (("wix", _tier_wix), ("jsonld", _tier_jsonld),
                                ("microdata_og", _tier_microdata_og),
                                ("css_platform", _tier_css_platform), ("line_scan", _tier_line_scan)):
            rows = confirmed_beans(tier(pages, strict_beans), beans_only)
            if tier_name == "wix":
                rows = confirmed_beans(_wix_prices(fetcher, rows, strict_beans), True)
            linked = [row for row in rows if row["url"]]
            if linked and len(linked) == len(rows):
                return linked, build_summary(linked), None, tier_name
        return [], None, "No coffee products identifiable on the listing", method
    except (CatalogueError, AttributeError, KeyError, ValueError, TypeError, InvalidOperation) as exc:
        return [], None, str(exc), method

