"""Shared helpers for the Canvas API example scripts.

These modules used to be duplicated across every script. Once we had
three scripts repeating the same retry/pagination/config/CSV logic, the
duplication crossed the threshold from "harmless" to "actively confusing
for new readers." Extracting kept each example small and focused.

Public surface (what example scripts import):

  from common.config import (
      PROJECT_ROOT, DEFAULT_OUTPUT_DIR, ENV_FILE,
      setup_logging, load_config,
  )
  from common.http import (
      PAGE_SIZE, request_with_retry, paginate,
  )
  from common.output import (
      write_json_atomic, write_csv_atomic, write_outputs_atomically,
  )

Each module is independently importable — no cross-imports inside common/.
"""
