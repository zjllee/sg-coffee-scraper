# sg-coffee-scraper

Scrapes specialty coffee bean listings from 40+ Singapore roasters and generates browsable reports.

Two scrapers are available:

| Script | Extraction method | API key needed? | Speed | Accuracy |
|--------|------------------|-----------------|-------|----------|
| `scrape.py` | Regex/heuristics | No | Fast (~30s, async) | Good for Shopify sites |
| `coffee_agent.py` | Local deterministic (default) or LLM | No (local) | ~1-2 min (local) | Best overall |

`coffee_agent.py` supports five extraction providers:

| Provider | Cost | Speed | Setup |
|----------|------|-------|-------|
| `local` (default) | Free · no key · no LLM | ~1-2 min (instant on cached re-runs) | None |
| `anthropic` | ~$3-5/run | ~10 min | `ANTHROPIC_API_KEY` in .env |
| `openai` | Usage-based | Varies | OpenAI-compatible endpoint variables in `.env` |
| `gemini` | Free (15 RPM) | ~3 min | `GOOGLE_GEMINI_API_KEY` in .env ([get key](https://aistudio.google.com/apikey)) |
| `ollama` | Free (local LLM) | Varies | Install [Ollama](https://ollama.com), pull a model, run `ollama serve` |

The `local` provider extracts deterministically with zero token usage: it reads
platform product APIs (Shopify `products.json`, WooCommerce Store API,
Squarespace collection JSON), then falls back through JSON-LD structured data,
microdata/OpenGraph, platform CSS selectors, and finally a text line scan. Each
roaster's result records which `method` extracted it. Fetched pages are cached
in `.cache/` for 24h (`--no-cache` / `--cache-ttl HOURS` to control).

## What it extracts

- Coffee name, roaster, origin, process, roast level
- Tasting notes
- Price, weight, price per 100g

## Setup

```bash
pip install -r requirements.txt
```

Requires Python 3.10+.

For `coffee_agent.py` with an LLM provider (not needed for the default `local` mode), create a `.env` file:

```bash
cp .env.example .env
# edit .env and add your API key(s)
```

The default provider is always `local` (zero tokens). Use the `--provider` flag at runtime to opt into an LLM; `LLM_PROVIDER` in `.env` is no longer used as the default.

## Usage

### Option 1: Regex scraper (no API key)

```bash
python scrape.py
```

Outputs `coffees.json` and `index.html`.

### Option 2: Full report scraper

```bash
# Default: local deterministic extraction (no API key, no LLM, no tokens)
python coffee_agent.py

# Optional LLM providers
python coffee_agent.py --provider anthropic
python coffee_agent.py --provider openai
python coffee_agent.py --provider gemini
python coffee_agent.py --provider ollama

# Test a subset of roasters (repeat --roaster for more than one)
python coffee_agent.py --provider local --roaster "Nylon Coffee Roasters"
python coffee_agent.py --provider local --roaster "Nylon Coffee Roasters" --roaster "Autumn Brews"
```

Outputs `roaster_data.json`, `coffee_report.html`, and `index.html`.

The default `local` mode parses structured product data directly (see provider
table above) — no LLM involved. The LLM providers extract from scraped page
text instead and can produce richer tasting notes on sites that expose no
structured data.

LLM extraction sends complete product blocks in batches instead of truncating
the catalogue. Set `LLM_BATCH_CHAR_LIMIT` in `.env` to adjust the default
18,000-character batch target. Products omitted from a multi-product response
are retried once individually.

**Coffee-bean filtering.** Every extraction path runs each product through a
shared title-first classifier (`is_coffee_product` in `coffee_parsing.py`) so
the report holds roasted coffee only. It drops equipment, resold gear brands,
merch, gift cards, subscriptions, classes, ready-to-drink / bottled drinks,
alt-milks, chocolate & tea, and — by default (strict "beans only") — drip bags,
capsules, pods and instant coffee. Flavour words that double as tasting notes
(e.g. "Milk Chocolate") are kept when the title also names an origin. To also
keep drip bags / capsules / instant coffee:

```bash
python coffee_agent.py --keep-formats
```

The Best Value card in the report recomputes over whatever is currently visible,
so it reflects the roaster, search, weight and price filters together.

**Price / 100g filter.** The report has a price-per-100g band filter (`< $5`,
`$5–10`, `$10–20`, `$20+`) plus free-form min/max boxes. Two uses:

- **Browse a price tier** — e.g. show only sub-$10 beans.
- **Hide extraction artifacts** — a few listings parse a serving size as a bag
  weight (a 350g cafe drink at $3.20 reads as $0.91/100g) or a sample size as a
  retail bag, which otherwise dominate the Best Value card. Setting a minimum of
  ~$2 removes them without touching the scraper. A maximum trims the other tail.

Bounds are inclusive at the bottom, exclusive at the top; rows with no
price-per-100g are hidden while any bound is set.

The **Coffees** and **Roasters** counters at the top of the report track the
visible set and show `of N` when a filter is narrowing them, as does each
roaster's own `(12 of 39 coffees)` header. **Attempted** describes the scrape
run, so it never changes.

## Output files

| File | Source | Description |
|------|--------|-------------|
| `coffees.json` | `scrape.py` | Flat list of all coffees with roaster metadata |
| `index.html` | `coffee_agent.py` | Interactive HTML report with search, filters, and archive picker |
| `roaster_data.json` | `coffee_agent.py` | Coffees grouped by roaster, with summaries and error logging |
| `coffee_report.html` | `coffee_agent.py` | Chart-only price-per-100g report with average/minimum/ranked-price sorting and toggleable per-roaster item details |
| `archives/` | `coffee_agent.py` | Archived previous runs (git-ignored) |

## Roasters

The canonical roaster list is `roasters.json` — both scrapers load it at startup. To add a roaster, add one `{"name": ..., "url": ...}` entry there (and optionally to the human-readable `sg_roasters.md`). When a roaster needs multiple collection pages, keep `url` as the primary shop link and add an optional `"additional_urls": [...]` array. Results from all URLs are merged and deduplicated.

## Archives

Each run of `coffee_agent.py` automatically archives the previous `roaster_data.json` to `archives/`. The HTML report includes an archive picker to browse previous runs.

To browse archives, serve the project directory (needed for CORS):

```bash
python -m http.server 8000
# Then open http://localhost:8000
```

## Documentation

See [DOCS.md](DOCS.md) for detailed documentation of the project architecture, functions, and data formats.
