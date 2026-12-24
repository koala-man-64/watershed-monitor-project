"""Command line for the static bake: ``python -m plia_engine.bake``."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import update

from ..db.models import Correction
from ..db.session import create_db_engine, create_session_factory, session_scope
from .baker import BakeError, bake
from .publication_gate import restricted_result_count


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m plia_engine.bake",
        description="Bake published, public results into static files. Reads DATABASE_URL.",
    )
    parser.add_argument("--out-dir", type=Path, required=True, help="e.g. client/public/baked")
    parser.add_argument(
        "--dataset-version",
        required=True,
        help="Stamped on every file; new content needs a new one",
    )
    parser.add_argument("--license", help="Data license to stamp on downloads, e.g. CC-BY-4.0")
    parser.add_argument(
        "--allow-empty", action="store_true", help="Bake even when nothing is public"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    # Serializable, so a publish that lands mid-bake cannot split the files across two states.
    engine = create_db_engine(isolation_level="SERIALIZABLE")
    try:
        with session_scope(create_session_factory(engine)) as session:
            result = bake(
                session,
                args.out_dir,
                args.dataset_version,
                license_id=args.license,
                allow_empty=args.allow_empty,
            )
            held_back = restricted_result_count(session)
            if result.correction_ids:
                session.execute(
                    update(Correction)
                    .where(Correction.id.in_(result.correction_ids), ~Correction.rebake_done)
                    .values(rebake_done=True)
                )
    except BakeError as error:
        print(f"Bake refused: {error}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()

    manifest = result.manifest
    print(f"Baked {manifest.published_result_count} results as {manifest.dataset_version}")
    for artifact in manifest.artifacts:
        print(f"  {artifact.relative_path}  {artifact.byte_size} bytes")
    print(f"Held back {held_back} results that are not published and public")
    if result.withheld_defect_ids:
        print(f"Withheld correction log entries: {', '.join(result.withheld_defect_ids)}")
    return 0
