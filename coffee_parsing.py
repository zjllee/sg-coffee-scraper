#!/usr/bin/env python3
"""
Shared pure parsing/normalization helpers for the SG coffee scrapers.

This is a leaf module: stdlib + bs4 only, no project imports, no network.
Both scrape.py (async pipeline) and the local extractor import from here.
"""

import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup


_WEIGHT_UNIT_PATTERN = (
    r"kilogrammes?|kilograms?|kilos?|kgs?|kg|"
    r"grammes?|grams?|gms?|grs?|g|"
    r"ounces?|ozs?|oz|pounds?|lbs?|lb"
)


def _normalise_weight_unit(unit: str) -> str:
    """Map common written and abbreviated weight units to report units."""
    value = unit.lower().rstrip(".")
    if value.startswith("kilogram") or value.startswith("kilo") or value in {"kg", "kgs"}:
        return "kg"
    if value.startswith("gram") or value in {"g", "gm", "gms", "gr", "grs"}:
        return "g"
    if value.startswith("ounce") or value in {"oz", "ozs"}:
        return "oz"
    return "lb"


def _format_weight_amount(amount: float, unit: str) -> str:
    """Format a calculated weight without an unnecessary decimal suffix."""
    value = int(amount) if amount.is_integer() else amount
    return f"{value}{unit.lower()}"


def parse_price(text: str) -> str | None:
    if not text:
        return None
    m = re.search(r'\$?\s*([\d,]+\.?\d*)', str(text))
    return f"${m.group(1)}" if m else None


def parse_weight(text: str) -> str | None:
    if not text:
        return None
    m = re.search(
        rf"(\d+(?:\.\d+)?)[\s-]*({_WEIGHT_UNIT_PATTERN})\b",
        str(text),
        re.I,
    )
    if m:
        return _format_weight_amount(
            float(m.group(1)), _normalise_weight_unit(m.group(2))
        )
    return None


def compute_price_per_100g(price: str | None, weight: str | None) -> str | None:
    if not price or not weight:
        return None
    try:
        p = float(re.search(r'([\d.]+)', price.replace(",", "")).group(1))
        normalised_weight = parse_weight(weight)
        wm = re.fullmatch(r'(\d+(?:\.\d+)?)(g|kg|oz|lb)', normalised_weight or "", re.I)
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


def shopify_products_endpoint(shop_url: str) -> str:
    """Build a Shopify JSON endpoint without discarding a collection scope."""
    parsed = urlparse(shop_url)
    collection = re.match(r"^(/collections/[^/]+)", parsed.path)
    path = f"{collection.group(1)}/products.json" if collection else "/products.json"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _parse_pack_weight(text: str) -> str | None:
    """Parse a customer-facing weight, including multipacks such as 150g x 2."""
    if not text:
        return None
    text = str(text)
    weight_then_count = re.search(
        rf'(\d+(?:\.\d+)?)[\s-]*({_WEIGHT_UNIT_PATTERN})\s*[x×]\s*(\d+)\b',
        text,
        re.I,
    )
    if weight_then_count:
        amount = float(weight_then_count.group(1)) * int(weight_then_count.group(3))
        return _format_weight_amount(
            amount, _normalise_weight_unit(weight_then_count.group(2))
        )
    count_then_weight = re.search(
        rf'(\d+)\s*[x×]\s*(\d+(?:\.\d+)?)[\s-]*({_WEIGHT_UNIT_PATTERN})\b',
        text,
        re.I,
    )
    if count_then_weight:
        amount = int(count_then_weight.group(1)) * float(count_then_weight.group(2))
        return _format_weight_amount(
            amount, _normalise_weight_unit(count_then_weight.group(3))
        )
    return parse_weight(text)


def _shopify_variant_weight(product: dict, variant: dict) -> tuple[str | None, bool]:
    """Return the weight encoded in a Shopify weight option.

    Some stores omit the unit from later values in a Weight option (for
    example ``150g, 300, 600``). In that case the explicit sibling value gives
    the unit. The boolean reports whether a dedicated weight option existed so
    callers do not incorrectly fall back to the first weight in the page body.
    """
    for index, option in enumerate(product.get("options", []) or [], start=1):
        if isinstance(option, dict):
            option_name = str(option.get("name", ""))
            sibling_values = option.get("values", []) or []
        else:
            option_name = str(option)
            sibling_values = []
        normalized_name = option_name.strip().lower()
        is_weight_option = (
            "weight" in normalized_name
            or normalized_name in {"size", "bag size", "pack size", "package size"}
        )
        if not is_weight_option:
            continue

        value = str(variant.get(f"option{index}") or "").strip()
        weight = _parse_pack_weight(value)
        if weight:
            return weight, True

        # Unitless numeric variants are meaningful only because Shopify labels
        # this option as Weight/Size. Prefer a unit demonstrated by its sibling
        # values; whole numbers of 10 or more are otherwise conventional grams.
        numeric = re.fullmatch(r'(\d+(?:\.\d+)?)', value)
        if numeric:
            units = {
                match.group(1).lower()
                for sibling in sibling_values
                for match in [re.search(r'\d\s*(g|kg|oz|lb)\b', str(sibling), re.I)]
                if match
            }
            unit = next(iter(units)) if len(units) == 1 else None
            amount = float(numeric.group(1))
            if unit:
                return _format_weight_amount(amount, unit), True
            if amount >= 10:
                return _format_weight_amount(amount, "g"), True
        return None, True

    return None, False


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


# ---------------------------------------------------------------------------
# Coffee-vs-non-coffee classification
#
# One classifier (`is_coffee_product`) is used by every extraction tier — the
# Shopify path and all local HTML tiers. Goal: keep only roasted coffee sold
# as whole bean or ground; drop equipment, merch, gift cards, subscriptions,
# classes, ready-to-drink drinks, and — unless keep_formats — drip bags /
# capsules / instant coffee.
#
# The decision is TITLE-FIRST. Descriptions of real beans legitimately mention
# "grinder", "brew", "milk chocolate" (a tasting note), so judging on the body
# text drops good beans. Two exclusion tiers make this safe:
#   * HARD excludes never appear in a genuine bean title (grinder, mug,
#     subscription, drip bag, bottled…) → reject outright.
#   * SOFT excludes are common tasting-note / flavour words that are ALSO
#     standalone products (chocolate, tea, milk…) → reject only when the title
#     carries no coffee signal of its own, so "Colombia — Milk Chocolate,
#     Caramel" survives but "Hot Chocolate" does not.
# Exclusions are matched on whole words (\bclass\b must not fire on "Classic").
# ---------------------------------------------------------------------------

# Never a coffee bean, whatever else the title says.
HARD_EXCLUDE_KEYWORDS = [
    # brewing equipment & tools
    "grinder", "brewer", "dripper", "kettle", "scale", "tamper",
    "portafilter", "carafe", "decanter", "server", "pitcher", "jug",
    "funnel", "spoon", "tumbler", "mug", "flask", "aeropress", "chemex",
    "moka pot", "french press", "filter paper", "paper filter", "filters",
    "brew kit", "brewing kit", "starter kit", "gift set", "gift box",
    "gift bundle", "thermometer", "distributor", "wdt", "knock box",
    "drip tray", "cupping bowl", "cupping spoon", "camp cup", "sip cup",
    "tasting cup", "measuring cup", "milk jug", "milk pitcher",
    "shaker", "container", "canister", "multiboiler", "tamping",
    "packing mat", "replacement parts", "brew bags", "refractometer",
    "vacuum storage", "storage canister", "orea", "3d printed", "rsvp",
    # espresso-machine / grinder / gear brands that roasters resell (these are
    # model-named appliances with no generic keyword, e.g. "Breville Bambino",
    # "Ceado Hoop", "Timemore Chestnut X", "notNeutral Vero Cortado" cups)
    "breville", "ceado", "eureka", "astoria", "porlex", "difluid",
    "notneutral", "timemore", "hario", "comandante", "1zpresso", "kinu",
    "acaia", "wacaco", "mazzer", "niche", "la marzocco", "rocket espresso",
    "gaggia", "rancilio", "kruve", "varia", "brewista", "flair", "lelit",
    "df64", "kingrinder", "loveramics", "kalita", "moccamaster", "fellow",
    "de'longhi", "delonghi", "mhw", "conti", "markibar", "descaling",
    "descaler", "cleaner", "grouphead", "cleaning tablet", "brush",
    "basket 58mm", "towel", "coffee press",
    # services / demos / non-coffee drinks-that-are-tea
    "book a demo", "earl grey", "oolong", "pu'er", "puer", "tieguanyin",
    "da hong pao", "tinned",
    # merch / apparel / other goods
    "t-shirt", "tshirt", "tee shirt", "shirt", "tee", "cotton tee", "cotton",
    "sweatshirt", "crewneck", "hoodie", "long sleeve", "tote", "beanie",
    "sticker", "poster", "notebook", "keychain", "enamel pin", "badge",
    "candle", "tape", "apparel", "merch", "packaging", "socks", "magazine",
    "resealable", "coffee bag", "kraft bag", "empty bag", "bowl",
    # prepared food
    "grain bowl", "teriyaki", "tofu", "sandwich", "salad",
    # alt-milk / dairy grocery (never beans; "milk" alone stays a soft word
    # so tasting notes like "Milk Chocolate" survive)
    "oat milk", "almond milk", "soy milk", "condensed milk", "milk powder",
    # services / non-products
    "gift card", "giftcard", "e-gift", "voucher", "subscription",
    "masterclass", "workshop", "class", "course", "cupping", "ticket",
    "event", "rental", "donation", "in-store", "in store", "instore",
    # ready-to-drink / bottled beverages & non-coffee drinks
    "bottled", "canned", "ready to drink", "ready-to-drink", "beverage",
    "chilled", "hojicha", "chai", "masala",
]

# Beans are sold by weight (g/kg); a liquid volume in the title means milk,
# syrup or a bottled drink, never whole beans.
_LIQUID_VOL_RE = re.compile(r"\b\d+\s?(?:ml|l)\b", re.I)

# Excluded only in strict-beans mode (kept when keep_formats=True).
NON_BEAN_FORMAT_KEYWORDS = [
    "drip bag", "drip bags", "drip pack", "drip coffee bag", "capsule",
    "pod", "coffee pod", "nespresso", "sachet", "instant", "soluble",
    "freeze dried", "freeze-dried", "steeped", "steep bag",
]

# Flavour / beverage words that double as standalone products. These drop a
# product only when the title has no coffee signal (see is_coffee_product).
SOFT_EXCLUDE_KEYWORDS = [
    "chocolate", "cocoa", "matcha", "tea", "milk", "honey", "syrup",
    "cookie", "biscuit", "cake", "pastry", "granola", "cold brew",
    "iced", "latte", "mocha", "cappuccino", "americano", "flat white",
    # prepared cafe drinks (a real origin in the title still rescues these)
    "long black", "macchiato", "cortado", "piccolo", "babycino", "affogato",
    "cascara", "craft cola",
]

# Shopify product_type signals.
COFFEE_PRODUCT_TYPES = {
    "coffee", "coffees", "coffee beans", "beans", "whole bean",
    "whole beans", "roasted coffee", "single origin", "single-origin",
    "espresso", "filter coffee",
}
# Category / product_type words that unambiguously mark a non-coffee product.
# Matched as substrings against product_type and category tags, so every entry
# must be safe from firing on a real coffee's category (e.g. no bare "gift"
# which would hit a giftable coffee, no "class" which hits "classic").
NON_COFFEE_MARKERS = (
    "accessor", "equipment", "merchandise", "apparel", "giftcard",
    "gift card", "teaware", "brew gear", "education", "service", "wine",
    "drink", "beverage",
    "pastry", "bakery", "bakes", "hardware", "vessel", "machine", "grinder",
    "glassware", "tableware", "cleaning", "magazine", "seafood", "snack",
    "homeware", "furniture", "stationery", "refractomet",
)

# Strong = enough to keep a product even past a soft-exclude word.
STRONG_COFFEE_KEYWORDS = [
    "beans", "single origin", "single-origin", "whole bean", "decaf",
    "geisha", "gesha", "arabica", "robusta", "liberica",
]
# Weak = keep only when no soft-exclude word is present.
WEAK_COFFEE_KEYWORDS = ["coffee", "roast", "blend", "espresso"]


def _compile_wordset(keywords) -> re.Pattern:
    """Whole-word alternation regex so short tokens don't match inside words
    ('class' must not fire on 'Classic') while still catching plurals
    ('capsule' -> 'Capsules', 'workshop' -> 'Workshops', 'class' -> 'Classes')."""
    return re.compile(
        "|".join(r"\b" + re.escape(k) + r"(?:es|s)?\b" for k in keywords), re.I)


_HARD_RE = _compile_wordset(HARD_EXCLUDE_KEYWORDS)
_FORMAT_RE = _compile_wordset(NON_BEAN_FORMAT_KEYWORDS)
_SOFT_RE = _compile_wordset(SOFT_EXCLUDE_KEYWORDS)
_NON_RETAIL_VARIANT_RE = re.compile(r"\b(?:corporate|wholesale|kkreate)\b", re.I)


def is_non_bean_format(text: str) -> bool:
    """Return whether text identifies drip bags, capsules, instant, etc."""
    return bool(_FORMAT_RE.search(text or ""))


def is_non_retail_variant(text: str) -> bool:
    """Return whether a variant is reserved for a non-public pricing channel."""
    return bool(_NON_RETAIL_VARIANT_RE.search(text or ""))


def is_coffee_product(title: str, context: str = "", *, product_type=None,
                      tags="", strict_beans: bool = True) -> bool:
    """Return True if a product is roasted coffee (whole bean / ground).

    Title-first classification; see the module comment above for the hard vs
    soft exclusion model. `context` (description/tags) only ever rescues a
    signal-less title, never overrides an exclusion.
    """
    t = (title or "").lower().strip()
    if not t:
        return False

    # 1. Hard exclusions — outright reject.
    if _HARD_RE.search(t) or _LIQUID_VOL_RE.search(t):
        return False
    if strict_beans and is_non_bean_format(t):
        return False

    # Platform category/product-type metadata is authoritative for explicit
    # non-bean categories such as Drinks. A drink can have an origin or the
    # word coffee in its title, so check this before title signals rescue it.
    ptype = (product_type or "").lower().strip()
    tag_text = tags.lower() if isinstance(tags, str) else " ".join(tags).lower()
    if any(m in ptype for m in NON_COFFEE_MARKERS):
        return False
    # Explicit Drinks/Beverage category tags are definitive. Other noisy tags
    # (for example "grinder recommended" on real beans) are evaluated only
    # after strong title signals below.
    if re.search(r"\b(?:drinks?|beverages?)\b", tag_text):
        return False

    # 2. Signals. A real origin (or explicit bean term) is STRONG; "blend" is
    #    only weak — it must not rescue a soft-exclude, or an oat-milk / matcha
    #    "Barista Blend" would sail through. guess_origin returns "Blend" for any
    #    blend, so exclude that value from the strong test.
    origin = guess_origin(title)
    has_strong = _has_kw(t, STRONG_COFFEE_KEYWORDS) or (bool(origin) and origin != "Blend")
    has_weak = _has_kw(t, WEAK_COFFEE_KEYWORDS)

    # 3. Soft exclusions — a flavour/drink word needs a strong bean signal to
    #    survive ("Colombia Milk Chocolate" via its origin; "Hot Chocolate" /
    #    "Cold Brew Black" do not).
    if _SOFT_RE.search(t):
        return bool(has_strong)

    # 4. A strong title signal (real origin / bean term) is trusted outright,
    #    even over a noisy category tag ("Ethiopia Guji" tagged "grinder").
    if has_strong:
        return True

    # 5. No strong signal: a non-coffee product_type or category tag rejects.
    #    This catches resold gear, teas and food shelved under a non-coffee
    #    category with no keyword in the title ("Ceado Hoop", "De'Longhi ...").
    if tag_text and any(m in tag_text for m in NON_COFFEE_MARKERS):
        return False
    # 6. Positive product_type (e.g. Shopify "Coffee"), then a weak title keyword.
    if ptype in COFFEE_PRODUCT_TYPES:
        return True
    if has_weak:
        return True

    # 7. Nothing in the title — let the description/tags rescue it.
    hay = f"{(context or '').lower()} {tag_text}"
    return _has_kw(hay, STRONG_COFFEE_KEYWORDS + WEAK_COFFEE_KEYWORDS)


def _has_kw(text: str, keywords) -> bool:
    return any(kw in text for kw in keywords)


def extract_shopify_coffees(products: list[dict], *, per_variant: bool = True,
                            skip_unavailable: bool = False,
                            strict_beans: bool = True) -> list[dict]:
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

        # Single shared coffee gate (title-first; uses product_type + tags).
        if not is_coffee_product(title, f"{tags} {body}",
                                 product_type=product_type, tags=tags,
                                 strict_beans=strict_beans):
            continue

        # Convert the product description to readable text before extracting
        # labeled fields. Shopify themes often split labels and values across
        # HTML elements, which makes regexes against raw HTML unreliable.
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
            variant_title = str(v.get("title", ""))
            if is_non_retail_variant(variant_title):
                continue
            # A bean product can expose a non-bean format as one of its
            # variants (Homeground's Vanta/Glow In The Dark include a Drip Bag
            # alongside 250g/500g/1kg). Apply the format gate at both levels.
            if strict_beans and is_non_bean_format(variant_title):
                continue
            price = parse_price(str(v.get("price", ""))) or parse_price(title)
            # Shopify's `grams` is sometimes the shipping/packed weight. A
            # named customer-facing Weight/Size option is authoritative and
            # can contain multipacks or unitless sibling values.
            weight, has_weight_option = _shopify_variant_weight(prod, v)
            if not weight:
                weight = _parse_pack_weight(v.get("title", ""))
            weight_grams = v.get("grams", 0)
            if not weight and weight_grams and weight_grams > 0:
                if weight_grams % 1000 == 0:
                    weight = f"{weight_grams // 1000}kg"
                else:
                    weight = f"{weight_grams}g"
            if not weight and not has_weight_option:
                weight = parse_weight(title) or parse_weight(body_text)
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
