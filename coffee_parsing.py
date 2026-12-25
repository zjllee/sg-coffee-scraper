#!/usr/bin/env python3
"""Shared parsing and product normalisation for the coffee catalogue."""

from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from fetcher import clean_url


_WEIGHT_RE = re.compile(
    r"(?<![\w.])(?:(\d+)\s*[x×]\s*)?(\d+(?:\.\d+)?)\s*"
    r"(kilograms?|kgs?|grams?|gms?|gr|g|ounces?|oz|pounds?|lbs?)\b",
    re.I,
)
_NET_WEIGHT_RE = re.compile(
    r"\b(?:net\s*(?:weight|wt\.?)|bag (?:weight|size)|pack (?:weight|size)|packing(?: size)?|packaging|"
    r"(?<!shipping )(?<!gross )weight)\s*[:;=–-]\s*"
    r"([^\n]{1,60})|\b(?:each bag contains|net content|available(?: only)? in)\s*:?\s*([^\n]{1,60})", re.I,
)
_WEIGHT_RANGE_RE = re.compile(
    r"(?<![\w./-])\d+(?:\.\d+)?\s*(?:/|-|–|to)\s*\d+(?:\.\d+)?\s*(?:g(?:rams?|ms?|r)?|kg|oz|lbs?)\b",
    re.I,
)
_WEIGHT_UNITS = {
    "kilogram": "kg", "kg": "kg", "gram": "g", "gm": "g", "gr": "g", "g": "g",
    "ounce": "oz", "oz": "oz", "pound": "lb", "lb": "lb",
}
_UNIT_GRAMS = {"kg": Decimal(1000), "g": Decimal(1),
               "oz": Decimal("28.3495"), "lb": Decimal("453.592")}
_COMMON_BAGS = {100, 150, 200, 227, 250, 300, 340, 454, 500, 750, 1000, 2000}
_SAMPLE_RE = re.compile(r"\b(?:samples?|sampler|taster|trial|tasting)\b", re.I)


def _number(value):
    return format(value.normalize(), "f")


def parse_price(text: str) -> str | None:
    if not text:
        return None
    match = re.search(r'\$?\s*([\d,]+\.?\d*)', str(text))
    return f"${match.group(1)}" if match else None


CURRENCIES = "SGD|USD|AUD|NZD|HKD|EUR|GBP|MYR|IDR|JPY|KRW|CNY|TWD|THB|CAD|CHF"


def currency_code(value):
    code = str(value or "").upper().strip()
    return code if re.fullmatch(r"[A-Z]{3}", code) else None


def price_currency(text):
    text = str(text or "")
    match = re.search(rf"\b({CURRENCIES})(?=\s*\$?\s*\d)|(?<=\d)\s*({CURRENCIES})\b", text)
    if match:
        return match.group(1) or match.group(2)
    for symbol, code in (("US$", "USD"), ("HK$", "HKD"), ("AU$", "AUD"),
                         ("A$", "AUD"), ("S$", "SGD"), ("€", "EUR"), ("£", "GBP")):
        if symbol in text:
            return code
    return None


def minor_amount(raw, exponent=2):
    if raw in (None, ""):
        return None
    return Decimal(str(raw)).scaleb(-int(exponent))


def _price_label(amount, currency):
    prefix = "$" if currency in (None, "SGD") else f"{currency} "
    return f"{prefix}{amount:.2f}"


def _amount(raw):
    if isinstance(raw, (Decimal, int, float)) and not isinstance(raw, bool):
        text = str(raw)
    else:
        text = str(raw or "").strip()
        text = re.sub(r"^(?:[A-Z]{1,3}\s*\$|[A-Z]{3}\s+|[$€£])\s*", "", text)
        text = re.sub(r"\s+[A-Z]{3}$", "", text)
    try:
        amount = Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount > 0 else None


def _plain_multipacks(text):
    """Rewrite "2 bags of 250g", "20pkt x 500g" and "250g x 2 bags" as "2 x 250g"."""
    text = re.sub(r"(\d+)\s*(?:packets?|pkts?|packs?|bags?|box(?:es)?|tins?)\s*(?:of|x|×)\s*(?=\d)",
                  r"\1 x ", text, flags=re.I)
    return re.sub(r"(?<![\w.])(\d+(?:\.\d+)?\s*(?:kgs?|g|gr|gms?|grams?|oz|lbs?))\s*[x×]\s*(\d+)\s*(?:packets?|pkts?|packs?|bags?|tins?)?\b(?!\s*(?:gr?|kgs?|gms?|grams?|oz|lbs?)\b)",
                  r"\2 x \1", text, flags=re.I)


def parse_weight(text: str) -> str | None:
    text = _plain_multipacks(str(text or ""))
    text = re.sub(r"([A-Za-z]\s+)\d{1,2}\s+[-–]\s+(?=\d)", r"\1", text)  # "Lot 4 - 200g" is not a range
    if _WEIGHT_RANGE_RE.search(text):
        return None
    weights = {}  # grams -> label, so "1kg (1000g)" counts as one size
    for count, amount, unit in _WEIGHT_RE.findall(text):
        size = int(count or 1) * Decimal(amount)
        if size > 0:
            unit = _WEIGHT_UNITS[unit.lower().rstrip("s")]
            weights.setdefault(size * _UNIT_GRAMS[unit], _number(size) + unit)
    return next(iter(weights.values())) if len(weights) == 1 else None


def weight_in_grams(weight):
    match = _WEIGHT_RE.fullmatch(weight or "")
    if match:
        return Decimal(match[2]) * _UNIT_GRAMS[match[3].lower()]
    return None


def product_weight(option_text, title, description, shipping_grams=None):
    for text in (option_text, title):
        weight = parse_weight(text)
        if weight or _WEIGHT_RE.search(text or ""):
            return weight
    # Some descriptions run the label into the previous word: "LavenderWeight: 200 Grams".
    description = re.sub(r"(?<=[a-z])(?=Weight\s*:)", "\n", description or "")
    explicit = []
    for first, second in _NET_WEIGHT_RE.findall(description or ""):
        label = _plain_multipacks(first or second)
        match = _WEIGHT_RE.match(label)
        if match:
            following = label[match.end():]
            if re.match(r"\s*(?:/|,|&|or\b|and\b|to\b|–|-)\s*\d", following, re.I):
                return None
            explicit.append(match[0])
    explicit += re.findall(r"\b\d+\s?g(?= packs?\s*(?:[.\n]|$))", description, re.I)
    standalone = [part.strip() for part in re.split(r"\n|\.(?:\s|$)", description)
                  if _WEIGHT_RE.fullmatch(part.strip())
                  and (weight_in_grams(parse_weight(part)) or 0) >= 50]
    if explicit or standalone:
        weights = {parse_weight(label) for label in explicit + standalone}
        return next(iter(weights)) if len(weights) == 1 else None
    if (isinstance(shipping_grams, (int, float)) and shipping_grams in _COMMON_BAGS
            and not (_SAMPLE_RE.search(title) or _SOFT_RE.search(title)
                     or _FORMAT_RE.search(title) or _DRINK_RE.search(title))):
        return "1kg" if shipping_grams == 1000 else f"{int(shipping_grams)}g"
    return None


def compute_price_per_100g(price: str | None, weight: str | None, currency=None) -> str | None:
    amount = _amount(price)
    grams = weight_in_grams(weight)
    if amount is None or not grams:
        return None
    return _price_label(amount * 100 / grams, currency or price_currency(price))


def sanitize_price_fields(price, weight, currency=None):
    amount = _amount(price)
    if amount is None:
        return None, None
    per100 = compute_price_per_100g(amount, weight, currency)
    if per100 and currency in (None, "SGD") and not Decimal("0.50") <= _amount(per100) <= 1000:
        per100 = None
    return _price_label(amount, currency), per100


GST = Decimal("0.09")
GST_NOTE = "prices include 9% GST, which this shop adds at checkout"


def add_gst(row):
    """Return the row with GST added, for shops that list prices without it."""
    amount = _amount(row["price"])
    if amount is None or row.get("currency") not in (None, "SGD"):
        return row
    price, per100 = sanitize_price_fields(amount * (1 + GST), row["weight"], row.get("currency"))
    return {**row, "price": price, "price_per_100g": per100}


def product_url(base, link):
    if not isinstance(link, str) or not link.strip():
        return None
    url = urljoin(base, link.strip())
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    return clean_url(url)


def stock_value(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.rsplit("/", 1)[-1].lower()
        if value in {"instock", "in_stock", "in stock", "limitedavailability", "preorder"}:
            return True
        if value in {"outofstock", "out_of_stock", "out of stock", "soldout", "discontinued"}:
            return False
    return None


def option_text(options):
    if isinstance(options, dict):
        return " / ".join(option_text(value) for value in options.values())
    if isinstance(options, list):
        return " / ".join(option_text(value) for value in options)
    if isinstance(options, str):
        return options
    return ""


def make_record(name, price_raw, weight_raw, context_text, *, product_type=None,
                tags="", categories="", strict_beans=True, base="", url=None,
                available=None, currency=None, shipping_grams=None, option_names="",
                variant_label=None, size_options=None):
    name = (name or "").strip()
    if not is_coffee_product(name, context_text, product_type=product_type, tags=tags,
                             categories=categories, strict_beans=strict_beans):
        return None
    option_values = weight_raw or ""
    if _PREPAID_RE.search(option_values):
        return None
    if any(_GREEN_FORM_RE.fullmatch(part.strip()) for part in re.split(r"[/,:]", option_values)) or is_green_coffee(context_text):
        return None
    non_bean_option = bool(_FORMAT_RE.search(option_values))
    if strict_beans and non_bean_option:
        return None
    if _MERCH_OPTION_RE.search(option_values) or TRADE_ONLY_RE.search(option_values):
        return None
    drink_options = _DRINK_OPTIONS_RE.search(option_names) and not parse_weight(option_values)
    if (drink_options or _SINGLE_DOSE_RE.search(option_values)
            or _LIQUID_VOL_RE.search(option_values)
            or re.search(r"\b(?:iced|(?:hot|ice) filter|(?:single|double) shot)\b", option_values, re.I)
            or re.search(r"\b(?:served (?:hot|iced|double ristretto)|for events only|espresso shot\s*\+\s*water)\b",
                         context_text, re.I)):
        return None
    weight_options = size_options or option_values
    weight = (parse_weight(weight_options) if non_bean_option else
              product_weight(weight_options, name, context_text, shipping_grams))
    weight = _times_packs(weight, option_values)
    kind = (product_type or "").lower().strip()
    listed_as_coffee = kind in COFFEE_PRODUCT_TYPES or in_coffee_category(categories)
    # A passing mention of coffee in the description is not enough on its own.
    confirmed = (listed_as_coffee or _STRONG_RE.search(name) or guess_origin(name)
                 or re.search(r"\broast(?:ed)?\b", name, re.I)
                 or (weight and _WEAK_RE.search(name)))
    currency = currency_code(currency) or price_currency(price_raw)
    price, per100 = sanitize_price_fields(price_raw, weight, currency)
    if not weight and not non_bean_option and not _FORMAT_RE.search(name):
        amount = _amount(price)
        has_bean_signal = has_bean_title(name)
        if (_CAFE_TITLE_RE.search(name)
                or (amount and currency == "SGD" and amount < 5 and not has_bean_signal)
                or (amount and amount > 200)  # a machine, not a bag of unstated size
                or (re.match(r"^filter\s*[-–]", name, re.I) and not product_type
                    and not _STRONG_RE.search(context_text))):
            return None
    if (re.search(r"\b(?:espresso|coffee) grounds\b", name, re.I)
            and price and currency == "SGD" and _amount(price) < 5):
        return None
    if weight and per100 is None and price and currency in (None, "SGD"):
        # Implausible unit prices are weak evidence for an inferred bag size.
        if _amount(price) * 100 / weight_in_grams(weight) < Decimal("0.50"):
            return None
        weight = None
    search_text = f"{name} {context_text}"
    return {
        "name": (f"{name} — {variant_label}" if variant_label else name)[:150],
        "origin": guess_origin(variant_label or "") or guess_origin(name, context_text),
        "process": guess_process(search_text),
        "tasting_notes": extract_tasting_notes(search_text),
        "roast_level": guess_roast_level(variant_label or "") or guess_roast_level(search_text),
        "price": price,
        "weight": weight,
        "price_per_100g": per100,
        "url": product_url(base, url),
        "available": stock_value(available),
        "currency": currency,
        **({} if confirmed else {"unconfirmed": True}),
    }


def confirmed_beans(records, beans_only=False):
    """Drop rows without evidence of being beans, unless the shop sells only beans."""
    kept = [r for r in records if beans_only or not r.get("unconfirmed")]
    return [{k: v for k, v in r.items() if k != "unconfirmed"} for r in kept]


def tidy_size(name, value):
    """Read sizes written as "300", "1k" or "150 x 2 kinds" under a Weight or Size option."""
    text = str(value or "").strip()
    if not re.search(r"\b(?:weight|size)\b", name or "", re.I):
        return value
    text = re.sub(r"^(\d{2,4})\s*x\s*(\d)\b(?!\s*k?g).*", r"\2 x \1g", text, flags=re.I)
    if re.fullmatch(r"\d{3,4}", text):
        return text + "g"
    return re.sub(r"^(\d+)k$", r"\1kg", text, flags=re.I)


def _times_packs(weight, option_values):
    """Multiply the bag size by a separate "2-Pack" option."""
    packs = re.search(r"(?:^|/)\s*(\d{1,2})[\s-]*packs?\s*(?:/|$)", option_values, re.I)
    match = _WEIGHT_RE.fullmatch(weight or "")
    if not packs or not match:
        return weight
    return _number(int(packs[1]) * Decimal(match[2])) + match[3]


def product_variant_label(options):
    """Keep variants for different coffees or roast profiles visible."""
    labels = []
    for name, value in options.items():
        name, value = name.strip(), str(value or "")
        if re.fullmatch(r"roast(?: profile)?|flavou?r|origin|process", name, re.I):
            labels.append(value)
        elif (re.fullmatch(r"options?|types?|variants?|single origins?|coffees?|beans?|blends?", name, re.I)
                and (guess_origin(value) or re.search(r"\bdecaf\b", value, re.I))):
            # Multi-brand shops list a roaster as the product and its coffees as options.
            labels.append(re.sub(r"\s*\(?\b\d+(?:\.\d+)?\s*(?:kg|g|oz)\b\)?\s*$", "", value, flags=re.I))
    return " / ".join(label for label in labels if label)


def dedupe_variants(records):
    merged = {}
    for record in records:
        if record is None:
            continue
        weight = record["weight"]
        key = (record["url"], record["name"], record["price"],
               weight_in_grams(weight), record["currency"])
        previous = merged.setdefault(key, record)
        if previous is not record:
            stock = (previous["available"], record["available"])
            previous["available"] = True if True in stock else False if stock == (False, False) else None
    return _cheapest_grind(_drop_unpriced_sizes(list(merged.values())))


def _cheapest_grind(records):
    """Keep one price a bag size: the lowest in stock. Some shops charge extra for grinding."""
    best = {}
    for index, record in enumerate(records):
        amount = _amount(record["price"])
        if not record["weight"] or amount is None:
            best[index] = record
            continue
        key = record["url"], record["name"], record["weight"]
        rank = record["available"] is False, amount
        if key not in best or rank < best[key][0]:
            best[key] = rank, record
    chosen = {id(value[1]) if isinstance(value, tuple) else id(value) for value in best.values()}
    return [record for record in records if id(record) in chosen]


def _drop_unpriced_sizes(records):
    """Drop unpriced rows of a priced coffee, and a bigger bag that costs no more than a smaller one.

    Shops leave a default price on options they forgot to price, which would
    otherwise win Best Value.
    """
    smallest = {}
    sized = [(r, weight_in_grams(r["weight"]), _amount(r["price"])) for r in records]
    for record, grams, price in sized:
        if grams and price:
            smallest.setdefault((record["url"], record["name"]), []).append((grams, price))
    priced = {(r["url"], r["name"]) for r, _, price in sized if price}
    return [record for record, grams, price in sized
            if (price or (record["url"], record["name"]) not in priced)
            and not (grams and price and any(
                g < grams and p >= price for g, p in smallest[record["url"], record["name"]]))]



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


def guess_origin(title: str, description: str = "") -> str | None:
    origins = [
        "Ethiopia", "Kenya", "Colombia", "Brazil", "Guatemala", "Costa Rica",
        "Honduras", "El Salvador", "Panama", "Peru", "Mexico", "Rwanda",
        "Burundi", "Tanzania", "Uganda", "DRC", "Congo", "Indonesia",
        "Sumatra", "Java", "Sulawesi", "Papua New Guinea", "India",
        "Vietnam", "Myanmar", "Laos", "Thailand", "China", "Yunnan",
        "Yemen", "Nepal", "Bolivia", "Ecuador", "Nicaragua", "Haiti",
        "Jamaica", "Hawaii", "Malawi", "Zambia", "Zimbabwe",
    ]
    pattern = r"\b(?:" + "|".join(origins) + r"|blend)\b"
    for text in (title, description):
        text = re.sub(r"\bBrasil\b", "Brazil", text or "", flags=re.I)
        match = re.search(pattern, text, re.I)
        if match:
            return next((origin for origin in origins if origin.lower() == match[0].lower()), "Blend")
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
    "descaling", "descaler", "cleaning tablet", "brush", "basket 58mm", "towel",
    # services / demos / non-coffee drinks-that-are-tea
    "book a demo", "pu'er", "puer", "tieguanyin",
    "da hong pao", "tinned",
    # merch / apparel / other goods
    "t-shirt", "tshirt", "tee shirt", "shirt", "tee", "cotton tee",
    "sweatshirt", "crewneck", "hoodie", "long sleeve", "tote", "beanie",
    "sticker", "poster", "notebook", "keychain", "enamel pin", "badge",
    "candle", "tape", "apparel", "merch", "packaging", "socks", "magazine",
    "resealable", "coffee bag", "kraft bag", "empty bag", "bowl",
    # prepared food
    "grain bowl", "teriyaki", "tofu", "sandwich", "salad", "smoked salmon",
    # alt-milk / dairy grocery (never beans; "milk" alone stays a soft word
    # so tasting notes like "Milk Chocolate" survive)
    "oat milk", "almond milk", "soy milk", "condensed milk", "milk powder",
    # services / non-products
    "gift card", "giftcard", "e-gift", "voucher", "subscription",
    "masterclass", "workshop", "class", "course", "cupping", "ticket",
    "event", "rental", "donation", "auto renew", "auto-renew",
    # ready-to-drink / bottled beverages & non-coffee drinks
    "bottled", "canned", "ready to drink", "ready-to-drink", "beverage",
    "chilled", "hojicha", "houjicha", "chai", "masala", "green coffee", "green beans",
    "unroasted", "espresso machine", "shot glass", "non coffee", "non-coffee",
    "milkshake", "nitro brew", "handbook", "book", "basket", "puck screen",
    # machine care, parts and services
    "detergent", "cleaner", "espresso clean", "grease", "softener", "burr", "filter holder",
    "coffee machine", "water dispenser", "warranty", "courier",
    # bakery and other drinks
    "doughnut", "cruffin", "escargot", "shortbread", "tea bag", "tea blend", "body scrub", "storage jar",
    "cocoa powder", "totebag", "subscribe", "analyzer", "analyser", "lighttells", "greem beans", "custom blend",
]

# Beans are sold by weight (g/kg); a liquid volume in the title means milk,
# syrup or a bottled drink, never whole beans.
_LIQUID_VOL_RE = re.compile(r"\b\d+\s?(?:ml|l)\b", re.I)

# Excluded only in strict-beans mode (kept when keep_formats=True).
NON_BEAN_FORMAT_KEYWORDS = [
    "drip bag", "drip bags", "drip pack", "drip coffee bag", "capsule",
    "pod", "coffee pod", "nespresso", "sachet", "instant", "soluble",
    "freeze dried", "freeze-dried", "steeped", "steep bag", "dripbag", "coffeepod",
    "drip coffee", "drip filter coffee", "pour-over bag", "pour over bag", "pourover bag",
]

# Flavour / beverage words that double as standalone products. These drop a
# product only when the title has no coffee signal (see is_coffee_product).
SOFT_EXCLUDE_KEYWORDS = [
    "chocolate", "cocoa", "matcha", "tea", "milk", "honey", "syrup",
    "cookie", "biscuit", "cake", "pastry", "granola", "cold brew",
    "iced", "latte", "mocha", "cappuccino", "americano", "flat white",
    # prepared cafe drinks (a real origin in the title still rescues these)
    "long black", "macchiato", "cortado", "piccolo", "babycino", "affogato",
    "cascara", "craft cola", "earl grey", "oolong", "cotton",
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
    "pastry", "bakery", "bakes", "hardware", "vessel", "machine", "grinder",
    "glassware", "tableware", "cleaning", "magazine", "seafood", "snack",
    "homeware", "furniture", "stationery", "refractomet",
)

# Strong = enough to keep a product even past a soft-exclude word.
STRONG_COFFEE_KEYWORDS = [
    "beans", "single origin", "single-origin", "whole bean", "decaf",
    "geisha", "gesha", "arabica", "robusta",
]
# Weak = keep only when no soft-exclude word is present.
WEAK_COFFEE_KEYWORDS = ["coffee", "roast", "blend", "espresso"]


def _compile_wordset(keywords) -> re.Pattern:
    """Whole-word alternation regex so short tokens don't match inside words
    ('class' must not fire on 'Classic') while still catching plurals
    ('capsule' -> 'Capsules', 'workshop' -> 'Workshops', 'class' -> 'Classes')."""
    return re.compile(
        "|".join(r"\b" + re.escape(k) + r"(?:es|s)?\b" for k in keywords), re.I)


# Model names without a clear product noun can indicate equipment. Give
# structured coffee data and explicit bean titles priority over these names.
_GEAR_BRANDS = [
    "breville", "ceado", "eureka", "astoria", "porlex", "difluid",
    "notneutral", "timemore", "hario", "comandante", "1zpresso", "kinu",
    "acaia", "wacaco", "mazzer", "niche", "la marzocco", "rocket espresso",
    "gaggia", "rancilio", "kruve", "varia", "brewista", "flair", "lelit",
    "df64", "kingrinder", "loveramics", "kalita", "moccamaster", "fellow",
    "de'longhi", "delonghi", "mhw", "conti", "markibar",
]
_GEAR_BRAND_RE = _compile_wordset(_GEAR_BRANDS)
_HARD_RE = _compile_wordset(HARD_EXCLUDE_KEYWORDS)
_FORMAT_RE = _compile_wordset(NON_BEAN_FORMAT_KEYWORDS)
_SOFT_RE = _compile_wordset(SOFT_EXCLUDE_KEYWORDS)
_STRONG_RE = _compile_wordset(STRONG_COFFEE_KEYWORDS)
_WEAK_RE = _compile_wordset(WEAK_COFFEE_KEYWORDS)


_DRINK_RE = re.compile(
    r"\b(?:long black|flat white|babycino|cold brew|iced|latte|macchiato|"
    r"cappuccino|americano|cortado|piccolo|affogato|mocha)\b", re.I,
)
_PLACEHOLDER_RE = re.compile(
    r"\b(?:test(?:ing)? (?:product|item|order)|dummy|placeholder|"
    r"wholesale|custom (?:order|invoice|listing|product|price|payment))\b|^\s*custom\s*:"
    r"|^\s*test\s*(?:\d+|coffee)?\s*$|\(in-?store\)|\bsame-day delivery\b|\d%\s*cocoa\b"
    r"|\bdisplay unit\b|\bcustomer.s listing\b", re.I,
)
TRADE_ONLY_RE = re.compile(r"\b(?:wholesale|corporate)\b", re.I)
_MERCH_OPTION_RE = re.compile(r"\b(?:tote bag|mug|nalgene|t-?shirt|tumbler)\b", re.I)
# Prepaid deliveries, such as WooCommerce's "Duration: 6 X".
_PREPAID_RE = re.compile(r"\bduration:\s*\d+\s*x\b|\bsubscri(?:be|ption)\b|\bprepaid\b", re.I)
_CAFE_TITLE_RE = re.compile(
    r"^\s*(?:coffee based|hand brew(?:ed)?(?: filter)?(?: coffee)?|"
    r"(?:\+\s*)?(?:(?:single|double|premium) )?espresso|"
    r"(?:[\w-]+\s+){0,2}(?:normal|premium) filter|scw filter)\s*[!]*\s*$", re.I,
)
_DRINK_OPTIONS_RE = re.compile(
    r"\b(?:non.coffee type|coffee type|milk(?: type)?|ice level|sugar level|shots?|temperature)\b",
    re.I,
)
_SINGLE_DOSE_RE = re.compile(r"\bsingle dose\b", re.I)
_GREEN_FORM_RE = re.compile(r"(?:raw|green|unroasted)(?:\s+(?:coffee|beans?))*", re.I)
_GREEN_DESCRIPTION_RE = re.compile(
    r"^(?:green coffee(?: beans?)?|raw (?:coffee|beans?)|unroasted(?: coffee| beans?)?)"
    r"\s*(?:[|:–-]|$)|\b(?:sold|supplied|ships?|available)\s+(?:as\s+)?"
    r"(?:green coffee|raw (?:coffee|beans?)|unroasted)\b|"
    r"\b(?:these|our|the)\s+(?:coffee\s+)?beans?\s+(?:are|is)\s+(?:sold\s+)?unroasted\b"
    r"|^these are (?:green|raw|unroasted) (?:coffee(?: beans?)?|beans?)\b",
    re.I,
)
_DRINK_TITLE_RE = re.compile(
    r"\b(?:espresso|coffee)\s+(?:concentrate|traveller box)\b"
    r"|^\s*(?:espresso|coffee) (?:bar|traveller box)\s*$", re.I,
)


def is_green_coffee(description):
    return bool(_GREEN_DESCRIPTION_RE.search(description.strip()))


def in_coffee_category(categories):
    return bool(re.search(r"\b(?:coffee|beans?)\b", option_text(categories), re.I))


def has_bean_title(title):
    return bool(_STRONG_RE.search(title) or guess_origin(title)
                or re.search(r"\broasted coffee\b", title, re.I))


_ROASTER_RE = re.compile(
    r"\b(?:coffee|sample|drum|electric|gas) roasters?\b"
    r"|\broasters?\s+(?=[a-z]*\d)", re.I,
)


def is_coffee_product(title: str, context: str = "", *, product_type=None,
                      tags="", categories="", strict_beans: bool = True) -> bool:
    """Classify roasted coffee using its title and structured catalogue fields."""
    title = (title or "").strip()
    if not title:
        return False
    kind = (product_type or "").lower().strip()
    structured_coffee = kind in COFFEE_PRODUCT_TYPES
    # Phrases describing the experience of drinking a named blend can mention
    # a vessel without making the vessel the product being sold.
    title_without_vessel_phrase = (
        re.sub(r"\b(?:in|from) (?:a|the|your) (?:mug|cup)\b", "", title, flags=re.I)
        if structured_coffee and re.search(r"\bblend\b", title, re.I) else title
    )
    if (_HARD_RE.search(title_without_vessel_phrase)
            or any(pattern.search(title) for pattern in
                   (_LIQUID_VOL_RE, _PLACEHOLDER_RE, _ROASTER_RE, _DRINK_TITLE_RE))):
        return False
    if any(marker in kind for marker in NON_COFFEE_MARKERS):
        return False
    if re.search(r"\b(?:green beans|green coffee|unroasted|wholesale|drinks?|beverages?|"
                 r"test products?|custom orders?)\b", kind):
        return False
    category = option_text(categories).lower()
    if re.search(r"\b(?:coffee machines?|coffee makers?|coffee roasters?|espresso machines?|"
                 r"equipment|appliances|accessories|drinkware|green coffee|green beans|"
                 r"ready.to.drink|prepared drinks?)\b", category):
        return False

    tag_text = option_text(tags).lower()
    if strict_beans and (_FORMAT_RE.search(title) or _FORMAT_RE.search(kind)):
        return False

    strong = has_bean_title(title)
    if (re.search(r"\b(?:earl grey|oolong|matcha)\s*(?:tea|powder|blend|\d|$)", title, re.I)
            or (guess_origin(title) in (None, "Blend") and not re.search(r"\b(?:coffee|beans?)\b", title, re.I)
                and re.search(r"\b(?:(?:hot|drinking) chocolate|matcha)\b", title, re.I))):
        return False  # a tea or cocoa product, not a coffee with that tasting note
    blend = bool(re.search(r"\bblend\b", title, re.I))
    if _DRINK_RE.search(title) and not (blend or re.search(r"\bbeans?\b", title, re.I)
                                       or title.lower() == "mocha java"):
        return False
    if _GEAR_BRAND_RE.search(title) and not (strong or kind in COFFEE_PRODUCT_TYPES):
        return False
    if _SOFT_RE.search(title):
        return strong or blend or structured_coffee
    if strong:
        return True
    if any(marker in tag_text for marker in NON_COFFEE_MARKERS):
        return False
    if kind in COFFEE_PRODUCT_TYPES or _WEAK_RE.search(title) or in_coffee_category(categories):
        return True
    haystack = f"{context or ''} {tag_text}"
    return bool(_STRONG_RE.search(haystack) or _WEAK_RE.search(haystack))



def extract_shopify_coffees(products: list[dict], *, per_variant: bool = True,
                            skip_unavailable: bool = False, strict_beans: bool = True,
                            base: str = "", currency: str | None = None) -> list[dict]:
    """Read Shopify's legacy products.json when the Storefront Catalog is unavailable."""
    coffees = []
    for product in products:
        title = product.get("title", "")
        body = product.get("body_html") or ""
        description = BeautifulSoup(body, "lxml").get_text(" ", strip=True) if body else ""
        variants = product.get("variants") or [{}]
        if not per_variant:
            variants = variants[:1]
        link = product.get("url")
        if not link and product.get("handle"):
            link = f"/products/{product['handle']}"
        coffees.extend(dedupe_variants(
            make_record(
                title, variant.get("price"), option_text([
                    variant.get("options"), variant.get("option1"), variant.get("option2"),
                    variant.get("option3"),
                ]).strip(" /") or variant.get("title"), description,
                product_type=product.get("product_type"), tags=product.get("tags") or "",
                strict_beans=strict_beans, base=base, url=link,
                available=variant.get("available"),
                currency=variant.get("currency") or product.get("currency") or currency,
                shipping_grams=variant.get("grams"),
                option_names=option_text([o.get("name") for o in product.get("options") or []
                                          if isinstance(o, dict)]),
                variant_label=product_variant_label({
                    o.get("name", ""): variant.get(f"option{index}")
                    for index, o in enumerate(product.get("options") or [], 1) if isinstance(o, dict)
                }),
            )
            for variant in variants if not (skip_unavailable and variant.get("available") is False)
        ))
    return coffees

