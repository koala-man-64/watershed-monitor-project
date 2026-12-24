"""``python -m plia_engine.extract <workbook.xlsm> --out <extract.json> [--manifest <manifest.json>]``"""

from __future__ import annotations

import argparse
import json
import sys
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path

from .manifest import build_manifest
from .pipeline import extract_workbook
from .workbook import WorkbookLayoutError


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m plia_engine.extract",
        description="Extract the PLIA water-quality workbook to JSON.",
    )
    parser.add_argument("workbook", type=Path, help="path to the .xlsm file (never modified)")
    parser.add_argument("--out", type=Path, required=True, help="where to write the extract JSON")
    parser.add_argument("--manifest", type=Path, help="also write the golden-master manifest here")
    args = parser.parse_args(argv)

    started = time.perf_counter()
    try:
        extract = extract_workbook(args.workbook)
    except (OSError, zipfile.BadZipFile, WorkbookLayoutError) as exc:
        print(f"error: cannot extract {args.workbook}: {exc}", file=sys.stderr)
        return 1
    elapsed = time.perf_counter() - started

    _write(args.out, extract.model_dump_json(indent=2))
    if args.manifest:
        _write(
            args.manifest, json.dumps(build_manifest(extract), indent=2, ensure_ascii=False) + "\n"
        )
    print(
        f"{len(extract.sheet_summaries)} sheets, {len(extract.charts)} charts, "
        f"{len(extract.raw_error_cells)} error cells in {elapsed:.2f}s -> {args.out}"
    )
    return 0


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
