"""Stream selected attempts and verified payloads to one private CSV manifest."""

from __future__ import annotations

import csv
import os
import re
import tempfile
from collections import deque
from collections.abc import Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Optional, Self

from lib.python.core.cli_api import APIError
from lib.python.core.gitlab.gitlab_session import BoundGitLabSession
from lib.python.core.gitlab.job_transport import WORKERS, JobTransport
from lib.python.core.json_types import (
    JSONObject,
    json_integer,
    json_object,
    json_objects,
    json_string,
)

MAX_QUEUE = 2 * WORKERS
MAX_ARTIFACTS = 128
MAX_ROWS = 200_000
MAX_MANIFEST = 128 * 1024**2
COLUMNS = (
    "project_id",
    "pipeline_id",
    "job_id",
    "kind",
    "identity",
    "state",
    "bytes",
    "sha256",
    "path",
    "reason",
    "name",
    "stage",
    "status",
    "ref",
    "created_at",
    "started_at",
    "finished_at",
    "failure_reason",
    "stuck",
    "duration",
    "web_url",
    "runner_id",
    "runner_description",
)


@dataclass(frozen=True)
class Payload:
    """One independently addressable file from the provider's job metadata."""

    kind: str
    identity: str
    suffix: str
    size: Optional[int]


def payloads(raw: JSONObject, selected: tuple[str, ...]) -> Iterator[Payload]:
    """Split a trace from archive, internal metadata and separate report files.

    :param raw: Project or pipeline job metadata.
    :param selected: Validated download categories.
    :yields: Distinct endpoints, including report-only jobs.
    :raises ValueError: Invalid, excessive or ambiguous metadata.
    """
    if not selected:
        return
    if "traces" in selected:
        yield Payload("trace", "trace", "/trace", None)
    if "artifacts" not in selected:
        return
    items = list(json_objects(raw.get("artifacts", [])))
    if len(items) > MAX_ARTIFACTS:
        raise ValueError("job_artifacts_limit")
    known: dict[str, JSONObject] = {}
    for item in items:
        identity = json_string(item["file_type"])
        if not re.fullmatch(r"[a-z0-9_]{1,80}", identity) or identity in known:
            raise ValueError("job_artifact_identity_invalid")
        known[identity] = item
    if raw.get("artifacts_file"):
        known.setdefault("archive", json_object(raw["artifacts_file"]))
    for identity, item in known.items():
        if identity in ("trace", "metadata"):
            continue
        size = json_integer(item["size"]) if item.get("size") is not None else None
        if size is not None and size < 0:
            raise ValueError("job_artifact_size_invalid")
        if identity == "archive":
            yield Payload("archive", identity, "/artifacts", size)
        else:
            yield Payload("report", identity, f"/artifacts?file_type={identity}", size)


def absence(raw: JSONObject, kind: str, reason: str) -> str:
    """Only classify absence from positive evidence.

    :param raw: Job metadata returned by the verified provider.
    :param kind: Requested evidence type.
    :param reason: Sanitized transport classification.
    :returns: Availability state without interpreting a bare 404 as expiry.
    """
    if reason in {"authentication", "authorization"}:
        return "denied"
    if reason != "provider_404":
        return "failed"
    if raw.get("erased_at"):
        return "erased"
    if kind != "trace" and raw.get("artifacts_expired") is True:
        return "expired"
    if kind == "trace" and raw.get("status") == "skipped" and not raw.get("started_at"):
        return "never_produced"
    return "missing"


class JobManifest:
    """Keep at most two tasks per worker pending and serialize in discovery order."""

    def __init__(
        self,
        session: BoundGitLabSession,
        project: int,
        client: JobTransport,
        directory: Optional[str],
        selected: tuple[str, ...],
    ):
        """Allocate a collision-free private run directory for a verified query.

        :param session: Bound GitLab project.
        :param project: Verified numeric identifier.
        :param client: Verified shared transport.
        :param directory: Caller-selected parent, or the private temporary location.
        :param selected: Requested evidence types.
        """
        self.session, self.project, self.client = session, project, client
        self.selected = selected
        base = Path(directory).expanduser().resolve() if directory else None
        if base:
            base.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="gitlab-jobs-", dir=base)).resolve()
        self.path = self.root / "manifest.csv"
        self.staging = self.root / ".manifest"
        self.stream = self.staging.open("x", encoding="utf-8", newline="")
        os.fchmod(self.stream.fileno(), 0o600)
        self.writer = csv.writer(self.stream)
        self.writer.writerow(COLUMNS)
        self.pool = ThreadPoolExecutor(max_workers=WORKERS)
        self.pending: deque[Future[tuple[object, ...]]] = deque()
        self.jobs = self.files = self.size = self.missing = self.rows = 0

    def __enter__(self) -> Self:
        """Open one collection scope.

        :returns: This private writer.
        """
        return self

    def __exit__(
        self,
        kind: Optional[type[BaseException]],
        value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        """Drain bounded work and publish only a fully flushed manifest.

        :param kind: Failure type, if the caller stopped.
        :param value: Caller exception.
        :param traceback: Original exception context.
        """
        try:
            with self.stream:
                if kind is None:
                    while self.pending:
                        self._drain()
                    self.stream.flush()
                    os.fsync(self.stream.fileno())
            if kind is None:
                self.staging.replace(self.path)
        finally:
            self.pool.shutdown(wait=True, cancel_futures=True)

    def _row(self, fields: tuple[object, ...]) -> None:
        """Write one bounded observation.

        :param fields: Ordered identity, file and optional job fields.
        :raises APIError: The manifest exhausted its disk or row budget.
        """
        if self.rows >= MAX_ROWS or self.stream.tell() >= MAX_MANIFEST:
            raise APIError("manifest_budget_exhausted")
        self.writer.writerow(fields + ("",) * (len(COLUMNS) - len(fields)))
        self.rows += 1

    def _drain(self) -> None:
        """Publish a completed file observation or explicit absence."""
        row = self.pending.popleft().result()
        self._row(row)
        if row[5] == "downloaded":
            self.files += 1
            self.size += int(str(row[6]))
        else:
            self.missing += 1

    def _fetch(
        self, base: tuple[int, int, int], raw: JSONObject, file: Payload
    ) -> tuple[object, ...]:
        """Read one attempt's file without another job metadata read.

        :param base: Project, pipeline and job IDs.
        :param raw: Private job metadata.
        :param file: Requested independent resource.
        :returns: Manifest row containing a verified file or unavailable reason.
        """
        project, pipeline, job = base
        dest = self.root / str(project) / str(pipeline) / str(job) / file.identity
        key = (*base, file.kind, file.identity)
        try:
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            size, digest = self.client.download(
                self.session,
                f"projects/{project}/jobs/{job}{file.suffix}",
                dest,
                file.size,
            )
            return (
                *key,
                "downloaded",
                size,
                digest,
                str(dest.relative_to(self.root)),
                "",
            )
        except (APIError, OSError, ValueError) as exc:
            reason = exc.reason if isinstance(exc, APIError) else "job_file_io"
            return (*key, absence(raw, file.kind, reason), 0, "", "", reason)

    def add(self, raw: JSONObject, record: Mapping[str, object]) -> None:
        """Write one matching attempt and queue only its requested evidence.

        :param raw: Source metadata used for evidence enumeration.
        :param record: Public validated job summary.
        :raises APIError: A new job would leave insufficient space for pending files.
        """
        # Reserve the final rows for in-flight files, including failures.
        if (
            self.rows + len(self.pending) + MAX_ARTIFACTS + 4 > MAX_ROWS
            or self.stream.tell()
            + 1024 * (MAX_QUEUE + MAX_ARTIFACTS + 4)
            + 2 * len(str(record).encode())
            >= MAX_MANIFEST
        ):
            raise APIError("manifest_budget_exhausted")
        base = (
            self.project,
            json_integer(json_object(raw["pipeline"])["id"]),
            json_integer(raw["id"]),
        )
        runner = json_object(raw["runner"]) if raw.get("runner") else {}
        self._row(
            (
                *base,
                "job",
                "job",
                "matched",
                0,
                "",
                "",
                "",
                *(record[name] for name in COLUMNS[10:-2]),
                runner.get("id"),
                runner.get("description"),
            )
        )
        self.jobs += 1
        try:
            for file in payloads(raw, self.selected):
                if len(self.pending) >= MAX_QUEUE:
                    self._drain()
                self.pending.append(self.pool.submit(self._fetch, base, raw, file))
        except (KeyError, TypeError, ValueError):
            self._row(
                (
                    *base,
                    "artifact",
                    "unknown",
                    "failed",
                    0,
                    "",
                    "",
                    "invalid_artifact_metadata",
                )
            )
            self.missing += 1

    def public(self, enumerated: bool) -> JSONObject:
        """Separate complete enumeration from byte availability.

        :param enumerated: Whether discovery proved the last matching attempt.
        :returns: Bounded summary and a safe rerun method when incomplete.
        """
        continuation = None
        if not enumerated:
            continuation = "Repeat without --limit or split the same inclusive range into disjoint smaller intervals."
        elif self.missing:
            continuation = "Inspect unavailable rows in the manifest and retry the affected job IDs with --job-range."
        return {
            "manifest": str(self.path),
            "jobs": self.jobs,
            "files": self.files,
            "bytes": self.size,
            "unavailable": self.missing,
            "enumerated": enumerated,
            "continuation": continuation,
        }
