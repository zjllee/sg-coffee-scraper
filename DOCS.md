# Documentation

## Files

| File | Purpose |
|------|---------|
| `coffee_agent.py` | Refreshes the data, archives the previous run and builds the page |
| `local_extractor.py` | Reads each platform's catalogue |
| `coffee_parsing.py` | Bean classification, weights, prices, origin, process and notes |
| `fetcher.py` | HTTP with rate limits and retries |
| `page_template.html` | The page's HTML, CSS and JavaScript; edit this, not the built pages |
| `check_site.py` | Publish gate for the data and built files |
| `tests/page_check.mjs` | Publish gate for page behaviour, in a real browser |
| `update_site.ps1` | Refresh, check, preview and publish |
| `discover.py` | Finds sellers that are not in `roasters.json` |
| `roasters.json` | Sellers to read |
| `roaster_data.json` | The latest data |
| `index.html`, `coffee_report.html` | The built page (identical) |
| `archives/` | Earlier runs, listed in `archives/manifest.json` |

## Refreshing: `coffee_agent.py`

| Option | Effect |
|--------|--------|
| `--max-age HOURS` | Reuse a shop checked more recently than this (default 24) |
| `--force` | Fetch every shop |
| `--only NAME` | Fetch the named shop; repeatable. Other shops keep their previous data |
| `--keep-formats` | Also keep drip bags, capsules and instant coffee |

A shop that fails, or lists nothing after previously listing coffees, keeps its previous
rows and is marked `stale`. The previous `roaster_data.json` is archived when the coffee
rows have changed. The command exits 1 if there are no rows at all.

### Reading shops: `local_extractor.py`

The platform comes from `roasters.json`, or is detected from the listing page.

| Platform | Source |
|----------|--------|
| Shopify | Storefront Catalog (`shopify_ucp`), falling back to `products.json` (`shopify_json`) |
| WooCommerce | Store API (`woocommerce_api`) |
| Squarespace | Collection JSON (`squarespace_json`) |
| Wix and others | Listing HTML: `wix`, `jsonld`, `microdata_og`, `css_platform`, `line_scan` |

If a platform source is missing, the HTML methods are tried. An incomplete catalogue
(for example, broken pagination) counts as a failure, so partial rows are not published.

`is_coffee_product` in `coffee_parsing.py` keeps roasted coffee and drops equipment,
merchandise, gift cards, subscriptions, classes, drinks, green coffee and, unless
`--keep-formats` is given, drip bags, capsules and instant coffee.

Without a coffee category, a product needs a bean word, an origin or a bag size to count.
Shops that sell nothing but beans can skip that rule with `"beans_only": true` in
`roasters.json`; use it where coffees are listed by farm name alone.

Shops marked `"gst_added": true` list prices without GST. The report adds 9% so they compare
fairly with the rest, and says so in the shop's summary line.

Shopify returns at most 10 variants a product. When a size or roast is missing because of
that, `_with_missing_variants` asks for it by name.

A bigger bag priced no higher than a smaller bag of the same coffee is left out as a
shop pricing slip, and prepaid multi-delivery options are skipped.

`fetcher.py` identifies itself as `sg-coffee-price-list/1.0`. It sends Shopify requests one
at a time, at least 1.5 s apart; other hosts get one request each at a time, eight in all.
It retries HTTP 429 and 5xx twice and waits as `Retry-After` asks, up to 120 s.

## Data: `roaster_data.json`

```json
{
  "scraped_at": "2026-12-25T06:00:00+00:00",
  "provider": "local",
  "roasters": [
    {
      "name": "Example Roasters",
      "url": "https://example.com/collections/coffee",
      "status": "fresh",
      "checked_at": "2026-12-25T06:00:00+00:00",
      "summary": "1 coffee · S$12.00 per 100g · origins: Ethiopia",
      "error": null,
      "method": "shopify_ucp",
      "coffees": [
        {
          "name": "Ethiopia Guji", "origin": "Ethiopia", "process": "Washed",
          "tasting_notes": "Jasmine, Lemon", "roast_level": "Light",
          "price": "$24.00", "weight": "200g", "price_per_100g": "$12.00",
          "url": "https://example.com/products/guji", "available": true, "currency": "SGD"
        }
      ]
    }
  ]
}
```

- `status` is `fresh`, `stale` (rows kept from an earlier check) or `failed` (no rows).
- `checked_at` is the last successful check, in UTC; it can be `null`.
- `available` is `true`, `false` (sold out) or `null` (unknown).
- Prices not in Singapore dollars carry their code, for example `USD 27.00`.

Older archives lack `status`, `checked_at`, `url`, `available` and `currency`, and a few
hold lists or `"$null"` where text is expected. The page accepts both.

## The page

`generate_report` in `coffee_agent.py` puts the data into `page_template.html` and writes
both built pages. After editing the template, rebuild them:

```powershell
.venv\Scripts\python.exe -c "import json, coffee_agent; coffee_agent.generate_report(json.load(open('roaster_data.json', encoding='utf-8')))"
```

- Coffee names link to the product when the shop gave an `http` or `https` address.
- **In stock only** is on for the latest run and off for archives. Unknown stock counts as
  in stock.
- **Best Value** is the lowest price per 100g among visible coffees that are not sold out.
- Price bands include the lower bound and exclude the upper. Unpriced rows are hidden while
  a bound is set.
- Each shop shows when it was checked (Singapore date), or that its prices are older because
  it could not be refreshed.
- Coffees and Roasters count what is visible, with `of N` when filtered. Attempted is the
  number of sellers in the run.

## Checks

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests
.venv\Scripts\python.exe check_site.py
node tests/page_check.mjs
```

### `check_site.py`

Exit 1 blocks publishing. It reports:

- **Data:** duplicate sellers; unknown status; rows without a checked time, product link or
  required field; non-beans; non-SGD, zero or negative prices; a price per 100g that is
  missing despite a price and weight, does not match them, or is under S$1.00; more than a quarter of sellers stale.
- **Coverage**, compared with `origin/main` (`--against REF`): under 90% of sellers with
  coffees, under 75% of rows, or a seller with five or more rows now having none.
  `--accept-drop` turns these into warnings once you have reviewed them.
- **Files:** built pages that do not match `roaster_data.json`; missing archives, or archive
  files not in the manifest; anything
  resembling an API key in a tracked file.

Unusual prices, prices over 30 days old and halved sellers are warnings.

### `tests/page_check.mjs`

Needs no npm packages. It serves the folder on localhost and drives headless Chrome or Edge
(`CHROME_PATH` overrides which) with no network access beyond this machine. It checks
`index.html` and a hostile fixture: figures against the embedded data, every filter and
sort, Best Value, each archive, a 390 px screen, injected HTML and console errors.

## Publishing: `update_site.ps1`

| Option | Effect |
|--------|--------|
| (none) | Fetch, run all three checks, open a local preview |
| `-Force` | Fetch every shop |
| `-NoFetch` | Check and preview what is already here |
| `-Publish` | On `main` with nothing staged: re-check without fetching, commit the data, pages and archives, and push |
| `-AcceptDrop` | Pass `--accept-drop` to the data check |
| `-NoPreview` | Do not start the preview server |
| `-MaxAge HOURS`, `-Port N` | Refresh age (24) and preview port (8017) |

`-Publish` only ships data: it stops if `main` has commits that are not live yet.

It expects the virtual environment at `.venv` and needs `node` and `git` on the path.

## Finding sellers: `discover.py`

Searches Shopify's public catalogue for coffee shipped from Singapore, looks at each shop
not in `roasters.json`, and writes `candidates.json` (ignored by Git) with a verdict of
`candidate`, `unverified` or `reject`. `--check URL ...` also looks at shops found
elsewhere; `--no-search` looks only at those. It never edits `roasters.json`.
