"""Verify private job manifests against a separate GitLab inventory.

The reference writer and the candidate share no selectors or pagination.
Read files again after the timed operation. Never extract archive members.
"""

from __future__ import annotations

import csv
import hashlib
import zipfile
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

MAX_MEMBERS = 100_000
MAX_EXPANDED_BYTES = 4 * 1024**3
MAX_ROWS = 200_000
CHUNK = 128 * 1024


class Key(NamedTuple):
    """Identify one attempt or evidence object within the selected project."""

    project_id: int
    pipeline_id: int
    job_id: int
    kind: str
    identity: str


@dataclass(frozen=True)
class Observation:
    """Record a private path and measured values or an explicit absence."""

    key: Key
    state: str
    size: int = 0
    sha256: str = ""
    path: str = ""
    reason: str = ""


class Difference(NamedTuple):
    """Describe one discrepancy, keeping paths and identities local."""

    problem: str
    key: Key
    detail: str


def members(path: Path) -> Counter[tuple[str, int, str]]:
    """Fingerprint every ZIP entry, including repeated names, without extracting it.

    :param path: Private file identified as a ZIP archive.
    :returns: Multiset of member names, lengths and uncompressed SHA-256 hashes.
    :raises ValueError: Inspection exceeds the bounded member or byte budget.
    :raises zipfile.BadZipFile: ZIP structure or a member CRC is invalid.
    :raises OSError: A local file cannot be read.
    """
    inventory: Counter[tuple[str, int, str]] = Counter()
    remaining = MAX_EXPANDED_BYTES
    with zipfile.ZipFile(path) as archive:
        if len(archive.filelist) > MAX_MEMBERS:
            raise ValueError("member_limit")
        for info in archive.infolist():
            if info.file_size > remaining:
                raise ValueError("expansion_limit")
            digest = hashlib.sha256()
            length = 0
            with archive.open(info) as stream:
                while chunk := stream.read(CHUNK):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("expansion_limit")
                    length += len(chunk)
                    digest.update(chunk)
            if length != info.file_size:
                raise ValueError("member_length")
            inventory[info.filename, length, digest.hexdigest()] += 1
    return inventory


def observations(manifest: Path) -> Iterator[Observation]:
    """Read manifest rows without using production parsing or expected identities.

    :param manifest: One private CSV produced by the measured command or reference.
    :returns: Attempt and evidence rows in their recorded order.
    :raises ValueError: A row is malformed or the verification budget is exhausted.
    :raises OSError: The manifest cannot be opened.
    :raises KeyError: A required column is missing.
    """
    with manifest.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(
            reader.fieldnames
        ):
            raise ValueError("invalid_header")
        for index, row in enumerate(reader):
            if index >= MAX_ROWS:
                raise ValueError("manifest_row_limit")
            key = Key(
                int(row["project_id"]),
                int(row["pipeline_id"]),
                int(row["job_id"]),
                row["kind"],
                row["identity"],
            )
            if min(key[:3]) <= 0 or not key.identity or not key.kind:
                raise ValueError("invalid_evidence_identity")
            yield Observation(
                key,
                row["state"],
                int(row["bytes"] or 0),
                row["sha256"],
                row["path"],
                row["reason"],
            )


def _local(root: Path, item: Observation) -> Path:
    """Resolve an existing payload within its run and reject path aliases.

    :param root: Resolved manifest directory.
    :param item: Declared file observation.
    :returns: Resolved, private regular file.
    :raises ValueError: Path leaves the run, is missing or is a symbolic link.
    :raises OSError: Path resolution failed.
    """
    path = root / item.path
    if (
        not item.path
        or path.resolve() != path
        or not path.is_relative_to(root)
        or not path.is_file()
    ):
        raise ValueError("invalid_payload_path")
    return path


def _inventory(
    manifest: Path,
    issues: list[Difference],
    side: str,
) -> dict[Key, Observation]:
    """Check all assertions against actual bytes, preserving duplicate findings.

    :param manifest: One reference or candidate inventory.
    :param issues: Accumulated discrepancies.
    :param side: Label for diagnostics.
    :returns: Unique items, including unavailable entries.
    """
    rows: dict[Key, Observation] = {}
    paths: set[Path] = set()
    root = manifest.parent.resolve()
    for item in observations(manifest):
        key = item.key
        if key in rows:
            issues.append(Difference("duplicate", key, side))
            continue
        rows[key] = item
        if key.kind == "job" and item.state == "matched":
            continue
        if item.state != "downloaded":
            issues.append(
                Difference("unresolved", key, f"{side}/{item.state}/{item.reason}")
            )
            continue
        try:
            path = _local(root, item)
            if path in paths:
                issues.append(Difference("duplicate", key, f"{side}/path"))
            paths.add(path)
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if path.stat().st_size != item.size or digest != item.sha256:
                issues.append(Difference("corrupt", key, f"{side}/readback"))
        except (OSError, ValueError):
            issues.append(Difference("missing", key, f"{side}/payload"))
    return rows


def reconcile(reference: Path, observed: Path) -> Sequence[Difference]:
    """Compare jobs, downloads, availability, lengths, hashes and ZIP contents.

    :param reference: Independently collected expected rows and source bytes.
    :param observed: Candidate or baseline manifest to inspect.
    :returns: Every missing, extra, duplicate, corrupt and unresolved observation.
    """
    issues: list[Difference] = []
    expected = _inventory(reference, issues, "reference")
    actual = _inventory(observed, issues, "observed")
    for key in sorted(expected.keys() - actual.keys()):
        issues.append(Difference("missing", key, "manifest"))
    for key in sorted(actual.keys() - expected.keys()):
        issues.append(Difference("extra", key, "manifest"))
    for key in sorted(expected.keys() & actual.keys()):
        left, right = expected[key], actual[key]
        if (left.size, left.sha256, left.state) != (
            right.size,
            right.sha256,
            right.state,
        ):
            issues.append(Difference("corrupt", key, "source_mismatch"))
        if (
            key.kind != "archive"
            or left.state != "downloaded"
            or right.state != "downloaded"
        ):
            continue
        try:
            source = _local(reference.parent.resolve(), left)
            candidate = _local(observed.parent.resolve(), right)
            if zipfile.is_zipfile(source) or zipfile.is_zipfile(candidate):
                if members(source) != members(candidate):
                    issues.append(Difference("corrupt", key, "archive_members"))
            elif source.suffix.lower() == ".zip":
                issues.append(Difference("corrupt", key, "invalid_zip"))
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, EOFError):
            issues.append(Difference("unresolved", key, "archive_inspection"))
    return issues


def totals(rows: Mapping[Key, Observation]) -> Counter[str]:
    """Count unique jobs, downloaded files by type and total measured bytes.

    :param rows: Inventory keyed by project, pipeline, attempt and file.
    :returns: Counts with unavailable evidence excluded from transferred bytes.
    """
    counts: Counter[str] = Counter()
    for item in rows.values():
        if item.state == "downloaded":
            counts[item.key.kind] += 1
            counts["bytes"] += item.size
        elif item.key.kind == "job" and item.state == "matched":
            counts["job"] += 1
        else:
            counts["unavailable"] += 1
    return counts
