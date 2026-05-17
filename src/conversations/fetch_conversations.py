"""
Fetch ALL Canvas LMS conversations for an institution (account).

================================================================
ALGORITHM
================================================================

Goal: collect every conversation belonging to every user in the
institution — INCLUDING users no longer enrolled in any course
(alumni, withdrawn students, former staff, deactivated accounts).

We deliberately do NOT walk courses → enrolments → users. That
path would miss anyone not currently enrolled. Instead we walk
the account user list, which contains every user record the
account knows about regardless of enrolment status.

Why masquerade? The Canvas API has no "list all conversations in
an account" endpoint. `GET /api/v1/conversations` is per-user and
returns the *authenticated* user's inbox. To get someone else's
inbox, an admin token must pass `as_user_id=<id>` (masquerade).

Steps:

  1. List every user in the account, including inactive/deleted:
       GET /api/v1/accounts/:account_id/users
            ?include[]=deleted_users
            ?include[]=last_login
       Canvas paginates 100 per page; we follow `Link: rel="next"`.

  2. For each user U (in parallel, via ThreadPoolExecutor):
       GET /api/v1/conversations
            ?as_user_id=U.id     # masquerade as U
            ?scope=              # all of U's conversations
            ?per_page=100
       Pulls U's entire inbox (sent + received + archived).

  3. Deduplicate across users by conversation.id. A single
     conversation between users A and B appears in both inboxes —
     we keep one copy.

  4. Write the merged list to:
       <output_dir>/conversations.json   (full fidelity)
       <output_dir>/conversations.csv    (flattened, Excel-friendly)

Requirements:
  - Admin token with "Users - act as" (masquerade) permission.
  - Admin can see deleted users (token must have account admin role).

Config is loaded from `.env.prod`:
  CANVAS_BASE_URL          e.g. https://your-institution.instructure.com
  CANVAS_ADMIN_API_TOKEN   admin token with masquerade permission
  CANVAS_ACCOUNT_ID        institution / root account id (often 1; overridable with -i)

Pagination note:
  Canvas REST is 1-indexed (`page=1` is the first page). This
  script never constructs page numbers itself — it follows the
  `Link: rel="next"` URL Canvas returns — but it logs the current
  page number for visibility.

Rate-limit note:
  On 429/5xx, retries up to MAX_ATTEMPTS times with jittered backoff.
  Each wait is capped at MAX_RETRY_DELAY seconds so a bad Retry-After
  header can never stall the run. Additionally, a process-wide
  RateLimitGate trips a global cooldown when 429s pile up across
  workers, preventing thundering-herd retries. Per-user failures are
  logged and skipped; the overall run continues.

Failure model (graceful degradation):
  - Bad config         → exits with code 2 *before* any API calls.
  - Phase 1 (users)    → exits with code 2 (cannot continue without users).
  - Per-user failures  → logged, skipped, run continues.
  - Ctrl+C             → cancels pending workers, WRITES the partial
                         results that completed before the interrupt,
                         exits 130.
  - Crash during write → temp file is used so partial files don't replace
                         a previous good output.
"""

from __future__ import annotations

# --- Standard library ------------------------------------------------------
import argparse
import csv
import itertools
import json
import logging
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, Future
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qs, urljoin, urlparse

# --- Third-party -----------------------------------------------------------
import requests
from dotenv import load_dotenv


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
# Resolved relative to this file so the script works no matter what cwd
# the user runs it from. PROJECT_ROOT = <repo-root>; this file lives in
# src/conversations/, so we walk three levels up: file → conversations → src → root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
ENV_FILE = PROJECT_ROOT / ".env.prod"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"

JSON_FILENAME = "conversations.json"
CSV_FILENAME = "conversations.csv"

# Canvas caps `per_page` at 100 for most endpoints. Using the max reduces
# round-trips dramatically (1 page of 100 vs. 10 pages of 10).
PAGE_SIZE = 100

# Per-request socket timeout. 60s is generous; Canvas usually responds in <2s.
REQUEST_TIMEOUT = 60

# Hard upper bound on any single retry wait. Protects against:
#   (a) bad Retry-After headers (date strings, huge integers),
#   (b) Canvas asking us to sleep longer than we're willing to.
MAX_RETRY_DELAY = 60

# Max attempts per request before we give up on it and either re-raise
# (Phase 1) or skip the user (Phase 2). 6 attempts with capped exponential
# backoff = up to ~3 minutes per request worst case.
MAX_ATTEMPTS = 6

# Default parallel workers for Phase 2. Canvas rate-limits per token, so
# more than ~10 workers usually just produces more 429s without speedup.
DEFAULT_WORKERS = 5

# Within-cell separator for list-valued CSV columns. We chose `|` because
# real human names sometimes contain `;` (e.g. "Smith; Jr."), which would
# silently corrupt downstream parsing. Pipes are very rare in personal names.
CSV_LIST_SEPARATOR = "|"

# --- Global rate-limit cooldown tuning -------------------------------------
# When THIS MANY 429 responses happen within COOLDOWN_WINDOW seconds, ALL
# worker threads sleep for COOLDOWN_PAUSE seconds before issuing more
# requests. This prevents thundering-herd: without it, 5 parallel workers
# all hitting 429 will all back off independently, wake up together, and
# hammer Canvas again at the same moment.
COOLDOWN_TRIGGER = 3      # number of 429s within the window that triggers a pause
COOLDOWN_WINDOW = 10.0    # rolling window (seconds) for counting 429s
COOLDOWN_PAUSE = 30.0     # how long the global pause lasts

# Logger configured by setup_logging(). Module-level so all functions share it.
log = logging.getLogger("canvas-conv")


class RateLimitGate:
    """Coordinates a global pause when many 429s arrive in a short window.

    Each worker calls `wait_if_paused()` before a request and `note_429()`
    after receiving one. When too many 429s pile up in a short rolling
    window, the gate "closes" — all workers calling `wait_if_paused()`
    will block until the pause expires.

    Thread-safe: all state mutations are under a single Lock. We use a
    monotonic clock so daylight-saving / NTP adjustments can't confuse it.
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
        self._recent_429s: list[float] = []  # monotonic timestamps
        self._paused_until: float = 0.0      # 0 = not paused

    def wait_if_paused(self) -> None:
        """Block (outside the lock) until the global pause has elapsed."""
        with self._lock:
            remaining = self._paused_until - time.monotonic()
        if remaining > 0:
            # Sleep outside the lock so other workers can update state.
            time.sleep(remaining)

    def note_429(self) -> None:
        """Record a 429 hit. May trip the gate into the paused state."""
        now = time.monotonic()
        with self._lock:
            # Drop timestamps outside the rolling window.
            cutoff = now - self._window
            self._recent_429s = [t for t in self._recent_429s if t >= cutoff]
            self._recent_429s.append(now)

            # Already paused? Don't re-trigger / extend.
            if now < self._paused_until:
                return

            if len(self._recent_429s) >= self._trigger:
                self._paused_until = now + self._pause
                self._recent_429s.clear()
                # Logged inside the lock so the warning order is stable.
                log.warning(
                    "Rate-limit cooldown: %d×429 within %.0fs — pausing all "
                    "workers for %.0fs.",
                    self._trigger, self._window, self._pause,
                )


# Shared instance used by request_with_retry(). Created here so it's a
# singleton for the whole process. Tests can inject their own by patching.
_rate_limit_gate = RateLimitGate()


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def setup_logging(verbose: bool) -> None:
    """Configure root logger with timestamped, level-tagged output.

    SECURITY NOTE: we deliberately format only the message — never the
    request headers — so the bearer token cannot leak into stdout. If you
    add new log statements, do NOT log `session.headers` or full request
    objects.
    """
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%H:%M:%S",
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    """Define and parse the CLI. See README for full usage."""
    p = argparse.ArgumentParser(
        description="Fetch all Canvas conversations across an institution.",
    )
    p.add_argument(
        "-o", "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory to write output files into (default: {DEFAULT_OUTPUT_DIR}/).",
    )
    p.add_argument(
        "-i", "--institution-id",
        type=str,
        default=None,
        help="Canvas account (institution) id. Overrides CANVAS_ACCOUNT_ID from .env.prod.",
    )
    p.add_argument(
        "-w", "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=(
            f"Parallel workers for per-user conversation fetches "
            f"(default: {DEFAULT_WORKERS}). Use 1 to disable threading. "
            f"Values above ~10 typically don't help — Canvas throttles per token."
        ),
    )
    p.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return p.parse_args()


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------
def load_config(cli_account_id: str | None) -> tuple[str, str, str]:
    """Read settings from .env.prod (and CLI overrides) into a tuple.

    The CLI's -i flag wins over CANVAS_ACCOUNT_ID so the user can target
    a different account without editing .env.prod.

    Exits with code 2 if any required value is missing — we want to fail
    BEFORE making any HTTP requests so misconfiguration is loud and cheap.
    """
    load_dotenv(ENV_FILE)
    base_url = os.getenv("CANVAS_BASE_URL", "").rstrip("/")
    token = os.getenv("CANVAS_ADMIN_API_TOKEN", "")
    account_id = cli_account_id or os.getenv("CANVAS_ACCOUNT_ID", "")

    # Build a list of missing fields so the error message names ALL of
    # them at once, not just the first one we hit.
    missing = [
        key for key, value in {
            "CANVAS_BASE_URL": base_url,
            "CANVAS_ADMIN_API_TOKEN": token,
            "CANVAS_ACCOUNT_ID (or -i)": account_id,
        }.items()
        if not value
    ]
    if missing:
        log.error("Missing config: %s", ", ".join(missing))
        log.error("Set them in %s or pass -i for the institution id.", ENV_FILE)
        sys.exit(2)

    return base_url, token, account_id


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def page_number_from_url(url: str) -> int | None:
    """Extract the `page` query param from a Canvas pagination URL.

    Used purely for logging — Canvas returns full next/last URLs in the
    `Link` header, and we want to surface "page 3 of 12" to the user.
    Returns None if the URL has no `page` param or it's not an integer.
    """
    try:
        page = parse_qs(urlparse(url).query).get("page")
        return int(page[0]) if page else None
    except (ValueError, TypeError):
        return None


def parse_retry_after(value: str | None) -> float:
    """Parse a Retry-After header value into seconds.

    Canvas typically sends an integer seconds value, but per RFC 7231 it
    could legally be an HTTP date. We accept the integer form and fall
    back to 2 seconds for anything we can't parse — never raising, so a
    malformed header can't crash the script mid-run.
    """
    if not value:
        return 2.0
    try:
        return max(0.0, float(value))
    except ValueError:
        # Could be an HTTP-date — we don't bother parsing those; treat
        # as "wait a moment and retry."
        return 2.0


def _backoff_with_jitter(base: float) -> float:
    """Add up to 25% random jitter to a backoff delay.

    Why: when many parallel workers hit 429 at the same instant, pure
    exponential backoff makes them all retry at the same future instant
    — a "thundering herd" that re-triggers the throttle. Jitter spreads
    the retries out in time so they arrive at different moments.

    Capped at MAX_RETRY_DELAY so jitter can't push us past the cap.
    """
    jittered = base + random.uniform(0, base * 0.25)
    return min(MAX_RETRY_DELAY, jittered)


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
      - Other 4xx          → raise immediately (not our fault, won't fix
                              itself).

    Backoff: max(Retry-After header, 2^attempt) + jitter, capped at
    MAX_RETRY_DELAY. Capping is the single most important guarantee here
    — a bad header can otherwise stall the script for hours. Jitter
    prevents parallel workers from synchronizing their retries.

    Global 429 cooldown: before each attempt, we check the shared
    RateLimitGate. If too many 429s have arrived recently across all
    workers, the gate blocks us briefly so Canvas can recover. Each
    individual 429 is reported to the gate via note_429().
    """
    last_exc: Exception | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        # Honour the process-wide cooldown if Canvas is being rate-limited.
        # This is a no-op when nothing's wrong, and a sleep when it is.
        _rate_limit_gate.wait_if_paused()

        # --- Make the request, catching transport-level errors ---------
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

        # --- Happy path -------------------------------------------------
        if resp.status_code < 400:
            return resp

        # --- Retryable: 429 (rate limit) or 5xx (server error) ---------
        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            # Tell the gate so it can decide whether to trip a global cooldown.
            # We only count 429s — 5xx errors are usually unrelated to throttling.
            if resp.status_code == 429:
                _rate_limit_gate.note_429()

            if attempt >= MAX_ATTEMPTS:
                # Out of retries — fall through to raise below.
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

        # --- Non-retryable 4xx (auth, not-found, etc.): raise now ------
        resp.raise_for_status()

    # Loop exited without returning: either out of retries on a bad
    # status, or final attempt was a network error.
    if last_exc:
        raise last_exc
    resp.raise_for_status()
    return resp  # unreachable, kept for type-checker happiness


def paginate(
    session: requests.Session,
    url: str,
    params: dict | None = None,
    *,
    label: str = "items",
) -> Iterator[dict]:
    """Yield items from a paginated Canvas endpoint.

    Canvas REST uses `Link` headers (RFC 5988) with rel="next"/"last"
    rather than offset/cursor params. We follow the next-link until it
    disappears. Page numbers are 1-indexed.

    We pass `params` only on the FIRST request — the next-link URL
    already encodes the query string, so re-passing `params` would
    duplicate them.
    """
    next_url: str | None = url
    next_params: dict | None = dict(params or {})
    page_idx = 1

    while next_url:
        resp = request_with_retry(session, "GET", next_url, params=next_params)
        items = resp.json()

        # Prefer the page number Canvas embedded in the URL; fall back to
        # our own counter if it's not there (shouldn't happen, but safe).
        page_from_url = page_number_from_url(resp.url) or page_idx

        # Optional: show "page N of M" when Canvas exposes a rel="last".
        last_link = resp.links.get("last", {}).get("url")
        last_page = page_number_from_url(last_link) if last_link else None
        of_total = f"/{last_page}" if last_page else ""

        log.info("  page %d%s — fetched %d %s", page_from_url, of_total, len(items), label)

        yield from items

        next_url = resp.links.get("next", {}).get("url")
        next_params = None  # only used on first request; see docstring
        page_idx += 1


# ---------------------------------------------------------------------------
# Canvas API wrappers
# ---------------------------------------------------------------------------
def list_account_users(
    session: requests.Session, base_url: str, account_id: str,
) -> list[dict]:
    """List every user in the account, INCLUDING deleted/inactive ones.

    By default Canvas's account-users endpoint hides deleted users. We
    pass `include[]=deleted_users` so alumni / withdrawn / deactivated
    accounts still appear — their conversations remain valuable
    historical data.

    `include[]=last_login` is informational and could be used to skip
    never-logged-in users (they cannot have conversations), but we
    don't filter by default — we'd rather pay the small per-user cost
    than risk excluding someone unexpectedly.
    """
    url = urljoin(base_url + "/", f"api/v1/accounts/{account_id}/users")
    params = {
        "per_page": PAGE_SIZE,
        # `include[]` is repeated for each value, hence the list form.
        "include[]": ["deleted_users", "last_login"],
    }
    return list(paginate(session, url, params, label="users"))


def list_conversations_for_user(
    session: requests.Session, base_url: str, user_id: int,
) -> list[dict]:
    """Pull every conversation visible to one user via masquerade.

    `scope=""` is a Canvas convention meaning "all scopes" (sent +
    received + archived). Specific scopes would be e.g. "unread",
    "starred", "sent".

    `as_user_id` is the masquerade parameter. It only works if the
    authenticated token has the "Users - act as" permission, otherwise
    Canvas returns 401/403 here even though listing users worked.
    """
    url = urljoin(base_url + "/", "api/v1/conversations")
    params = {
        "scope": "",
        "per_page": PAGE_SIZE,
        "as_user_id": user_id,
        "include[]": "participant_avatars",
    }
    return list(paginate(session, url, params, label="conversations"))


# ---------------------------------------------------------------------------
# CSV output
# ---------------------------------------------------------------------------
# Columns are explicit (not derived from the first row) so:
#   (a) the order is stable across runs,
#   (b) every conversation produces the same shape even when fields are missing.
CSV_COLUMNS = [
    "id",
    "subject",
    "workflow_state",
    "last_message_at",
    "last_authored_message_at",
    "message_count",
    "subscribed",
    "private",
    "starred",
    "context_type",
    "context_name",
    "participant_count",
    "participant_ids",
    "participant_names",
    "last_message",
]


def conversation_to_row(c: dict) -> dict:
    """Flatten a Canvas conversation object into a single CSV row.

    The Canvas list endpoint truncates `participants` for large threads,
    so `participant_count` here is the *visible* count, not necessarily
    the true thread size. For the authoritative participant list, fetch
    the conversation by id (GET /api/v1/conversations/:id) — we don't do
    that here to keep the script fast.

    List-valued fields are joined with CSV_LIST_SEPARATOR (`|`) to avoid
    collisions with the more common `;` and `,` characters in human names.
    """
    participants = c.get("participants") or []
    return {
        "id": c.get("id"),
        "subject": c.get("subject"),
        "workflow_state": c.get("workflow_state"),
        "last_message_at": c.get("last_message_at"),
        "last_authored_message_at": c.get("last_authored_message_at"),
        "message_count": c.get("message_count"),
        "subscribed": c.get("subscribed"),
        "private": c.get("private"),
        "starred": c.get("starred"),
        "context_type": c.get("context_type"),
        "context_name": c.get("context_name"),
        # NOTE: this is the *visible* participant count — see docstring.
        "participant_count": len(participants),
        "participant_ids": CSV_LIST_SEPARATOR.join(
            str(p.get("id", "")) for p in participants
        ),
        "participant_names": CSV_LIST_SEPARATOR.join(
            str(p.get("name", "")) for p in participants
        ),
        "last_message": c.get("last_message"),
    }


def write_csv(path: Path, conversations: list[dict]) -> None:
    """Write conversations to CSV with UTF-8 BOM so Excel opens it correctly.

    `utf-8-sig` adds the BOM that tells Excel-on-Windows to treat the
    file as UTF-8 instead of the legacy Windows-1252. Without it,
    non-ASCII names render as mojibake.

    `newline=""` is the standard Python recipe for the csv module — it
    lets csv handle line endings instead of the file layer, preventing
    blank lines on Windows.
    """
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for c in conversations:
            writer.writerow(conversation_to_row(c))


def write_outputs_atomically(
    output_dir: Path, json_file: Path, csv_file: Path, conversations: list[dict],
) -> None:
    """Write JSON + CSV to disk, never leaving a corrupt file behind.

    Strategy: write each file to `<name>.tmp` first, then rename into
    place. `Path.replace()` is atomic on the same filesystem, so a crash
    mid-write can never corrupt a previously good output.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    json_tmp = json_file.with_suffix(json_file.suffix + ".tmp")
    csv_tmp = csv_file.with_suffix(csv_file.suffix + ".tmp")

    try:
        json_tmp.write_text(json.dumps(conversations, indent=2), encoding="utf-8")
        write_csv(csv_tmp, conversations)
        json_tmp.replace(json_file)
        csv_tmp.replace(csv_file)
    except Exception:
        # Clean up partial temp files so they don't accumulate.
        for tmp in (json_tmp, csv_tmp):
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        raise


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------
def fetch_all_conversations(
    session: requests.Session,
    base_url: str,
    users: list[dict],
    workers: int,
    by_id: dict[int, dict],
    skipped: list[tuple[int, str]],
) -> None:
    """Phase 2: pull each user's conversations in parallel and merge.

    Mutates `by_id` (dict of dedup'd conversations) and `skipped` (list
    of (user_id, error) tuples). These are passed in by the caller so
    that on KeyboardInterrupt the caller still has the partial results
    — we cannot return them when an exception unwinds the stack.

    Concurrency model:
      - One shared `requests.Session` — safe for concurrent GETs and lets
        us reuse the HTTPS connection pool for free.
      - Per-user calls run in a ThreadPoolExecutor. Each worker calls
        list_conversations_for_user() which transparently handles
        pagination + retries.
      - `merge_lock` serializes the writes to `by_id` and `skipped` so
        the merge phase is thread-safe.
      - `progress_counter` (an itertools.count) is consumed under the
        lock so each completed user gets a monotonically increasing index
        for logging, even though Futures complete out of order.

    Failure handling: a per-user failure is captured as (uid, message)
    and appended to `skipped`. The run continues — losing one user's
    inbox to a 401/timeout shouldn't kill an export of 10,000 users.

    On KeyboardInterrupt: pending futures are cancelled, the pool is
    shut down without waiting for in-flight work, and the exception
    re-raises so the caller knows to flag the run as partial.
    """
    merge_lock = threading.Lock()
    progress_counter = itertools.count(1)  # 1, 2, 3, ... for log lines
    total = len(users)

    def fetch_one(user: dict) -> tuple[dict, list[dict] | None, str | None]:
        """Worker body. Returns (user, conversations, error_message).

        Catches everything we'd want to skip on. Anything truly unexpected
        (bug, OOM, etc.) still propagates and will fail the run via the
        future.result() call below — which is what we want.
        """
        uid = user["id"]
        try:
            convs = list_conversations_for_user(session, base_url, uid)
            return user, convs, None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            return user, None, f"HTTP {status}"
        except requests.RequestException as exc:
            # Covers Timeout, ConnectionError, etc. after retries are exhausted.
            return user, None, f"network: {type(exc).__name__}"

    # Use a context-manager so the pool is always shut down cleanly,
    # even on exception. `thread_name_prefix` gives readable names in
    # thread dumps if you ever need to debug a hang.
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="convfetch")
    futures: list[Future] = [pool.submit(fetch_one, u) for u in users]

    try:
        for fut in as_completed(futures):
            user, convs, err = fut.result()
            uid = user["id"]
            name = user.get("name", "?")

            # All mutation of shared state happens under the lock so
            # the merge is consistent and log indexes never collide.
            with merge_lock:
                idx = next(progress_counter)

                if err is not None:
                    log.warning(
                        "[%d/%d] user %s (%s) — skipped (%s)",
                        idx, total, uid, name, err,
                    )
                    skipped.append((uid, err))
                    continue

                # Dedupe: a conversation between A and B appears in
                # both their inboxes; setdefault would also work, but
                # the explicit form lets us count what was actually new.
                added = 0
                for c in convs:
                    if c["id"] not in by_id:
                        by_id[c["id"]] = c
                        added += 1

                log.info(
                    "[%d/%d] user %s (%s) — +%d new (user total: %d, running unique: %d)",
                    idx, total, uid, name, added, len(convs), len(by_id),
                )
    except KeyboardInterrupt:
        # Ctrl+C: cancel queued work, but don't wait for in-flight calls
        # — we want to exit quickly. `cancel_futures=True` is the Python
        # 3.9+ way to do this. Re-raise so main() flags the run as partial.
        log.warning("Interrupted — cancelling pending workers ...")
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        # Normal completion path: ensure the pool is closed. Idempotent
        # if shutdown() was already called in the except branch above.
        pool.shutdown(wait=True)


def main() -> int:
    """Entry point. Returns a shell-style exit code (0=ok)."""
    args = parse_args()
    setup_logging(args.verbose)

    # Load config FIRST so misconfiguration fails before any HTTP calls.
    base_url, token, account_id = load_config(args.institution_id)
    output_dir: Path = args.output_dir
    json_file = output_dir / JSON_FILENAME
    csv_file = output_dir / CSV_FILENAME

    # Clamp workers to a sane minimum. argparse allows negative ints.
    workers = max(1, args.workers)

    log.info("Canvas base URL : %s", base_url)
    log.info("Account / inst. : %s", account_id)
    log.info("Output JSON     : %s", json_file)
    log.info("Output CSV      : %s", csv_file)
    log.info("Parallel workers: %d", workers)

    # Single shared Session for the whole run — gives us connection
    # pooling (faster) and one place to set auth headers.
    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })

    # === Phase 1: list every user ==========================================
    log.info("Listing users in account %s ...", account_id)
    try:
        users = list_account_users(session, base_url, account_id)
    except requests.HTTPError as exc:
        # Phase 1 is non-recoverable: without users we have nothing to
        # query. Be explicit about likely causes to save the user time.
        status = exc.response.status_code if exc.response is not None else "?"
        log.error("Failed to list users (HTTP %s).", status)
        if status in (401, 403):
            log.error("Check that CANVAS_ADMIN_API_TOKEN belongs to an admin "
                      "with read access to the account.")
        elif status == 404:
            log.error("Check CANVAS_ACCOUNT_ID — %s does not exist or is not "
                      "visible to this token.", account_id)
        return 2
    except requests.RequestException as exc:
        log.error("Network error while listing users: %s", exc)
        return 2

    if not users:
        log.warning("No users returned for account %s — nothing to do.", account_id)
        return 0
    log.info("Found %d users in account %s", len(users), account_id)

    # === Phase 2: per-user conversations (parallel) ========================
    # Owned by main() (not fetch_all_conversations) so that on Ctrl+C the
    # partial results survive the exception and can still be written out.
    by_id: dict[int, dict] = {}
    skipped: list[tuple[int, str]] = []
    started = time.monotonic()
    interrupted = False

    try:
        fetch_all_conversations(session, base_url, users, workers, by_id, skipped)
    except KeyboardInterrupt:
        # fetch_all_conversations cancelled pending workers before re-raising.
        # by_id and skipped already hold everything that completed before the
        # interrupt — we proceed to Phase 3 to persist them.
        interrupted = True
        log.warning(
            "Interrupted — writing partial results (%d conversations from %d "
            "users so far).",
            len(by_id), len(users) - len(skipped),
        )

    # === Phase 3: write outputs ===========================================
    # We write even on partial-interrupt so the user keeps what they've got.
    conversations = list(by_id.values())
    try:
        write_outputs_atomically(output_dir, json_file, csv_file, conversations)
    except OSError as exc:
        log.error("Failed to write output: %s", exc)
        return 3

    # === Summary ==========================================================
    elapsed = time.monotonic() - started
    log.info("=" * 60)
    if interrupted:
        log.warning("Run was INTERRUPTED — output reflects partial data.")
    log.info("Done in %.1fs", elapsed)
    log.info("Users processed : %d", len(users) - len(skipped))
    log.info("Users skipped   : %d", len(skipped))
    log.info("Unique convos   : %d", len(by_id))
    log.info("Output JSON     : %s", json_file)
    log.info("Output CSV      : %s", csv_file)
    if skipped:
        # Show first 20 skipped ids so problems are visible without
        # spamming the log when many users fail.
        head = ", ".join(str(uid) for uid, _ in skipped[:20])
        more = f" (+{len(skipped) - 20} more)" if len(skipped) > 20 else ""
        log.warning("Skipped user ids: %s%s", head, more)

    return 130 if interrupted else 0


if __name__ == "__main__":
    # Top-level try keeps Ctrl+C from spewing a traceback at the user.
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log.warning("Interrupted by user.")
        sys.exit(130)
    except Exception:
        # Last-resort net: log the traceback at ERROR level and exit
        # non-zero so CI / cron sees the failure.
        log.exception("Unhandled error — aborting.")
        sys.exit(1)
