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
    is_non_retail_variant,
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
            if is_non_bean_format(vt) or is_non_retail_variant(vt):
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


def get_roaster_urls(bookmark: dict) -> list[str]:
    """Return the primary URL followed by any optional additional scrape URLs."""
    return list(dict.fromkeys([bookmark["url"], *bookmark.get("additional_urls", [])]))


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
    --blue: #93c5fd; --red: #fca5a5;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.6;
  }
  .container { max-width: 1400px; margin: 0 auto; padding: 2rem 1rem; }
  header {
    text-align: center; padding: 1.5rem 1rem;
    border-bottom: 1px solid var(--border); margin-bottom: 2rem;
  }
  header h1 { font-size: 2rem; color: var(--accent); margin-bottom: 0.25rem; }
  header p { color: var(--muted); }
  .stats {
    display: flex; gap: 1rem; justify-content: flex-start; flex-wrap: wrap; margin-bottom: 2rem;
  }
  .stat { background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 1.25rem 2rem; text-align: center; }
  .stat .num { font-size: 2rem; font-weight: 700; color: var(--accent); }
  .stat .lbl { color: var(--muted); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; }
  /* "of N" line, shown only while a filter is narrowing the stat above it */
  .stat .sub { color: var(--muted); font-size: 0.72rem; margin-top: 0.2rem; opacity: 0.75; min-height: 0.95rem; }
  .cost-chart { background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 1.25rem; margin-bottom: 2rem; }
  .cost-chart h2 { font-size: 1.05rem; margin-bottom: 0.25rem; }
  .cost-chart-note { color: var(--muted); font-size: 0.78rem; margin-bottom: 1rem; }
  .cost-chart-layout { display: grid; grid-template-columns: minmax(0, 1fr); gap: 1rem; align-items: start; }
  .cost-chart-layout.has-details { grid-template-columns: minmax(0, 1fr) minmax(280px, 340px); }
  .cost-row { display: grid; grid-template-columns: minmax(150px, 1fr) 3fr 170px 62px;
    gap: 0.75rem; align-items: center; margin: 0.45rem 0; font-size: 0.78rem; }
  .cost-row.selected { background: rgba(200,169,126,0.07); border-radius: 6px; }
  .cost-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .cost-track { height: 10px; position: relative; background: var(--surface2); border-radius: 999px; }
  .cost-range { position: absolute; top: 2px; height: 6px; background: var(--accent2); border-radius: 999px; }
  .cost-average { position: absolute; top: -3px; width: 2px; height: 16px; background: var(--accent); }
  .cost-values { color: var(--muted); white-space: nowrap; text-align: right; }
  .cost-axis { margin-left: 34%; margin-right: 245px; color: var(--muted); font-size: 0.7rem;
    display: flex; justify-content: space-between; }
  .cost-detail-toggle, .cost-detail-close {
    border: 1px solid var(--border); background: var(--surface2); color: var(--muted);
    border-radius: 6px; cursor: pointer; font-size: 0.72rem;
  }
  .cost-detail-toggle { padding: 0.3rem 0.45rem; }
  .cost-detail-toggle:hover, .cost-detail-toggle.active { border-color: var(--accent); color: var(--accent); }
  .cost-detail-panel {
    position: sticky; top: 1rem; border: 1px solid var(--border); border-radius: 10px;
    background: var(--surface2); padding: 1rem; max-height: calc(100vh - 2rem); overflow-y: auto;
  }
  .cost-detail-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 0.75rem; }
  .cost-detail-header h3 { color: var(--accent); font-size: 0.95rem; line-height: 1.35; }
  .cost-detail-metric, .cost-detail-note { color: var(--muted); font-size: 0.75rem; }
  .cost-detail-metric { margin-top: 0.2rem; }
  .cost-detail-note { margin: 0.75rem 0; }
  .cost-detail-close { flex: 0 0 auto; padding: 0.15rem 0.45rem; font-size: 1rem; line-height: 1.2; }
  .cost-detail-list { display: flex; flex-direction: column; gap: 0.5rem; }
  .cost-detail-empty { color: var(--muted); font-size: 0.78rem; font-style: italic; }
  .cost-detail-item { border-top: 1px solid var(--border); padding-top: 0.5rem; }
  .cost-detail-name { font-size: 0.8rem; line-height: 1.35; }
  .cost-detail-price { color: var(--accent); font-size: 0.78rem; font-weight: 600; }
  .cost-detail-package { color: var(--muted); font-size: 0.72rem; }
  .chart-nav { display: flex; justify-content: space-between; align-items: center; gap: 1rem;
    margin-bottom: 1.25rem; }
  .chart-nav a { color: var(--accent); text-decoration: none; font-size: 0.85rem; }
  .chart-nav a:hover { text-decoration: underline; }
  .chart-controls { display: flex; align-items: center; justify-content: flex-end; gap: 1rem; flex-wrap: wrap; }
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
  .error-msg { color: var(--red); font-size: 0.9rem; }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
  th { text-align: left; padding: 0.6rem 0.75rem; border-bottom: 2px solid var(--border);
    color: var(--muted); font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em; }
  td { padding: 0.5rem 0.75rem; border-bottom: 1px solid var(--border); vertical-align: top; }
  tr:hover { background: var(--surface2); }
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
  .archive-select, .chart-sort-select {
    padding: 0.4rem 0.85rem; border-radius: 6px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); font-size: 0.82rem;
    cursor: pointer; outline: none;
  }
  .archive-select:focus, .chart-sort-select:focus { border-color: var(--accent); }
  .archive-msg {
    color: var(--muted); font-size: 0.8rem; font-style: italic;
    text-align: center; padding: 0.5rem; display: none;
  }
  @media (max-width: 1050px) {
    .cost-chart-layout.has-details { grid-template-columns: 1fr; }
    .cost-detail-panel { position: static; max-height: none; }
  }
  @media (max-width: 768px) {
    header h1 { font-size: 1.8rem; }
    .stats { flex-direction: column; align-items: flex-start; }
    th, td { padding: 0.4rem 0.5rem; font-size: 0.8rem; }
    .cost-row { grid-template-columns: minmax(120px, 1fr) 2fr 58px; }
    .cost-values { grid-column: 2; text-align: left; }
    .cost-detail-toggle { grid-column: 3; grid-row: 1 / span 2; }
    .cost-axis { margin-left: 34%; margin-right: 70px; }
  }
</style>
</head>
<body>
<header>
  <h1>Singapore Coffee Report</h1>
</header>
<div class="container">
  <div class="chart-nav">
    <a href="index.html">&larr; Back to coffee listings</a>
    <div class="chart-controls">
      <div class="filter-group">
        <label class="filter-label" for="chart-sort-select">Sort chart by</label>
        <select class="chart-sort-select" id="chart-sort-select" onchange="setChartSort(this.value)">
          <option value="avg">Average price</option>
          <option value="min">Minimum price</option>
          <option value="second">2nd-lowest price</option>
          <option value="third">3rd-lowest price</option>
        </select>
      </div>
      <div class="filter-group" id="archive-group">
        <span class="filter-label">Run</span>
        <select class="archive-select" id="archive-select">
          <option value="">Latest</option>
        </select>
      </div>
    </div>
  </div>
  <p class="archive-msg" id="archive-msg">Archive browsing requires an HTTP server. Run: python -m http.server 8000</p>
  <div class="stats" id="stats"></div>
  <div class="cost-chart" id="cost-chart"></div>
</div>
<footer id="footer"></footer>
<script>
const INLINE_DATA = """ + inline_json + """;

let currentData = null;
let currentWeight = 'all';
let currentSort = 'default';
let priceMin = null;   // inclusive lower bound on price per 100g (null = no bound)
let priceMax = null;   // exclusive upper bound on price per 100g (null = no bound)
let chartSort = 'avg';
let chartDetailName = null;
let currentChartData = [];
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
  chartDetailName = null;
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

  // Static run totals; the report page is chart-only.
  document.getElementById('stats').innerHTML =
    '<div class="stat"><div class="num">' + totalCoffees + '</div><div class="lbl">Coffees</div></div>' +
    '<div class="stat"><div class="num">' + totalRoasters + '</div><div class="lbl">Roasters</div></div>' +
    '<div class="stat"><div class="num">' + roasters.length + '</div><div class="lbl">Attempted</div>' +
      '</div>';
  renderCostChart(roasters);

  // Header
  const provider = data.provider || 'Claude API';
  document.getElementById('footer').innerHTML =
    '<p>Generated by coffee_agent.py using ' + esc(provider) + '</p>';

}

function renderCostChart(roasters) {
  const chart = document.getElementById('cost-chart');
  const chartData = roasters.map(r => {
    const items = (r.coffees || []).map(c => {
      const grams = parseGrams(c.weight);
      const per100 = parsePricePer100g(c.price_per_100g);
      if (grams === null || grams < 100 || grams >= 400 || !Number.isFinite(per100) || per100 < 5 || per100 > 30) return null;
      return {
        name: c.name || 'Unnamed coffee',
        price: c.price || null,
        weight: c.weight || null,
        per100: per100,
      };
    }).filter(Boolean);
    const values = items.map(item => item.per100);
    if (!values.length) return null;
    values.sort((a, b) => a - b);
    return {
      name: r.name,
      items: items,
      min: values[0],
      second: values.length >= 2 ? values[1] : null,
      third: values.length >= 3 ? values[2] : null,
      max: values[values.length - 1],
      avg: values.reduce((s, v) => s + v, 0) / values.length,
    };
  }).filter(Boolean);
  const sortValue = d => d[chartSort];
  chartData.sort((a, b) => {
    const av = sortValue(a);
    const bv = sortValue(b);
    if (av === null && bv === null) return a.name.localeCompare(b.name);
    if (av === null) return 1;
    if (bv === null) return -1;
    return av - bv || a.name.localeCompare(b.name);
  });
  currentChartData = chartData;
  const sortLabels = {
    avg: 'average price',
    min: 'minimum price',
    second: '2nd-lowest price',
    third: '3rd-lowest price',
  };
  let selected = chartData.find(d => d.name === chartDetailName) || null;
  if (!selected) chartDetailName = null;
  const pct = value => ((value - 5) / 25 * 100).toFixed(2);
  const rowsHtml = chartData.map((d, index) => {
    const isSelected = selected && selected.name === d.name;
    return '<div class="cost-row' + (isSelected ? ' selected' : '') + '"><div class="cost-name" title="' + esc(d.name) + '">' + esc(d.name) + '</div>' +
      '<div class="cost-track"><span class="cost-range" style="left:' + pct(d.min) + '%;width:' + (pct(d.max) - pct(d.min)).toFixed(2) + '%"></span>' +
      '<span class="cost-average" style="left:' + pct(d.avg) + '%"></span></div>' +
      '<div class="cost-values">$' + d.min.toFixed(2) + ' – $' + d.avg.toFixed(2) + ' – $' + d.max.toFixed(2) + '</div>' +
      '<button class="cost-detail-toggle' + (isSelected ? ' active' : '') + '" type="button" aria-expanded="' + (isSelected ? 'true' : 'false') + '" onclick="toggleCostItems(' + index + ')">' + (isSelected ? 'Hide' : 'Items') + '</button></div>';
  }).join('');
  let detailHtml = '';
  if (selected) {
    const selectedValue = selected[chartSort];
    const hasSelectedValue = selectedValue !== null;
    const detailItems = (chartSort === 'avg'
      ? selected.items
      : hasSelectedValue
        ? selected.items.filter(item => Math.abs(item.per100 - selectedValue) < 0.005)
        : [])
      .slice().sort((a, b) => a.per100 - b.per100 || a.name.localeCompare(b.name));
    const rankNeeded = chartSort === 'second' ? 2 : 3;
    const detailNote = !hasSelectedValue
      ? 'This roaster has fewer than ' + rankNeeded + ' eligible coffee rows.'
      : chartSort === 'avg'
      ? 'All eligible coffee rows contributing to this average.'
      : 'Coffee item(s) at this ranked price; ties are shown together.';
    const detailList = detailItems.length
      ? detailItems.map(item => '<div class="cost-detail-item"><div class="cost-detail-name">' + esc(item.name) + '</div>' +
          '<div class="cost-detail-price">$' + item.per100.toFixed(2) + '/100g</div>' +
          '<div class="cost-detail-package">' + esc((item.price || 'Price unavailable') + (item.weight ? ' · ' + item.weight : '')) + '</div></div>').join('')
      : '<p class="cost-detail-empty">No item is available for this rank.</p>';
    detailHtml = '<aside class="cost-detail-panel"><div class="cost-detail-header"><div><h3>' + esc(selected.name) + '</h3>' +
      '<p class="cost-detail-metric">' + sortLabels[chartSort] + ': ' + (hasSelectedValue ? '$' + selectedValue.toFixed(2) + '/100g' : 'not available') + '</p></div>' +
      '<button class="cost-detail-close" type="button" aria-label="Close item details" onclick="toggleCostItems(-1)">&times;</button></div>' +
      '<p class="cost-detail-note">' + detailNote + '</p><div class="cost-detail-list">' +
      detailList + '</div></aside>';
  }
  chart.innerHTML = '<h2>Cost per 100g by roaster</h2>' +
    '<p class="cost-chart-note">Sorted by ' + sortLabels[chartSort] + ' (ascending). Eligible rows only: 100g ≤ weight &lt; 400g and $5–$30 per 100g. Range shows min–max; marker shows average. Ranked prices count tied coffee rows separately.</p>' +
    '<div class="cost-chart-layout' + (selected ? ' has-details' : '') + '"><div class="cost-chart-main">' + rowsHtml +
    '<div class="cost-axis"><span>$5</span><span>$10</span><span>$15</span><span>$20</span><span>$25</span><span>$30</span></div></div>' + detailHtml + '</div>';
}

function setChartSort(value) {
  chartSort = ['avg', 'min', 'second', 'third'].includes(value) ? value : 'avg';
  renderCostChart((currentData.roasters || []).slice());
}

function toggleCostItems(index) {
  const selected = index >= 0 ? currentChartData[index] : null;
  chartDetailName = selected && chartDetailName !== selected.name ? selected.name : null;
  renderCostChart((currentData.roasters || []).slice());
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

// ── Init ──
loadData(INLINE_DATA);
loadArchiveList();
</script>
</body>
</html>"""

    out_path = Path(__file__).parent / "coffee_report.html"
    out_path.write_text(html, encoding="utf-8")


def update_index_data(data: dict) -> bool:
    """Refresh index.html's inline dataset without replacing its separate UI."""
    index_path = Path(__file__).parent / "index.html"
    if not index_path.exists():
        return False
    html = index_path.read_text(encoding="utf-8")
    inline_json = json.dumps(data, ensure_ascii=False)
    updated, count = re.subn(
        r"const INLINE_DATA = .*?;\n\nlet currentData",
        "const INLINE_DATA = " + inline_json + ";\n\nlet currentData",
        html,
        count=1,
        flags=re.DOTALL,
    )
    if count != 1:
        return False
    index_path.write_text(updated, encoding="utf-8")
    return True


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
        urls = get_roaster_urls(bm)
        print(f"[{i}/{len(BOOKMARKS)}] {name} ({len(urls)} URL{'s' if len(urls) != 1 else ''})")

        if provider is None:
            # Local deterministic extraction — no LLM involved
            coffees = []
            summaries = []
            errors = []
            methods = []
            for scrape_url in urls:
                found, found_summary, found_error, found_method = extract_roaster_local(
                    name, scrape_url, session, cache, strict_beans=not args.keep_formats)
                coffees.extend(found)
                if found_summary:
                    summaries.append(found_summary)
                if found_error:
                    errors.append(found_error)
                methods.append(found_method)
            coffees = _deduplicate_coffees(coffees)
            summary = summaries[0] if summaries else None
            error = "; ".join(dict.fromkeys(errors)) if errors and not coffees else None
            method = methods[0] if len(set(methods)) == 1 else "mixed"
        else:
            # Scrape
            scraped_parts = []
            pages = 0
            for scrape_url in urls:
                part, part_pages = scrape_roaster_pages(scrape_url, session)
                if part:
                    scraped_parts.append(part)
                pages += part_pages
            scraped_text = "\n\n".join(scraped_parts)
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
            structured = []
            structured_summary = None
            for scrape_url in urls:
                found, found_summary, _, _ = extract_roaster_local(
                    name, scrape_url, session, cache=None, strict_beans=not args.keep_formats
                )
                structured.extend(found)
                if found_summary and not structured_summary:
                    structured_summary = found_summary
            structured = _deduplicate_coffees(structured)
            coffees = reconcile_with_structured_data(
                coffees, structured, strict_beans=not args.keep_formats
            )
            coffees = _deduplicate_coffees(coffees)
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
    if update_index_data(output):
        print("Generated coffee_report.html and refreshed index.html data")
    else:
        print("Generated coffee_report.html (index.html data marker not found)")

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
