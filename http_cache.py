#!/usr/bin/env python3
"""
Tiny TTL disk cache for HTTP GET bodies.

Used by the local (no-LLM) extraction path so repeat runs are near-instant
and polite to the roaster sites. Cache files live in .cache/ (gitignored),
one JSON file per URL: {"url", "fetched_at", "body"}.
"""

import hashlib
import json
import time
from pathlib import Path


class HttpCache:
    def __init__(self, cache_dir: Path | str = Path(".cache"), ttl_seconds: int = 86_400):
        self.cache_dir = Path(cache_dir)
        self.ttl_seconds = ttl_seconds
        self.cache_dir.mkdir(exist_ok=True)

    def _path(self, url: str) -> Path:
        return self.cache_dir / (hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + ".json")

    def get(self, url: str) -> str | None:
        """Return the cached body if present and fresh, else None."""
        path = self._path(url)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - payload["fetched_at"] > self.ttl_seconds:
                return None
            return payload["body"]
        except (json.JSONDecodeError, KeyError, OSError):
            return None

    def put(self, url: str, body: str) -> None:
        try:
            self._path(url).write_text(
                json.dumps({"url": url, "fetched_at": time.time(), "body": body},
                           ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass  # cache is best-effort


def cached_get(session, url: str, cache: HttpCache | None = None,
               headers: dict | None = None, timeout: int = 20) -> str | None:
    """GET a URL through the cache. Returns body text, or None on failure.

    Only 200 responses are returned and cached; failures are never cached.
    """
    if cache is not None:
        body = cache.get(url)
        if body is not None:
            return body
    try:
        resp = session.get(url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        body = resp.text
    except Exception:
        return None
    if cache is not None:
        cache.put(url, body)
    return body
