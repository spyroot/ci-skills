"""Independent, serial REST baseline and source inventory for GitLab job reads.

Use the selected installation's target resolver, authentication and access gate.
This module never imports job selectors, pagination or download code.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from http.client import HTTPException
from pathlib import Path
from typing import Optional, TextIO
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, build_opener

from job_inventory import CHUNK, Key, Observation
from lib.python.core.cli_api import (
    MAX_RESPONSE_BYTES,
    APIError,
    RequestDeadline,
    http_failure,
    read_retry_delay,
    response_decoder,
    validate_endpoint,
)
from lib.python.core.gitlab.cli import setup_gitlab_operation
from lib.python.core.gitlab.gitlab_api import GlabAPIClient
from lib.python.core.gitlab.gitlab_session import BoundGitLabSession
from lib.python.core.json_types import (
    JSONDocument,
    JSONObject,
    json_integer,
    json_object,
    json_objects,
    json_string,
)
from lib.python.protocol.http import _NoRedirect

PAGE = 100
MAX_PAGES = 2_000
MAX_REDIRECTS = 5
MAX_FILE = 512 * 1024**2


@dataclass(frozen=True)
class Selection:
    """Independent fixed filters for the reference enumeration."""

    pipelines: Optional[tuple[int, int]]
    jobs: Optional[tuple[int, int]]
    glob: str
    ref: Optional[str] = None
    search: Optional[str] = None
    statuses: tuple[str, ...] = ()
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    stuck_after: int = 600

    def accepts(self, row: JSONObject, now: datetime) -> bool:
        """Filter a raw REST object independently, before requesting any bytes.

        :param row: One job object.
        :param now: Fixed observation instant for derived pending age.
        :returns: Whether all selected constraints hold for the attempt.
        """
        pipeline = json_integer(json_object(row["pipeline"])["id"])
        job = json_integer(row["id"])
        created = datetime.fromisoformat(json_string(row["created_at"]))
        stamp = datetime.fromisoformat(
            json_string(row.get("finished_at") or row["created_at"])
        )
        if created.tzinfo is None or stamp.tzinfo is None:
            raise ValueError("reference_timestamp")
        stuck = (
            row["status"] in ("pending", "created")
            and (now - created).total_seconds() >= self.stuck_after
        )
        return (
            (not self.pipelines or self.pipelines[0] <= pipeline <= self.pipelines[1])
            and (not self.jobs or self.jobs[0] <= job <= self.jobs[1])
            and fnmatchcase(json_string(row["name"]), self.glob)
            and (self.ref is None or row["ref"] == self.ref)
            and (self.start is None or self.start <= stamp)
            and (self.end is None or stamp <= self.end)
            and (
                not self.statuses
                or row["status"] in self.statuses
                or (stuck and "stuck" in self.statuses)
            )
            and (
                not self.search
                or any(
                    self.search.casefold() in str(row.get(key) or "").casefold()
                    for key in ("name", "stage", "ref", "failure_reason")
                )
            )
        )


class Source(GlabAPIClient):
    """Perform independent authenticated HTTPS reads with no automatic redirects."""

    def __init__(self, deadline: RequestDeadline):
        """Create one bounded reader for access, enumeration and transfer.

        :param deadline: Monotonic limit shared by every read.
        """
        super().__init__(deadline=deadline)
        self.bound = deadline
        self.opener = build_opener(_NoRedirect())

    def _read(
        self,
        session: BoundGitLabSession,
        endpoint: str,
        path: Optional[Path],
    ) -> tuple[bytes, int, str]:
        """Stream a binary object or retain one bounded metadata response.

        :param session: Installed credential binding.
        :param endpoint: Relative REST endpoint.
        :param path: Private destination or None for metadata.
        :returns: Metadata bytes, body length and digest.
        :raises APIError: A response is unsafe, incomplete or exceeds the read budget.
        """
        url = f"{session.origin}/api/v4/{validate_endpoint(endpoint)}"
        token = session.environment["GITLAB_TOKEN"]
        if not token:
            raise APIError("reference_token_missing")
        headers = {"Authorization": f"Bearer {token}"}
        if path is None:
            headers["Accept-Encoding"] = "gzip"
        retries = redirects = 0
        while True:
            request = Request(url, headers=headers)
            try:
                with self.opener.open(
                    request, timeout=min(25, self.bound.remaining())
                ) as response:
                    if response.status != 200:
                        raise APIError("reference_status")
                    expected = response.headers.get("Content-Length")
                    if path is None:
                        body = response.read(MAX_RESPONSE_BYTES + 1)
                        size = len(body)
                        if size > MAX_RESPONSE_BYTES:
                            raise APIError("reference_page_size")
                        digest = hashlib.sha256(body)
                    else:
                        size, body, digest = 0, b"", hashlib.sha256()
                        with path.open("wb") as stream:
                            while block := response.read(CHUNK):
                                self.bound.remaining()
                                size += len(block)
                                if size > MAX_FILE:
                                    raise APIError("reference_file_budget")
                                stream.write(block)
                                digest.update(block)
                    if expected is not None and int(expected) != size:
                        raise APIError("reference_short_response")
                    if (
                        path is None
                        and response.headers.get("Content-Encoding") == "gzip"
                    ):
                        with gzip.GzipFile(fileobj=io.BytesIO(body)) as compressed:
                            body = compressed.read(MAX_RESPONSE_BYTES + 1)
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise APIError("reference_page_size")
                    return body, size, digest.hexdigest()
            except HTTPError as exc:
                with exc:
                    if exc.code in (301, 302, 303, 307, 308):
                        location = exc.headers.get("Location")
                        if path is None or not location or redirects >= MAX_REDIRECTS:
                            raise APIError("reference_redirect") from None
                        url = urljoin(url, location)
                        dest = urlsplit(url)
                        if (
                            dest.scheme != "https"
                            or not dest.hostname
                            or dest.username is not None
                        ):
                            raise APIError("reference_redirect") from None
                        if dest.netloc.lower() != session.host:
                            headers = {}
                        redirects += 1
                        continue
                    reason = http_failure(exc.code) or "reference_status"
                    delay_header = "Retry-After: " + exc.headers.get("Retry-After", "")
            except (OSError, HTTPException):
                reason, delay_header = "transport", ""
            delay = read_retry_delay("GET", reason, delay_header, endpoint, retries)
            time.sleep(min(delay, self.bound.remaining()))
            retries += 1

    def get_json(
        self,
        session: BoundGitLabSession,
        endpoint: str,
        *,
        deadline: Optional[RequestDeadline] = None,
    ) -> JSONDocument:
        """Provide the installed gate with independently transported JSON.

        :param session: Bound read-only session.
        :param endpoint: Relative GitLab API endpoint.
        :param deadline: Optional tighter deadline supplied by the caller.
        :returns: One bounded object or array.
        :raises APIError: Unexpected scalar response or request failure.
        """
        if deadline is not None:
            deadline.remaining()
        body, _, _ = self._read(session, endpoint, None)
        document = response_decoder().decode(body.decode())
        if not isinstance(document, (list, dict)):
            raise APIError("reference_shape")
        return document

    def fetch(
        self,
        session: BoundGitLabSession,
        endpoint: str,
        dest: Path,
        key: Key,
        row: JSONObject,
        expected_size: Optional[int],
    ) -> Observation:
        """Independently retrieve one exposed trace, archive or report.

        :param session: Access-verified installation.
        :param endpoint: Job-scoped provider endpoint.
        :param dest: Fresh private output file.
        :param key: Independent evidence identity.
        :param row: Raw job metadata for interpreting explicit absences.
        :param expected_size: Advertised size if present.
        :returns: Source fingerprint or an availability classification.
        """
        partial = dest.with_suffix(".partial")
        try:
            _, size, digest = self._read(session, endpoint, partial)
            if expected_size is not None and size != expected_size:
                return Observation(key, "failed", reason="metadata_length")
            partial.replace(dest)
            return Observation(key, "downloaded", size, digest, dest.name)
        except APIError as exc:
            state = {
                "authentication": "denied",
                "authorization": "denied",
                "provider_404": "missing",
            }.get(exc.reason, "failed")
            if state == "missing":
                if row.get("erased_at"):
                    state = "erased"
                elif key.kind != "trace" and row.get("artifacts_expired") is True:
                    state = "expired"
                elif (
                    key.kind == "trace"
                    and not row.get("started_at")
                    and row.get("status") == "skipped"
                ):
                    state = "never_produced"
            return Observation(key, state, reason=exc.reason)
        finally:
            partial.unlink(missing_ok=True)


def _pages(
    client: Source,
    session: BoundGitLabSession,
    endpoint: str,
    options: Mapping[str, str],
    floor: int,
    ledger: TextIO,
) -> Iterator[JSONObject]:
    """Read offset pages in descending ID order through an empty or lower page.

    :param client: Independent serial REST reader.
    :param session: Verified project session.
    :param endpoint: Project pipeline, project job or pipeline job route.
    :param options: Fixed endpoint query parameters.
    :param floor: First admissible global ID.
    :param ledger: Private record of page bounds and termination.
    :yields: Validated rows up to the requested lower boundary.
    :raises ValueError: Ordering, shape, scope or page bounds are unproven.
    """
    previous = None
    for page in range(1, MAX_PAGES + 1):
        params = urlencode({**options, "per_page": PAGE, "page": page})
        data = client.get_json(session, f"{endpoint}?{params}")
        if not isinstance(data, list) or len(data) > PAGE:
            raise ValueError("reference_page_invalid")
        items = json_objects(data)
        ids = [json_integer(item["id"]) for item in items]
        lower = bool(ids and ids[-1] < floor)
        terminal = "lower" if lower else "short" if len(ids) < PAGE else "more"
        csv.writer(ledger).writerow(
            (
                endpoint,
                options.get("source", "default"),
                page,
                len(ids),
                ids[0] if ids else "",
                ids[-1] if ids else "",
                terminal,
            )
        )
        for identifier, row in zip(ids, items, strict=True):
            if identifier < 1 or (previous is not None and identifier >= previous):
                raise ValueError("reference_order_invalid")
            previous = identifier
            if identifier >= floor:
                yield row
        if terminal != "more":
            return
    raise ValueError("reference_page_budget")


def _jobs(
    client: Source,
    session: BoundGitLabSession,
    project: int,
    selection: Selection,
    ledger: TextIO,
) -> Iterator[JSONObject]:
    """Enumerate project jobs by ID or list parent and child pipelines separately.

    :param client: Independent REST reader.
    :param session: Project session from the existing gate.
    :param project: Verified numeric project identifier.
    :param selection: Fixed bounds and filters.
    :param ledger: Private page-boundary record.
    :yields: All attempts from the selected routes before job filtering.
    :raises ValueError: Project or pipeline identity does not match.
    """
    base = f"projects/{project}"
    if selection.pipelines is None:
        if selection.jobs is None:
            raise ValueError("reference_range_required")
        yield from _pages(
            client, session, f"{base}/jobs", {}, selection.jobs[0], ledger
        )
        return
    low, high = selection.pipelines
    seen: set[int] = set()
    for extra in ({}, {"source": "parent_pipeline"}):
        params = {"order_by": "id", "sort": "desc", **extra}
        for pipeline in _pages(
            client, session, f"{base}/pipelines", params, low, ledger
        ):
            number = json_integer(pipeline["id"])
            if json_integer(pipeline["project_id"]) != project:
                raise ValueError("reference_wrong_project")
            if extra and pipeline.get("source") != "parent_pipeline":
                raise ValueError("reference_child_filter_ignored")
            if number > high or number in seen:
                continue
            seen.add(number)
            for job in _pages(
                client,
                session,
                f"{base}/pipelines/{number}/jobs",
                {"include_retried": "true"},
                1,
                ledger,
            ):
                if json_integer(json_object(job["pipeline"])["id"]) != number:
                    raise ValueError("reference_wrong_pipeline")
                yield job


def _payloads(
    row: JSONObject,
    project: int,
    downloads: Sequence[str],
) -> Iterator[tuple[Key, str, Optional[int], str]]:
    """Derive report and trace routes independently from raw source metadata.

    :param row: Unmodified GitLab job.
    :param project: Verified GitLab project.
    :param downloads: Requested categories.
    :yields: Identity, endpoint, expected length and safe local suffix.
    :raises ValueError: Invalid or ambiguous artifact declaration.
    """
    job = json_integer(row["id"])
    pipeline = json_integer(json_object(row["pipeline"])["id"])
    path = f"projects/{project}/jobs/{job}"
    if "traces" in downloads:
        yield (
            Key(project, pipeline, job, "trace", "trace"),
            path + "/trace",
            None,
            ".trace",
        )
    if "artifacts" not in downloads:
        return
    artifacts = list(json_objects(row.get("artifacts", [])))
    archive = row.get("artifacts_file")
    if archive and not any(x.get("file_type") == "archive" for x in artifacts):
        artifacts.append({**json_object(archive), "file_type": "archive"})
    for obj in artifacts:
        identity = json_string(obj["file_type"])
        if identity in ("trace", "metadata"):
            continue
        if not re.fullmatch("[a-z0-9_]+", identity):
            raise ValueError("reference_artifact_type")
        kind = "archive" if identity == "archive" else "report"
        suffix = (
            ".zip"
            if obj.get("file_format") == "zip"
            or str(obj.get("filename")).endswith(".zip")
            else ".bin"
        )
        endpoint = path + "/artifacts"
        if kind == "report":
            endpoint += "?file_type=" + quote(identity, safe="")
        size = json_integer(obj["size"]) if obj.get("size") is not None else None
        yield Key(project, pipeline, job, kind, identity), endpoint, size, suffix


def collect(
    selection: Selection,
    downloads: Sequence[str],
    directory: Path,
    deadline: RequestDeadline,
) -> tuple[int, int]:
    """Run the serial equivalent workload independently of candidate discovery.

    :param selection: Fixed comparison filters.
    :param downloads: Requested trace and artifact categories.
    :param directory: Fresh private run directory.
    :param deadline: Total operation budget.
    :returns: Verified project ID and number of unavailable items.
    :raises ValueError: Project access or inventory identity cannot be established.
    """
    client = Source(deadline)
    session, access = setup_gitlab_operation(
        None, None, project=None, group=None, revision=None, api_client=client
    )
    if access["status"] != "PASS" or session.target_kind != "project":
        raise ValueError("reference_access_blocked")
    project = json_integer(json_object(access["target"])["id"])
    now = datetime.now(UTC)
    missing = 0
    seen: set[int] = set()
    with (
        (directory / "pages.csv").open("x") as ledger,
        (directory / "manifest.csv").open("x") as stream,
    ):
        writer = csv.writer(stream)
        writer.writerow((*Key._fields, "state", "bytes", "sha256", "path", "reason"))
        for row in _jobs(client, session, project, selection, ledger):
            pipeline = json_object(row["pipeline"])
            job = json_integer(row["id"])
            if json_integer(pipeline["project_id"]) != project or job in seen:
                raise ValueError("reference_invalid_attempt")
            seen.add(job)
            if not selection.accepts(row, now):
                continue
            writer.writerow(
                (
                    project,
                    json_integer(pipeline["id"]),
                    job,
                    "job",
                    "job",
                    "matched",
                    0,
                    "",
                    "",
                    "",
                )
            )
            for index, (key, endpoint, size, suffix) in enumerate(
                _payloads(row, project, downloads)
            ):
                dest = directory / f"{project}-{key.pipeline_id}-{job}-{index}{suffix}"
                result = client.fetch(session, endpoint, dest, key, row, size)
                writer.writerow(
                    (
                        *key,
                        result.state,
                        result.size,
                        result.sha256,
                        result.path,
                        result.reason,
                    )
                )
                missing += int(result.state != "downloaded")
    return project, missing
