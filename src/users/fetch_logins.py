"""
Fetch every Canvas login (auth method) for every user in the account.

================================================================
PURPOSE
================================================================

Inventory the auth methods (logins) registered against each user
account. Each "login" is a way a user can authenticate — SAML,
LDAP, manual password, SIS-imported, OAuth.

Forensic question this answers: **"Did anyone add a backdoor login
method to a legitimate user account?"**

Attackers compromising a single account often add their own login
(e.g. a manual password) to maintain access even after the user
changes their primary password. Surface every login row and diff
against a clean baseline.

Steps:

  1. Phase 1 — list every user in the account:
       GET /api/v1/accounts/:account_id/users
            ?per_page=100
            ?include[]=last_login

  2. Phase 2 (parallel) — for each user U:
       GET /api/v1/users/:user_id/logins
            ?per_page=100

  3. Flatten into one CSV row per login (a user with 3 logins
     produces 3 rows), and write JSON keyed by user id.

Permissions:
  Account admin able to view users and their logins. No masquerade
  required — Canvas exposes the logins to admin users directly.

Pace:
  This is N+1 calls (1 account-users walk + 1 per user). For
  10,000 users it's similar to the Conversations example in cost.
  Default 5 workers; safe range 5-10.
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
from urllib.parse import urljoin

# --- Third-party -----------------------------------------------------------
import requests

# --- Shared helpers --------------------------------------------------------
from common.config import DEFAULT_OUTPUT_DIR, load_config, setup_logging
from common.http import PAGE_SIZE, paginate
from common.output import write_outputs_atomically


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
JSON_FILENAME = "user_logins.json"
CSV_FILENAME = "user_logins.csv"

# Default parallel workers for Phase 2. Canvas rate-limits per token,
# so >10 typically just produces more 429s without speedup.
DEFAULT_WORKERS = 5

# Module-level logger so top-level except clauses can log safely.
log = logging.getLogger("canvas-logins")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Inventory every Canvas login (auth method) for every "
                    "user in an account.",
    )
    p.add_argument("-o", "--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR,
                   help=f"Output dir (default: {DEFAULT_OUTPUT_DIR}/).")
    p.add_argument("-i", "--institution-id", type=str, default=None,
                   help="Override CANVAS_ACCOUNT_ID from .env.prod.")
    p.add_argument("-w", "--workers", type=int, default=DEFAULT_WORKERS,
                   help=f"Parallel workers (default: {DEFAULT_WORKERS}). "
                        f"Use 1 to disable threading.")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Enable debug logging.")
    return p.parse_args()


# ---------------------------------------------------------------------------
# Canvas API wrappers
# ---------------------------------------------------------------------------
def list_account_users(
    session: requests.Session, base_url: str, account_id: str,
) -> list[dict]:
    """List every user in the account (active + deleted).

    `include[]=deleted_users` so attackers can't hide their backdoor by
    soft-deleting the user record. `include[]=last_login` is useful for
    surfacing whether a user has actually used Canvas recently.
    """
    url = urljoin(base_url + "/", f"api/v1/accounts/{account_id}/users")
    params = {
        "per_page": PAGE_SIZE,
        "include[]": ["deleted_users", "last_login"],
    }
    return list(paginate(session, url, params, label="users"))


def list_user_logins(
    session: requests.Session, base_url: str, user_id: int,
) -> list[dict]:
    """List every login (auth method) for one user.

    A "login" in Canvas-speak is a way to authenticate as the user.
    Most users have one (SAML or SIS-imported); attackers sometimes
    add a second manual-password login to maintain access.
    """
    url = urljoin(base_url + "/", f"api/v1/users/{user_id}/logins")
    return list(paginate(session, url, {"per_page": PAGE_SIZE}, label="logins"))


# ---------------------------------------------------------------------------
# CSV column mapping
# ---------------------------------------------------------------------------
CSV_COLUMNS = [
    "user_id",
    "user_name",
    "user_login_id",       # the "email/username" the user logs in with
    "user_workflow_state",
    "user_last_login",
    "login_id",            # Canvas internal login row id (unique per auth method)
    "login_account_id",    # which account this login is scoped to
    "auth_provider_id",    # which SSO/SAML/LDAP provider, if any
    "authentication_provider_type",  # canvas, saml, ldap, cas, oauth, ...
    "unique_id",           # the actual username on the login row
    "sis_user_id",
    "integration_id",
    "workflow_state",      # active / suspended
    "declared_user_type",
    "created_at",
    "updated_at",
]


def login_to_row(login: dict, user: dict) -> dict:
    """Flatten one login + its user context into one CSV row.

    Each user contributes one row per login, so a user with two
    auth methods produces two rows. The user fields are duplicated
    across those rows — that's the right shape for filtering /
    pivoting in Excel.
    """
    return {
        "user_id": user.get("id"),
        "user_name": user.get("name") or user.get("sortable_name"),
        "user_login_id": user.get("login_id"),
        "user_workflow_state": user.get("workflow_state"),
        "user_last_login": user.get("last_login"),
        "login_id": login.get("id"),
        "login_account_id": login.get("account_id"),
        "auth_provider_id": login.get("authentication_provider_id"),
        "authentication_provider_type": login.get("authentication_provider_type"),
        "unique_id": login.get("unique_id"),
        "sis_user_id": login.get("sis_user_id"),
        "integration_id": login.get("integration_id"),
        "workflow_state": login.get("workflow_state"),
        "declared_user_type": login.get("declared_user_type"),
        "created_at": login.get("created_at"),
        "updated_at": login.get("updated_at"),
    }


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------
def fetch_all_logins(
    session: requests.Session,
    base_url: str,
    users: list[dict],
    workers: int,
    logins_by_user: dict[int, list[dict]],
    csv_rows: list[dict],
    skipped: list[tuple[int, str]],
) -> None:
    """Phase 2: pull each user's logins in parallel.

    Mutates `logins_by_user`, `csv_rows`, and `skipped` in place so the
    caller still sees partial results on KeyboardInterrupt.
    """
    merge_lock = threading.Lock()
    progress_counter = itertools.count(1)
    total = len(users)

    def fetch_one(user: dict) -> tuple[dict, list[dict] | None, str | None]:
        uid = user["id"]
        try:
            return user, list_user_logins(session, base_url, uid), None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            return user, None, f"HTTP {status}"
        except requests.RequestException as exc:
            return user, None, f"network: {type(exc).__name__}"

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="loginfetch")
    futures: list[Future] = [pool.submit(fetch_one, u) for u in users]

    try:
        for fut in as_completed(futures):
            user, logins, err = fut.result()
            uid = user["id"]
            name = user.get("name", "?")

            with merge_lock:
                idx = next(progress_counter)
                if err is not None:
                    log.warning("[%d/%d] user %s (%s) — skipped (%s)",
                                idx, total, uid, name, err)
                    skipped.append((uid, err))
                    continue

                logins_by_user[uid] = logins
                for login in logins:
                    csv_rows.append(login_to_row(login, user))

                log.info(
                    "[%d/%d] user %s (%s) — %d login%s",
                    idx, total, uid, name, len(logins),
                    "" if len(logins) == 1 else "s",
                )
    except KeyboardInterrupt:
        log.warning("Interrupted — cancelling pending workers ...")
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        pool.shutdown(wait=True)


def main() -> int:
    args = parse_args()
    setup_logging(args.verbose, "canvas-logins")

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
        status = exc.response.status_code if exc.response is not None else "?"
        log.error("Failed to list users (HTTP %s).", status)
        if status in (401, 403):
            log.error("Token must be an admin able to read account users.")
        elif status == 404:
            log.error("Account id %s not found or not visible.", account_id)
        return 2
    except requests.RequestException as exc:
        log.error("Network error while listing users: %s", exc)
        return 2

    if not users:
        log.warning("No users in account %s — nothing to do.", account_id)
        return 0
    log.info("Found %d users in account %s", len(users), account_id)

    # === Phase 2: per-user logins (parallel) ===============================
    # Owned by main() so partial results survive Ctrl+C.
    logins_by_user: dict[int, list[dict]] = {}
    csv_rows: list[dict] = []
    skipped: list[tuple[int, str]] = []
    started = time.monotonic()
    interrupted = False

    try:
        fetch_all_logins(
            session, base_url, users, workers,
            logins_by_user, csv_rows, skipped,
        )
    except KeyboardInterrupt:
        interrupted = True
        log.warning(
            "Interrupted — writing partial results (%d login rows from %d users).",
            len(csv_rows), len(logins_by_user),
        )

    # === Phase 3: write outputs ===========================================
    try:
        write_outputs_atomically(
            output_dir,
            json_file=json_file, json_data=logins_by_user,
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
    log.info("Users processed  : %d", len(users) - len(skipped))
    log.info("Users skipped    : %d", len(skipped))
    log.info("Total login rows : %d", len(csv_rows))
    log.info("Output JSON      : %s", json_file)
    log.info("Output CSV       : %s", csv_file)
    if skipped:
        head = ", ".join(str(uid) for uid, _ in skipped[:20])
        more = f" (+{len(skipped) - 20} more)" if len(skipped) > 20 else ""
        log.warning("Skipped user ids: %s%s", head, more)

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
