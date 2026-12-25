# sg-coffee-scraper

A price list of roasted coffee beans from Singapore sellers. It reads each shop's public
catalogue and builds a single-page report with search, stock, weight, price-per-100g and
roaster filters, and earlier runs to browse. Extraction is local and deterministic: no API
key and no LLM.

## Setup

Needs Python 3.10+, Node 22+ and Chrome or Edge (for the page check), and Git.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Use

Nothing runs on a schedule and nothing is published unless you ask.

```powershell
pwsh -File update_site.ps1             # fetch shops older than 24 h, check, preview locally
pwsh -File update_site.ps1 -Publish    # re-check what you previewed, then commit and push
```

To refresh the data without the checks:

```powershell
.venv\Scripts\python.exe coffee_agent.py          # --force, --only NAME, --max-age HOURS, --keep-formats
```

To look for sellers that are not yet listed:

```powershell
.venv\Scripts\python.exe discover.py              # writes candidates.json for review
```

Opening `index.html` directly shows the latest run. Browsing earlier runs needs a server:
`python -m http.server 8000`, then <http://localhost:8000>.

## Sellers

`roasters.json` is the list the scraper reads. Add an entry with `name`, `url` and,
if known, `platform` (`shopify`, `woocommerce`, `squarespace` or `wix`). Add `"beans_only": true` if the shop sells only beans and lists them by farm name, and `"gst_added": true` if it adds GST only at checkout.

See [DOCS.md](DOCS.md) for how it works, the data format and the checks.
