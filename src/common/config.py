"""Shared config + logging setup for Canvas API example scripts.

Provides:
  - PROJECT_ROOT, DEFAULT_OUTPUT_DIR, ENV_FILE constants
  - setup_logging(verbose) — uniform timestamped log format
  - load_config(cli_account_id) — reads .env.prod with CLI override

Resolved paths are anchored to this file's location, NOT the cwd, so
scripts work regardless of where they're invoked from.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv


# This file lives in src/common/ — walk two levels up to reach repo root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
ENV_FILE = PROJECT_ROOT / ".env.prod"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"


def setup_logging(verbose: bool, logger_name: str = "canvas") -> logging.Logger:
    """Configure root logger with timestamped, level-tagged output.

    SECURITY NOTE: we format the *message* only, never the request
    headers or session state. The bearer token lives in the
    Authorization header — formatting a request/response object would
    leak it. If you add new log statements anywhere in this repo, do
    NOT log `session.headers`, `request.headers`, or full request
    objects.

    Returns a child logger named `logger_name` so scripts can use a
    distinctive identifier in their log output if they want.
    """
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%H:%M:%S",
    )
    return logging.getLogger(logger_name)


def load_config(cli_account_id: str | None) -> tuple[str, str, str]:
    """Read settings from .env.prod (+ CLI override) into a tuple.

    The CLI's -i flag wins over CANVAS_ACCOUNT_ID so the user can target
    a different account without editing .env.prod.

    Exits with code 2 if any required value is missing — we want to
    fail BEFORE making any HTTP requests so misconfiguration is loud
    and cheap.
    """
    load_dotenv(ENV_FILE)
    base_url = os.getenv("CANVAS_BASE_URL", "").rstrip("/")
    token = os.getenv("CANVAS_ADMIN_API_TOKEN", "")
    account_id = cli_account_id or os.getenv("CANVAS_ACCOUNT_ID", "")

    log = logging.getLogger("canvas")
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
