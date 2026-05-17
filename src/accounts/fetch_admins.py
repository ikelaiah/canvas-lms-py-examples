"""
Fetch the current list of admin users for a Canvas account.

================================================================
PURPOSE
================================================================

Produce a periodic SNAPSHOT of every user with admin privileges on
the account. Intended use:

  1. Run today, save the output.
  2. Run tomorrow, diff against yesterday's snapshot.
  3. Any unexpected entries — particularly new admins you didn't
     grant — are a serious red flag in the aftermath of a breach.

Steps:

  1. Single paginated call:
       GET /api/v1/accounts/:account_id/admins
            ?per_page=100

  2. Write to:
       <output_dir>/admins.json   (full fidelity)
       <output_dir>/admins.csv    (flattened, Excel-friendly)

Permissions:
  Account admin role with permission to view admins. No masquerade.

Shared helpers (HTTP retry, pagination, config, atomic writes) live
in src/common/. The path shim at the top of the file lets us import
them as `from common.<module> import ...` regardless of how the
script is invoked.
"""

from __future__ import annotations

# --- Make `from common.* import ...` work regardless of cwd ----------------
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# --- Standard library ------------------------------------------------------
import argparse
import time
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
JSON_FILENAME = "admins.json"
CSV_FILENAME = "admins.csv"

# Module-level logger so the top-level except clauses below can log
# safely even if main() raised before it had a chance to call
# setup_logging() itself.
import logging
log = logging.getLogger("canvas-admins")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Snapshot of all admin users on a Canvas account "
                    "(for post-incident diff against a known-good baseline).",
    )
    p.add_argument("-o", "--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR,
                   help=f"Output dir (default: {DEFAULT_OUTPUT_DIR}/).")
    p.add_argument("-i", "--institution-id", type=str, default=None,
                   help="Override CANVAS_ACCOUNT_ID from .env.prod.")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Enable debug logging.")
    return p.parse_args()


# ---------------------------------------------------------------------------
# Canvas API wrapper
# ---------------------------------------------------------------------------
def list_account_admins(
    session: requests.Session, base_url: str, account_id: str,
) -> list[dict]:
    """List every admin assignment on the account.

    Each row is "user X has role Y." A user with multiple admin roles
    appears once per role.
    """
    url = urljoin(base_url + "/", f"api/v1/accounts/{account_id}/admins")
    return list(paginate(session, url, {"per_page": PAGE_SIZE}, label="admins"))


# ---------------------------------------------------------------------------
# CSV column mapping
# ---------------------------------------------------------------------------
CSV_COLUMNS = [
    "user_id",
    "user_name",
    "user_login_id",       # often the email — useful for identifying who this is
    "role",                # canonical role name (e.g. "AccountAdmin")
    "role_id",             # numeric, for custom roles
    "workflow_state",      # active / deleted
    "sis_user_id",         # SIS sync identifier, if present
]


def admin_to_row(admin: dict) -> dict:
    """Flatten one admin assignment. Nested `user` data is inlined."""
    user = admin.get("user") or {}
    return {
        "user_id": user.get("id"),
        "user_name": user.get("name") or user.get("sortable_name"),
        "user_login_id": user.get("login_id"),
        "role": admin.get("role"),
        "role_id": admin.get("role_id"),
        "workflow_state": admin.get("workflow_state"),
        "sis_user_id": user.get("sis_user_id"),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    args = parse_args()
    setup_logging(args.verbose, "canvas-admins")

    base_url, token, account_id = load_config(args.institution_id)
    output_dir: Path = args.output_dir
    json_file = output_dir / JSON_FILENAME
    csv_file = output_dir / CSV_FILENAME

    log.info("Canvas base URL : %s", base_url)
    log.info("Account / inst. : %s", account_id)
    log.info("Output JSON     : %s", json_file)
    log.info("Output CSV      : %s", csv_file)

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })

    log.info("Fetching admin assignments ...")
    started = time.monotonic()
    try:
        admins = list_account_admins(session, base_url, account_id)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        log.error("Failed to list admins (HTTP %s).", status)
        if status in (401, 403):
            log.error("Token must be an account admin able to view admins.")
        elif status == 404:
            log.error("Account id %s not found or not visible.", account_id)
        return 2
    except requests.RequestException as exc:
        log.error("Network error: %s", exc)
        return 2

    rows = [admin_to_row(a) for a in admins]
    try:
        write_outputs_atomically(
            output_dir,
            json_file=json_file, json_data=admins,
            csv_file=csv_file, csv_columns=CSV_COLUMNS, csv_rows=rows,
        )
    except OSError as exc:
        log.error("Failed to write output: %s", exc)
        return 3

    elapsed = time.monotonic() - started
    log.info("=" * 60)
    log.info("Done in %.1fs", elapsed)
    log.info("Admin assignments: %d", len(admins))
    log.info("Unique users     : %d",
             len({(a.get("user") or {}).get("id") for a in admins} - {None}))
    log.info("Output JSON      : %s", json_file)
    log.info("Output CSV       : %s", csv_file)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log.warning("Interrupted by user.")
        sys.exit(130)
    except Exception:
        log.exception("Unhandled error — aborting.")
        sys.exit(1)
