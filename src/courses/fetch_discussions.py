"""
Fetch ALL Canvas LMS discussion topics across every course in an institution.

================================================================
ALGORITHM
================================================================

Goal: collect every discussion topic (and optionally every entry/reply)
from every course in the account, regardless of course state.

Steps:

  1. List every course in the account, including unpublished/concluded:
       GET /api/v1/accounts/:account_id/courses
            ?state[]=available
            ?state[]=completed
            ?state[]=unpublished
            ?include[]=term
       Canvas paginates 100 per page; we follow `Link: rel="next"`.

  2. For each course C (in parallel, via ThreadPoolExecutor):
       GET /api/v1/courses/:course_id/discussion_topics
            ?per_page=100
            ?include[]=all_dates
       Pulls every topic the course owns.

  3. Optionally (--with-entries flag), for each topic T:
       GET /api/v1/courses/:course_id/discussion_topics/:topic_id/entries
            ?per_page=100
       Pulls the top-level entries/replies. Note: this can be MANY more
       calls (one per topic), so it's opt-in.

  4. Write the merged list to:
       <output_dir>/discussions.json   (full fidelity)
       <output_dir>/discussions.csv    (flattened, Excel-friendly)

Unlike the Conversations example, this does NOT require masquerade —
the discussion topics endpoint returns topics visible to the
authenticated admin user. An admin token with account read access is
all that's needed.

Config is loaded from `.env.prod`:
  CANVAS_BASE_URL          e.g. https://your-institution.instructure.com
  CANVAS_ADMIN_API_TOKEN   admin token with account read access
  CANVAS_ACCOUNT_ID        institution / root account id (often 1; overridable with -i)

Rate-limit / failure model: identical to the Conversations example —
bounded retry with jittered backoff, capped wait, process-wide
RateLimitGate cooldown, per-course failures logged and skipped, Ctrl+C
preserves partial results.

NOTE: this file currently duplicates the shared HTTP/retry/CSV helpers
from src/conversations/fetch_conversations.py. When example #3 lands,
these helpers will be extracted into src/common/.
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
# This file lives in src/courses/ — walk three levels up to reach the repo root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
ENV_FILE = PROJECT_ROOT / ".env.prod"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"

JSON_FILENAME = "discussions.json"
CSV_FILENAME = "discussions.csv"

# Canvas caps per_page at 100 on most endpoints.
PAGE_SIZE = 100

# Per-request socket timeout (seconds).
REQUEST_TIMEOUT = 60

# Hard cap on any single retry wait. Protects against bad Retry-After headers.
MAX_RETRY_DELAY = 60

# Max attempts per request before we give up and skip the course/topic.
MAX_ATTEMPTS = 6

# Default parallel workers for the per-course fetch phase. Canvas
# rate-limits per token, so values above ~10 are usually counter-productive.
DEFAULT_WORKERS = 5

# Within-cell separator for list-valued CSV columns. Pipe avoids collision
# with ; and , which can both appear in human-written titles.
CSV_LIST_SEPARATOR = "|"

# --- Global rate-limit cooldown tuning -------------------------------------
COOLDOWN_TRIGGER = 3      # number of 429s within the window that triggers a pause
COOLDOWN_WINDOW = 10.0    # rolling window (seconds) for counting 429s
COOLDOWN_PAUSE = 30.0     # how long the global pause lasts

log = logging.getLogger("canvas-disc")


class RateLimitGate:
    """Coordinates a global pause when many 429s arrive in a short window.

    See src/conversations/fetch_conversations.py for the full design
    rationale. Short version: pure exponential backoff causes parallel
    workers to synchronize their retries on 429, which re-triggers the
    throttle. This gate breaks that pattern by pausing everyone briefly
    when a burst of 429s is detected.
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


_rate_limit_gate = RateLimitGate()


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def setup_logging(verbose: bool) -> None:
    """Configure root logger with timestamped, level-tagged output.

    SECURITY NOTE: message-only format. Do NOT add log statements that
    include request headers or session state — the bearer token lives
    in the Authorization header.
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
    """Define and parse the CLI. See README for usage examples."""
    p = argparse.ArgumentParser(
        description="Fetch all Canvas discussion topics across every course "
                    "in an institution.",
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
            f"Parallel workers for per-course fetches (default: {DEFAULT_WORKERS}). "
            f"Use 1 to disable threading. Values above ~10 typically don't help."
        ),
    )
    p.add_argument(
        "--with-entries",
        action="store_true",
        help=(
            "Also fetch top-level entries (replies) for every topic. "
            "Significantly more API calls — opt-in for that reason."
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
    """Read settings from .env.prod (and CLI overrides). Exits 2 on bad config."""
    load_dotenv(ENV_FILE)
    base_url = os.getenv("CANVAS_BASE_URL", "").rstrip("/")
    token = os.getenv("CANVAS_ADMIN_API_TOKEN", "")
    account_id = cli_account_id or os.getenv("CANVAS_ACCOUNT_ID", "")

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
    """Extract the `page` query param from a Canvas pagination URL."""
    try:
        page = parse_qs(urlparse(url).query).get("page")
        return int(page[0]) if page else None
    except (ValueError, TypeError):
        return None


def parse_retry_after(value: str | None) -> float:
    """Parse a Retry-After header value into seconds. Never raises."""
    if not value:
        return 2.0
    try:
        return max(0.0, float(value))
    except ValueError:
        # Could be an HTTP-date — we don't parse those; just wait briefly.
        return 2.0


def _backoff_with_jitter(base: float) -> float:
    """Add up to 25% random jitter, capped at MAX_RETRY_DELAY.

    Prevents parallel workers from synchronizing their retries on 429.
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

    See conversations/fetch_conversations.py for the full design notes.
    Short version: retries up to MAX_ATTEMPTS times, respects Retry-After
    but caps each wait at MAX_RETRY_DELAY, adds jitter to avoid herd
    behaviour, and consults the global RateLimitGate.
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

        # Non-retryable 4xx (auth, not-found, etc.)
        resp.raise_for_status()

    if last_exc:
        raise last_exc
    resp.raise_for_status()
    return resp  # unreachable; for type-checker


def paginate(
    session: requests.Session,
    url: str,
    params: dict | None = None,
    *,
    label: str = "items",
) -> Iterator[dict]:
    """Yield items from a paginated Canvas endpoint, following Link headers.

    Canvas uses 1-indexed pagination. `params` are sent only on the FIRST
    request — the next-link URL already encodes them.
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


# ---------------------------------------------------------------------------
# Canvas API wrappers
# ---------------------------------------------------------------------------
def list_account_courses(
    session: requests.Session, base_url: str, account_id: str,
) -> list[dict]:
    """List every course in the account, including unpublished/concluded.

    By default Canvas hides unpublished and concluded courses from this
    endpoint. We explicitly request all three workflow states so the
    export covers historical courses too — vital for an institution-wide
    discussion archive.

    `include[]=term` adds enrolment-term info to each course, which we
    surface in the CSV for filtering by academic year/semester.
    """
    url = urljoin(base_url + "/", f"api/v1/accounts/{account_id}/courses")
    params = {
        "per_page": PAGE_SIZE,
        # Repeated query params: requests sends one ?state[]= entry per list item.
        "state[]": ["available", "completed", "unpublished"],
        "include[]": ["term"],
    }
    return list(paginate(session, url, params, label="courses"))


def list_course_discussions(
    session: requests.Session, base_url: str, course_id: int,
) -> list[dict]:
    """Pull every discussion topic for one course.

    `include[]=all_dates` returns per-section override dates (useful when
    a topic has different availability windows for different sections).
    """
    url = urljoin(base_url + "/", f"api/v1/courses/{course_id}/discussion_topics")
    params = {
        "per_page": PAGE_SIZE,
        "include[]": "all_dates",
    }
    return list(paginate(session, url, params, label="topics"))


def list_topic_entries(
    session: requests.Session, base_url: str, course_id: int, topic_id: int,
) -> list[dict]:
    """Pull top-level entries (replies) for one discussion topic.

    Only top-level entries are returned by this endpoint — nested replies
    require a further call to /entries/:id/replies which we deliberately
    do not make here (it would blow up the call count). For a complete
    nested view, post-process the topic ids from the JSON output.
    """
    url = urljoin(
        base_url + "/",
        f"api/v1/courses/{course_id}/discussion_topics/{topic_id}/entries",
    )
    params = {"per_page": PAGE_SIZE}
    return list(paginate(session, url, params, label="entries"))


# ---------------------------------------------------------------------------
# CSV output
# ---------------------------------------------------------------------------
# One row per topic. We flatten the course context inline so the CSV is
# usable without a JOIN — Excel users don't want to cross-reference files.
CSV_COLUMNS = [
    "course_id",
    "course_name",
    "course_workflow_state",
    "term_name",
    "topic_id",
    "title",
    "topic_type",            # side_comment / threaded
    "discussion_type",       # same field under a different name in older Canvas
    "published",
    "posted_at",
    "delayed_post_at",
    "lock_at",
    "last_reply_at",
    "discussion_subentry_count",
    "unread_count",
    "read_state",
    "pinned",
    "locked",
    "author_id",
    "author_name",
    "url",
    "html_url",
    "message_preview",       # first 200 chars of stripped message
    "entries_fetched",       # 0 unless --with-entries was passed
]


def _strip_and_truncate(html_or_text: str | None, limit: int = 200) -> str:
    """Naively flatten a possibly-HTML message and truncate to `limit` chars.

    Canvas returns the `message` field as HTML. We strip the tags with a
    minimal regex (no BeautifulSoup dependency for this example) and
    truncate — the full HTML is still available in the JSON output for
    anyone who wants the rich content.
    """
    if not html_or_text:
        return ""
    import re
    text = re.sub(r"<[^>]+>", " ", html_or_text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def topic_to_row(topic: dict, course: dict, entries_count: int) -> dict:
    """Flatten a topic + its course context into one CSV row."""
    author = topic.get("author") or {}
    term = (course.get("term") or {}) if course else {}
    return {
        "course_id": course.get("id"),
        "course_name": course.get("name"),
        "course_workflow_state": course.get("workflow_state"),
        "term_name": term.get("name"),
        "topic_id": topic.get("id"),
        "title": topic.get("title"),
        "topic_type": topic.get("discussion_type"),
        "discussion_type": topic.get("discussion_type"),
        "published": topic.get("published"),
        "posted_at": topic.get("posted_at"),
        "delayed_post_at": topic.get("delayed_post_at"),
        "lock_at": topic.get("lock_at"),
        "last_reply_at": topic.get("last_reply_at"),
        "discussion_subentry_count": topic.get("discussion_subentry_count"),
        "unread_count": topic.get("unread_count"),
        "read_state": topic.get("read_state"),
        "pinned": topic.get("pinned"),
        "locked": topic.get("locked"),
        "author_id": author.get("id"),
        "author_name": author.get("display_name") or author.get("name"),
        "url": topic.get("url"),
        "html_url": topic.get("html_url"),
        "message_preview": _strip_and_truncate(topic.get("message")),
        "entries_fetched": entries_count,
    }


def write_csv(path: Path, rows: list[dict]) -> None:
    """Write CSV with UTF-8 BOM so Excel-on-Windows opens it correctly."""
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def write_outputs_atomically(
    output_dir: Path,
    json_file: Path,
    csv_file: Path,
    courses_with_topics: list[dict],
    csv_rows: list[dict],
) -> None:
    """Write JSON + CSV atomically (temp file + rename).

    A crash mid-write can never replace a previous good output with a
    half-written file. The .tmp files are cleaned up on failure so they
    don't accumulate.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    json_tmp = json_file.with_suffix(json_file.suffix + ".tmp")
    csv_tmp = csv_file.with_suffix(csv_file.suffix + ".tmp")

    try:
        json_tmp.write_text(
            json.dumps(courses_with_topics, indent=2),
            encoding="utf-8",
        )
        write_csv(csv_tmp, csv_rows)
        json_tmp.replace(json_file)
        csv_tmp.replace(csv_file)
    except Exception:
        for tmp in (json_tmp, csv_tmp):
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        raise


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------
def fetch_all_discussions(
    session: requests.Session,
    base_url: str,
    courses: list[dict],
    workers: int,
    with_entries: bool,
    results: list[dict],
    csv_rows: list[dict],
    skipped: list[tuple[int, str]],
) -> None:
    """Phase 2: pull each course's discussion topics in parallel.

    Mutates `results`, `csv_rows`, and `skipped` in place so the caller
    can still see partial results on KeyboardInterrupt.

    Result shape (per course):
        {"course": {...full course object...}, "topics": [...]}

    Each topic in `topics` is the raw Canvas object, optionally extended
    with an `"entries"` key when --with-entries is passed.
    """
    merge_lock = threading.Lock()
    progress_counter = itertools.count(1)
    total = len(courses)

    def fetch_one(course: dict) -> tuple[dict, list[dict] | None, str | None]:
        """Worker: fetch one course's topics (and optionally entries)."""
        cid = course["id"]
        try:
            topics = list_course_discussions(session, base_url, cid)
            if with_entries:
                # Sequential per-course for entry fetch — keeps things
                # simple and avoids nested thread pools. The course-level
                # parallelism is usually enough.
                for t in topics:
                    try:
                        t["entries"] = list_topic_entries(
                            session, base_url, cid, t["id"],
                        )
                    except requests.RequestException as exc:
                        log.warning(
                            "  failed entries for topic %s in course %s: %s",
                            t.get("id"), cid, type(exc).__name__,
                        )
                        t["entries"] = []
            return course, topics, None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            return course, None, f"HTTP {status}"
        except requests.RequestException as exc:
            return course, None, f"network: {type(exc).__name__}"

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="discfetch")
    futures: list[Future] = [pool.submit(fetch_one, c) for c in courses]

    try:
        for fut in as_completed(futures):
            course, topics, err = fut.result()
            cid = course["id"]
            cname = course.get("name", "?")

            with merge_lock:
                idx = next(progress_counter)

                if err is not None:
                    log.warning(
                        "[%d/%d] course %s (%s) — skipped (%s)",
                        idx, total, cid, cname, err,
                    )
                    skipped.append((cid, err))
                    continue

                results.append({"course": course, "topics": topics})

                # Build CSV rows now while we have both course and topics in scope.
                for t in topics:
                    entries_count = len(t.get("entries") or []) if with_entries else 0
                    csv_rows.append(topic_to_row(t, course, entries_count))

                log.info(
                    "[%d/%d] course %s (%s) — %d topics%s",
                    idx, total, cid, cname, len(topics),
                    " (with entries)" if with_entries else "",
                )
    except KeyboardInterrupt:
        log.warning("Interrupted — cancelling pending workers ...")
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        pool.shutdown(wait=True)


def main() -> int:
    """Entry point. Returns a shell-style exit code (0=ok)."""
    args = parse_args()
    setup_logging(args.verbose)

    base_url, token, account_id = load_config(args.institution_id)
    output_dir: Path = args.output_dir
    json_file = output_dir / JSON_FILENAME
    csv_file = output_dir / CSV_FILENAME

    workers = max(1, args.workers)

    log.info("Canvas base URL : %s", base_url)
    log.info("Account / inst. : %s", account_id)
    log.info("Output JSON     : %s", json_file)
    log.info("Output CSV      : %s", csv_file)
    log.info("Parallel workers: %d", workers)
    log.info("Fetch entries   : %s", "yes" if args.with_entries else "no")

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })

    # === Phase 1: list every course ========================================
    log.info("Listing courses in account %s ...", account_id)
    try:
        courses = list_account_courses(session, base_url, account_id)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        log.error("Failed to list courses (HTTP %s).", status)
        if status in (401, 403):
            log.error("Check that CANVAS_ADMIN_API_TOKEN belongs to an admin "
                      "with read access to the account.")
        elif status == 404:
            log.error("Check CANVAS_ACCOUNT_ID — %s does not exist or is not "
                      "visible to this token.", account_id)
        return 2
    except requests.RequestException as exc:
        log.error("Network error while listing courses: %s", exc)
        return 2

    if not courses:
        log.warning("No courses returned for account %s — nothing to do.", account_id)
        return 0
    log.info("Found %d courses in account %s", len(courses), account_id)

    # === Phase 2: per-course discussions (parallel) ========================
    # Owned by main() so partial results survive Ctrl+C.
    results: list[dict] = []
    csv_rows: list[dict] = []
    skipped: list[tuple[int, str]] = []
    started = time.monotonic()
    interrupted = False

    try:
        fetch_all_discussions(
            session, base_url, courses, workers, args.with_entries,
            results, csv_rows, skipped,
        )
    except KeyboardInterrupt:
        interrupted = True
        log.warning(
            "Interrupted — writing partial results (%d topics from %d courses so far).",
            len(csv_rows), len(courses) - len(skipped),
        )

    # === Phase 3: write outputs ===========================================
    try:
        write_outputs_atomically(output_dir, json_file, csv_file, results, csv_rows)
    except OSError as exc:
        log.error("Failed to write output: %s", exc)
        return 3

    # === Summary ==========================================================
    elapsed = time.monotonic() - started
    log.info("=" * 60)
    if interrupted:
        log.warning("Run was INTERRUPTED — output reflects partial data.")
    log.info("Done in %.1fs", elapsed)
    log.info("Courses processed : %d", len(courses) - len(skipped))
    log.info("Courses skipped   : %d", len(skipped))
    log.info("Total topics      : %d", len(csv_rows))
    log.info("Output JSON       : %s", json_file)
    log.info("Output CSV        : %s", csv_file)
    if skipped:
        head = ", ".join(str(cid) for cid, _ in skipped[:20])
        more = f" (+{len(skipped) - 20} more)" if len(skipped) > 20 else ""
        log.warning("Skipped course ids: %s%s", head, more)

    return 130 if interrupted else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log.warning("Interrupted by user.")
        sys.exit(130)
    except Exception:
        log.exception("Unhandled error — aborting.")
        sys.exit(1)
