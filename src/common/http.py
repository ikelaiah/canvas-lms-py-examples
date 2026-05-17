"""Shared HTTP helpers for Canvas API example scripts.

Provides three layers of defense against rate limiting and transient
errors:

  1. Per-request retry (request_with_retry) — bounded by MAX_ATTEMPTS,
     caps backoff at MAX_RETRY_DELAY, respects Retry-After when present.

  2. Jittered backoff (_backoff_with_jitter) — randomises the wait so
     parallel workers don't synchronise their retries on 429.

  3. Global RateLimitGate — when many 429s arrive in a short window
     across all callers, EVERYONE pauses briefly so Canvas can recover.

Plus:

  4. paginate() — follows Canvas's `Link: rel="next"` headers, yielding
     items page by page. Logs progress with "page N/M" when possible.

A single process-wide RateLimitGate instance is shared across all
callers — import `_rate_limit_gate` only if you need to introspect
it; normal users just call request_with_retry() and paginate().
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Iterator
from urllib.parse import parse_qs, urlparse

import requests


# ---------------------------------------------------------------------------
# Tunable constants
# ---------------------------------------------------------------------------
# Canvas caps per_page at 100 for most endpoints.
PAGE_SIZE = 100

# Per-request socket timeout. 60s is generous; Canvas usually responds in <2s.
REQUEST_TIMEOUT = 60

# Hard cap on any single retry wait. Protects against:
#   (a) bad Retry-After headers (date strings, huge integers),
#   (b) Canvas asking us to sleep longer than we're willing to.
MAX_RETRY_DELAY = 60

# Max attempts per request before we give up. 6 attempts × capped
# backoff = up to ~3 minutes per request worst case.
MAX_ATTEMPTS = 6

# Global cooldown tuning. When this many 429s arrive within
# COOLDOWN_WINDOW seconds, all callers pause for COOLDOWN_PAUSE seconds.
COOLDOWN_TRIGGER = 3
COOLDOWN_WINDOW = 10.0
COOLDOWN_PAUSE = 30.0

log = logging.getLogger("canvas")


# ---------------------------------------------------------------------------
# Rate-limit cooldown
# ---------------------------------------------------------------------------
class RateLimitGate:
    """Coordinates a global pause when many 429s arrive in a short window.

    Each caller invokes wait_if_paused() before a request and note_429()
    after receiving one. When too many 429s pile up, the gate "closes"
    — all callers calling wait_if_paused() will block until the pause
    expires.

    Thread-safe: all state mutations are under a single Lock. Monotonic
    clock so daylight-saving / NTP adjustments can't confuse it.
    """

    def __init__(
        self,
        trigger: int = COOLDOWN_TRIGGER,
        window: float = COOLDOWN_WINDOW,
        pause: float = COOLDOWN_PAUSE,
    ) -> None:
        self._trigger = trigger
        self._window = window
        self._pause = pause
        self._lock = threading.Lock()
        self._recent_429s: list[float] = []
        self._paused_until: float = 0.0

    def wait_if_paused(self) -> None:
        """Block (outside the lock) until the global pause has elapsed."""
        with self._lock:
            remaining = self._paused_until - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

    def note_429(self) -> None:
        """Record a 429 hit. May trip the gate into the paused state."""
        now = time.monotonic()
        with self._lock:
            cutoff = now - self._window
            self._recent_429s = [t for t in self._recent_429s if t >= cutoff]
            self._recent_429s.append(now)

            if now < self._paused_until:
                return

            if len(self._recent_429s) >= self._trigger:
                self._paused_until = now + self._pause
                self._recent_429s.clear()
                log.warning(
                    "Rate-limit cooldown: %d×429 within %.0fs — pausing all "
                    "workers for %.0fs.",
                    self._trigger, self._window, self._pause,
                )


# Shared process-wide instance.
_rate_limit_gate = RateLimitGate()


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------
def page_number_from_url(url: str) -> int | None:
    """Extract the `page` query param from a Canvas pagination URL.

    Used purely for logging — Canvas returns full next/last URLs in the
    Link header. Returns None if the URL has no `page` param.
    """
    try:
        page = parse_qs(urlparse(url).query).get("page")
        return int(page[0]) if page else None
    except (ValueError, TypeError):
        return None


def parse_retry_after(value: str | None) -> float:
    """Parse a Retry-After header into seconds. Never raises.

    Canvas typically sends an integer seconds value, but per RFC 7231
    it could legally be an HTTP date. We accept the integer form and
    fall back to 2 seconds for anything we can't parse.
    """
    if not value:
        return 2.0
    try:
        return max(0.0, float(value))
    except ValueError:
        return 2.0


def _backoff_with_jitter(base: float) -> float:
    """Add up to 25% random jitter, capped at MAX_RETRY_DELAY.

    Prevents parallel workers from synchronising their retries on 429.
    """
    jittered = base + random.uniform(0, base * 0.25)
    return min(MAX_RETRY_DELAY, jittered)


# ---------------------------------------------------------------------------
# Request with retry
# ---------------------------------------------------------------------------
def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    params: dict | None = None,
) -> requests.Response:
    """Issue a request with bounded retry on 429, 5xx, and network errors.

    Retry policy:
      - 429 + 5xx          → retry up to MAX_ATTEMPTS times.
      - Timeout / ConnErr  → retry (network blips are common).
      - Other 4xx          → raise immediately.

    Backoff: max(Retry-After header, 2^attempt) + jitter, capped at
    MAX_RETRY_DELAY. Capping is the single most important guarantee —
    a bad header can otherwise stall the script for hours.

    Before each attempt we consult the shared RateLimitGate. When 429s
    pile up across the process, all callers pause briefly.
    """
    last_exc: Exception | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        _rate_limit_gate.wait_if_paused()

        try:
            resp = session.request(method, url, params=params, timeout=REQUEST_TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_exc = exc
            delay = _backoff_with_jitter(min(MAX_RETRY_DELAY, 2 ** attempt))
            log.warning(
                "network error (%s) — retry in %.1fs [attempt %d/%d]",
                type(exc).__name__, delay, attempt, MAX_ATTEMPTS,
            )
            time.sleep(delay)
            continue

        if resp.status_code < 400:
            return resp

        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            if resp.status_code == 429:
                _rate_limit_gate.note_429()
            if attempt >= MAX_ATTEMPTS:
                break
            header_delay = parse_retry_after(resp.headers.get("Retry-After"))
            backoff = 2 ** attempt
            delay = _backoff_with_jitter(
                min(MAX_RETRY_DELAY, max(header_delay, backoff))
            )
            log.warning(
                "HTTP %d on %s — retry in %.1fs [attempt %d/%d]",
                resp.status_code, url, delay, attempt, MAX_ATTEMPTS,
            )
            time.sleep(delay)
            continue

        # Non-retryable 4xx (auth, not-found, etc.): raise now.
        resp.raise_for_status()

    if last_exc:
        raise last_exc
    resp.raise_for_status()
    return resp  # unreachable; for type-checker


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------
def paginate(
    session: requests.Session,
    url: str,
    params: dict | None = None,
    *,
    label: str = "items",
) -> Iterator[dict]:
    """Yield items from a paginated Canvas endpoint.

    Canvas uses Link: rel="next" headers (RFC 5988) rather than offset
    or cursor params. We follow the next-link until it disappears.

    `params` are sent only on the FIRST request — the next-link URL
    already encodes the query string, so passing them again would
    duplicate them.

    Note: this helper assumes the response body is a bare JSON array.
    Endpoints that wrap the array in an object (like the audit log,
    which returns `{"events": [...]}`) need a small custom loop —
    see src/audit/fetch_authentication_log.py for that pattern.
    """
    next_url: str | None = url
    next_params: dict | None = dict(params or {})
    page_idx = 1

    while next_url:
        resp = request_with_retry(session, "GET", next_url, params=next_params)
        items = resp.json()

        page_from_url = page_number_from_url(resp.url) or page_idx
        last_link = resp.links.get("last", {}).get("url")
        last_page = page_number_from_url(last_link) if last_link else None
        of_total = f"/{last_page}" if last_page else ""

        log.info("  page %d%s — fetched %d %s", page_from_url, of_total, len(items), label)

        yield from items

        next_url = resp.links.get("next", {}).get("url")
        next_params = None
        page_idx += 1
