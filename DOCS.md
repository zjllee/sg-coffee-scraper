# Documentation

Detailed reference for the sg-coffee-scraper project.

## Project structure

```
sg-coffee-scraper/
  scrape.py             # Regex-based scraper (no API key needed)
  coffee_agent.py       # Full report scraper (local deterministic default, or LLM)
  local_extractor.py    # Zero-LLM tiered extraction backend for coffee_agent.py
  coffee_parsing.py     # Shared pure parsing/normalization helpers
  http_cache.py         # TTL disk cache for HTTP GETs (local provider)
  llm_providers.py      # LLM provider abstraction (Anthropic, Gemini, Ollama)
  roasters.json         # Canonical roaster list (consumed by both scrapers)
  sg_roasters.md        # Human-readable copy of the roaster list
  requirements.txt      # Python dependencies
  .env.example          # Template for API key config
  .gitignore            # Ignores .env, __pycache__, .venv, .cache/
  README.md             # Quick-start guide
  DOCS.md               # This file
  coffees.json          # Output: flat coffee list (scrape.py)
  index.html            # Output: interactive HTML report (coffee_agent.py)
  coffee_report.html    # Output: chart-only price report (coffee_agent.py)
  roaster_data.json     # Output: grouped coffee data (coffee_agent.py)
  .cache/               # Cached HTTP bodies, 24h TTL (git-ignored)
  archives/             # Archived previous runs
    manifest.json       # Index of all archived runs
    <timestamp>.json    # Archived roaster_data.json per run
```

---

## scrape.py

Async scraper using `httpx` and `BeautifulSoup`. Extracts coffee data using regex heuristics — no API key needed.

### How it works

1. For each roaster, tries the Shopify `/products.json` endpoint first (most SG roasters use Shopify).
2. Falls back to HTML scraping with pagination (`?page=2`, `?page=3`, etc.) for non-Shopify sites.
3. Extracts fields using regex pattern matching.
4. Outputs `coffees.json`, generates `index.html` and `coffees.md`.

### Constants

| Constant | Value | Description |
|----------|-------|-------------|
| `TOTAL_LIMIT` | 500,000 | Max total scraped text chars across all roasters |
| `TIMEOUT` | 20 | HTTP request timeout in seconds |
| `HEADERS` | Browser UA | User-Agent and Accept headers to avoid blocks |

### Functions

#### Web fetching

| Function | Description |
|----------|-------------|
| `get_base_url(url)` | Extracts `scheme://host` from a full URL |
| `try_shopify_json(client, base_url)` | Fetches all products via Shopify's `/products.json?limit=250&page=N`. Returns list of product dicts, or `None` if not a Shopify site. Paginates up to 10 pages. |
| `fetch_pages(client, start_url, max_pages=5)` | HTML fallback. Fetches the start URL and probes `?page=2..5`. Stops early if a page is empty or identical to the previous. Returns concatenated text. |

#### Extraction (regex-based)

| Function | Description |
|----------|-------------|
| `extract_shopify_coffees(products, roaster_name)` | Filters Shopify product JSON to coffee-only items using keyword matching. Extracts name, price, weight from the first variant, then uses regex helpers for origin/process/notes. |
| `extract_coffees_from_html(html_text, roaster_name, url)` | Fallback extractor for non-Shopify HTML. Scans for lines containing price patterns (`$XX.XX`) and extracts what it can. Less accurate. |
| `parse_price(text)` | Regex for `$XX.XX` patterns. Returns formatted price string or `None`. |
| `parse_weight(text)` | Regex for weight patterns like `200g`, `1kg`. Returns normalized string or `None`. |
| `compute_price_per_100g(price, weight)` | Calculates price per 100g from price and weight strings. Handles g, kg, oz, lb. Returns `$X.XX` or `None`. |
| `guess_origin(text)` | Matches against a list of ~40 coffee-producing countries/regions. Returns first match or `"Blend"` if blend keyword found. |
| `guess_process(text)` | Matches against common processing methods (natural, washed, honey, anaerobic, etc.). Ordered longest-first to prefer "natural anaerobic" over "natural". |
| `guess_roast_level(text)` | Matches compound levels first (light-medium), then simple levels (light, medium, dark, espresso, filter, omni). |
| `extract_tasting_notes(text)` | Regex for patterns like "Tasting notes: X, Y, Z". Cuts off at common stop words (Roast Profile, Region, etc.) to avoid capturing non-note text. |

#### Orchestration

| Function | Description |
|----------|-------------|
| `scrape_roaster(client, bookmark, semaphore)` | Scrapes one roaster: tries Shopify JSON, falls back to HTML. Returns a dict with roaster name, URL, coffees list, method used, and timestamp. |
| `main()` | Runs all roasters concurrently (semaphore limits to 5 at a time). Collects results, saves `coffees.json`, generates `index.html`. |
| `generate_html(data)` | Builds a static HTML page with CSS-styled cards, stats bar, and JS-powered search/filter by origin and roast level. |

---

## coffee_agent.py

Full report scraper. Defaults to local deterministic extraction (no API key, no LLM, zero tokens); optionally uses an LLM provider for extraction from page text.

### Usage

```bash
# Default: local deterministic extraction (no API key, no tokens)
python coffee_agent.py

# Cache control (local provider only)
python coffee_agent.py --no-cache
python coffee_agent.py --cache-ttl 6

# Also keep drip bags / capsules / instant coffee (default is beans-only)
python coffee_agent.py --keep-formats

# LLM providers
python coffee_agent.py --provider anthropic
python coffee_agent.py --provider gemini
python coffee_agent.py --provider ollama
```

The default is always `local` — `LLM_PROVIDER` in `.env` is deliberately not
used as the default anymore, so a plain `python coffee_agent.py` can never
consume API tokens. Pass `--provider` explicitly to use an LLM.

### Local extraction (local_extractor.py)

`extract_roaster_local(name, url, session, cache)` replaces the fetch + LLM
extraction pair when `--provider local` (the default) is active. It walks a
tier ladder — the first tier yielding at least one coffee wins, and the tier
name is recorded in the roaster's `method` field in `roaster_data.json`:

| Tier | Method | How it works |
|------|--------|--------------|
| 1a | `shopify_json` | `{base}/products.json` (paginated, raw dicts). One record per size variant; grind-only variants deduped by (price, weight). |
| 1b | `woocommerce_api` | Public WooCommerce Store API `/wp-json/wc/store/v1/products` (prices arrive in minor units and are divided by `10^currency_minor_unit`). |
| 1c | `squarespace_json` | Squarespace collection URL + `?format=json` (`items[].structuredContent.variants[]`). |
| 2 | `jsonld` | Raw HTML pages parsed for `<script type="application/ld+json">` schema.org `Product` objects (tolerates `@graph`, `ItemList`, lists). |
| 3 | `microdata_og` | `itemtype=schema.org/Product` microdata scopes; OpenGraph `product` meta tags. |
| 4 | `css_platform` | Platform-specific CSS selectors (WooCommerce `ul.products li.product`, Squarespace `.ProductList-item`) and Wix's embedded `wix-warmup-data` JSON. |
| 5 | `line_scan` | Last resort: text lines containing a price pattern and a coffee keyword. |

All tiers funnel through `_make_record()`, which applies the shared
`coffee_parsing` helpers so every record carries the identical 8-key schema
the report consumes. `build_summary()` generates the per-roaster one-liner
(count, price-per-100g range, top origins/process/roasts) deterministically.

**Coffee-bean gate.** `_make_record()` (and the Shopify path's
`extract_shopify_coffees()`) reject non-coffee products up front via
`is_coffee_product(title, context, *, product_type, tags, strict_beans)` — the
single classifier for every path. It is **title-first**:

1. *Hard excludes* (title): equipment, resold gear brands (Breville, Ceado,
   Timemore, De'Longhi…), merch, gift cards, subscriptions, classes, RTD /
   bottled drinks, alt-milks, plus a liquid-volume rule (`\d+ml|l` → a drink,
   never beans). In strict mode also drip bags / capsules / pods / instant /
   soluble (the `--keep-formats` flag skips this rung).
2. *Signals*: a real origin (via `guess_origin`, excluding its "Blend" value) or
   an explicit bean term (`beans`, `single origin`, `decaf`, `geisha`…) is
   **strong**; `coffee`/`roast`/`blend`/`espresso` are **weak**.
3. *Soft excludes* (chocolate, tea, milk, cold brew, latte…) drop a product
   only when it has no strong signal — so "Colombia Milk Chocolate" survives via
   its origin but "Hot Chocolate" does not.
4. A strong signal is trusted outright (even over a noisy tag).
5. Otherwise a non-coffee `product_type` or category tag (`Accessories`,
   `Machines`, `Tea`…) rejects — catching brand-named gear with no keyword.
6. A positive `product_type` ("Coffee") or a weak keyword keeps it; else the
   description/tags get one last chance.

Shared helpers live in `coffee_parsing.py` (also used by `scrape.py`):
`parse_price`, `parse_weight`, `compute_price_per_100g`, `guess_origin`,
`guess_process`, `guess_roast_level`, `extract_tasting_notes`,
`is_coffee_product`, `extract_shopify_coffees`.

HTTP GETs in the local path go through `http_cache.py` (`.cache/`, 24h TTL,
sha256-keyed files) so re-runs are near-instant; disable with `--no-cache`.

### LLM providers (llm_providers.py)

| Provider | Cost | Speed | Setup |
|----------|------|-------|-------|
| `anthropic` | ~$3-5/run | ~10 min | `ANTHROPIC_API_KEY` in .env |
| `gemini` | Free (15 RPM) | ~3 min | `GOOGLE_GEMINI_API_KEY` in .env ([get key](https://aistudio.google.com/apikey)) |
| `ollama` | Free (local) | Varies | Install Ollama, `ollama pull llama3.1`, `ollama serve` |

**Env vars:**
| Variable | Default | Description |
|----------|---------|-------------|
| `LLM_PROVIDER` | — | Legacy; no longer consulted (default is always `local`) |
| `ANTHROPIC_API_KEY` | — | Required for anthropic provider |
| `ANTHROPIC_MODEL` | `claude-sonnet-4-20250514` | Anthropic model to use |
| `GOOGLE_GEMINI_API_KEY` | — | Required for gemini provider |
| `GEMINI_MODEL` | `gemini-2.0-flash` | Gemini model to use |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama server URL |
| `OLLAMA_MODEL` | `qwen3:8b` | Ollama model to use |

### How it works

1. Archives previous run's data (if any) to `archives/`.
2. For each roaster, tries Shopify `/products.json` first.
3. Pre-filters products to remove non-coffee items before sending to LLM.
4. Enriches each Shopify item with its product detail content.
5. Packs complete product blocks into bounded LLM batches without splitting a product.
6. Falls back to complete HTML-page batches for non-Shopify sites.
7. Retries a product once by itself when a multi-product response omits it.
8. Deduplicates batch results and verifies commercial fields deterministically.
9. Outputs `roaster_data.json` and generates `coffee_report.html` + `index.html`.

### Archive system

Each run automatically archives the previous `roaster_data.json` to `archives/<timestamp>.json` and updates `archives/manifest.json`. The HTML report includes an archive picker dropdown to browse previous runs.

**Note:** Archive browsing in the HTML report requires an HTTP server (due to browser CORS restrictions on `file://`). The latest run always works when opening the file directly.

```bash
# To browse archives, serve the project directory:
python -m http.server 8000
# Then open http://localhost:8000
```

### Constants

| Constant | Value | Description |
|----------|-------|-------------|
| `TIMEOUT` | 20 | HTTP request timeout in seconds |
| `PAGE_CHAR_LIMIT` | 15,000 | Max chars per HTML page sent to LLM |
| `LLM_BATCH_CHAR_LIMIT` | 18,000 | Target maximum characters per LLM batch; complete units are never split |
| `EXTRACTION_PROMPT` | (see source) | Prompt instructing LLM to return structured JSON |

### Functions

#### Web fetching

| Function | Description |
|----------|-------------|
| `get_base_url(url)` | Extracts `scheme://host` from a full URL. |
| `fetch_page(url, session)` | Fetches a single URL, strips scripts/styles, returns cleaned text. Returns `None` on any HTTP error. |
| `fetch_shopify_json(shop_url, session)` | Fetches Shopify product JSON while preserving a requested `/collections/<handle>` scope, pre-filters with `_is_likely_coffee()`, enriches product details, and formats complete product blocks. Returns `None` if not Shopify. |
| `_is_likely_coffee(product)` | Pre-filter for Shopify products on the LLM path. Delegates to the shared `is_coffee_product()` classifier (see `coffee_parsing.py`) so the LLM and local paths agree on what counts as coffee. |
| `_format_shopify_products(products)` | Converts Shopify product dicts into complete, explicitly delimited product blocks with title, type, tags, product-page content, and all variants. |
| `scrape_roaster_pages(url, session)` | Main fetch function. Tries complete Shopify product blocks first, then complete HTML pages (up to 5 pages). Returns `(text, pages_fetched)`. |

#### LLM extraction

| Function | Description |
|----------|-------------|
| `extract_coffees(provider, roaster_name, scraped_text)` | Sends scraped text + extraction prompt to the selected LLM provider. Parses the JSON response. Returns `(coffees_list, summary, error)`. Handles JSON parse errors and LLM errors gracefully, returning the specific error string. |
| `extract_coffees_batched(provider, roaster_name, scraped_text)` | Packs complete products/pages into bounded calls, retries omitted products once, and deduplicates the combined results. |

The extraction prompt instructs the LLM to:
- Extract only coffee beans (ignore equipment, merch, accessories)
- Create one entry per size variant (e.g. 200g and 1kg = 2 entries)
- Calculate `price_per_100g` when price and weight are available
- Return raw JSON with no markdown fences

#### HTML report generation

| Function | Description |
|----------|-------------|
| `generate_report(data, provider_name)` | Generates the chart-only `coffee_report.html`. The horizontal min–average–max chart uses eligible 100g–399g rows priced from S$5–S$30 per 100g and can be ordered by average, minimum, second-lowest, or third-lowest price. Each roaster has an Items toggle that shows the coffee rows behind the active sorting criterion, including ties. Roasters without enough eligible rows sort last for ranked-price modes. Includes an archive picker for browsing previous runs. |

### Price / 100g filter (frontend)

A band filter on the `PER 100G` column, used to browse a price tier and to
exclude implausible values that survive extraction (e.g. a cafe drink whose cup
volume was parsed as bag weight, giving ~$0.91/100g).

| Piece | Role |
|-------|------|
| `priceMin` / `priceMax` (JS globals) | The bounds, in dollars per 100g. `null` = unbounded. Match is `per >= priceMin && per < priceMax` — lower bound inclusive, upper exclusive, so adjacent bands don't double-count. |
| `setPriceBand(btn, min, max)` | Preset buttons (`All`, `< $5`, `$5–10`, `$10–20`, `$20+`). Writes the bounds into the two number inputs, which remain the source of truth. |
| `onPriceInput()` | Reads the `#priceMin` / `#priceMax` inputs on every keystroke. Re-highlights a preset button when the typed pair matches a band exactly, otherwise clears the highlight. |
| `applyFilters()` | Rows with no parseable price per 100g are hidden whenever either bound is set — they can't answer a price question either way. When no bound is set they are unaffected. |

`applyFilters()` also hides a roaster card whose every row was filtered out (it
previously only did so for search). Roasters that scraped zero coffees have no
rows at all and stay visible so their error is still reported.

### Filter-aware counts

`updateStats(shownCoffees, shownRoasters)` fills the **Coffees** and **Roasters**
stat tiles from the counts `applyFilters()` accumulated while walking the cards,
and adds an `of N` sub-line whenever the number is below the run total. Run
totals live in the `totalCoffees` / `totalRoasters` globals, set by `renderAll()`
so they follow the archive picker. **Attempted** is a property of the run, not of
the view, so it stays fixed.

Each card's own `h2 .count` header is rewritten in the same pass, reading
`(12 of 39 coffees)` when narrowed and `(39 coffees)` otherwise. The count lives
in its own `<span class="count">`, so `h2.childNodes[0]` — which
`buildRoasterDropdown()` and `updateBestValue()` use to read the roaster name —
is untouched.

The italic `roaster-summary` line is built server-side by `build_summary()` and
still describes the roaster's full catalogue, not the filtered view.

#### Archive

| Function | Description |
|----------|-------------|
| `archive_previous_run()` | Copies current `roaster_data.json` to `archives/<timestamp>.json` and updates `archives/manifest.json` with run metadata. |

#### Orchestration

| Function | Description |
|----------|-------------|
| `main()` | Parses `--provider` flag, archives previous run, iterates through all roasters sequentially. For each: scrapes pages, sends to LLM, collects results. Prints progress to console. Saves `roaster_data.json`, generates `coffee_report.html` + `index.html`, prints summary with failure list. |

### Error handling

Errors are captured at multiple levels and stored in `roaster_data.json`:

| Error type | Stored as | Example |
|------------|-----------|---------|
| HTTP fetch failure | `"No content could be fetched from the site."` | SSL cert error, timeout, 403 |
| JSON parse error | `"JSON parse error: Unterminated string..."` | Response truncated at token limit |
| LLM API error | `"Anthropic API error: ..."` / `"Gemini API error: ..."` | Rate limit, auth failure |
| No products found | `"No coffees found on page."` | Empty/JS-rendered page |

### Cost estimate

| Provider | Full run (43 roasters) | Notes |
|----------|----------------------|-------|
| Anthropic (Sonnet) | ~$3-5 | $3/M input, $15/M output tokens |
| Gemini (Flash) | Free | 15 RPM, 1M TPM free tier |
| Ollama (local) | Free | Requires local GPU, quality varies by model |

---

## Data formats

### coffees.json (from scrape.py)

```json
{
  "coffees": [
    {
      "name": "Ethiopia Yirgacheffe",
      "roaster": "Nylon Coffee Roasters",
      "origin": "Ethiopia",
      "process": "Washed",
      "tasting_notes": "Blueberry, jasmine, lemon",
      "price": "$28.00",
      "weight": "200g",
      "price_per_100g": "$14.00",
      "roast_level": "Light"
    }
  ],
  "summary": "Found 1557 coffees from 43 roasters...",
  "last_updated": "2026-03-22 10:00 UTC",
  "roasters": [
    { "name": "...", "url": "...", "coffee_count": 17, "method": "shopify_json" }
  ],
  "errors": []
}
```

### roaster_data.json (from coffee_agent.py)

```json
{
  "scraped_at": "2026-03-22T10:00:00",
  "provider": "gemini",
  "roasters": [
    {
      "name": "Nylon Coffee Roasters",
      "url": "https://nylon.coffee/collections/coffee",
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
      "summary": "Nylon offers single-origin coffees from...",
      "error": null,
      "method": "shopify_json"
    }
  ]
}
```

Each roaster entry also carries a `method` field recording how it was
extracted: one of the local tier names (`shopify_json`, `woocommerce_api`,
`squarespace_json`, `jsonld`, `microdata_og`, `css_platform`, `line_scan`,
`none`) or `llm` when an LLM provider was used. The report JS ignores it;
it exists for debugging extraction quality per roaster.

### Key differences between outputs

| | `coffees.json` | `roaster_data.json` |
|--|----------------|---------------------|
| Structure | Flat list of all coffees | Grouped by roaster |
| `roaster` field | On each coffee | Parent object |
| Summary | One global summary | Per-roaster summaries |
| Error tracking | Global errors list | Per-roaster error field |
| Extraction method | Regex heuristics | Local tier ladder (default) or LLM |

---

## Adding a new roaster

1. Add a `{"name": ..., "url": ...}` entry to `roasters.json` (both scrapers load it at startup). For multiple collection pages, add `"additional_urls": [...]`; `url` remains the primary shop link.
2. Optionally add it to the human-readable `sg_roasters.md`
3. The URL should point to the roaster's coffee/beans collection page
4. Shopify stores work best (auto-detected via `/products.json`); WooCommerce and Squarespace stores are also extracted via their public JSON endpoints
5. Other stores fall back through JSON-LD → microdata → CSS selectors → line scan (or LLM text extraction when using an LLM provider)
