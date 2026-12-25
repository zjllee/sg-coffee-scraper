"""HTTP transport with a shared Shopify rate limit and per-host concurrency."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from threading import Lock, BoundedSemaphore, local
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests


USER_AGENT = "sg-coffee-price-list/1.0"


def clean_url(url: str) -> str:
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(key, value) for key, value in pairs
            if not key.lower().startswith("utm_") and key.lower() != "_gsid"]
    query = parts.query if len(kept) == len(pairs) else urlencode(kept)
    return urlunsplit(parts._replace(query=query))


class FetchStatus(Enum):
    OK = "ok"
    MISSING = "missing"
    BLOCKED = "blocked"
    NETWORK_ERROR = "network_error"
    HTTP_ERROR = "http_error"


@dataclass(frozen=True)
class FetchResult:
    status: FetchStatus
    url: str
    body: str = ""
    code: int | None = None
    headers: dict = field(default_factory=dict)
    error: str | None = None


class Fetcher:
    def __init__(self, session=None, *, clock=time.monotonic, wall_clock=time.time,
                 sleep=time.sleep, shopify_interval=1.5, retries=2, max_wait=120):
        self._session = session
        self._local = local()
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep
        self._shopify_interval = shopify_interval
        self._retries = retries
        self._max_wait = max_wait
        self._shopify_lock = Lock()
        self._shopify_ready = float("-inf")
        self._slots = BoundedSemaphore(8)
        self._host_locks = defaultdict(Lock)
        self._host_locks_guard = Lock()

    def _get_session(self):
        if self._session is not None:
            return self._session
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
        return self._local.session

    def _retry_delay(self, header, attempt):
        delay = 2 ** attempt
        if header:
            try:
                delay = float(header)
            except ValueError:
                try:
                    date = parsedate_to_datetime(header)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=timezone.utc)
                    delay = date.timestamp() - self._wall_clock()
                except (TypeError, ValueError, OverflowError):
                    pass
        return max(0, min(delay, self._max_wait))

    def _request(self, method, url, *, headers, payload, shopify):
        host = urlsplit(url).hostname
        with self._host_locks_guard:
            lock = self._host_locks[host]
        with lock:
            if shopify:
                wait = self._shopify_ready - self._clock()
                if wait > 0:
                    self._sleep(wait)
                self._shopify_ready = self._clock() + self._shopify_interval
                return self._send(method, url, headers, payload)
            with self._slots:
                return self._send(method, url, headers, payload)

    def _send(self, method, url, headers, payload):
        return self._get_session().request(
            method, url, headers=headers, json=payload,
            timeout=20, allow_redirects=False,
        )

    def fetch(self, url, *, method="GET", headers=None, payload=None, shopify=False):
        headers = {key: value for key, value in (headers or {}).items()
                   if key.lower() != "user-agent"}
        headers["User-Agent"] = USER_AGENT
        if shopify:
            with self._shopify_lock:
                return self._fetch(url, method, headers, payload, shopify=True)
        return self._fetch(url, method, headers, payload, shopify=False)

    def _fetch(self, url, method, headers, payload, *, shopify):
        url = clean_url(url)
        for _ in range(11):
            for attempt in range(self._retries + 1):
                try:
                    response = self._request(method, url, headers=headers,
                                             payload=payload, shopify=shopify)
                except requests.RequestException as exc:
                    return FetchResult(FetchStatus.NETWORK_ERROR, url, error=str(exc))
                code = response.status_code
                if code != 429 and not 500 <= code <= 599:
                    break
                delay = self._retry_delay(response.headers.get("Retry-After"), attempt)
                if shopify and code == 429:
                    self._shopify_ready = max(self._shopify_ready, self._clock() + delay)
                elif attempt < self._retries:
                    self._sleep(delay)

            final_url = clean_url(response.url or url)
            location = response.headers.get("Location")
            if location and code in (301, 302, 303, 307, 308):
                url = clean_url(urljoin(final_url, location))
                if code == 303 or (code in (301, 302) and method == "POST"):
                    method, payload = "GET", None
                continue
            if 200 <= code < 300:
                status = FetchStatus.OK
            elif code == 404:
                status = FetchStatus.MISSING
            elif code in (403, 429):
                status = FetchStatus.BLOCKED
            else:
                status = FetchStatus.HTTP_ERROR
            return FetchResult(status, final_url, response.text, code, dict(response.headers),
                               None if status is FetchStatus.OK else f"HTTP {code}")
        return FetchResult(FetchStatus.HTTP_ERROR, url, error="Too many redirects")

