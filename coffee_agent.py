#!/usr/bin/env python3
"""Refresh the Singapore coffee price catalogue and render its report."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from tempfile import NamedTemporaryFile

from fetcher import Fetcher, clean_url
from coffee_parsing import GST_NOTE, add_gst
from local_extractor import build_summary, extract_roaster_local


BASE = Path(__file__).parent



def generate_report(data: dict):
    """Fill page_template.html with the data; write coffee_report.html and index.html."""
    # Escaping every "<" also covers "</", so shop text cannot close the script tag.
    inline_json = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    template = Path(__file__).with_name("page_template.html").read_text(encoding="utf-8")
    html = template.replace("__INLINE_DATA__", inline_json, 1)
    for name in ("coffee_report.html", "index.html"):
        (BASE / name).write_text(html, encoding="utf-8")



def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write_json(path, data):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                            prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _legacy_roaster(roaster):
    rows = [{"url": None, "available": None, "currency": None, **row}
            for row in roaster.get("coffees", [])]
    default_status = ("stale" if rows else "failed") if roaster.get("error") else (
        "fresh" if rows else "failed")
    return {"checked_at": None, "status": default_status, **roaster, "coffees": rows}


def _timestamp(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _refresh_one(bookmark, old, fetcher, now, strict_beans):
    name, url = bookmark["name"], clean_url(bookmark["url"])
    coffees, summary, error, method = extract_roaster_local(
        name, url, fetcher, platform=bookmark.get("platform"), strict_beans=strict_beans,
        beans_only=bookmark.get("beans_only", False),
    )
    if bookmark.get("gst_added") and coffees:
        coffees = [add_gst(row) for row in coffees]
        summary = f"{build_summary(coffees)} · {GST_NOTE}"
    if old and old["coffees"] and (error or not coffees):
        return {**old, "url": url, "status": "stale",
                "error": error or "Shop returned zero coffees after previously listing coffees"}
    checked_at = now.astimezone(timezone.utc).isoformat(timespec="seconds") if error is None else (old or {}).get("checked_at")
    return {
        "name": name, "url": url, "coffees": coffees, "summary": summary,
        "error": error, "method": method, "status": "failed" if error else "fresh",
        "checked_at": checked_at,
    }


def refresh(bookmarks, previous, fetcher, *, now, max_age=24, force=False, only=None,
            strict_beans=True):
    """Return refreshed catalogue data, retaining usable previous rows on failure."""
    old = {roaster["name"]: _legacy_roaster(roaster) for roaster in previous.get("roasters", [])}
    results = {}
    with (ThreadPoolExecutor(max_workers=1) as shopify,
          ThreadPoolExecutor(max_workers=8) as other):
        for bookmark in bookmarks:
            name = bookmark["name"]
            prior = old.get(name)
            if only is not None and name not in only:
                if prior:
                    results[name] = prior
                continue
            checked = _timestamp(prior["checked_at"]) if prior else None
            if checked and prior.get("status") == "fresh" and not force and 0 <= (now - checked).total_seconds() / 3600 < max_age:
                results[name] = prior
                continue
            queue = shopify if bookmark.get("platform") == "shopify" else other
            results[name] = queue.submit(_refresh_one, bookmark, prior, fetcher, now, strict_beans)

        roasters = [result if isinstance(result, dict) else result.result() for result in results.values()]
    return {"scraped_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"), "provider": "local", "roasters": roasters}


def _coffee_data(data):
    return {roaster["name"]: sorted(json.dumps(row, sort_keys=True, ensure_ascii=False)
                                    for row in _legacy_roaster(roaster)["coffees"])
            for roaster in data.get("roasters", []) if roaster.get("coffees")}


def archive_previous_run(base, previous):
    scraped_at = previous.get("scraped_at") or "unknown"
    directory = base / "archives"
    filename = f"{scraped_at.replace(':', '-')}.json"
    directory.mkdir(exist_ok=True)
    archive = directory / filename
    manifest_path = directory / "manifest.json"
    manifest = _read_json(manifest_path, {"runs": []})
    if not archive.exists():
        _write_json(archive, previous)
    if any(run.get("filename") == filename for run in manifest["runs"]):
        return
    roasters = previous.get("roasters", [])
    manifest["runs"].append({
        "filename": filename, "scraped_at": scraped_at,
        "coffee_count": sum(len(roaster.get("coffees", [])) for roaster in roasters),
        "roaster_count": len(roasters), "provider": previous.get("provider", "unknown"),
    })
    manifest["runs"].sort(key=lambda run: run["scraped_at"], reverse=True)
    _write_json(manifest_path, manifest)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Refresh the Singapore coffee price catalogue.")
    parser.add_argument("--max-age", type=float, default=24, metavar="HOURS")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--only", action="append", metavar="NAME",
                        help="Refresh a named roaster. Repeat for multiple roasters.")
    parser.add_argument("--keep-formats", action="store_true",
                        help="Include drip bags, capsules and instant coffee.")
    args = parser.parse_args(argv)
    if not math.isfinite(args.max_age) or args.max_age < 0:
        parser.error("--max-age must be a finite, non-negative duration")
    bookmarks = _read_json(BASE / "roasters.json", [])
    names = {bookmark["name"].casefold(): bookmark["name"] for bookmark in bookmarks}
    only = None
    if args.only:
        unknown = [name for name in args.only if name.casefold() not in names]
        if unknown:
            parser.error(f"unknown roaster(s): {', '.join(unknown)}")
        only = {names[name.casefold()] for name in args.only}
    data_path = BASE / "roaster_data.json"
    previous = _read_json(data_path, {})
    output = refresh(bookmarks, previous, Fetcher(), now=datetime.now(timezone.utc),
                     max_age=args.max_age, force=args.force, only=only,
                     strict_beans=not args.keep_formats)
    if previous and _coffee_data(previous) != _coffee_data(output):
        archive_previous_run(BASE, previous)
    _write_json(data_path, output)
    generate_report(output)

    total = 0
    for roaster in output["roasters"]:
        count = len(roaster["coffees"])
        total += count
        error = f" ({roaster['error']})" if roaster.get("error") else ""
        print(f"{roaster['name']}: {count} rows, {roaster['status']}{error}")
    print(f"{total} coffee rows across {len(output['roasters'])} roasters")
    return 0 if total else 1


if __name__ == "__main__":
    raise SystemExit(main())

