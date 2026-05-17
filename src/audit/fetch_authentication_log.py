"""
Fetch the Canvas LMS account-wide authentication audit log.

================================================================
ALGORITHM
================================================================

Goal: produce a forensic timeline of every login (and login attempt)
across the institution within a given date range.

This is the **primary breach-investigation endpoint**: it answers
"when did anyone log in, from where, with what user-agent, and did
it succeed?"

Steps:

  1. Paginated call (Canvas wraps the response in {"events": [...]}):
       GET /api/v1/audit/authentication/accounts/:account_id
            ?start_time=<ISO8601>     (optional but strongly recommended)
            ?end_time=<ISO8601>       (optional but strongly recommended)
            ?per_page=100
       Canvas paginates via `Link: rel="next"`.

  2. Write to:
       <output_dir>/auth_log.json   (full fidelity)
       <output_dir>/auth_log.csv    (flattened, Excel-friendly)

Why this matters: when you suspect a compromise, this log is the
ground truth of "what authentication activity actually occurred"
during the breach window. The cyber team can filter by IP, user, or
user-agent to find suspicious activity.

Date filtering:
  Canvas's auth log can hold years of data. Always pass --since and
  --until in production; an unfiltered run can return millions of
  rows. Defaults to the last 30 days for ad-hoc exploration.

Permissions:
  Token must have "View login details" OR be a root-account admin.
  No masquerade required.

Failure model: bounded retry, capped backoff, global 429 cooldown,
partial results on Ctrl+C — same defenses as the other examples.

Note on pagination:
  This endpoint wraps its results in {"events": [...]} rather than
  returning a bare array, so we can't use common.http.paginate()
  directly. Instead we use common.http.request_with_retry() in a
  small custom loop that extracts the "events" sub-array.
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
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

# --- Third-party -----------------------------------------------------------
import requests

# --- Shared helpers --------------------------------------------------------
from common.config import DEFAULT_OUTPUT_DIR, load_config, setup_logging
from common.http import PAGE_SIZE, page_number_from_url, request_with_retry
from common.output import write_outputs_atomically


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
JSON_FILENAME = "auth_log.json"
CSV_FILENAME = "auth_log.csv"

# Default look-back window when --since is not specified. 30 days
# is long enough to span most breach windows, short enough to keep
# the result set sane on big institutions.
DEFAULT_LOOKBACK_DAYS = 30

# Module-level logger so top-level except clauses can log safely.
log = logging.getLogger("canvas-auth-log")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_iso8601(value: str) -> datetime:
    """argparse type for ISO 8601 dates / datetimes.

    Accepts "YYYY-MM-DD" (treated as midnight UTC) OR a full ISO 8601
    datetime. Naive datetimes are assumed UTC.

    Permissive on input format because incident-response notes paste
    timestamps with varying levels of precision.
    """
    try:
        if len(value) == 10:
            return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Could not parse '{value}' as a date/datetime. "
            f"Use YYYY-MM-DD or full ISO 8601 (e.g. 2026-04-01T12:00:00Z)."
        ) from exc


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Fetch Canvas account-wide authentication audit log "
                    "for forensic timeline analysis.",
    )
    p.add_argument("-o", "--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR,
                   help=f"Output dir (default: {DEFAULT_OUTPUT_DIR}/).")
    p.add_argument("-i", "--institution-id", type=str, default=None,
                   help="Override CANVAS_ACCOUNT_ID from .env.prod.")
    p.add_argument("--since", type=_parse_iso8601, default=None,
                   help=f"Earliest event (YYYY-MM-DD or ISO 8601). "
                        f"Default: {DEFAULT_LOOKBACK_DAYS} days ago.")
    p.add_argument("--until", type=_parse_iso8601, default=None,
                   help="Latest event (YYYY-MM-DD or ISO 8601). Default: now.")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Enable debug logging.")
    return p.parse_args()


# ---------------------------------------------------------------------------
# Canvas API wrapper
# ---------------------------------------------------------------------------
def fetch_auth_log(
    session: requests.Session,
    base_url: str,
    account_id: str,
    since: datetime,
    until: datetime,
    sink: list[dict],
) -> None:
    """Pull the authentication audit log into `sink`.

    `sink` is passed in (not returned) so on Ctrl+C the caller still
    has every event captured before the interrupt.

    Canvas wraps this endpoint's response in {"events": [...], "linked": {...}}
    rather than returning a bare array. We handle that ourselves with a
    small custom paginator instead of using common.http.paginate().
    """
    url = urljoin(base_url + "/", f"api/v1/audit/authentication/accounts/{account_id}")
    next_url: str | None = url
    next_params: dict | None = {
        "per_page": PAGE_SIZE,
        "start_time": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_time": until.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    page_idx = 1
    running = itertools.count(0)

    while next_url:
        resp = request_with_retry(session, "GET", next_url, params=next_params)
        body = resp.json()
        # Tolerant: some Canvas versions return a bare array on this endpoint.
        events = body.get("events", []) if isinstance(body, dict) else body

        page_from_url = page_number_from_url(resp.url) or page_idx
        last_link = resp.links.get("last", {}).get("url")
        last_page = page_number_from_url(last_link) if last_link else None
        of_total = f"/{last_page}" if last_page else ""

        sink.extend(events)
        # Use the size of `sink` as the running total — exactly what
        # the user wants to see.
        _ = next(running)
        log.info(
            "  page %d%s — fetched %d events (running total: %d)",
            page_from_url, of_total, len(events), len(sink),
        )

        next_url = resp.links.get("next", {}).get("url")
        next_params = None
        page_idx += 1


# ---------------------------------------------------------------------------
# CSV column mapping
# ---------------------------------------------------------------------------
CSV_COLUMNS = [
    "id",
    "created_at",
    "event_type",       # login / logout / login_failure (varies by Canvas version)
    "user_id",
    "pseudonym_id",
    "account_id",
    "hostname",
    "remote_ip",        # not always returned, but priceless when it is
    "http_method",
    "user_agent",
    "request_id",
    "session_id",
]


def event_to_row(event: dict) -> dict:
    """Flatten one audit event into a CSV row.

    Canvas's auth-log schema has changed across releases. Some fields
    (notably `remote_ip`) are present in some versions and missing in
    others. We tolerate that with .get() everywhere.
    """
    return {
        "id": event.get("id"),
        "created_at": event.get("created_at"),
        "event_type": event.get("event_type"),
        "user_id": event.get("user_id"),
        "pseudonym_id": event.get("pseudonym_id"),
        "account_id": event.get("account_id"),
        "hostname": event.get("hostname"),
        "remote_ip": event.get("remote_ip"),
        "http_method": event.get("http_method"),
        "user_agent": event.get("user_agent"),
        "request_id": event.get("request_id"),
        "session_id": event.get("session_id"),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    args = parse_args()
    setup_logging(args.verbose, "canvas-auth-log")

    base_url, token, account_id = load_config(args.institution_id)
    output_dir: Path = args.output_dir
    json_file = output_dir / JSON_FILENAME
    csv_file = output_dir / CSV_FILENAME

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

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })

    # Owned by main() so Ctrl+C still has the partial events.
    events: list[dict] = []
    started = time.monotonic()
    interrupted = False

    log.info("Fetching authentication events ...")
    try:
        fetch_auth_log(session, base_url, account_id, since, until, events)
    except KeyboardInterrupt:
        interrupted = True
        log.warning("Interrupted — writing partial results (%d events so far).", len(events))
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        log.error("Failed to fetch auth log (HTTP %s).", status)
        if status in (401, 403):
            log.error("Token must have 'View login details' permission "
                      "or root-account admin role.")
        elif status == 404:
            log.error("Account id %s not found or not visible to this token.", account_id)
        return 2
    except requests.RequestException as exc:
        log.error("Network error: %s", exc)
        return 2

    rows = [event_to_row(e) for e in events]
    try:
        write_outputs_atomically(
            output_dir,
            json_file=json_file, json_data=events,
            csv_file=csv_file, csv_columns=CSV_COLUMNS, csv_rows=rows,
        )
    except OSError as exc:
        log.error("Failed to write output: %s", exc)
        return 3

    elapsed = time.monotonic() - started
    log.info("=" * 60)
    if interrupted:
        log.warning("Run was INTERRUPTED — output reflects partial data.")
    log.info("Done in %.1fs", elapsed)
    log.info("Events captured : %d", len(events))
    log.info("Output JSON     : %s", json_file)
    log.info("Output CSV      : %s", csv_file)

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
