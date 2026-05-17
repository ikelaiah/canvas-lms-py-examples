"""
Fetch grade-change audit events for every course in a Canvas account.

================================================================
PURPOSE
================================================================

Produce a forensic record of every grade change across the
institution within a date range. Answers: **"Was data tampered
with while attackers had access?"**

Grade tampering is one of the most common attack motivations in
education — students compromising teacher accounts to alter their
own marks. Even when the breach is external, surfacing all grade
mutations in the breach window is a baseline integrity check.

Steps:

  1. Phase 1 — list every course in the account (active, completed,
     unpublished):
       GET /api/v1/accounts/:account_id/courses
            ?state[]=available&state[]=completed&state[]=unpublished
            ?per_page=100

  2. Phase 2 (parallel) — for each course C:
       GET /api/v1/audit/grade_change/courses/:course_id
            ?start_time=<ISO8601>
            ?end_time=<ISO8601>
            ?per_page=100

  3. Aggregate every event across all courses, flatten to CSV.

Permissions:
  Token must have **"View grade change audit log"** permission
  OR be a root-account admin.

Date filtering:
  Always pass --since / --until in production. Without filters the
  endpoint returns the entire course history; a large institution
  can produce millions of events.

Failure model: bounded retry, capped backoff, global 429 cooldown,
partial-results-on-Ctrl+C. Per-course failures (e.g. a course where
the token lacks visibility) are logged and skipped — the run
continues.
"""

from __future__ import annotations

# --- Make `from common.* import ...` work regardless of cwd ----------------
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# --- Standard library ------------------------------------------------------
import argparse
import itertools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, Future
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

# --- Third-party -----------------------------------------------------------
import requests

# --- Shared helpers --------------------------------------------------------
from common.config import DEFAULT_OUTPUT_DIR, load_config, setup_logging
from common.http import PAGE_SIZE, page_number_from_url, paginate, request_with_retry
from common.output import write_outputs_atomically


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
JSON_FILENAME = "grade_changes.json"
CSV_FILENAME = "grade_changes.csv"

# Default look-back window when --since is not specified.
DEFAULT_LOOKBACK_DAYS = 30

# Default parallel workers. Like the other multi-course scripts, 5
# is the sweet spot — more workers don't help once Canvas's per-token
# rate limit kicks in.
DEFAULT_WORKERS = 5

# Module-level logger so top-level except clauses can log safely.
log = logging.getLogger("canvas-grade-audit")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_iso8601(value: str) -> datetime:
    """Accepts YYYY-MM-DD (midnight UTC) or full ISO 8601."""
    try:
        if len(value) == 10:
            return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Could not parse '{value}'. Use YYYY-MM-DD or full ISO 8601."
        ) from exc


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Fetch grade-change audit events for every course in the "
                    "account. Useful for post-incident tamper detection.",
    )
    p.add_argument("-o", "--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR,
                   help=f"Output dir (default: {DEFAULT_OUTPUT_DIR}/).")
    p.add_argument("-i", "--institution-id", type=str, default=None,
                   help="Override CANVAS_ACCOUNT_ID from .env.prod.")
    p.add_argument("-w", "--workers", type=int, default=DEFAULT_WORKERS,
                   help=f"Parallel workers (default: {DEFAULT_WORKERS}).")
    p.add_argument("--since", type=_parse_iso8601, default=None,
                   help=f"Earliest event. Default: {DEFAULT_LOOKBACK_DAYS} days ago.")
    p.add_argument("--until", type=_parse_iso8601, default=None,
                   help="Latest event. Default: now.")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Enable debug logging.")
    return p.parse_args()


# ---------------------------------------------------------------------------
# Canvas API wrappers
# ---------------------------------------------------------------------------
def list_account_courses(
    session: requests.Session, base_url: str, account_id: str,
) -> list[dict]:
    """List every course (active, completed, unpublished).

    Concluded and unpublished courses are included because historical
    grade changes are equally interesting for forensic work.
    """
    url = urljoin(base_url + "/", f"api/v1/accounts/{account_id}/courses")
    params = {
        "per_page": PAGE_SIZE,
        "state[]": ["available", "completed", "unpublished"],
        "include[]": ["term"],
    }
    return list(paginate(session, url, params, label="courses"))


def fetch_course_grade_changes(
    session: requests.Session,
    base_url: str,
    course_id: int,
    since: datetime,
    until: datetime,
) -> list[dict]:
    """Pull grade-change events for one course within the date range.

    Like the auth log, this endpoint wraps results in {"events": [...]}
    rather than returning a bare array — so we use request_with_retry()
    directly with a small custom paginator.
    """
    url = urljoin(
        base_url + "/", f"api/v1/audit/grade_change/courses/{course_id}",
    )
    params = {
        "per_page": PAGE_SIZE,
        "start_time": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_time": until.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    events: list[dict] = []
    next_url: str | None = url
    next_params: dict | None = dict(params)

    while next_url:
        resp = request_with_retry(session, "GET", next_url, params=next_params)
        body = resp.json()
        page_events = body.get("events", []) if isinstance(body, dict) else body
        events.extend(page_events)
        next_url = resp.links.get("next", {}).get("url")
        next_params = None

    return events


# ---------------------------------------------------------------------------
# CSV column mapping
# ---------------------------------------------------------------------------
# Grade-change events have a rich structure; we pick the fields most
# useful to the cyber team for tamper investigation.
CSV_COLUMNS = [
    "id",
    "created_at",
    "course_id",
    "course_name",
    "assignment_id",
    "student_id",
    "grader_id",
    "event_type",        # grade_change.created / grade_change.deleted / ...
    "grade_before",
    "grade_after",
    "score_before",
    "score_after",
    "excused_before",
    "excused_after",
    "graded_anonymously",
    "version_number",
    "request_id",
]


def event_to_row(event: dict, course: dict) -> dict:
    """Flatten one grade-change event into a CSV row.

    Some fields are nested under `links` in Canvas's response shape;
    we surface them at the top level for Excel-friendly viewing.
    """
    links = event.get("links") or {}
    return {
        "id": event.get("id"),
        "created_at": event.get("created_at"),
        "course_id": course.get("id"),
        "course_name": course.get("name"),
        "assignment_id": links.get("assignment"),
        "student_id": links.get("student"),
        "grader_id": links.get("grader"),
        "event_type": event.get("event_type"),
        "grade_before": event.get("grade_before"),
        "grade_after": event.get("grade_after"),
        "score_before": event.get("score_before"),
        "score_after": event.get("score_after"),
        "excused_before": event.get("excused_before"),
        "excused_after": event.get("excused_after"),
        "graded_anonymously": event.get("graded_anonymously"),
        "version_number": event.get("version_number"),
        "request_id": event.get("request_id"),
    }


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------
def fetch_all_grade_changes(
    session: requests.Session,
    base_url: str,
    courses: list[dict],
    since: datetime,
    until: datetime,
    workers: int,
    all_events_by_course: dict[int, list[dict]],
    csv_rows: list[dict],
    skipped: list[tuple[int, str]],
) -> None:
    """Phase 2: pull grade-change events per course in parallel.

    Mutates the three containers in place so partial results survive
    Ctrl+C.
    """
    merge_lock = threading.Lock()
    progress_counter = itertools.count(1)
    total = len(courses)

    def fetch_one(course: dict) -> tuple[dict, list[dict] | None, str | None]:
        cid = course["id"]
        try:
            return course, fetch_course_grade_changes(
                session, base_url, cid, since, until,
            ), None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            return course, None, f"HTTP {status}"
        except requests.RequestException as exc:
            return course, None, f"network: {type(exc).__name__}"

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gradefetch")
    futures: list[Future] = [pool.submit(fetch_one, c) for c in courses]

    try:
        for fut in as_completed(futures):
            course, events, err = fut.result()
            cid = course["id"]
            cname = course.get("name", "?")

            with merge_lock:
                idx = next(progress_counter)
                if err is not None:
                    log.warning("[%d/%d] course %s (%s) — skipped (%s)",
                                idx, total, cid, cname, err)
                    skipped.append((cid, err))
                    continue

                all_events_by_course[cid] = events
                for ev in events:
                    csv_rows.append(event_to_row(ev, course))

                log.info(
                    "[%d/%d] course %s (%s) — %d grade-change events",
                    idx, total, cid, cname, len(events),
                )
    except KeyboardInterrupt:
        log.warning("Interrupted — cancelling pending workers ...")
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        pool.shutdown(wait=True)


def main() -> int:
    args = parse_args()
    setup_logging(args.verbose, "canvas-grade-audit")

    base_url, token, account_id = load_config(args.institution_id)
    output_dir: Path = args.output_dir
    json_file = output_dir / JSON_FILENAME
    csv_file = output_dir / CSV_FILENAME
    workers = max(1, args.workers)

    until = args.until or datetime.now(timezone.utc)
    since = args.since or (until - timedelta(days=DEFAULT_LOOKBACK_DAYS))
    if since >= until:
        log.error("--since (%s) must be earlier than --until (%s).", since, until)
        return 2

    log.info("Canvas base URL : %s", base_url)
    log.info("Account / inst. : %s", account_id)
    log.info("Date range      : %s  →  %s", since.isoformat(), until.isoformat())
    log.info("Output JSON     : %s", json_file)
    log.info("Output CSV      : %s", csv_file)
    log.info("Parallel workers: %d", workers)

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
            log.error("Token must be an admin able to read account courses.")
        elif status == 404:
            log.error("Account id %s not found or not visible.", account_id)
        return 2
    except requests.RequestException as exc:
        log.error("Network error: %s", exc)
        return 2

    if not courses:
        log.warning("No courses in account %s — nothing to do.", account_id)
        return 0
    log.info("Found %d courses in account %s", len(courses), account_id)

    # === Phase 2: per-course grade-change events ===========================
    all_events_by_course: dict[int, list[dict]] = {}
    csv_rows: list[dict] = []
    skipped: list[tuple[int, str]] = []
    started = time.monotonic()
    interrupted = False

    try:
        fetch_all_grade_changes(
            session, base_url, courses, since, until, workers,
            all_events_by_course, csv_rows, skipped,
        )
    except KeyboardInterrupt:
        interrupted = True
        log.warning(
            "Interrupted — writing partial results (%d events from %d courses).",
            len(csv_rows), len(all_events_by_course),
        )

    # === Phase 3: write outputs ===========================================
    try:
        write_outputs_atomically(
            output_dir,
            json_file=json_file, json_data=all_events_by_course,
            csv_file=csv_file, csv_columns=CSV_COLUMNS, csv_rows=csv_rows,
        )
    except OSError as exc:
        log.error("Failed to write output: %s", exc)
        return 3

    elapsed = time.monotonic() - started
    log.info("=" * 60)
    if interrupted:
        log.warning("Run was INTERRUPTED — output reflects partial data.")
    log.info("Done in %.1fs", elapsed)
    log.info("Courses processed : %d", len(courses) - len(skipped))
    log.info("Courses skipped   : %d", len(skipped))
    log.info("Grade-change events: %d", len(csv_rows))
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
