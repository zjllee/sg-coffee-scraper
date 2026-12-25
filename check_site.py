#!/usr/bin/env python3
"""Local gate for the published site: data sanity and a comparison with what is live.

    python check_site.py                 compare with origin/main
    python check_site.py --accept-drop   allow a fall in coverage you have reviewed

Exit 0 means safe to publish; exit 1 lists what blocks it. Page behaviour is
checked separately by tests/page_check.mjs.
"""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
ROW_KEYS = {"name", "origin", "process", "tasting_notes", "roast_level", "price",
            "weight", "price_per_100g", "url", "available", "currency"}
GRAMS = {"g": 1, "kg": 1000, "oz": 28.3495, "lb": 453.592}

# Deliberately independent of the scraper's own filter, so one bug cannot hide in both.
NOT_BEANS = re.compile(
    r"\b(jura|santoker|roaster machine|production roaster|sample roaster|grinder|kettle|"
    r"espresso machine|coffee machine|tumbler|mug(?!.*\bblend)|gift card|voucher|workshop|subscription|"
    r"capsules?|drip bags?|detergent|cleaner|matcha|doughnuts?|tote|t-?shirt|green beans?|unroasted|in-store|wholesale)\b", re.I)
SECRETS = re.compile(r"sk-ant-[\w-]{10,}|AIza[\w-]{30,}|sk-[A-Za-z0-9]{32,}")

FLOOR = 1.0                     # S$/100g below this is a misread weight or price
LOW, HIGH = 1.5, 300.0          # S$/100g outside this needs a look
MAX_STALE_SHARE = 0.25
MIN_SELLER_SHARE, MIN_ROW_SHARE = 0.9, 0.75


def number(text):
    m = re.search(r"\d+(?:\.\d+)?", str(text or "").replace(",", ""))
    return float(m.group()) if m else None


def grams(text):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(g|kg|oz|lb)\s*", str(text or ""), re.I)
    return float(m.group(1)) * GRAMS[m.group(2).lower()] if m else None


def when(text):
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def rows_by_seller(data):
    return {r["name"]: len(r.get("coffees") or []) for r in data["roasters"]}


def check_data(data, now=None):
    """Return (errors, warnings) for one dataset on its own."""
    now = now or datetime.now(timezone.utc)
    errors, warnings = [], []
    sellers = data.get("roasters") or []
    if not sellers:
        return ["no sellers in the data"], []
    names = [s.get("name") for s in sellers]
    for n in sorted({n for n in names if names.count(n) > 1}):
        errors.append(f"seller listed twice: {n}")

    stale = 0
    for s in sellers:
        coffees = s.get("coffees") or []
        if s.get("status") not in ("fresh", "stale", "failed"):
            errors.append(f"{s.get('name')}: unknown status {s.get('status')!r}")
        if s.get("status") == "stale":
            stale += 1
        checked = when(s.get("checked_at"))
        if coffees and not checked:
            errors.append(f"{s.get('name')}: prices have no last-checked time")
        elif coffees and now - checked > timedelta(days=30):
            warnings.append(f"{s['name']}: prices last checked {checked:%d %b %Y}")
        for c in coffees:
            at = f"{s['name']} / {c.get('name')}"
            if missing := ROW_KEYS - c.keys():
                errors.append(f"{at}: missing {', '.join(sorted(missing))}")
                continue
            if not c["name"]:
                errors.append(f"{at}: blank name")
            if NOT_BEANS.search(c["name"] or ""):
                errors.append(f"{at}: does not look like beans")
            if c["price"] and c["currency"] != "SGD":
                errors.append(f"{at}: currency is {c['currency'] or 'unknown'}, not SGD")
            if not str(c["url"] or "").startswith(("https://", "http://")):
                errors.append(f"{at}: no product link")
            per, price, weight = number(c["price_per_100g"]), number(c["price"]), grams(c["weight"])
            if c["price"] and (not price or "-" in c["price"]):
                errors.append(f"{at}: price is {c['price']}")
            if per is None:
                if price and weight:
                    errors.append(f"{at}: no price per 100g for {c['price']} and {c['weight']}")
                continue
            if not price or not weight:
                errors.append(f"{at}: price per 100g without a price and weight")
            elif abs(price / weight * 100 - per) > 0.02:
                errors.append(f"{at}: {c['price']} for {c['weight']} is not {c['price_per_100g']}/100g")
            elif per < FLOOR:
                errors.append(f"{at}: too cheap to be right, {c['price']} for {c['weight']}")
            elif not LOW <= per <= HIGH:
                warnings.append(f"{at}: unusual price, {c['price']} for {c['weight']} "
                                f"({c['price_per_100g']}/100g)")
    if stale > MAX_STALE_SHARE * len(sellers):
        errors.append(f"{stale} of {len(sellers)} sellers could not be refreshed; try again later")
    return errors, warnings


def check_drop(data, live):
    """Return (errors, warnings) for coverage lost since the live version."""
    new, old = rows_by_seller(data), rows_by_seller(live)
    errors, warnings = [], []
    with_rows = lambda d: sum(n > 0 for n in d.values())
    if with_rows(new) < MIN_SELLER_SHARE * with_rows(old):
        errors.append(f"sellers with coffees fell from {with_rows(old)} to {with_rows(new)}")
    if sum(new.values()) < MIN_ROW_SHARE * sum(old.values()):
        errors.append(f"rows fell from {sum(old.values())} to {sum(new.values())}")
    for name, n in old.items():
        now_n = new.get(name, 0)
        if n >= 5 and now_n == 0:
            errors.append(f"{name}: had {n} rows, now none")
        elif n >= 5 and now_n < n / 2:
            warnings.append(f"{name}: rows fell from {n} to {now_n}")
    return errors, warnings


def inline_data(html):
    """The JSON embedded in the page, or None."""
    start = html.find("const INLINE_DATA = ")
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(html, start + len("const INLINE_DATA = "))[0]
    except json.JSONDecodeError:
        return None


def check_files(data, root=ROOT):
    errors = []
    for name in ("index.html", "coffee_report.html"):
        path = root / name
        if not path.exists():
            errors.append(f"{name} is missing")
        elif inline_data(path.read_text(encoding="utf-8")) != data:
            errors.append(f"{name} was not rebuilt from roaster_data.json")
    try:
        runs = json.loads((root / "archives/manifest.json").read_text(encoding="utf-8"))["runs"]
        errors += [f"archive missing: {r['filename']}" for r in runs
                   if not (root / "archives" / r["filename"]).exists()]
        listed = {r["filename"] for r in runs} | {"manifest.json"}
        errors += [f"archives/{p.name} is not in the manifest" for p in (root / "archives").iterdir()
                   if p.name not in listed]
    except (OSError, ValueError, KeyError) as e:
        errors.append(f"archives/manifest.json unreadable: {e}")
    # Pages serves every tracked file, so look for keys in all of them.
    tracked = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True,
                             text=True, encoding="utf-8", check=True).stdout.split("\0")
    new = {p.relative_to(root).as_posix() for p in (root / "archives").glob("*")}
    for name in sorted({*filter(None, tracked), *new}):
        path = root / name
        if path.is_file() and SECRETS.search(path.read_text(encoding="utf-8", errors="ignore")):
            errors.append(f"{name} seems to contain an API key")
    return errors


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--accept-drop", action="store_true",
                    help="treat a fall in sellers or rows as reviewed")
    ap.add_argument("--against", default="origin/main", help="git ref that is live")
    args = ap.parse_args()

    data = json.loads((ROOT / "roaster_data.json").read_text(encoding="utf-8"))
    errors, warnings = check_data(data)
    errors += check_files(data)
    live = subprocess.run(["git", "show", f"{args.against}:roaster_data.json"], cwd=ROOT,
                          capture_output=True, text=True, encoding="utf-8")
    if live.returncode:
        errors.append(f"cannot read the live data from {args.against}")
    else:
        lost, thinner = check_drop(data, json.loads(live.stdout))
        warnings += thinner
        (warnings if args.accept_drop else errors).extend(lost)

    counts = rows_by_seller(data)
    print(f"{sum(counts.values())} rows from {sum(n > 0 for n in counts.values())} "
          f"of {len(counts)} sellers")
    for label, items in (("CHECK", warnings), ("BLOCK", errors)):
        for item in items[:40]:
            print(f"{label}  {item}")
        if len(items) > 40:
            print(f"{label}  ... and {len(items) - 40} more")
    print("Not safe to publish." if errors else "Data checks passed.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
