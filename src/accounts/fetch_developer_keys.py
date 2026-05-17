"""
Fetch the current list of developer keys (API/OAuth keys) for a Canvas account.

================================================================
PURPOSE
================================================================

Inventory every developer key / OAuth application registered on the
account. In a breach investigation:

  - Find unfamiliar / unauthorized keys an attacker may have created
    to maintain persistent access.
  - Verify the legitimate key inventory matches your records.
  - Flag keys whose `last_used_at` activity shows suspicious origins.

Stolen tokens are the #1 way attackers come back AFTER the initial
breach is contained. This script gives you the data to confirm
nothing was left behind.

Steps:

  1. Single paginated call:
       GET /api/v1/accounts/:account_id/developer_keys
            ?per_page=100

  2. Write to:
       <output_dir>/developer_keys.json   (full fidelity)
       <output_dir>/developer_keys.csv    (flattened, Excel-friendly)

Permissions:
  Root-account admin. Developer keys are root-account scoped, not
  sub-account.

WARNING — this endpoint returns sensitive data:
  Each key may include its `api_key` (the actual secret) in the
  response. Treat the output file with the same care as the secrets
  themselves: encrypt at rest, do not commit to git, purge after the
  audit. Pass --redact-secrets to strip secrets from the output for
  safer sharing with non-IR staff.
"""

from __future__ import annotations

# --- Make `from common.* import ...` work regardless of cwd ----------------
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# --- Standard library ------------------------------------------------------
import argparse
import logging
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
JSON_FILENAME = "developer_keys.json"
CSV_FILENAME = "developer_keys.csv"

# Module-level logger so the top-level except clauses below can log
# safely even if main() raised before setup_logging() ran.
log = logging.getLogger("canvas-devkeys")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Snapshot of all developer keys / OAuth apps on a Canvas "
                    "account (for post-incident inventory and diff).",
    )
    p.add_argument("-o", "--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR,
                   help=f"Output dir (default: {DEFAULT_OUTPUT_DIR}/).")
    p.add_argument("-i", "--institution-id", type=str, default=None,
                   help="Override CANVAS_ACCOUNT_ID from .env.prod.")
    p.add_argument("--redact-secrets", action="store_true",
                   help="Replace api_key fields with '<redacted>' in BOTH outputs.")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Enable debug logging.")
    return p.parse_args()


# ---------------------------------------------------------------------------
# Canvas API wrapper
# ---------------------------------------------------------------------------
def list_developer_keys(
    session: requests.Session, base_url: str, account_id: str,
) -> list[dict]:
    """List every developer key on the account. Root-account scoped."""
    url = urljoin(base_url + "/", f"api/v1/accounts/{account_id}/developer_keys")
    return list(paginate(session, url, {"per_page": PAGE_SIZE}, label="developer keys"))


# ---------------------------------------------------------------------------
# CSV output
# ---------------------------------------------------------------------------
CSV_COLUMNS = [
    "id",
    "name",
    "email",                  # contact email for the key owner
    "user_id",                # Canvas user who created/owns it
    "user_name",
    "workflow_state",         # active / inactive / deleted
    "created_at",
    "developer_key_account_binding_workflow_state",
    "redirect_uri",
    "redirect_uris",
    "vendor_code",
    "client_credentials_audience",
    "api_key_present",        # boolean — true if the response included the secret
    "last_used_at",
]


def key_to_row(k: dict, redact_secrets: bool) -> dict:
    """Flatten one developer key.

    SECURITY: we surface a boolean `api_key_present` flag in the CSV
    rather than the secret itself. The full JSON retains the key when
    --redact-secrets is NOT passed.
    """
    return {
        "id": k.get("id"),
        "name": k.get("name"),
        "email": k.get("email"),
        "user_id": k.get("user_id"),
        "user_name": k.get("user_name"),
        "workflow_state": k.get("workflow_state"),
        "created_at": k.get("created_at"),
        "developer_key_account_binding_workflow_state":
            k.get("developer_key_account_binding_workflow_state"),
        "redirect_uri": k.get("redirect_uri"),
        "redirect_uris": "; ".join(k.get("redirect_uris") or []),
        "vendor_code": k.get("vendor_code"),
        "client_credentials_audience": k.get("client_credentials_audience"),
        "api_key_present": bool(k.get("api_key")) and not redact_secrets,
        "last_used_at": k.get("last_used_at"),
    }


def redact_in_place(keys: list[dict]) -> None:
    """Replace sensitive secret fields with '<redacted>' for safe sharing."""
    for k in keys:
        if "api_key" in k and k["api_key"]:
            k["api_key"] = "<redacted>"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    args = parse_args()
    setup_logging(args.verbose, "canvas-devkeys")

    base_url, token, account_id = load_config(args.institution_id)
    output_dir: Path = args.output_dir
    json_file = output_dir / JSON_FILENAME
    csv_file = output_dir / CSV_FILENAME

    log.info("Canvas base URL : %s", base_url)
    log.info("Account / inst. : %s", account_id)
    log.info("Output JSON     : %s", json_file)
    log.info("Output CSV      : %s", csv_file)
    log.info("Redact secrets  : %s", "yes" if args.redact_secrets else "no")
    if not args.redact_secrets:
        log.warning("Output may contain api_key secrets. Handle with care; "
                    "consider --redact-secrets if sharing.")

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })

    log.info("Fetching developer keys ...")
    started = time.monotonic()
    try:
        keys = list_developer_keys(session, base_url, account_id)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        log.error("Failed to list developer keys (HTTP %s).", status)
        if status in (401, 403):
            log.error("Token must be a root-account admin. Sub-account "
                      "admin tokens cannot list developer keys.")
        elif status == 404:
            log.error("Account id %s not found or is not the root account.", account_id)
        return 2
    except requests.RequestException as exc:
        log.error("Network error: %s", exc)
        return 2

    if args.redact_secrets:
        redact_in_place(keys)

    rows = [key_to_row(k, args.redact_secrets) for k in keys]
    try:
        write_outputs_atomically(
            output_dir,
            json_file=json_file, json_data=keys,
            csv_file=csv_file, csv_columns=CSV_COLUMNS, csv_rows=rows,
        )
    except OSError as exc:
        log.error("Failed to write output: %s", exc)
        return 3

    elapsed = time.monotonic() - started
    log.info("=" * 60)
    log.info("Done in %.1fs", elapsed)
    log.info("Developer keys   : %d", len(keys))
    log.info("Active keys      : %d",
             sum(1 for k in keys if k.get("workflow_state") == "active"))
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
