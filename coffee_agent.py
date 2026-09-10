#!/usr/bin/env python3
"""
Scrape Singapore coffee roaster websites and extract bean offerings using Claude API.

1. Fetch each roaster's collection page (+ pagination).
2. For Shopify sites, also try /products.json for richer data.
3. Pass scraped text to Claude API to extract structured coffee data.
4. Save results to roaster_data.json and generate coffee_report.html.
"""

import argparse
from difflib import SequenceMatcher
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from coffee_parsing import (
    is_coffee_product,
    is_non_bean_format,
    shopify_products_endpoint,
)
from http_cache import HttpCache
from llm_providers import LLMError, LLMProvider, get_provider
from local_extractor import extract_roaster_local

load_dotenv()

# Roaster list lives in roasters.json (single source of truth).
BOOKMARKS = json.loads(
    (Path(__file__).parent / "roasters.json").read_text(encoding="utf-8")
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

TIMEOUT = 20
PAGE_CHAR_LIMIT = 15_000  # per-page text cap sent to Claude
LLM_BATCH_CHAR_LIMIT = int(os.environ.get("LLM_BATCH_CHAR_LIMIT", 18_000))

EXTRACTION_PROMPT = """You are extracting current roasted coffee-bean listings from website content.

The input can contain Shopify product blocks, WooCommerce text, or ordinary HTML
page text. Treat each explicitly marked PRODUCT START/PRODUCT END block as one
product. Do not copy facts from navigation, footer text, articles, or recommended
products into the current product.

EVIDENCE RULES:
- Extract ONLY roasted coffee beans sold whole or ground. Exclude drinks, bottled
  or canned coffee, drip bags, capsules, instant coffee, subscriptions, equipment,
  cleaners, presses, accessories, merchandise, food, gift cards, services, and
  products explicitly marked as in-store-only or unavailable for online purchase.
- Use only information explicitly stated for that product. Never guess or infer a
  field from general coffee knowledge, the roaster, another product, or a country
  mentioned only in background/navigation/recommendations. Use null when evidence
  is absent or ambiguous.
- origin: capture the stated coffee-growing country or countries. For a blend,
  include every explicitly identified component origin, comma-separated. Do not
  reduce a multi-origin blend to one country.
- process: capture explicit production processes such as Washed, Natural, Honey,
  Anaerobic, or Wet Hulled. For a blend with different component processes, retain
  all explicitly stated processes. Do not infer process from origin or flavour.
- roast_level: return Light, Medium Light, Medium, Medium Dark, Dark, or Omni only
  when the page explicitly calls it a roast level/profile. "Espresso" and "Filter"
  usually describe brewing intent, not roast level. Flavour phrases such as "dark
  chocolate" are not roast evidence.
- tasting_notes: look throughout the product's own description for sensory/flavour
  language, not only a field labeled "Tasting Notes". Recognize wording such as
  "notes of", "we are picking up", "delivers", "expect", "reminds us of",
  "reminiscent of", "flavours/aromas of", "cup profile", and concise unlabeled
  flavour lists such as "Cherry. Hazelnut Praline. Chocolate." Return only the
  flavour descriptors, preserving their meaning; omit surrounding marketing prose.
- Variants: create one entry for every distinct customer-facing bag size and price.
  Deduplicate grind choices that have the same size and price. Prefer visible size
  options or variant titles (for example 300g or 1kg). A value labeled "Shopify
  packed grams" may include packaging and must not be used as the bag weight when
  a customer-facing size is available.
- Calculate price_per_100g as price / weight_in_grams * 100, formatted "$X.XX".
  Otherwise return null.
- All fields except name may be null. Accuracy is more important than filling every
  field.
- Return raw JSON only, with no markdown fences, commentary, or extra keys.

Return a JSON object with this exact shape:
{
  "coffees": [
    {
      "name": "Ethiopia Yirgacheffe",
      "origin": "Ethiopia",
      "process": "Washed",
      "tasting_notes": "Blueberry, jasmine, lemon",
      "roast_level": "Light",
      "price": "$28",
      "weight": "200g",
      "price_per_100g": "$14.00"
    }
  ],
  "summary": "One sentence about what this roaster offers or what stands out."
}

Here is the website content to extract from:

"""


# ---------- Web fetching ----------

def get_base_url(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def fetch_page(url: str, session: requests.Session) -> str | None:
    """Fetch a single page and return cleaned text, or None on failure."""
    try:
        resp = session.get(url, headers=HEADERS, timeout=TIMEOUT)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")
        for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
            tag.decompose()
        return soup.get_text(" ", strip=True)
    except requests.RequestException as e:
        print(f"    Error fetching {url}: {e}")
        return None


def _is_likely_coffee(product: dict) -> bool:
    """Pre-filter for the LLM path: True if a Shopify product is likely coffee.

    Delegates to the shared title-first classifier so both the local and LLM
    paths agree on what counts as coffee.
    """
    tags = product.get("tags", [])
    tags_str = " ".join(tags) if isinstance(tags, list) else str(tags)
    body = product.get("body_html", "") or ""
    return is_coffee_product(
        product.get("title", ""),
        f"{tags_str} {body}",
        product_type=product.get("product_type"),
        tags=tags_str,
    )


def fetch_shopify_json(shop_url: str, session: requests.Session) -> str | None:
    """Try Shopify JSON and return products from the requested collection."""
    base_url = get_base_url(shop_url)
    endpoint = shopify_products_endpoint(shop_url)
    products = []
    for page in range(1, 6):
        url = f"{endpoint}?limit=250&page={page}"
        try:
            resp = session.get(url, headers=HEADERS, timeout=TIMEOUT)
            if resp.status_code != 200:
                return None if page == 1 else _format_shopify_products(products)
            data = resp.json()
            batch = data.get("products", [])
            if not batch:
                break
            products.extend(batch)
        except Exception:
            return None if page == 1 else _format_shopify_products(products)

    # Pre-filter to likely coffee products before sending to Claude
    filtered = [p for p in products if _is_likely_coffee(p)]
    if products and not filtered:
        # If filtering removed everything, send all (let Claude decide)
        filtered = products
    elif products:
        print(f"    Pre-filtered: {len(products)} -> {len(filtered)} likely coffee products")

    # Collection JSON often omits the rich product description. Enrich each
    # Shopify product from its product JSON endpoint so the LLM sees fields
    # such as Nylon's Processing and Tasting Notes sections.
    for product in filtered:
        handle = product.get("handle")
        if not handle:
            continue
        try:
            detail = session.get(
                f"{base_url}/products/{handle}.js",
                headers=HEADERS,
                timeout=TIMEOUT,
            )
            if detail.status_code == 200:
                detail_product = detail.json()
                description = (detail_product.get("body_html")
                               or detail_product.get("description"))
                if description:
                    product["body_html"] = description
                # /products/{handle}.js commonly expresses prices in cents,
                # unlike /products.json. Preserve the collection variants when
                # available so the LLM receives correctly scaled prices.
                if detail_product.get("variants") and not product.get("variants"):
                    product["variants"] = detail_product["variants"]

            # Some themes render important metafields (for example Nylon's
            # Processing and Tasting Notes) only on the product page rather
            # than in either Shopify JSON response.
            page = session.get(
                f"{base_url}/products/{handle}",
                headers=HEADERS,
                timeout=TIMEOUT,
            )
            if page.status_code == 200:
                soup = BeautifulSoup(page.text, "lxml")
                main = soup.find("main") or soup.body
                if main:
                    page_text = main.get_text(" ", strip=True)
                    if page_text:
                        current = product.get("body_html", "") or ""
                        product["body_html"] = f"{current} {page_text[:5000]}"
        except Exception:
            continue

    return _format_shopify_products(filtered) if filtered else None


def _format_shopify_products(products: list[dict]) -> str:
    """Convert Shopify product JSON into a text summary suitable for Claude."""
    lines = []
    for p in products:
        title = p.get("title", "")
        product_type = p.get("product_type", "")
        tags = ", ".join(p.get("tags", [])) if isinstance(p.get("tags"), list) else str(p.get("tags", ""))
        body = p.get("body_html", "") or ""
        body_text = BeautifulSoup(body, "lxml").get_text(" ", strip=True) if body else ""
        # Keep enough of the product page to include structured sections such
        # as Tasting Notes and Processing. Complete product blocks are batched
        # below rather than truncating the whole catalogue.
        if len(body_text) > 2500:
            body_text = body_text[:2500] + "..."

        variants = p.get("variants", [])
        variant_lines = []
        for v in variants:
            vt = v.get("title", "")
            if is_non_bean_format(vt):
                continue
            price = v.get("price", "")
            grams = v.get("grams", 0)
            weight_str = f"{grams}g" if grams else ""
            variant_lines.append(
                f"  Variant: {vt} | Price: ${price} | Shopify packed grams: {weight_str}. "
                "Use the customer-facing variant size/title for weight."
            )

        lines.append(
            "=== PRODUCT START ===\n"
            f"  Product name: {title}\n"
            f"  Type: {product_type}\n"
            f"  Tags: {tags}\n"
            f"  Product page content: {body_text}\n"
            + "\n".join(variant_lines)
            + "\n=== PRODUCT END ==="
        )
    return "\n\n".join(lines)


def scrape_roaster_pages(url: str, session: requests.Session) -> tuple[str, int]:
    """
    Fetch a roaster's collection pages with pagination.
    Returns (combined_text, pages_fetched).
    """
    base_url = get_base_url(url)

    # Try Shopify JSON first — much richer data
    shopify_text = fetch_shopify_json(url, session)
    if shopify_text:
        return shopify_text, 1

    # Fallback: HTML scraping with pagination
    all_text = []
    pages_fetched = 0
    prev_text = None

    for page_num in range(1, 6):
        if page_num == 1:
            page_url = url
        else:
            sep = "&" if "?" in url else "?"
            page_url = f"{url}{sep}page={page_num}"

        text = fetch_page(page_url, session)
        if text is None:
            break

        # Stop if page is empty or identical to previous
        if len(text.strip()) < 100:
            break
        if prev_text and text.strip() == prev_text.strip():
            break

        # Cap per page
        trimmed = text[:PAGE_CHAR_LIMIT]
        header = f"=== PAGE START {page_num}: {page_url} ===\n"
        all_text.append(header + trimmed + f"\n=== PAGE END {page_num} ===")
        pages_fetched += 1
        prev_text = text

    return "\n\n".join(all_text), pages_fetched


def split_scraped_units(scraped_text: str) -> list[str]:
    """Split scraped text at semantic boundaries without cutting products."""
    products = re.findall(
        r"=== PRODUCT START ===.*?=== PRODUCT END ===",
        scraped_text,
        flags=re.DOTALL,
    )
    if products:
        return products

    pages = re.findall(
        r"=== PAGE START .*?=== PAGE END \d+ ===",
        scraped_text,
        flags=re.DOTALL,
    )
    return pages or ([scraped_text] if scraped_text.strip() else [])


def pack_llm_batches(units: list[str], max_chars: int = LLM_BATCH_CHAR_LIMIT) -> list[str]:
    """Pack complete semantic units into bounded LLM requests."""
    batches = []
    current = []
    current_chars = 0
    for unit in units:
        added = len(unit) + (2 if current else 0)
        if current and current_chars + added > max_chars:
            batches.append("\n\n".join(current))
            current = []
            current_chars = 0
        current.append(unit)
        current_chars += len(unit) + (2 if len(current) > 1 else 0)
    if current:
        batches.append("\n\n".join(current))
    return batches


# ---------- LLM extraction ----------

def extract_coffees(
    provider: LLMProvider,
    roaster_name: str,
    scraped_text: str,
) -> tuple[list[dict], str | None, str | None]:
    """
    Send scraped text to an LLM provider for coffee extraction.
    Returns (coffees_list, summary_string, error_string).
    """
    if not scraped_text or len(scraped_text.strip()) < 50:
        return [], None, "Input text too short for extraction."

    prompt = EXTRACTION_PROMPT + f"Roaster: {roaster_name}\n\n{scraped_text}"

    try:
        raw = provider.generate(prompt)

        # Strip thinking tags (qwen3, deepseek-r1, gemma4, etc.)
        raw = re.sub(r'<think>.*?</think>\s*', '', raw, flags=re.DOTALL)

        # Strip markdown fences if LLM added them despite instructions
        raw = re.sub(r'^```(?:json)?\s*', '', raw.strip())
        raw = re.sub(r'\s*```$', '', raw)

        # Extract first JSON object from response (models may add preamble text)
        match = re.search(r'\{', raw)
        if match:
            raw = raw[match.start():]
        # Find matching closing brace
        depth = 0
        end = 0
        for i, ch in enumerate(raw):
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end:
            raw = raw[:end]

        data = json.loads(raw)
        # Handle model returning a list instead of an object
        if isinstance(data, list):
            data = {"coffees": data}
        coffees = data.get("coffees", [])
        summary = data.get("summary")
        return coffees, summary, None

    except json.JSONDecodeError as e:
        err = f"JSON parse error: {e}"
        print(f"    {err}")
        return [], None, err
    except LLMError as e:
        err = str(e)
        print(f"    {err}")
        return [], None, err


def _normalise_product_name(value) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _product_name_from_unit(unit: str) -> str | None:
    match = re.search(r"^\s*Product name:\s*(.+)$", unit, re.MULTILINE)
    return match.group(1).strip() if match else None


def _contains_product(coffees: list[dict], product_name: str) -> bool:
    expected = _normalise_product_name(product_name)
    return any(
        SequenceMatcher(
            None, expected, _normalise_product_name(item.get("name"))
        ).ratio() >= 0.72
        for item in coffees
    )


def _deduplicate_coffees(coffees: list[dict]) -> list[dict]:
    unique = []
    seen = set()
    for item in coffees:
        key = (
            _normalise_product_name(item.get("name")),
            str(item.get("weight") or "").lower(),
            str(item.get("price") or "").lower(),
        )
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def extract_coffees_batched(
    provider: LLMProvider,
    roaster_name: str,
    scraped_text: str,
) -> tuple[list[dict], str | None, str | None]:
    """Extract all content in bounded calls without splitting product blocks."""
    units = split_scraped_units(scraped_text)
    batches = pack_llm_batches(units)
    all_coffees = []
    summaries = []
    errors = []

    print(f"  Sending {len(units)} complete unit(s) in {len(batches)} LLM batch(es)")
    for batch_number, batch in enumerate(batches, 1):
        print(f"    LLM batch {batch_number}/{len(batches)} ({len(batch)} chars)")
        batch_coffees, summary, error = extract_coffees(
            provider, roaster_name, batch
        )
        if summary and summary not in summaries:
            summaries.append(summary)
        if error:
            errors.append(f"batch {batch_number}: {error}")

        batch_units = split_scraped_units(batch)
        named_units = [
            (unit, _product_name_from_unit(unit)) for unit in batch_units
        ]
        # Retry an omitted or failed product once on its own. A single-unit
        # batch has already received that exact request and is not repeated.
        if len(batch_units) > 1:
            for unit, product_name in named_units:
                if product_name and not _contains_product(batch_coffees, product_name):
                    print(f"      Retrying omitted product: {product_name}")
                    retry_coffees, _, retry_error = extract_coffees(
                        provider, roaster_name, unit
                    )
                    if retry_error:
                        errors.append(f"{product_name}: {retry_error}")
                    batch_coffees.extend(retry_coffees)

        all_coffees.extend(batch_coffees)

    all_coffees = _deduplicate_coffees(all_coffees)
    summary = summaries[0] if len(summaries) == 1 else None
    error = "; ".join(errors) if errors and not all_coffees else None
    return all_coffees, summary, error


def reconcile_with_structured_data(llm_coffees: list[dict], structured_coffees: list[dict], *,
                                   strict_beans: bool = True) -> list[dict]:
    """Use deterministic platform data to validate the LLM's JSON output.

    The LLM remains the first pass over scraped content. Structured extraction
    is authoritative for variant-specific commercial fields, which are easy
    for a model to misread (for example Shopify shipping grams vs bag size).
    Descriptive fields from the LLM are retained when present.
    """
    # LLM output must pass the same title-level safety gate as deterministic
    # output. Supplying a coffee context preserves bean names that lack an
    # explicit origin while hard exclusions still remove gear and formats.
    llm_coffees = [
        item for item in llm_coffees
        if is_coffee_product(item.get("name", ""), "coffee beans",
                             strict_beans=strict_beans)
    ]
    structured_coffees = [
        item for item in structured_coffees
        if is_coffee_product(item.get("name", ""), "coffee beans",
                             strict_beans=strict_beans)
    ]

    if not structured_coffees:
        return llm_coffees
    if not llm_coffees:
        return structured_coffees

    reconciled = []
    used = set()
    for item in llm_coffees:
        name = _normalise_product_name(item.get("name"))
        candidates = []
        for i, candidate in enumerate(structured_coffees):
            if i in used:
                continue
            name_score = SequenceMatcher(
                None, name, _normalise_product_name(candidate.get("name"))
            ).ratio()
            score = name_score
            if item.get("weight") and item.get("weight") == candidate.get("weight"):
                score += 1.0
            if item.get("price") and item.get("price") == candidate.get("price"):
                score += 0.5
            candidates.append((score, name_score, i, candidate))
        match = max(candidates, key=lambda value: (value[0], -value[2]),
                    default=(0, 0, None, None))
        result = dict(item)
        if match[1] >= 0.55:
            _, _, index, candidate = match
            used.add(index)
            for field in ("price", "weight", "price_per_100g"):
                if candidate.get(field):
                    if result.get(field) and result[field] != candidate[field]:
                        print(f"    Reconciled {result.get('name')}: {field} "
                              f"{result[field]!r} -> {candidate[field]!r}")
                    result[field] = candidate[field]
            # Descriptive fields vary too much across roaster page designs for
            # deterministic heuristics to overrule the LLM. Use them only as a
            # fallback when the LLM omitted a field, and report disagreements.
            for field in ("origin", "process", "tasting_notes", "roast_level"):
                if not result.get(field) and candidate.get(field):
                    result[field] = candidate[field]
                elif (result.get(field) and candidate.get(field)
                      and result[field] != candidate[field]):
                    print(f"    Verification difference for {result.get('name')}: "
                          f"{field} LLM={result[field]!r}, "
                          f"deterministic={candidate[field]!r}; keeping LLM value")
        reconciled.append(result)

    # Preserve variants that the LLM omitted entirely.
    reconciled.extend(candidate for i, candidate in enumerate(structured_coffees)
                      if i not in used)
    return reconciled
# ---------- HTML report generation ----------

def generate_report(data: dict, provider_name: str = "anthropic"):
    """Generate coffee_report.html with dynamic JS rendering and archive support."""
    inline_json = json.dumps(data, ensure_ascii=False)

    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Singapore Coffee Report</title>
<style>
  :root {
    --bg: #0f1114; --surface: #1a1d23; --surface2: #22262e;
    --border: #2d3139; --text: #e4e4e7; --muted: #9ca3af;
    --accent: #c8a97e; --accent2: #a67c52; --green: #6ee7b7;
    --blue: #93c5fd; --red: #fca5a5; --gold: #fbbf24;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.6;
  }
  .container { max-width: 1400px; margin: 0 auto; padding: 2rem 1rem; }
  header {
    text-align: center; padding: 3rem 1rem;
    border-bottom: 1px solid var(--border); margin-bottom: 2rem;
  }
  header h1 { font-size: 2.5rem; color: var(--accent); margin-bottom: 0.5rem; }
  header p { color: var(--muted); }
  .stats {
    display: flex; gap: 1rem; justify-content: center; flex-wrap: wrap; margin-bottom: 2rem;
  }
  .stat { background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 1.25rem 2rem; text-align: center; }
  .stat .num { font-size: 2rem; font-weight: 700; color: var(--accent); }
  .stat .lbl { color: var(--muted); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; }
  /* "of N" line, shown only while a filter is narrowing the stat above it */
  .stat .sub { color: var(--muted); font-size: 0.72rem; margin-top: 0.2rem; opacity: 0.75; min-height: 0.95rem; }
  .highlight-card {
    background: linear-gradient(135deg, rgba(251,191,36,0.1), rgba(200,169,126,0.1));
    border: 1px solid var(--gold); border-radius: 12px;
    padding: 1.5rem; text-align: center; margin-bottom: 2rem;
  }
  .highlight-label { color: var(--gold); font-size: 0.8rem; text-transform: uppercase;
    letter-spacing: 0.1em; font-weight: 600; }
  .highlight-name { font-size: 1.3rem; font-weight: 700; margin: 0.25rem 0; }
  .highlight-detail { color: var(--muted); }
  .filter-bar {
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 1rem 1.25rem; margin-bottom: 2rem; display: flex; gap: 1rem; flex-wrap: wrap;
    align-items: center;
  }
  .filter-bar input {
    flex: 1; min-width: 200px; padding: 0.6rem 1rem; border-radius: 8px;
    border: 1px solid var(--border); background: var(--surface2); color: var(--text);
    font-size: 0.95rem; outline: none;
  }
  .filter-bar input:focus { border-color: var(--accent); }
  .filter-group { display: flex; align-items: center; gap: 0.4rem; flex-wrap: wrap; }
  .filter-label { color: var(--muted); font-size: 0.8rem; text-transform: uppercase;
    letter-spacing: 0.05em; white-space: nowrap; }
  .filter-btn {
    padding: 0.4rem 0.85rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--muted); font-size: 0.82rem;
    cursor: pointer; transition: all 0.15s;
  }
  .filter-btn:hover { border-color: var(--accent); color: var(--accent); }
  .filter-btn.active { background: var(--accent); color: #000; border-color: var(--accent); font-weight: 600; }
  /* Price / 100g custom range inputs — override the wide .filter-bar input rule */
  .filter-bar input.price-input {
    flex: 0 0 auto; width: 68px; min-width: 0; padding: 0.35rem 0.5rem;
    border-radius: 6px; font-size: 0.82rem; text-align: right;
  }
  .price-sep { color: var(--muted); font-size: 0.82rem; }
  tr.hidden-row { display: none; }
  .roaster-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 12px; padding: 1.5rem; margin-bottom: 1.5rem;
  }
  .roaster-header {
    display: flex; justify-content: space-between; align-items: baseline;
    margin-bottom: 0.75rem;
  }
  .roaster-header h2 { font-size: 1.3rem; }
  .roaster-header a { color: var(--accent); text-decoration: none; font-size: 0.85rem; }
  .roaster-header a:hover { text-decoration: underline; }
  .count { color: var(--muted); font-weight: 400; font-size: 0.95rem; }
  .roaster-summary { color: var(--muted); font-style: italic; margin-bottom: 0.75rem; font-size: 0.9rem; }
  .error-msg { color: var(--red); font-size: 0.9rem; }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
  th { text-align: left; padding: 0.6rem 0.75rem; border-bottom: 2px solid var(--border);
    color: var(--muted); font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em; }
  td { padding: 0.5rem 0.75rem; border-bottom: 1px solid var(--border); vertical-align: top; }
  tr:hover { background: var(--surface2); }
  .best-value { background: rgba(251,191,36,0.06); }
  .best-tag {
    display: inline-block; background: var(--gold); color: #000; font-size: 0.65rem;
    padding: 0.1rem 0.4rem; border-radius: 4px; font-weight: 700; margin-left: 0.5rem;
    vertical-align: middle;
  }
  .notes { max-width: 200px; font-style: italic; color: var(--muted); }
  footer {
    text-align: center; padding: 2rem; border-top: 1px solid var(--border);
    color: var(--muted); font-size: 0.85rem; margin-top: 2rem;
  }
  /* Roaster dropdown */
  .roaster-dropdown-wrap { position: relative; }
  .roaster-dropdown-btn {
    padding: 0.4rem 0.85rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); font-size: 0.82rem;
    cursor: pointer; display: flex; align-items: center; gap: 0.4rem; white-space: nowrap;
    transition: border-color 0.15s;
  }
  .roaster-dropdown-btn:hover { border-color: var(--accent); }
  .roaster-dropdown-btn.has-filter { border-color: var(--accent); color: var(--accent); }
  .roaster-dropdown-panel {
    display: none; position: absolute; top: calc(100% + 6px); left: 0; z-index: 100;
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    padding: 0.5rem; min-width: 260px; max-height: 320px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.4);
  }
  .roaster-dropdown-panel.open { display: flex; flex-direction: column; gap: 0.25rem; }
  .roaster-dropdown-search {
    padding: 0.45rem 0.75rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); font-size: 0.82rem; outline: none;
    margin-bottom: 0.25rem;
  }
  .roaster-dropdown-search:focus { border-color: var(--accent); }
  .roaster-list {
    overflow-y: auto; max-height: 210px; display: flex; flex-direction: column; gap: 1px;
  }
  .roaster-list label {
    display: flex; align-items: center; gap: 0.5rem; padding: 0.35rem 0.5rem;
    border-radius: 5px; cursor: pointer; font-size: 0.82rem; color: var(--text);
    transition: background 0.1s;
  }
  .roaster-list label:hover { background: var(--surface2); }
  .roaster-list input[type=checkbox] { accent-color: var(--accent); width: 14px; height: 14px; flex-shrink: 0; }
  .dropdown-actions {
    display: flex; gap: 0.4rem; padding-top: 0.4rem;
    border-top: 1px solid var(--border); margin-top: 0.25rem;
  }
  .dropdown-action-btn {
    flex: 1; padding: 0.35rem; border-radius: 5px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--muted); font-size: 0.78rem;
    cursor: pointer; text-align: center; transition: all 0.15s;
  }
  .dropdown-action-btn:hover { border-color: var(--accent); color: var(--accent); }
  /* Archive select */
  .archive-select {
    padding: 0.4rem 0.85rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); font-size: 0.82rem;
    cursor: pointer; outline: none;
  }
  .archive-select:focus { border-color: var(--accent); }
  .archive-msg {
    color: var(--muted); font-size: 0.8rem; font-style: italic;
    text-align: center; padding: 0.5rem; display: none;
  }
  @media (max-width: 768px) {
    header h1 { font-size: 1.8rem; }
    .stats { flex-direction: column; align-items: center; }
    th, td { padding: 0.4rem 0.5rem; font-size: 0.8rem; }
  }
</style>
</head>
<body>
<header>
  <h1>Singapore Coffee Report</h1>
  <p id="subtitle"></p>
  <p id="scraped-date" style="margin-top:0.3rem; font-size:0.85rem;"></p>
</header>
<div class="container">
  <div class="stats" id="stats"></div>
  <div id="best-value-container"></div>
  <div class="filter-bar">
    <input type="text" id="search" placeholder="Search coffees, origins, tasting notes..." oninput="applyFilters()">
    <div class="filter-group">
      <span class="filter-label">Weight</span>
      <button class="filter-btn active" data-weight="all" onclick="setWeight(this,'all')">All</button>
      <button class="filter-btn" data-weight="small" onclick="setWeight(this,'small')">&lt; 400g</button>
      <button class="filter-btn" data-weight="large" onclick="setWeight(this,'large')">&gt; 400g</button>
    </div>
    <div class="filter-group">
      <span class="filter-label">Price / 100g</span>
      <button class="filter-btn active" data-price="all" onclick="setPriceBand(this,null,null)">All</button>
      <button class="filter-btn" data-price="b1" onclick="setPriceBand(this,null,5)">&lt; $5</button>
      <button class="filter-btn" data-price="b2" onclick="setPriceBand(this,5,10)">$5&ndash;10</button>
      <button class="filter-btn" data-price="b3" onclick="setPriceBand(this,10,20)">$10&ndash;20</button>
      <button class="filter-btn" data-price="b4" onclick="setPriceBand(this,20,null)">$20+</button>
      <input class="price-input" type="number" id="priceMin" min="0" step="0.5"
             placeholder="min" oninput="onPriceInput()" title="Minimum price per 100g">
      <span class="price-sep">&ndash;</span>
      <input class="price-input" type="number" id="priceMax" min="0" step="0.5"
             placeholder="max" oninput="onPriceInput()" title="Maximum price per 100g">
    </div>
    <div class="filter-group">
      <span class="filter-label">Sort rows by</span>
      <button class="filter-btn active" data-sort="default" onclick="setSort(this,'default')">Default</button>
      <button class="filter-btn" data-sort="price" onclick="setSort(this,'price')">Price / 100g &#8593;</button>
      <button class="filter-btn" data-sort="alpha" onclick="setSort(this,'alpha')">A &rarr; Z</button>
    </div>
    <div class="filter-group">
      <span class="filter-label">Roasters</span>
      <div class="roaster-dropdown-wrap" id="roasterDropdownWrap">
        <button class="roaster-dropdown-btn" id="roasterDropdownBtn" onclick="toggleRoasterDropdown(event)">
          <span id="roasterBtnLabel">All roasters</span> &#9660;
        </button>
        <div class="roaster-dropdown-panel" id="roasterDropdownPanel">
          <input class="roaster-dropdown-search" type="text" placeholder="Find roaster..." oninput="filterRoasterList(this)">
          <div class="roaster-list" id="roasterList"></div>
          <div class="dropdown-actions">
            <button class="dropdown-action-btn" onclick="selectAllRoasters()">Select all</button>
            <button class="dropdown-action-btn" onclick="deselectAllRoasters()">Deselect all</button>
          </div>
        </div>
      </div>
    </div>
    <div class="filter-group" id="archive-group">
      <span class="filter-label">Run</span>
      <select class="archive-select" id="archive-select">
        <option value="">Latest</option>
      </select>
    </div>
  </div>
  <p class="archive-msg" id="archive-msg">Archive browsing requires an HTTP server. Run: python -m http.server 8000</p>
  <div id="roasters"></div>
</div>
<footer id="footer"></footer>
<script>
const INLINE_DATA = """ + inline_json + """;

let currentData = null;
let currentWeight = 'all';
let currentSort = 'default';
let priceMin = null;   // inclusive lower bound on price per 100g (null = no bound)
let priceMax = null;   // exclusive upper bound on price per 100g (null = no bound)
let totalCoffees = 0;  // unfiltered totals for the current run, for the "of N" line
let totalRoasters = 0;
let hiddenRoasters = new Set();
let originalOrders = new WeakMap();

// ── Helpers ──
function esc(s) {
  if (!s) return '';
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function parseGrams(weightStr) {
  if (!weightStr || weightStr === '-') return null;
  const s = weightStr.toLowerCase().replace(/\\s/g, '');
  const kg = s.match(/^([\\d.]+)kg$/);
  if (kg) return parseFloat(kg[1]) * 1000;
  const g = s.match(/^([\\d.]+)g$/);
  if (g) return parseFloat(g[1]);
  return null;
}

function parsePricePer100g(str) {
  if (!str || str === '-') return Infinity;
  const m = str.match(/\\$?([\\d.]+)/);
  return m ? parseFloat(m[1]) : Infinity;
}

// ── Data Loading ──
function loadData(data) {
  currentData = data;
  hiddenRoasters.clear();
  originalOrders = new WeakMap();
  renderAll();
}

async function loadFromUrl(url) {
  try {
    const resp = await fetch(url);
    if (!resp.ok) throw new Error('fetch failed');
    const data = await resp.json();
    document.getElementById('archive-msg').style.display = 'none';
    loadData(data);
  } catch (e) {
    document.getElementById('archive-msg').style.display = 'block';
  }
}

async function loadArchiveList() {
  try {
    const resp = await fetch('archives/manifest.json');
    if (!resp.ok) return;
    const manifest = await resp.json();
    const select = document.getElementById('archive-select');
    (manifest.runs || []).forEach(run => {
      const opt = document.createElement('option');
      opt.value = 'archives/' + run.filename;
      const date = run.scraped_at || run.filename;
      const info = run.coffee_count + ' coffees, ' + (run.provider || '?');
      opt.textContent = date + ' (' + info + ')';
      select.appendChild(opt);
    });
  } catch (e) {
    // No archives yet or file:// — silently ignore
  }
}

document.getElementById('archive-select').addEventListener('change', function() {
  if (this.value) {
    loadFromUrl(this.value);
  } else {
    document.getElementById('archive-msg').style.display = 'none';
    loadData(INLINE_DATA);
  }
});

// ── Rendering ──
function renderAll() {
  const data = currentData;
  const roasters = (data.roasters || []).slice().sort((a, b) => a.name.localeCompare(b.name));

  totalCoffees = roasters.reduce((s, r) => s + (r.coffees || []).length, 0);
  totalRoasters = roasters.filter(r => r.coffees && r.coffees.length > 0).length;

  // Stats. The Coffees/Roasters numbers are filled in by updateStats() so they
  // track the filters; Attempted is a property of the run, so it stays fixed.
  document.getElementById('stats').innerHTML =
    '<div class="stat"><div class="num" id="stat-coffees"></div><div class="lbl">Coffees</div>' +
      '<div class="sub" id="stat-coffees-sub"></div></div>' +
    '<div class="stat"><div class="num" id="stat-roasters"></div><div class="lbl">Roasters</div>' +
      '<div class="sub" id="stat-roasters-sub"></div></div>' +
    '<div class="stat"><div class="num">' + roasters.length + '</div><div class="lbl">Attempted</div>' +
      '<div class="sub"></div></div>';

  // Roaster cards (best-value highlight is applied by applyFilters, below)
  const container = document.getElementById('roasters');
  container.innerHTML = roasters.map((r, i) => renderRoasterCard(r, i)).join('');

  // Header
  const provider = data.provider || 'Claude API';
  document.getElementById('subtitle').textContent =
    'Extracted via ' + provider + ' from ' + roasters.length + ' roasters';
  document.getElementById('scraped-date').textContent = 'Scraped: ' + (data.scraped_at || '');
  document.getElementById('footer').innerHTML =
    '<p>Generated by coffee_agent.py using ' + esc(provider) + '</p>';

  // Rebuild filters
  buildRoasterDropdown();
  applyFilters();
}

function renderRoasterCard(r, index) {
  const coffees = r.coffees || [];
  const error = r.error;
  const name = r.name;
  const url = r.url;

  if (error && !coffees.length) {
    return '<div class="roaster-card">' +
      '<div class="roaster-header"><h2>' + esc(name) + '</h2>' +
      '<a href="' + esc(url) + '" target="_blank">Visit Shop</a></div>' +
      '<p class="error-msg">Error: ' + esc(error) + '</p></div>';
  }

  if (!coffees.length) return '';

  const summaryHtml = r.summary
    ? '<p class="roaster-summary">' + esc(r.summary) + '</p>'
    : '';

  const rows = coffees.map(c => {
    return '<tr>' +
      '<td>' + esc(c.name) + '</td>' +
      '<td>' + esc(c.origin || '-') + '</td>' +
      '<td>' + esc(c.process || '-') + '</td>' +
      '<td>' + esc(c.roast_level || '-') + '</td>' +
      '<td class="notes">' + esc(c.tasting_notes || '-') + '</td>' +
      '<td>' + esc(c.price || '-') + '</td>' +
      '<td>' + esc(c.weight || '-') + '</td>' +
      '<td>' + esc(c.price_per_100g || '-') + '</td>' +
      '</tr>';
  }).join('');

  return '<div class="roaster-card">' +
    '<div class="roaster-header">' +
    '<h2>' + esc(name) + ' <span class="count">(' + coffees.length + ' coffees)</span></h2>' +
    '<a href="' + esc(url) + '" target="_blank">Visit Shop</a></div>' +
    summaryHtml +
    '<div class="table-wrap"><table><thead><tr>' +
    '<th>Name</th><th>Origin</th><th>Process</th><th>Roast</th>' +
    '<th>Tasting Notes</th><th>Price</th><th>Weight</th><th>Per 100g</th>' +
    '</tr></thead><tbody>' + rows + '</tbody></table></div></div>';
}

// ── Filter buttons ──
function setWeight(btn, val) {
  currentWeight = val;
  document.querySelectorAll('[data-weight]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}

// Price/100g band presets fill the min/max boxes, which stay the source of truth.
function setPriceBand(btn, min, max) {
  priceMin = min;
  priceMax = max;
  document.getElementById('priceMin').value = (min === null ? '' : min);
  document.getElementById('priceMax').value = (max === null ? '' : max);
  document.querySelectorAll('[data-price]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}

// Typing a custom bound drops the preset highlight (unless it matches one).
function onPriceInput() {
  const rawMin = document.getElementById('priceMin').value.trim();
  const rawMax = document.getElementById('priceMax').value.trim();
  priceMin = rawMin === '' ? null : parseFloat(rawMin);
  priceMax = rawMax === '' ? null : parseFloat(rawMax);
  if (isNaN(priceMin)) priceMin = null;
  if (isNaN(priceMax)) priceMax = null;
  document.querySelectorAll('[data-price]').forEach(b => b.classList.remove('active'));
  const match = { 'all': [null, null], 'b1': [null, 5], 'b2': [5, 10],
                  'b3': [10, 20], 'b4': [20, null] };
  document.querySelectorAll('[data-price]').forEach(b => {
    const [m, x] = match[b.dataset.price];
    if (m === priceMin && x === priceMax) b.classList.add('active');
  });
  applyFilters();
}

function setSort(btn, val) {
  currentSort = val;
  document.querySelectorAll('[data-sort]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}

// ── Roaster dropdown ──
function buildRoasterDropdown() {
  hiddenRoasters.clear();
  const list = document.getElementById('roasterList');
  list.innerHTML = '';
  document.querySelectorAll('.roaster-card').forEach((card, i) => {
    const id = 'rc-' + i;
    card.dataset.rcid = id;
    const h2 = card.querySelector('h2');
    if (!h2) return;
    const name = h2.childNodes[0].textContent.trim();
    const label = document.createElement('label');
    label.dataset.name = name.toLowerCase();
    label.innerHTML = '<input type="checkbox" checked onchange="toggleRoaster(\\'' + id + '\\', this.checked)"> ' + name;
    list.appendChild(label);
  });
  updateRoasterBtnLabel();
}

function toggleRoasterDropdown(e) {
  e.stopPropagation();
  document.getElementById('roasterDropdownPanel').classList.toggle('open');
}

function filterRoasterList(input) {
  const q = input.value.toLowerCase();
  document.querySelectorAll('#roasterList label').forEach(lbl => {
    lbl.style.display = lbl.dataset.name.includes(q) ? '' : 'none';
  });
}

function toggleRoaster(id, checked) {
  if (checked) hiddenRoasters.delete(id);
  else hiddenRoasters.add(id);
  updateRoasterBtnLabel();
  applyFilters();
}

function selectAllRoasters() {
  hiddenRoasters.clear();
  document.querySelectorAll('#roasterList input').forEach(cb => cb.checked = true);
  updateRoasterBtnLabel();
  applyFilters();
}

function deselectAllRoasters() {
  document.querySelectorAll('.roaster-card').forEach(c => hiddenRoasters.add(c.dataset.rcid));
  document.querySelectorAll('#roasterList input').forEach(cb => cb.checked = false);
  updateRoasterBtnLabel();
  applyFilters();
}

function updateRoasterBtnLabel() {
  const total = document.querySelectorAll('.roaster-card').length;
  const hidden = hiddenRoasters.size;
  const btn = document.getElementById('roasterDropdownBtn');
  const lbl = document.getElementById('roasterBtnLabel');
  if (hidden === 0) {
    lbl.textContent = 'All roasters';
    btn.classList.remove('has-filter');
  } else {
    lbl.textContent = (total - hidden) + ' / ' + total + ' roasters';
    btn.classList.add('has-filter');
  }
}

document.addEventListener('click', e => {
  const wrap = document.getElementById('roasterDropdownWrap');
  if (wrap && !wrap.contains(e.target)) {
    document.getElementById('roasterDropdownPanel').classList.remove('open');
  }
});

// ── Core filter + sort ──
function applyFilters() {
  const q = document.getElementById('search').value.toLowerCase().trim();
  let shownCoffees = 0, shownRoasters = 0;

  document.querySelectorAll('.roaster-card').forEach(card => {
    if (hiddenRoasters.has(card.dataset.rcid)) {
      card.style.display = 'none';
      return;
    }

    const tbody = card.querySelector('tbody');
    if (!tbody) { card.style.display = ''; return; }

    if (!originalOrders.has(tbody)) {
      originalOrders.set(tbody, Array.from(tbody.rows));
    }

    const rows = Array.from(tbody.rows);
    let visibleCount = 0;

    rows.forEach(row => {
      const cells = Array.from(row.cells).map(c => c.textContent.toLowerCase());
      const weightCell = row.cells[6] ? row.cells[6].textContent.trim() : '';
      const grams = parseGrams(weightCell);

      const matchesSearch = !q || cells.some(c => c.includes(q));
      const matchesWeight =
        currentWeight === 'all' ? true :
        currentWeight === 'small' ? (grams === null || grams < 400) :
        (grams !== null && grams > 400);

      // Price / 100g band. Unpriced rows are dropped whenever a bound is set —
      // they can't satisfy a price question either way.
      let matchesPrice = true;
      if (priceMin !== null || priceMax !== null) {
        const per = parsePricePer100g(row.cells[7] ? row.cells[7].textContent : '');
        matchesPrice = isFinite(per)
          && (priceMin === null || per >= priceMin)
          && (priceMax === null || per < priceMax);
      }

      const visible = matchesSearch && matchesWeight && matchesPrice;
      row.classList.toggle('hidden-row', !visible);
      if (visible) visibleCount++;
    });

    const visibleRows = rows.filter(r => !r.classList.contains('hidden-row'));
    const hiddenRows = rows.filter(r => r.classList.contains('hidden-row'));

    if (currentSort === 'price') {
      visibleRows.sort((a, b) => {
        const pa = parsePricePer100g(a.cells[7] ? a.cells[7].textContent : '');
        const pb = parsePricePer100g(b.cells[7] ? b.cells[7].textContent : '');
        return pa - pb;
      });
    } else if (currentSort === 'alpha') {
      visibleRows.sort((a, b) =>
        (a.cells[0] ? a.cells[0].textContent : '').localeCompare(
         b.cells[0] ? b.cells[0].textContent : ''));
    } else {
      const orig = originalOrders.get(tbody);
      visibleRows.sort((a, b) => orig.indexOf(a) - orig.indexOf(b));
    }

    [...visibleRows, ...hiddenRows].forEach(r => tbody.appendChild(r));
    // Hide a roaster whose every row was filtered out. Roasters that scraped
    // zero coffees (errors) have no rows at all and stay visible.
    card.style.display = (rows.length > 0 && visibleCount === 0) ? 'none' : '';

    // Keep each card's own "(N coffees)" header in step with the top stats.
    const countEl = card.querySelector('h2 .count');
    if (countEl) {
      countEl.textContent = (visibleCount === rows.length)
        ? '(' + rows.length + ' coffees)'
        : '(' + visibleCount + ' of ' + rows.length + ' coffees)';
    }

    shownCoffees += visibleCount;
    if (visibleCount > 0) shownRoasters++;
  });

  updateStats(shownCoffees, shownRoasters);
  updateBestValue();
}

// Coffees/Roasters stats track the visible set; the "of N" line appears only
// when a filter is actually hiding something.
function updateStats(shownCoffees, shownRoasters) {
  const pairs = [
    ['stat-coffees', shownCoffees, totalCoffees],
    ['stat-roasters', shownRoasters, totalRoasters],
  ];
  pairs.forEach(([id, shown, total]) => {
    const num = document.getElementById(id);
    const sub = document.getElementById(id + '-sub');
    if (!num) return;
    num.textContent = shown;
    if (sub) sub.textContent = (shown === total) ? '' : 'of ' + total;
  });
}

// Recompute the Best Value box + row tag over whatever is currently visible
// (respects the roaster, search, weight and price filters). Reads the rendered DOM
// directly, so it needs no mapping back to the source data.
function updateBestValue() {
  document.querySelectorAll('tr.best-value').forEach(r => r.classList.remove('best-value'));
  document.querySelectorAll('span.best-tag').forEach(s => s.remove());

  let best = null;
  let bestVal = Infinity;
  document.querySelectorAll('.roaster-card').forEach(card => {
    if (card.style.display === 'none') return;
    const h2 = card.querySelector('h2');
    const roaster = (h2 && h2.childNodes[0]) ? h2.childNodes[0].textContent.trim() : '';
    const tbody = card.querySelector('tbody');
    if (!tbody) return;
    Array.from(tbody.rows).forEach(row => {
      if (row.classList.contains('hidden-row')) return;
      const per = parsePricePer100g(row.cells[7] ? row.cells[7].textContent : '');
      if (per > 0 && per < bestVal) {
        bestVal = per;
        best = {
          row: row,
          roaster: roaster,
          coffee: row.cells[0] ? row.cells[0].textContent.trim() : '',
          per100g: row.cells[7] ? row.cells[7].textContent.trim() : ''
        };
      }
    });
  });

  const bv = document.getElementById('best-value-container');
  if (best) {
    best.row.classList.add('best-value');
    if (best.row.cells[0]) {
      best.row.cells[0].insertAdjacentHTML('beforeend', ' <span class="best-tag">BEST VALUE</span>');
    }
    bv.innerHTML =
      '<div class="highlight-card">' +
      '<div class="highlight-label">Best Value</div>' +
      '<div class="highlight-name">' + esc(best.coffee) + '</div>' +
      '<div class="highlight-detail">' + esc(best.roaster) + ' &mdash; ' + esc(best.per100g) + '/100g</div>' +
      '</div>';
  } else {
    bv.innerHTML = '';
  }
}

// ── Init ──
loadData(INLINE_DATA);
loadArchiveList();
</script>
</body>
</html>"""

    out_path = Path(__file__).parent / "coffee_report.html"
    out_path.write_text(html, encoding="utf-8")


# ---------- Archive ----------

def archive_previous_run():
    """Archive the current roaster_data.json before overwriting."""
    base = Path(__file__).parent
    data_path = base / "roaster_data.json"
    archive_dir = base / "archives"
    manifest_path = archive_dir / "manifest.json"

    if not data_path.exists():
        return

    try:
        current = json.loads(data_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, IOError):
        return

    scraped_at = current.get("scraped_at", "unknown")
    roasters = current.get("roasters", [])
    total_coffees = sum(len(r.get("coffees", [])) for r in roasters)
    roaster_count = len(roasters)
    provider = current.get("provider", "anthropic")

    safe_ts = scraped_at.replace(":", "-")
    archive_filename = f"{safe_ts}.json"
    archive_dir.mkdir(exist_ok=True)
    archive_path = archive_dir / archive_filename

    if archive_path.exists():
        return

    shutil.copy2(data_path, archive_path)

    manifest = {"runs": []}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, IOError):
            pass

    manifest["runs"].append({
        "filename": archive_filename,
        "scraped_at": scraped_at,
        "coffee_count": total_coffees,
        "roaster_count": roaster_count,
        "provider": provider,
    })
    manifest["runs"].sort(key=lambda r: r["scraped_at"], reverse=True)

    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"Archived previous run ({scraped_at}) to archives/{archive_filename}")


# ---------- Main ----------

def main():
    parser = argparse.ArgumentParser(
        description="Scrape SG coffee roasters (local deterministic extraction by default, "
                    "or LLM extraction via --provider)"
    )
    parser.add_argument(
        "--provider",
        choices=["local", "anthropic", "openai", "gemini", "ollama"],
        default="local",
        help="Extraction provider (default: local = deterministic, no API key, no LLM). "
             "The LLM_PROVIDER env var is intentionally NOT used as the default so a "
             "plain run can never consume API tokens.",
    )
    parser.add_argument(
        "--no-cache", action="store_true",
        help="Disable the on-disk HTTP cache (local provider only)",
    )
    parser.add_argument(
        "--cache-ttl", type=float, default=24, metavar="HOURS",
        help="HTTP cache freshness in hours (default: 24; local provider only)",
    )
    parser.add_argument(
        "--keep-formats", action="store_true",
        help="Also keep drip bags, capsules and instant coffee as products "
             "(local provider only). Default: strict — whole-bean/ground only.",
    )
    parser.add_argument(
        "--roaster", action="append", metavar="NAME",
        help="Scrape only this roaster (repeat the option for multiple roasters). "
             "Names are matched case-insensitively; default is all roasters.",
    )
    args = parser.parse_args()

    roasters = BOOKMARKS
    if args.roaster:
        requested = {name.casefold() for name in args.roaster}
        roasters = [bm for bm in BOOKMARKS if bm["name"].casefold() in requested]
        found = {bm["name"].casefold() for bm in roasters}
        missing = [name for name in args.roaster if name.casefold() not in found]
        if missing:
            parser.error("Unknown roaster(s): " + ", ".join(missing))

    if args.provider == "local":
        provider = None  # no LLM, no key checks, zero token usage
        print("Using local deterministic extraction (no LLM, no API tokens)")
    else:
        try:
            provider = get_provider(args.provider)
        except LLMError as e:
            print(f"ERROR: {e}")
            sys.exit(1)
        print(f"Using LLM provider: {args.provider}")

    cache = None
    if args.provider == "local" and not args.no_cache:
        cache = HttpCache(Path(__file__).parent / ".cache",
                          ttl_seconds=int(args.cache_ttl * 3600))

    # Archive previous run before starting new one
    archive_previous_run()

    session = requests.Session()

    print(f"Starting scrape of {len(roasters)} roaster(s)...\n")

    results = []
    total_coffees = 0
    failed = []

    for i, bm in enumerate(roasters, 1):
        name = bm["name"]
        url = bm["url"]
        print(f"[{i}/{len(BOOKMARKS)}] {name}")

        if provider is None:
            # Local deterministic extraction — no LLM involved
            coffees, summary, error, method = extract_roaster_local(
                name, url, session, cache, strict_beans=not args.keep_formats)
        else:
            # Scrape
            scraped_text, pages = scrape_roaster_pages(url, session)
            print(f"  Fetched {pages} page(s), {len(scraped_text)} chars")

            if not scraped_text or len(scraped_text.strip()) < 50:
                print(f"  No content retrieved, skipping LLM extraction")
                results.append({
                    "name": name,
                    "url": url,
                    "coffees": [],
                    "summary": None,
                    "error": "No content could be fetched from the site.",
                    "method": "llm",
                })
                failed.append(name)
                continue

            # Extract via bounded LLM batches. Complete Shopify product blocks
            # and complete fallback pages are never split across requests.
            coffees, summary, error = extract_coffees_batched(
                provider, name, scraped_text
            )
            # Second pass: verify the LLM output against platform/HTML
            # extraction, especially variant-specific weight and price.
            structured, structured_summary, structured_error, structured_method = extract_roaster_local(
                name, url, session, cache=None, strict_beans=not args.keep_formats
            )
            coffees = reconcile_with_structured_data(
                coffees, structured, strict_beans=not args.keep_formats
            )
            if structured and not summary:
                summary = structured_summary
            method = "llm"
        if not coffees and not error:
            error = "No coffees found on page."

        print(f"  Extracted {len(coffees)} coffees ({method})")
        if summary:
            print(f"  Summary: {summary}")

        results.append({
            "name": name,
            "url": url,
            "coffees": coffees,
            "summary": summary,
            "error": error,
            "method": method,
        })
        total_coffees += len(coffees)

        if not coffees:
            failed.append(name)

        # Small delay to be polite to both sites and API
        time.sleep(0.5)

    # Build output
    output = {
        "scraped_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        "provider": args.provider,
        "roasters": results,
    }

    # Save JSON
    out_path = Path(__file__).parent / "roaster_data.json"
    out_path.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved to {out_path}")

    # Generate HTML report
    generate_report(output, args.provider)
    report_path = Path(__file__).parent / "coffee_report.html"
    index_path = Path(__file__).parent / "index.html"
    shutil.copy2(report_path, index_path)
    print(f"Generated coffee_report.html + index.html")

    # Final summary
    print(f"\n{'='*50}")
    print(f"SUMMARY")
    print(f"  Provider: {args.provider}")
    print(f"  Roasters scraped: {len(roasters)}")
    print(f"  Roasters with coffees: {len(roasters) - len(failed)}")
    print(f"  Total coffees found: {total_coffees}")
    if failed:
        print(f"  Failed/empty ({len(failed)}):")
        for f in failed:
            print(f"    - {f}")
    print(f"{'='*50}")


if __name__ == "__main__":
    main()
