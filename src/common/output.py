"""Shared output helpers for Canvas API example scripts.

Provides atomic file writers that prevent a previous good output from
being replaced with a half-written one if the process crashes
mid-write.

Strategy: write to a `.tmp` sibling, then `Path.replace()` into place.
`replace()` is atomic on POSIX *and* Windows when source and target
are on the same filesystem — which they always are here, because we
build the temp name from the target path itself.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Callable, Iterable


def _write_json_tmp(path: Path, data) -> Path:
    """Write data as pretty JSON to `path.tmp`. Returns the temp path."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return tmp


def _write_csv_tmp(
    path: Path,
    columns: list[str],
    rows: Iterable[dict],
) -> Path:
    """Write rows as CSV (UTF-8 BOM) to `path.tmp`. Returns the temp path.

    `utf-8-sig` includes the BOM so Excel-on-Windows recognises the file
    as UTF-8 and renders non-ASCII names correctly. `newline=""` lets
    the csv module handle line endings, preventing blank lines on
    Windows.

    `extrasaction="ignore"` means rows with extra keys won't blow up —
    only the columns declared in `columns` are written. This makes the
    CSV stable across schema additions.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return tmp


def write_outputs_atomically(
    output_dir: Path,
    *,
    json_file: Path | None = None,
    json_data=None,
    csv_file: Path | None = None,
    csv_columns: list[str] | None = None,
    csv_rows: Iterable[dict] | None = None,
    csv_writer: Callable[[Path], None] | None = None,
) -> None:
    """Write JSON and/or CSV outputs atomically (temp file + rename).

    Two CSV modes are supported:

      a) Simple — pass csv_columns and csv_rows; this module handles
         the DictWriter loop.

      b) Custom — pass csv_writer, a callable that takes a Path and
         writes the CSV however it likes. Use this when you need a
         non-trivial row transformation (e.g. flattening nested data
         with per-cell logic).

    On exception, any partial .tmp files are removed so they don't
    accumulate over time.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    tmps: list[Path] = []
    final_pairs: list[tuple[Path, Path]] = []

    try:
        if json_file is not None:
            if json_data is None:
                raise ValueError("json_file given but json_data is None")
            json_tmp = _write_json_tmp(json_file, json_data)
            tmps.append(json_tmp)
            final_pairs.append((json_tmp, json_file))

        if csv_file is not None:
            if csv_writer is not None:
                csv_tmp = csv_file.with_suffix(csv_file.suffix + ".tmp")
                csv_writer(csv_tmp)
            elif csv_columns is not None and csv_rows is not None:
                csv_tmp = _write_csv_tmp(csv_file, csv_columns, csv_rows)
            else:
                raise ValueError(
                    "csv_file given but no csv_writer or csv_columns/csv_rows"
                )
            tmps.append(csv_tmp)
            final_pairs.append((csv_tmp, csv_file))

        # All temp files written successfully — promote to final names.
        # Each rename is atomic on its own; if the script dies between
        # them, you get JSON-but-no-CSV (or vice versa), which is still
        # better than corrupting either file.
        for tmp, final in final_pairs:
            tmp.replace(final)

    except Exception:
        # Clean up any leftover temp files so they don't accumulate.
        for tmp in tmps:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        raise
