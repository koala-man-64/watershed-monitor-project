"""Write-once release bundles for the Consent Judgment chain of custody.

This follows the chain-of-custody SOP of September 21, 2022 (Wil Swiecki): every distributed dataset
stays paired with the untouched lab file it came from, and says who released it and when. One bundle
looks like this::

    releases/<release_id>/raw/<original file name>
    releases/<release_id>/canonical_snapshot.json
    releases/<release_id>/<name>.xlsx               (optional, macro-free)
    releases/<release_id>/manifest.json             (SHA-256 of every file above)
    releases/<release_id>/manifest.json.sha256

The hashes expose any later change to a bundle. Someone who can write to the archive could still
replace a file and its hashes together, so record the SHA-256 returned by ``create_release``
somewhere else too, such as the release email to PLIA and BCD.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ..exports.xlsx_exporter import macro_free_problems

MANIFEST_NAME = "manifest.json"
MANIFEST_HASH_NAME = f"{MANIFEST_NAME}.sha256"
SNAPSHOT_NAME = "canonical_snapshot.json"
SCHEMA_VERSION = "1.0.0"

#: No separators, and no trailing dot, which Windows drops: "r1." and "r1" would be one folder.
_RELEASE_ID = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9_-])?")


class CustodyImmutabilityError(RuntimeError):
    """The release already exists and may not be written again."""


@dataclass(frozen=True)
class Release:
    release_id: str
    path: Path
    #: Keep a copy of this outside the archive.
    manifest_sha256: str


class CustodyArchive:
    def __init__(self, root_dir: Path | str) -> None:
        self.releases_dir = Path(root_dir) / "releases"

    def create_release(
        self,
        release_id: str,
        raw_files: Iterable[Path | str],
        canonical_snapshot: BaseModel | Mapping[str, Any] | list[Any],
        *,
        actor: str,
        qa_verdict: str,
        qa_summary: Mapping[str, Any] | None = None,
        xlsx_path: Path | str | None = None,
        released_at: datetime | None = None,
    ) -> Release:
        """Write one bundle, or raise and leave nothing behind.

        The bundle is built under a temporary name and renamed when complete, so an interrupted run
        never leaves a partial release.
        """
        final = self._release_path(release_id)
        sources = [Path(path) for path in raw_files]
        moment = released_at or datetime.now(UTC)
        if not sources:
            raise ValueError("A release needs the original file it was made from")
        if len({path.name.casefold() for path in sources}) != len(sources):
            raise ValueError("Two original files have the same name")
        if not actor.strip() or not qa_verdict.strip():
            raise ValueError("A release needs an actor and a QA verdict")
        if moment.tzinfo is None:
            raise ValueError("released_at needs a time zone")
        workbook = Path(xlsx_path) if xlsx_path is not None else None
        if workbook and (problems := macro_free_problems(workbook)):
            raise ValueError(f"{workbook.name} is not macro-free: {'; '.join(problems)}")
        if final.exists():
            raise CustodyImmutabilityError(f"Release {release_id!r} already exists")

        staging = self.releases_dir / f".staging-{uuid.uuid4().hex}"
        try:
            (staging / "raw").mkdir(parents=True)
            for source in sources:
                shutil.copyfile(source, staging / "raw" / source.name)
            if workbook:
                shutil.copyfile(workbook, staging / workbook.name)
            (staging / SNAPSHOT_NAME).write_bytes(_canonical_bytes(canonical_snapshot))
            manifest = {
                "schema_version": SCHEMA_VERSION,
                "release_id": release_id,
                "released_at": moment.astimezone(UTC).isoformat(),
                "actor": actor.strip(),
                "qa_verdict": qa_verdict.strip(),
                "qa_summary": dict(qa_summary) if qa_summary is not None else None,
                "files": [
                    {
                        "path": path.relative_to(staging).as_posix(),
                        "sha256": _sha256(path),
                        "byte_size": path.stat().st_size,
                    }
                    for path in _files(staging)
                ],
            }
            content = _canonical_bytes(manifest)
            digest = hashlib.sha256(content).hexdigest()
            (staging / MANIFEST_NAME).write_bytes(content)
            (staging / MANIFEST_HASH_NAME).write_text(
                f"{digest}  {MANIFEST_NAME}\n", encoding="ascii", newline="\n"
            )
            for path in _files(staging):
                path.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
            try:
                os.rename(staging, final)
            except OSError as error:
                if final.exists():  # another process finished the same release first
                    raise CustodyImmutabilityError(
                        f"Release {release_id!r} already exists"
                    ) from error
                raise
        finally:
            if staging.exists():
                for path in _files(staging):
                    path.chmod(stat.S_IWRITE | stat.S_IREAD)
                shutil.rmtree(staging)
        return Release(release_id, final, digest)

    def verify_release_integrity(self, release_id: str) -> bool:
        """Whether the release holds exactly the files its manifest lists, all unchanged."""
        return not self.integrity_problems(release_id)

    def integrity_problems(self, release_id: str) -> list[str]:
        """What is wrong with a release, for a person to act on. Empty when it is intact."""
        return release_problems(self._release_path(release_id))

    def _release_path(self, release_id: str) -> Path:
        if not _RELEASE_ID.fullmatch(release_id):
            raise ValueError(
                f"Release ID {release_id!r} may hold only letters, digits, '.', '_' and '-'"
            )
        return self.releases_dir / release_id


def release_problems(folder: Path) -> list[str]:
    """What differs between a release folder and its manifest. Empty when nothing does.

    The portal writes its releases in the same layout, but spells the ID ``releaseId``.
    """
    try:
        content = (folder / MANIFEST_NAME).read_bytes()
        recorded = (folder / MANIFEST_HASH_NAME).read_text(encoding="ascii").split()[0]
        manifest = json.loads(content)
        listed = {item["path"]: item["sha256"] for item in manifest["files"]}
        release_id = manifest.get("release_id") or manifest.get("releaseId")
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        return [f"the manifest is missing or unreadable: {error}"]
    problems = []
    if hashlib.sha256(content).hexdigest() != recorded:
        problems.append(f"{MANIFEST_NAME} was changed")
    if release_id != folder.name:
        problems.append(f"the manifest belongs to release {release_id!r}")
    own_files = {MANIFEST_NAME, MANIFEST_HASH_NAME}
    present = {
        name: path
        for path in _files(folder)
        if (name := path.relative_to(folder).as_posix()) not in own_files
    }
    problems += [f"{name} is missing" for name in sorted(listed.keys() - present.keys())]
    problems += [f"{name} was added" for name in sorted(present.keys() - listed.keys())]
    problems += [
        f"{name} was changed"
        for name in sorted(listed.keys() & present.keys())
        if _sha256(present[name]) != listed[name]
    ]
    return problems


def _files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.rglob("*") if path.is_file())


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _canonical_bytes(value: Any) -> bytes:
    """Key-sorted JSON, so equal content always has an equal hash."""
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    text = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return f"{text}\n".encode()
