"""The end-of-life drill: leave with everything, then prove the leftovers work without the database.

The archive holds::

    README.txt                 how to serve, restore and check it
    site/                      the baked public data files, to serve at /baked/
    exports/wqx3_results.csv   every public result in EPA WQX 3.0 columns
    database/<table>.json      every row of every table
    database/restore.sql       the same rows as a SQL script
    SHA256SUMS                 checksum of every file, in ``sha256sum -c`` format
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Table, insert, select
from sqlalchemy.orm import Session

from ..bake.publication_gate import public_results
from ..bake.wqx_export import wqx3_rows
from ..contracts import BakedManifest
from ..db.models import Base
from ..db.session import create_db_engine
from ..stations import StationPosition

CHECKSUMS_NAME = "SHA256SUMS"
RESTORE_NAME = "restore.sql"
_README = """\
PLIA water quality archive, dataset {version}

site/       The data files behind the public site. Serve them at /baked/ next to the built web
            client, on any static host. They need no database and no server code. The client
            itself is not in this archive; build it from the client/ folder of the repository.
exports/    Every public result in EPA WQX 3.0 columns.
database/   Every table, as JSON and as one SQL script. To restore:
                sqlite3 plia.sqlite < database/restore.sql
            DO NOT PUBLISH this folder. It holds user email addresses and unpublished results.

To check that nothing changed, run this in the archive folder:
    sha256sum -c SHA256SUMS
"""


def run_freeze_at_eol_drill(
    db_session: Session,
    baked_dir: Path,
    archive_out_dir: Path,
    *,
    positions: Mapping[str, StationPosition] | None = None,
) -> dict[str, Any]:
    """Export everything to ``archive_out_dir``, then verify that archive from its files alone.

    ``passed`` means the exit would lose nothing: the SQL script restores every row, the export and
    the baked site hold the same results the database publishes now, and every checksum matches. The
    database is only read. ``positions`` are the ones the site was baked with.
    """
    source, archive = Path(baked_dir), Path(archive_out_dir)
    if archive.exists() and any(archive.iterdir()):
        raise FileExistsError(f"{archive} is not empty; every drill needs a new folder")
    manifest = BakedManifest.model_validate_json((source / "manifest.json").read_bytes())
    archive.mkdir(parents=True, exist_ok=True)

    tables = _dump_database(db_session, archive / "database")
    results = public_results(db_session)
    wqx = _csv_bytes(wqx3_rows(results, positions))
    (archive / "exports").mkdir()
    (archive / "exports" / "wqx3_results.csv").write_bytes(wqx)
    shutil.copytree(source, archive / "site")
    (archive / "README.txt").write_text(
        _README.format(version=manifest.dataset_version), encoding="utf-8", newline="\n"
    )
    _write_checksums(archive)

    detached = verify_exit_archive(archive)
    baked_wqx = [a.sha256 for a in manifest.artifacts if a.name == "wqx3_results"]
    checks = {
        "sql_dump_restores_every_row": _restores_exactly(archive / "database"),
        "wqx3_export_complete": wqx.count(b"\n") == len(results) + 1 and bool(results),
        # A site baked before the latest publish or correction would freeze outdated data.
        "baked_site_is_current": baked_wqx == [hashlib.sha256(wqx).hexdigest()]
        and manifest.published_result_count == len(results),
        "archive_verified": detached["ok"],
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "db_detached_ok": detached["ok"],
        "problems": detached["problems"],
        "archive": str(archive),
        "archive_files": detached["files"],
        "dataset_version": manifest.dataset_version,
        "tables": tables,
        "total_rows": sum(tables.values()),
        "public_results": len(results),
    }


def verify_exit_archive(archive_dir: Path) -> dict[str, Any]:
    """Check an archive using nothing but its own files: checksums, then the baked site.

    Takes no database session on purpose, so it can be rerun years later on any machine.
    """
    archive = Path(archive_dir)
    problems = _checksum_problems(archive)
    problems += _site_problems(archive / "site")
    return {
        "ok": not problems,
        "problems": problems,
        "files": sum(path.is_file() for path in archive.rglob("*")),
    }


# --- Database ------------------------------------------------------------------------------------


def _dump_database(session: Session, folder: Path) -> dict[str, int]:
    """Write each table as JSON and all of them as SQL. Returns the row count of each table."""
    folder.mkdir()
    counts = {}
    # Copying through SQLite gives one restorable script from either PostgreSQL or SQLite.
    engine = create_db_engine("sqlite://")
    try:
        with engine.begin() as copy:
            Base.metadata.create_all(copy)
            for table in Base.metadata.sorted_tables:
                rows = _rows(session, table)
                if rows:
                    copy.execute(insert(table), _parents_first(table.name, rows))
                (folder / f"{table.name}.json").write_bytes(_json_bytes(rows))
                counts[table.name] = len(rows)
        with engine.connect() as copy:
            script = "\n".join(copy.connection.driver_connection.iterdump())
    finally:
        engine.dispose()
    # The script creates tables alphabetically, so references cannot be checked while it runs.
    script = f"PRAGMA foreign_keys=OFF;\n{script}\n"
    (folder / RESTORE_NAME).write_bytes(script.encode())
    return counts


def _restores_exactly(folder: Path) -> bool:
    """Run the SQL script in a new, empty database and compare every table with its JSON file."""
    engine = create_db_engine("sqlite://")
    try:
        with engine.connect() as restored:
            script = (folder / RESTORE_NAME).read_text(encoding="utf-8")
            restored.connection.driver_connection.executescript(script)
            return not restored.exec_driver_sql("PRAGMA foreign_key_check").fetchall() and all(
                _json_bytes(_rows(restored, table)) == (folder / f"{table.name}.json").read_bytes()
                for table in Base.metadata.sorted_tables
            )
    finally:
        engine.dispose()


def _rows(source: Session | Connection, table: Table) -> list[dict[str, Any]]:
    rows = [dict(row) for row in source.execute(select(table)).mappings()]
    # Sorted here because databases do not agree on how UUIDs are ordered.
    return sorted(rows, key=lambda row: str(row["id"]))


def _json_bytes(rows: list[dict[str, Any]]) -> bytes:
    text = json.dumps(
        rows, indent=1, sort_keys=True, ensure_ascii=False, allow_nan=False, default=str
    )
    return f"{text}\n".encode()


def _parents_first(table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A QC activity points at another activity, which has to be inserted before it."""
    if table != "activity":
        return rows
    ordered: list[dict[str, Any]] = []
    placed, waiting = {None}, rows
    while waiting:
        ready = [row for row in waiting if row["parent_activity_id"] in placed]
        if not ready:
            raise ValueError("Activities refer to each other in a circle or to a missing parent")
        ordered += ready
        placed |= {row["id"] for row in ready}
        waiting = [row for row in waiting if row["id"] not in placed]
    return ordered


def _csv_bytes(rows: list[list[Any]]) -> bytes:
    """The same dialect the bake uses, so equal results give equal files."""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    return buffer.getvalue().encode()


# --- Archive -------------------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _archive_files(archive: Path) -> dict[str, Path]:
    return {
        name: path
        for path in sorted(archive.rglob("*"))
        if path.is_file() and (name := path.relative_to(archive).as_posix()) != CHECKSUMS_NAME
    }


def _write_checksums(archive: Path) -> None:
    lines = [f"{_sha256(path)}  {name}\n" for name, path in _archive_files(archive).items()]
    (archive / CHECKSUMS_NAME).write_text("".join(lines), encoding="utf-8", newline="\n")


def _checksum_problems(archive: Path) -> list[str]:
    try:
        lines = (archive / CHECKSUMS_NAME).read_text(encoding="utf-8").splitlines()
    except OSError as error:
        return [f"{CHECKSUMS_NAME} is unreadable: {error}"]
    listed = {name: digest for digest, _, name in (line.partition("  ") for line in lines)}
    present = _archive_files(archive)
    problems = [f"{name} is missing" for name in sorted(listed.keys() - present.keys())]
    problems += [f"{name} is not in {CHECKSUMS_NAME}" for name in sorted(present.keys() - listed)]
    problems += [
        f"{name} was changed"
        for name in sorted(listed.keys() & present.keys())
        if _sha256(present[name]) != listed[name]
    ]
    return problems


def _site_problems(site: Path) -> list[str]:
    """Whether the baked manifest describes files that are here, unchanged and readable."""
    try:
        manifest = BakedManifest.model_validate_json((site / "manifest.json").read_bytes())
    except (OSError, ValueError) as error:
        return [f"site/manifest.json is unreadable: {error}"]
    problems = []
    if not manifest.artifacts:
        problems.append("site/manifest.json lists no files")
    listed = {artifact.relative_path for artifact in manifest.artifacts}
    for waterbody in manifest.waterbodies:
        if waterbody.get("artifact") not in listed:
            problems.append(f"the page data for {waterbody.get('slug')} is not in the manifest")
    for artifact in manifest.artifacts:
        name = f"site/{artifact.relative_path}"
        path = site / artifact.relative_path
        if not path.resolve().is_relative_to(site.resolve()):
            problems.append(f"{name} points outside the site")
        elif not path.is_file():
            problems.append(f"{name} is missing")
        elif _sha256(path) != artifact.sha256 or path.stat().st_size != artifact.byte_size:
            problems.append(f"{name} does not match its manifest entry")
        elif artifact.content_type == "application/json":
            try:
                json.loads(path.read_bytes())
            except ValueError as error:
                problems.append(f"{name} is not valid JSON: {error}")
    return problems
