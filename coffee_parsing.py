#!/usr/bin/env python3
"""
Shared pure parsing/normalization helpers for the SG coffee scrapers.

This is a leaf module: stdlib + bs4 only, no project imports, no network.
Both scrape.py (async pipeline) and the local extractor import from here.
"""

import re

from bs4 import BeautifulSoup


def parse_price(text: str) -> str | None:
    if not text:
        return None
    m = re.search(r'\$?\s*([\d,]+\.?\d*)', str(text))
    return f"${m.group(1)}" if m else None


def parse_weight(text: str) -> str | None:
    if not text:
        return None
    m = re.search(r'(\d+)\s*(g|kg|oz|lb)\b', str(text), re.I)
    if m:
        return f"{m.group(1)}{m.group(2).lower()}"
    return None


def compute_price_per_100g(price: str | None, weight: str | None) -> str | None:
    if not price or not weight:
        return None
    try:
        p = float(re.search(r'([\d.]+)', price.replace(",", "")).group(1))
        wm = re.match(r'(\d+)(g|kg|oz|lb)', weight, re.I)
        if not wm:
            return None
        w = float(wm.group(1))
        unit = wm.group(2).lower()
        if unit == 'kg':
            w *= 1000
        elif unit == 'oz':
            w *= 28.3495
        elif unit == 'lb':
            w *= 453.592
        if w == 0:
            return None
        per100 = (p / w) * 100
        return f"${per100:.2f}"
    except Exception:
        return None


def sanitize_price_fields(price: str | None, weight: str | None) -> tuple[str | None, str | None]:
    """Drop zero prices and implausible per-100g values.

    Returns (price, price_per_100g). A $0 price is a placeholder, not a price;
    a computed per-100g outside S$0.50-S$1000 is almost always a mis-parsed
    weight and would corrupt the report's best-value comparison.
    """
    if price:
        m = re.search(r'([\d.]+)', price.replace(",", ""))
        if not m or float(m.group(1)) == 0:
            return None, None
    per100 = compute_price_per_100g(price, weight)
    if per100:
        val = float(re.search(r'([\d.]+)', per100).group(1))
        if val < 0.5 or val > 1000:
            per100 = None
    return price, per100


def guess_roast_level(text: str) -> str | None:
    text_lower = text.lower()
    for level in ["light-medium", "medium-dark", "medium-light"]:
        if level in text_lower:
            return level.replace("-", " ").title()
    for level in ["light", "medium", "dark", "espresso", "filter", "omni"]:
        if level in text_lower:
            return level.title()
    return None


def guess_process(text: str) -> str | None:
    text_lower = text.lower()
    processes = [
        "natural anaerobic", "washed anaerobic", "honey anaerobic",
        "double washed", "fully washed", "semi washed",
        "natural", "washed", "honey", "wet hulled", "anaerobic",
        "carbonic maceration", "lactic", "thermal shock",
    ]
    for p in processes:
        if p in text_lower:
            return p.title()
    return None


def guess_origin(text: str) -> str | None:
    origins = [
        "Ethiopia", "Kenya", "Colombia", "Brazil", "Guatemala", "Costa Rica",
        "Honduras", "El Salvador", "Panama", "Peru", "Mexico", "Rwanda",
        "Burundi", "Tanzania", "Uganda", "DRC", "Congo", "Indonesia",
        "Sumatra", "Java", "Sulawesi", "Papua New Guinea", "India",
        "Vietnam", "Myanmar", "Laos", "Thailand", "China", "Yunnan",
        "Yemen", "Nepal", "Bolivia", "Ecuador", "Nicaragua", "Haiti",
        "Jamaica", "Hawaii", "Malawi", "Zambia", "Zimbabwe",
        "Geisha", "Gesha",
    ]
    for o in origins:
        if o.lower() in text.lower():
            return o
    # Check for blends
    if re.search(r'\bblend\b', text, re.I):
        return "Blend"
    return None


def extract_tasting_notes(text: str) -> str | None:
    """Try to find tasting notes from text."""
    patterns = [
        r'(?:tasting\s*notes?|flavou?r\s*notes?|cup\s*profile|taste\s*notes?)[:\s]*([^\n]{5,120})',
        r'(?:notes?)[:\s]*([A-Z][a-z]+(?:\s*[,&/]\s*[A-Z][a-z]+){1,8})',
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            notes = m.group(1).strip()
            # Clean up HTML artifacts
            notes = re.sub(r'<[^>]+>', '', notes).strip()
            # Cut off at common stop words/patterns
            notes = re.split(r'\s*(?:Roast\s*Profile|Agtron|Region|Origin|Process|Elevation|Altitude|Varietal|Variety|Weight|SCA|Score|ABout|Description)\b', notes, flags=re.I)[0]
            notes = notes.strip().strip(".,;: ")
            if len(notes) > 5 and len(notes) < 120:
                return notes
    return None


def is_likely_coffee(product: dict) -> bool:
    """Pre-filter: return True if a Shopify product is likely coffee beans."""
    title = product.get("title", "").lower()
    ptype = (product.get("product_type") or "").lower()
    tags = product.get("tags", [])
    tags_str = " ".join(tags).lower() if isinstance(tags, list) else str(tags).lower()
    combined = f"{title} {ptype} {tags_str}"

    # Definite non-coffee product types
    skip_types = {
        "merchandise", "accessories", "tea", "teapot", "teaware", "tea blend",
        "pastry", "bakery", "bakes", "wines", "wine", "gift cards",
        "education", "service", "birthday candles", "tote bag",
        "coffee maker", "coffee grinder", "coffee lab tools",
        "brewing equipment", "home brewer's accessories", "filter paper",
        "drinking vessel", "composite",
    }
    if ptype in skip_types:
        return False

    # Skip by keywords in title
    skip_kw = [
        "grinder", "brewer", "mug", "cup", "tumbler", "filter paper",
        "dripper", "kettle", "scale", "gift card", "tote", "shirt",
        "cap", "hat", "sticker", "poster", "candle", "wine", "tea ",
        "teapot", "pastry", "cake", "cookie", "merch",
    ]
    if any(kw in combined for kw in skip_kw):
        # Unless it also clearly mentions coffee beans
        if not any(kw in combined for kw in ["coffee bean", "roast", "single origin", "espresso blend"]):
            return False

    return True


# Keyword sets used to decide whether a Shopify product is a coffee listing.
COFFEE_KEYWORDS = ["coffee", "bean", "roast", "espresso", "filter", "blend",
                   "single origin", "decaf", "drip", "pour over"]
SKIP_KEYWORDS = ["grinder", "brewer", "mug", "cup", "tumbler", "filter paper",
                 "dripper", "kettle", "scale", "subscription", "gift card",
                 "merchandise", "merch", "tote", "shirt", "cap", "hat",
                 "sticker", "poster"]
# Titles containing these are never coffee, even if they also mention
# coffee/roast (e.g. "Resealable Coffee Bag", "RoundboyRoasters Tape").
HARD_SKIP_KEYWORDS = ["gift card", "giftcard", "voucher", "tape", "sticker",
                      "tote", "resealable", "t-shirt", "tshirt", "tumbler",
                      "mug", "apparel", "merch", "packaging",
                      "oat milk", "tamper", "portafilter", "carafe", "server",
                      "decanter", "kettle", "grinder", "dripper", "brewer",
                      "bowl"]


def is_hard_skip_title(title: str) -> bool:
    lower = title.lower()
    return any(kw in lower for kw in HARD_SKIP_KEYWORDS)


def extract_shopify_coffees(products: list[dict], *, per_variant: bool = True,
                            skip_unavailable: bool = False) -> list[dict]:
    """
    Extract coffee records from raw Shopify /products.json product dicts.

    per_variant=True emits one record per size variant (matching the LLM
    extraction semantics); False mimics the legacy behavior of using only
    variants[0]. Records carry exactly the 8 report-schema keys:
    name, origin, process, tasting_notes, roast_level, price, weight,
    price_per_100g.
    """
    coffees = []

    for prod in products:
        title = prod.get("title", "")
        product_type = prod.get("product_type", "").lower()
        tags = " ".join(prod.get("tags", [])).lower() if isinstance(prod.get("tags"), list) else str(prod.get("tags", "")).lower()
        body = prod.get("body_html", "") or ""
        full_text = f"{title} {product_type} {tags} {body}".lower()

        # Skip non-coffee products
        if is_hard_skip_title(title):
            continue
        if any(kw in full_text for kw in SKIP_KEYWORDS):
            if not any(kw in full_text for kw in COFFEE_KEYWORDS):
                continue

        # Must have some coffee indicator
        is_coffee = (
            any(kw in full_text for kw in COFFEE_KEYWORDS)
            or product_type in ["coffee", "beans", "coffee beans"]
            or not product_type  # if no type, might still be coffee on a coffee-only store
        )
        if not is_coffee:
            continue

        # Clean body HTML for text extraction
        body_text = BeautifulSoup(body, "lxml").get_text(" ", strip=True) if body else ""
        search_text = f"{title} {body_text} {tags}"

        variants = prod.get("variants", []) or []
        if not per_variant:
            variants = variants[:1]

        seen = set()  # dedupe grind-type variants sharing price+weight
        emitted = 0
        for v in variants:
            if skip_unavailable and v.get("available") is False:
                continue
            price = parse_price(str(v.get("price", ""))) or parse_price(title)
            weight_grams = v.get("grams", 0)
            if weight_grams and weight_grams > 0:
                if weight_grams % 1000 == 0:
                    weight = f"{weight_grams // 1000}kg"
                else:
                    weight = f"{weight_grams}g"
            else:
                weight = (parse_weight(v.get("title", "")) or parse_weight(title)
                          or parse_weight(body))
            key = (price, weight)
            if key in seen:
                continue
            seen.add(key)
            price, per100 = sanitize_price_fields(price, weight)
            coffees.append({
                "name": title.strip(),
                "origin": guess_origin(search_text),
                "process": guess_process(search_text),
                "tasting_notes": extract_tasting_notes(search_text),
                "roast_level": guess_roast_level(search_text),
                "price": price,
                "weight": weight,
                "price_per_100g": per100,
            })
            emitted += 1

        if not variants and not emitted:
            # Product with no variants: still record it if a price is findable
            price = parse_price(title)
            coffees.append({
                "name": title.strip(),
                "origin": guess_origin(search_text),
                "process": guess_process(search_text),
                "tasting_notes": extract_tasting_notes(search_text),
                "roast_level": guess_roast_level(search_text),
                "price": price,
                "weight": parse_weight(title) or parse_weight(body),
                "price_per_100g": None,
            })

    return coffees
