"""Exercise bounded GitLab job reads without contacting a provider.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from collections.abc import MutableMapping, MutableSequence, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Optional
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import SKILL_ROOT, import_script_module

JOBS = import_script_module("lib.python.core.gitlab.gitlab_jobs")
API = import_script_module("lib.python.core.gitlab.gitlab_api")
SCRIPT = import_script_module("gitlab_job")


if TYPE_CHECKING:
    from lib.python.core.json_types import JSONObject, JSONValue


def _query(*options: str) -> JOBS.JobQuery:
    """Parse one declared job-list query through its public CLI.

    :param *options: Value supplied by the fixture or parameterized regression.
    :returns: Validated job query.

    """
    args = SCRIPT.build_parser().parse_args(
        ["list", "--project", "unit/repo", *options]
    )
    return JOBS.JobQuery.from_args(args)


def _job(identifier: int, **changes: JSONValue) -> MutableMapping[str, JSONValue]:
    """Build one provider response with optional field overrides.

    :param identifier: Positive job ID.
    :param **changes: Field changes applied to the default provider record.
    :returns: A job response for the test API.

    """
    job: MutableMapping[str, JSONValue] = {
        "id": identifier,
        "name": "build-app",
        "stage": "test",
        "status": "failed",
        "failure_reason": "script_failure",
        "created_at": "2026-10-07T18:00:00Z",
        "started_at": "2026-10-07T18:01:00Z",
        "finished_at": "2026-10-07T18:02:00Z",
        "duration": 60.0,
        "runner": {"id": 9, "description": "test-runner"},
        "pipeline": {"id": 77},
        "ref": "main",
        "web_url": f"https://gitlab.example.test/unit/repo/-/jobs/{identifier}",
    }
    job.update(changes)
    return job


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        (("--limit", "0"), "job_limit_out_of_range"),
        (("--limit", "501"), "job_limit_out_of_range"),
        (("--pipeline-id", "0"), "pipeline_id_must_be_positive"),
        (("--ref", ""), "job_filter_must_be_nonempty"),
        (("--name-glob", ""), "job_filter_must_be_nonempty"),
        (("--stuck-after", "0"), "stuck_after_must_be_positive"),
        (
            ("--last", "1h", "--from", "2026-10-07T18:00:00Z"),
            "last_conflicts_with_from_or_to",
        ),
        (
            ("--from", "2026-10-07T19:00:00Z", "--to", "2026-10-07T18:00:00Z"),
            "from_after_to",
        ),
    ],
)
def test_job_query_rejects_invalid_or_conflicting_filters(
    options: tuple[str, ...],
    reason: str,
) -> None:
    """Reject bad filter inputs before a provider read.

    :param options: Invalid CLI flag combination.
    :param reason: Specific error returned to the caller.

    :returns: None; assertions in the body validate the regression.
    """
    with pytest.raises(ValueError, match=f"^{reason}$"):
        _query(*options)


def test_job_query_combines_declared_filters_and_derives_stuck_state() -> None:
    """Apply combined filters and derive stuck state from pending age.
    :returns: None; assertions in the body validate the regression.
    """
    query = _query(
        "--status",
        "failed",
        "--pipeline-id",
        "77",
        "--ref",
        "main",
        "--search",
        "script",
        "--name-glob",
        "build*",
        "--from",
        "2026-10-07T18:01:00Z",
        "--to",
        "2026-10-07T18:03:00Z",
    )
    now = datetime(2026, 10, 7, 19, tzinfo=UTC)
    job = JOBS.JobRecord.from_api(_job(5), "gitlab.example.test")
    assert query.matches(job, now)
    assert not query.matches(
        JOBS.JobRecord.from_api(_job(4, ref="other"), "gitlab.example.test"), now
    )
    pending = JOBS.JobRecord.from_api(
        _job(3, status="pending", finished_at=None), "gitlab.example.test"
    )
    assert _query("--status", "stuck", "--stuck-after", "600").matches(pending, now)
    assert not _query("--status", "stuck", "--stuck-after", "7200").matches(
        pending, now
    )


def test_job_record_rejects_off_host_and_malformed_provider_data() -> None:
    """Reject an off-host link and a nonfinite provider duration.
    :returns: None; assertions in the body validate the regression.
    """
    with pytest.raises(ValueError, match="job_response_invalid"):
        JOBS.JobRecord.from_api(
            _job(5, web_url="https://other.example.test/job/5"),
            "gitlab.example.test",
        )
    with pytest.raises(ValueError, match="job_duration_invalid"):
        JOBS.JobRecord.from_api(_job(5, duration=float("nan")), "gitlab.example.test")


def test_job_list_follows_keyset_cursor_and_preserves_descending_ids() -> None:
    """Read successive provider pages without changing job order.
    :returns: None; assertions in the body validate the regression.
    """

    class Pages:
        """Return two cursor pages and capture requested endpoints."""

        def __init__(self):
            """Start with no requested endpoints."""
            self.endpoints: MutableSequence[str] = []

        def get_json_with_headers(
            self, _session: SimpleNamespace, endpoint: str
        ) -> tuple[Sequence[JSONObject], str]:
            """Return the next page for the requested cursor.

            :param _session: Unused bound session.
            :param endpoint: Requested project job endpoint.
            :returns: Provider records and response headers.
            """
            self.endpoints.append(endpoint)
            if len(self.endpoints) == 1:
                link = f'<https://gitlab.example.test/api/v4/{endpoint}&id_before=4>; rel="next"'
                return [_job(5), _job(4)], f"Link: {link}"
            return [_job(3)], ""

    pages = Pages()
    result = JOBS.list_jobs(
        SimpleNamespace(host="gitlab.example.test"),
        42,
        _query("--limit", "10"),
        api_client=pages,
    )
    assert [record["id"] for record in result.records] == [5, 4, 3]
    assert not result.errors
    assert result.truncated is False
    assert "id_before=4" in pages.endpoints[1]


def test_job_list_reports_duplicate_cursor_data_as_incomplete() -> None:
    """Mark repeated provider records as incomplete.
    :returns: None; assertions in the body validate the regression.
    """

    class Pages:
        """Repeat one job on the second page."""

        def __init__(self):
            """Start with no API reads."""
            self.calls = 0

        def get_json_with_headers(
            self, _session: SimpleNamespace, endpoint: str
        ) -> tuple[Sequence[JSONObject], str]:
            """Return a repeated job after the first cursor.

            :param _session: Unused bound session.
            :param endpoint: Requested project job endpoint.
            :returns: Provider records and response headers.
            """
            self.calls += 1
            if self.calls == 1:
                link = f'<https://gitlab.example.test/api/v4/{endpoint}&id_before=5>; rel="next"'
                return [_job(5)], f"Link: {link}"
            return [_job(5)], ""

    result = JOBS.list_jobs(
        SimpleNamespace(host="gitlab.example.test"), 42, _query(), api_client=Pages()
    )
    assert result.truncated
    assert result.errors == [{"source": "jobs", "reason": "pagination_order_invalid"}]


def test_job_list_rejects_off_host_cursor() -> None:
    """Keep the first page but refuse a cursor on another GitLab host.
    :returns: None; assertions in the body validate the regression.
    """

    class Page:
        """Return one page with a cross-host next link."""

        def get_json_with_headers(
            self, _session: SimpleNamespace, _endpoint: str
        ) -> tuple[Sequence[JSONObject], str]:
            """Supply a GitLab page with an invalid next host.

            :param _session: Unused bound session.
            :param _endpoint: Unused job endpoint.
            :returns: One provider record and cross-host response headers.
            """
            return [_job(5)], (
                'Link: <https://other.example.test/api/v4/projects/42/jobs?id_before=5>; rel="next"'
            )

    result = JOBS.list_jobs(
        SimpleNamespace(host="gitlab.example.test"), 42, _query(), api_client=Page()
    )
    assert [record["id"] for record in result.records] == [5]
    assert result.errors == [{"source": "jobs", "reason": "pagination_link_invalid"}]
    assert result.truncated


def test_job_list_classifies_malformed_record_and_limit_truncation() -> None:
    """Keep valid jobs but report malformed data and a result limit.
    :returns: None; assertions in the body validate the regression.
    """

    class Page:
        """Return one page containing a malformed provider record."""

        def get_json_with_headers(
            self, _session: SimpleNamespace, _endpoint: str
        ) -> tuple[Sequence[JSONObject], str]:
            """Return four jobs including one with missing fields.

            :param _session: Unused bound session.
            :param _endpoint: Unused project job endpoint.
            :returns: Provider records and empty response headers.
            """
            return [{"id": 9}, _job(5), _job(4), _job(3)], ""

    result = JOBS.list_jobs(
        SimpleNamespace(host="gitlab.example.test"),
        42,
        _query("--limit", "2"),
        api_client=Page(),
    )
    assert [record["id"] for record in result.records] == [5, 4]
    assert result.truncated
    assert result.errors == [{"source": "jobs", "reason": "job_response_invalid"}]


@pytest.mark.parametrize(
    ("current_query", "next_query"),
    [
        ("per_page=100", "per_page=100&id_before=5&scope%5B%5D=failed"),
        (
            "per_page=100&scope%5B%5D=pending",
            "per_page=100&scope%5B%5D=failed&id_before=5",
        ),
        (
            "per_page=100&scope%5B%5D=pending",
            "per_page=100&scope%5B%5D=pending&scope%5B%5D=pending&id_before=5",
        ),
        ("per_page=100&scope%5B%5D=pending", "per_page=100&id_before=5"),
    ],
)
def test_keyset_cursor_preserves_exact_collection_filters(
    current_query: str, next_query: str
) -> None:
    """Reject added, changed, duplicated, or removed collection filters.

    :param current_query: Query sent for the current page.
    :param next_query: Query supplied by the provider's next link.

    :returns: None; assertions in the body validate the regression.
    """
    session = SimpleNamespace(host="gitlab.example.test")
    current = f"projects/42/jobs?{current_query}"
    next_url = f"https://gitlab.example.test/api/v4/projects/42/jobs?{next_query}"
    with pytest.raises(API.GitLabAPIError, match="pagination_link_invalid"):
        API.next_keyset_endpoint(session, current, f'Link: <{next_url}>; rel="next"')


@pytest.mark.parametrize("fail_first", [True, False])
def test_job_list_distinguishes_first_and_later_page_failure(
    fail_first: bool,
) -> None:
    """Classify a total read failure separately from an incomplete scan.

    :param fail_first: Fail before any valid provider page when true.

    :returns: None; assertions in the body validate the regression.
    """

    class Pages:
        """Fail on the requested page after zero or one successful reads."""

        def __init__(self):
            """Track how many API pages were requested."""
            self.calls = 0

        def get_json_with_headers(
            self, _session: SimpleNamespace, endpoint: str
        ) -> tuple[Sequence[JSONObject], str]:
            """Return one page or a classified provider failure.

            :param _session: Unused bound session.
            :param endpoint: Requested project jobs endpoint.
            :returns: One job and its next cursor when permitted.
            :raises GitLabAPIError: Configured provider failure for this page.
            """  # noqa: DOC503 - The test raises the imported provider error class.
            self.calls += 1
            if fail_first or self.calls > 1:
                raise API.GitLabAPIError("transport")
            next_link = f"https://gitlab.example.test/api/v4/{endpoint}&id_before=5"
            return [_job(5)], f'Link: <{next_link}>; rel="next"'

    result = JOBS.list_jobs(
        SimpleNamespace(host="gitlab.example.test"), 42, _query(), api_client=Pages()
    )
    assert [record["id"] for record in result.records] == ([] if fail_first else [5])
    assert result.first_page_failed is fail_first
    assert result.errors == [{"source": "jobs", "reason": "transport"}]
    assert result.truncated


@pytest.mark.parametrize(
    ("fault", "problem"),
    [
        ("none", None),
        ("drop_job", "missing"),
        ("duplicate", "duplicate"),
        ("missing_report", "missing"),
        ("alter_byte", "corrupt"),
        ("wrong_pipeline", "extra"),
        ("unavailable", "unresolved"),
        ("forged_hash", "corrupt"),
    ],
)
def test_job_inventory_detects_injected_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, problem: Optional[str]
) -> None:
    """Reject a damaged inventory even if totals or manifest hashes seem plausible.

    :param tmp_path: Private independent directories for each observation.
    :param monkeypatch: Local benchmark import path.
    :param fault: Single change injected into the measured run.
    :param problem: Required reason, absent for the clean control.
    """
    monkeypatch.syspath_prepend(str(SKILL_ROOT / "benchmarks"))
    from job_inventory import reconcile

    for side in ("source", "candidate"):
        directory = tmp_path / side
        directory.mkdir()
        change = fault if side == "candidate" else "none"
        archive = directory / "archive.zip"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr(zipfile.ZipInfo("../untrusted"), b"binary\x00\xff")
        report = directory / "journal.gz"
        report.write_bytes(b"report")
        job = (42, 9 if change == "wrong_pipeline" else 8, 17)
        with (directory / "manifest.csv").open("w") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                (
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
                )
            )
            if change != "drop_job":
                writer.writerow((*job, "job", "job", "matched", 0, "", "", ""))
            if change == "duplicate":
                writer.writerow((*job, "job", "job", "matched", 0, "", "", ""))
            for path, kind, identity in (
                (archive, "archive", "archive"),
                (report, "report", "junit"),
            ):
                if path == report:
                    if change == "missing_report":
                        continue
                    if change == "unavailable":
                        writer.writerow(
                            (*job, kind, identity, "missing", 0, "", "", "provider_404")
                        )
                        continue
                    if change == "forged_hash":
                        path.write_bytes(b"Report")
                writer.writerow(
                    (
                        *job,
                        kind,
                        identity,
                        "downloaded",
                        path.stat().st_size,
                        hashlib.sha256(path.read_bytes()).hexdigest(),
                        path.name,
                        "",
                    )
                )
        if change == "alter_byte":
            report.write_bytes(b"Report")
    errors = reconcile(
        tmp_path / "source/manifest.csv", tmp_path / "candidate/manifest.csv"
    )
    if problem is None:
        assert not errors
    else:
        assert any(error.problem == problem for error in errors)
    assert not (tmp_path / "untrusted").exists()


def test_reference_pages_prove_boundary_and_include_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use independent project IDs, full pages, child runs and retry records.

    :param monkeypatch: Select a deliberately tiny page for the REST fixture.
    """
    monkeypatch.syspath_prepend(str(SKILL_ROOT / "benchmarks"))
    import job_reference as reference

    monkeypatch.setattr(reference, "PAGE", 2)
    requests: list[str] = []

    def fetch(_session: object, endpoint: str) -> Sequence[JSONObject]:
        """Return two normal pipelines and one child, with a sparse ID gap.

        :param _session: Offline dummy session.
        :param endpoint: Reference query under inspection.
        :returns: One fixed page of API rows.
        """
        requests.append(endpoint)
        url = urlsplit(endpoint)
        params = parse_qs(url.query)
        if params["page"] == ["2"]:
            return []
        if url.path.endswith("/pipelines"):
            if "source" in params:
                return [{"id": 9, "project_id": 42, "source": "parent_pipeline"}]
            return [{"id": 11, "project_id": 42}, {"id": 7, "project_id": 42}]
        assert params["include_retried"] == ["true"]
        pipeline = int(url.path.split("/")[-2])
        return [
            _job(pipeline * 10 + i, pipeline={"id": pipeline, "project_id": 42})
            for i in (2, 1)
        ]

    page_log = io.StringIO()
    records = list(
        reference._jobs(
            SimpleNamespace(get_json=fetch),
            object(),
            42,
            reference.Selection((7, 11), None, "*"),
            page_log,
        )
    )
    assert [row["id"] for row in records] == [112, 111, 72, 71, 92, 91]
    assert len(requests) == 9
    assert page_log.getvalue().count("short") == 5


def test_reference_rejects_repeated_full_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop when a server ignores the requested offset.

    :param monkeypatch: Isolate benchmark modules and the one-row fixture.
    """
    monkeypatch.syspath_prepend(str(SKILL_ROOT / "benchmarks"))
    import job_reference as reference

    monkeypatch.setattr(reference, "PAGE", 1)
    source = SimpleNamespace(get_json=lambda *_: [{"id": 5}])
    with pytest.raises(ValueError, match="reference_order_invalid"):
        list(reference._pages(source, object(), "jobs", {}, 1, io.StringIO()))


def test_reference_splits_job_artifacts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep report downloads distinct from archives and skip internal metadata.

    :param monkeypatch: Local benchmark import path.
    """
    monkeypatch.syspath_prepend(str(SKILL_ROOT / "benchmarks"))
    import job_reference as reference

    row = _job(
        10,
        artifacts=[
            {"file_type": kind, "size": 1}
            for kind in ("archive", "metadata", "trace", "junit", "dotenv")
        ],
    )
    payloads = list(reference._payloads(row, 42, ("traces", "artifacts")))
    assert [(key.kind, key.identity) for key, *_ in payloads] == [
        ("trace", "trace"),
        ("archive", "archive"),
        ("report", "junit"),
        ("report", "dotenv"),
    ]
    assert payloads[2][1].endswith("/artifacts?file_type=junit")
    assert len(list(reference._payloads(row, 42, ("traces",)))) == 1
    assert len(list(reference._payloads(row, 42, ("artifacts",)))) == 3


@pytest.mark.parametrize("flag", ["--pipeline-range", "--job-range"])
@pytest.mark.parametrize(
    "value",
    ["1", "2:1", "0:1", "2:0", "-1:2", "1:2:3", ":3", "1:", "1: 2", "a:b", "１:２"],
)
def test_invalid_job_bounds(flag: str, value: str) -> None:
    """Reject malformed or reversed ranges before access.

    :param flag: Range selector.
    :param value: Malformed pair passed without argparse option ambiguity.
    """
    reason = "job_range_reversed" if value == "2:1" else "job_range_invalid"
    with pytest.raises(ValueError, match=f"^{reason}$"):
        _query(f"{flag}={value}")


@pytest.mark.parametrize(
    "value", ["", "trace", "traces,traces", "artifacts,", "artifacts, traces"]
)
def test_invalid_download_categories(value: str) -> None:
    """Require exactly the requested download vocabulary.

    :param value: Invalid category list.
    """
    with pytest.raises(ValueError, match="^job_download_invalid$"):
        _query("--download", value)


def test_combined_ranges_apply_to_distinct_id_spaces() -> None:
    """Exercise out-of-order pipeline IDs, equal endpoints, full filters and retry IDs."""
    with pytest.raises(ValueError, match="^pipeline_id_conflicts_with_pipeline_range$"):
        _query("--pipeline-range", "1:9", "--pipeline-id", "8")
    assert _query().limit == 50
    assert _query("--download", "artifacts").limit is None
    assert _query("--pipeline-range", "7:7", "--limit", "50").limit == 50
    query = _query(
        "--job-range",
        "3:9",
        "--pipeline-range",
        "7:9",
        "--name-glob",
        "build-*",
        "--ref",
        "main",
        "--status",
        "failed",
        "--status",
        "stuck",
        "--search",
        "app",
        "--from",
        "2026-10-07T18:00:00Z",
        "--to",
        "2026-10-07T18:02:00Z",
    )
    assert query.public()["job_range"] == "3:9"
    now = datetime(2026, 10, 7, 19, tzinfo=UTC)
    for identifier, pipeline, selected in (
        (10, 8, False),
        (9, 7, True),
        (8, 2, False),
        (7, 9, True),
        (3, 9, True),
        (2, 8, False),
    ):
        row = _job(identifier, pipeline={"id": pipeline, "iid": 1})
        assert (
            query.matches(JOBS.JobRecord.from_api(row, "gitlab.example.test"), now)
            is selected
        )


def _collect_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pages: Sequence[Sequence[JSONObject]],
    *options: str,
) -> tuple[JOBS.JobListResult, list[str]]:
    """Collect real CSV output with only network pagination substituted.

    :param tmp_path: Parent for the run-owned directory.
    :param monkeypatch: Isolate provider traffic.
    :param pages: Ordered responses for the selected route.
    :param *options: Actual CLI options to parse.
    :returns: Scan result and requested endpoints.
    """
    calls: list[str] = []
    client = JOBS.JobTransport()

    def fetch(_session: object, endpoint: str) -> Sequence[JSONObject]:
        """Read one page in ascending offset sequence.

        :param _session: Fixture binding.
        :param endpoint: Relative jobs route.
        :returns: One fixture page.
        """
        calls.append(endpoint)
        assert parse_qs(urlsplit(endpoint).query)["page"] == [str(len(calls))]
        return pages[len(calls) - 1]

    monkeypatch.setattr(client, "get_json", fetch)
    with client.active():
        result = JOBS.list_jobs(
            SimpleNamespace(host="gitlab.example.test"),
            42,
            _query("--output-dir", str(tmp_path), *options),
            client,
        )
    return result, calls


@pytest.mark.parametrize("count", [0, 49, 50, 51, 100, 499, 500, 501, 2101])
def test_complete_job_pages_ignore_preview_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    """Retain every distinct attempt past both legacy scan bounds.

    :param tmp_path: Private output directory.
    :param monkeypatch: Substitute REST pages.
    :param count: Number of matching jobs.
    """
    rows = [_job(i, pipeline={"id": 7 if i % 2 else 9}) for i in range(count, 0, -1)]
    pages = [rows[i : i + 100] for i in range(0, count + 1, 100)]
    result, calls = _collect_pages(
        tmp_path, monkeypatch, pages, "--pipeline-range", "7:9"
    )
    assert len(calls) == count // 100 + 1
    assert not result.truncated and not result.errors
    assert len(result.records) == min(count, 50)
    assert result.collection["enumerated"] and result.collection["jobs"] == count
    manifest = Path(result.collection["manifest"])
    assert (
        manifest.parent.parent == tmp_path.resolve()
        and manifest.parent.stat().st_mode & 0o077 == 0
    )
    with manifest.open() as stream:
        assert [int(row["job_id"]) for row in csv.DictReader(stream)] == list(
            range(count, 0, -1)
        )


@pytest.mark.parametrize("overflow", [False, True])
def test_exact_pipeline_retries_and_explicit_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overflow: bool
) -> None:
    """Prove a full final page by looking for an extra matching attempt.

    :param tmp_path: Private output directory.
    :param monkeypatch: Substitute REST pages.
    :param overflow: Include a matching retry over the explicit limit.
    """
    pages = [[_job(i) for i in range(105, 5, -1)], [_job(5)] if overflow else []]
    result, calls = _collect_pages(
        tmp_path,
        monkeypatch,
        pages,
        "--pipeline-id",
        "77",
        "--job-range",
        "5:105",
        "--limit",
        "100",
    )
    assert all(
        "projects/42/pipelines/77/jobs?" in endpoint
        and "include_retried=true" in endpoint
        for endpoint in calls
    )
    assert len(calls) == 2 and result.collection["jobs"] == 100
    assert (
        result.truncated is overflow and result.collection["enumerated"] is not overflow
    )
    assert bool(result.collection["continuation"]) is overflow
    assert result.errors == (
        [{"source": "jobs", "reason": "job_limit_exceeded"}] if overflow else []
    )


def test_unproven_job_pages_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject duplicate pages, a wrong pipeline and an exhausted read budget.

    :param tmp_path: Fresh run parent.
    :param monkeypatch: Set a one-page scan budget for the final case.
    """
    page = [_job(i) for i in range(101, 1, -1)]
    for options, pages, reason in (
        (["--pipeline-range", "77:77"], [page, page], "pagination_order_invalid"),
        (
            ["--pipeline-id", "76", "--job-range", "1:4"],
            [[_job(4)]],
            "job_pipeline_mismatch",
        ),
        (["--job-range", "1:999"], [page], "job_page_budget_exhausted"),
    ):
        if reason == "job_page_budget_exhausted":
            monkeypatch.setattr(JOBS, "COLLECTION_PAGES", 1)
        result, _ = _collect_pages(tmp_path, monkeypatch, pages, *options)
        assert result.truncated and result.errors[0]["reason"] == reason
        assert not result.collection["enumerated"] and result.collection["continuation"]


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "authentication"),
        (403, "authorization"),
        (404, "provider_404"),
        (429, "rate_limited"),
        (503, "provider_5xx"),
    ],
)
def test_download_denials_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, reason: str
) -> None:
    """Count actual requests and retain no partial file after failures.

    :param tmp_path: Private output directory.
    :param monkeypatch: Stub only the underlying connection.
    :param status: Terminal or retryable HTTP response.
    :param reason: Shared transport classification.
    """
    from unittest.mock import MagicMock

    transport = import_script_module("lib.python.core.gitlab.job_transport")
    connection = MagicMock(host="gitlab.example.test", port=443)
    connection.getresponse.return_value.__enter__.return_value.status = status
    connection.getresponse.return_value.__enter__.return_value.getheader.return_value = "0"
    monkeypatch.setattr(transport, "HTTPSConnection", lambda *a, **k: connection)
    session = SimpleNamespace(
        host="gitlab.example.test", environment={"GITLAB_TOKEN": "unit"}
    )
    client = transport.JobTransport()
    monkeypatch.setattr(client, "_sleep", MagicMock(side_effect=[None, None]))
    with client.active(), pytest.raises(API.GitLabAPIError, match=reason):
        client.download(session, "projects/42/jobs/1/trace", tmp_path / "trace", None)
    assert (
        connection.request.call_count
        == client.attempts
        == (3 if status in (429, 503) else 1)
    )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "fault", ["none", "short", "mismatch", "interrupt", "redirect", "corrupt"]
)
def test_download_binary_redirect_and_atomicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Check that a storage host receives no authorization and no partial file survives.

    :param tmp_path: New run directory.
    :param monkeypatch: Substitute provider response bytes.
    :param fault: Error injection point or successful control.
    """
    from unittest.mock import MagicMock

    transport = import_script_module("lib.python.core.gitlab.job_transport")
    origin, storage = (
        MagicMock(host="gitlab.example.test", port=443),
        MagicMock(host="storage.example.test", port=443),
    )
    redirect = origin.getresponse.return_value.__enter__.return_value
    redirect.status = 302
    redirect.getheader.return_value = (
        "http" if fault == "redirect" else "https"
    ) + "://storage.example.test/object"
    content = b"\x00ABC\xff\x01"
    response = storage.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.length = len(content) + int(fault == "short")
    response.getheader.return_value = "identity"
    response.read.side_effect = [
        content,
        OSError("interrupted") if fault == "interrupt" else b"",
    ] * 3
    monkeypatch.setattr(
        transport,
        "HTTPSConnection",
        lambda host, **kw: origin if host == origin.host else storage,
    )
    if fault == "corrupt":
        monkeypatch.setattr(
            transport.hashlib, "file_digest", lambda *_: hashlib.sha256(b"other")
        )
    session = SimpleNamespace(host=origin.host, environment={"GITLAB_TOKEN": "unit"})
    client = transport.JobTransport()
    monkeypatch.setattr(client, "_sleep", MagicMock(side_effect=[None, None]))
    dest = tmp_path / "archive"
    with client.active():
        if fault == "none":
            assert client.download(
                session, "projects/42/jobs/1/artifacts", dest, len(content)
            ) == (len(content), hashlib.sha256(content).hexdigest())
            assert dest.read_bytes() == content and dest.stat().st_mode & 0o077 == 0
        else:
            with pytest.raises(API.GitLabAPIError) as failure:
                client.download(
                    session,
                    "projects/42/jobs/1/artifacts",
                    dest,
                    len(content) + int(fault == "mismatch"),
                )
            if fault == "corrupt":
                assert failure.value.reason == "job_checksum_mismatch"
            assert not list(tmp_path.iterdir())
    assert "Authorization" in origin.request.call_args.kwargs["headers"]
    assert storage.request.call_count == (
        0 if fault == "redirect" else 3 if fault == "interrupt" else 1
    )
    assert all(
        "Authorization" not in call.kwargs["headers"]
        for call in storage.request.call_args_list
    )


def test_evidence_inventory_and_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blocked first batch forces the pool to use its concurrent allowance.

    :param tmp_path: Private evidence root.
    :param monkeypatch: Substitute transfer and page reads.
    """
    import threading

    module = import_script_module("lib.python.core.gitlab.job_manifest")
    lock = threading.Lock()
    gate = threading.Barrier(module.WORKERS, timeout=10)
    counts = {"active": 0, "peak": 0, "calls": 0}

    def download(
        _client: object,
        _session: object,
        endpoint: str,
        path: Path,
        size: Optional[int],
    ) -> tuple[int, str]:
        """Materialize exactly one file for each distinct provider route.

        :param _client: Fixture transport.
        :param _session: Fixture binding.
        :param endpoint: Selected suffix.
        :param path: Identity-specific private destination.
        :param size: Declared provider bytes.
        :returns: File length and SHA-256.
        """
        with lock:
            counts["calls"] += 1
            counts["active"] += 1
            counts["peak"] = max(counts["peak"], counts["active"])
            first = counts["calls"] <= module.WORKERS
        try:
            if first:
                gate.wait()
            assert size in (None, 1)
            if endpoint.endswith("/jobs/2/trace"):
                raise API.GitLabAPIError("provider_404")
            path.write_bytes(b"x")
            return 1, hashlib.sha256(b"x").hexdigest()
        finally:
            with lock:
                counts["active"] -= 1

    monkeypatch.setattr(JOBS.JobTransport, "download", download)
    artifacts = [
        {"file_type": kind, "size": 1}
        for kind in ("metadata", "trace", "archive", "junit", "dotenv")
    ]
    page = [_job(i, artifacts=artifacts) for i in range(8, 0, -1)]
    page[0]["name"] = "excluded"
    page[-1]["artifacts"] = [{"file_type": "junit", "size": 1}]
    result, calls = _collect_pages(
        tmp_path,
        monkeypatch,
        [page],
        "--download",
        "traces,artifacts",
        "--name-glob",
        "build-*",
    )
    assert len(calls) == 1 and counts == {
        "active": 0,
        "peak": module.WORKERS,
        "calls": 26,
    }
    assert result.collection["enumerated"] and not result.truncated and result.errors
    assert result.collection["files"] == 25 and result.collection["unavailable"] == 1
    with Path(result.collection["manifest"]).open() as stream:
        rows = list(csv.DictReader(stream))
    assert len({row["path"] for row in rows if row["path"]}) == 25
    assert [row["job_id"] for row in rows if row["state"] == "missing"] == ["2"]
    for row, kind, expected in (
        ({}, "trace", "missing"),
        ({"status": "skipped"}, "trace", "never_produced"),
        ({"erased_at": "then"}, "trace", "erased"),
        ({"artifacts_expired": True}, "report", "expired"),
    ):
        assert module.absence(row, kind, "provider_404") == expected
    assert module.absence({}, "archive", "authorization") == "denied"


@pytest.mark.parametrize("partial", [True, False])
def test_job_discovery_never_accepts_nested_graphql_as_a_complete_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """An incomplete nested connection cannot substitute for REST retry enumeration.

    :param tmp_path: Private collection directory.
    :param monkeypatch: Inject a misleading successful response and a clean REST control.
    :param partial: Include field errors alongside otherwise valid nested data.
    """
    from unittest.mock import MagicMock

    module = import_script_module("lib.python.core.gitlab.job_transport")
    nested = {
        "nodes": [_job(4)],
        "pageInfo": {"hasNextPage": True, "endCursor": "repeated"},
    }
    document = {
        "data": {"project": {"pipelines": {"nodes": [{"id": 77, "jobs": nested}]}}}
    }
    if partial:
        document["errors"] = [{"message": "field unavailable"}]
    response = MagicMock(status=200)
    body = json.dumps(document).encode()
    response.read.side_effect = [body, b""]
    response.length = len(body)
    response.getheader.return_value = None
    connection = MagicMock(host="gitlab.example.test", port=443)
    connection.getresponse.return_value.__enter__.return_value = response
    monkeypatch.setattr(module, "HTTPSConnection", lambda *a, **kw: connection)
    session = SimpleNamespace(
        host=connection.host, environment={"GITLAB_TOKEN": "unit"}
    )
    options = ["--pipeline-range", "77:77", "--output-dir", str(tmp_path)]
    with module.JobTransport().active() as transport:
        monkeypatch.setattr(transport, "_sleep", pytest.fail)
        result = JOBS.list_jobs(session, 42, _query(*options), transport)
    assert result.first_page_failed and not result.collection["enumerated"]
    assert result.errors[0]["reason"] == (
        "job_response_errors" if partial else "pipeline_jobs_envelope_invalid"
    )
    control, calls = _collect_pages(
        tmp_path, monkeypatch, [[_job(4), _job(3)]], "--pipeline-range", "77:77"
    )
    assert len(calls) == 1 and calls[0].startswith("projects/42/jobs?")
    assert control.collection["jobs"] == 2 and not control.errors


def test_contradictory_job_pagination_headers() -> None:
    """A declared next page must never be mistaken for a short terminal page."""
    headers = {"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": "2"}
    response = SimpleNamespace(getheader=headers.get)
    with pytest.raises(API.GitLabAPIError, match="job_page_headers_invalid"):
        JOBS.JobTransport._page(response, "projects/42/jobs?per_page=100&page=1", 1)


def test_range_public_filters_and_time_boundaries() -> None:
    """Check both inclusive bounds and the complete normalized public projection."""
    query = _query(
        "--status",
        "failed",
        "--status",
        "failed",
        "--status",
        "stuck",
        "--pipeline-range",
        "77:79",
        "--job-range",
        "5:6",
        "--download",
        "artifacts,traces",
        "--from",
        "2026-10-07T18:02:00Z",
        "--to",
        "2026-10-07T18:02:00Z",
        "--name-glob",
        "build-*",
        "--search",
        "SCRIPT",
        "--ref",
        "main",
        "--limit",
        "500",
    )
    assert query.public() == {
        "pipeline_range": "77:79",
        "job_range": "5:6",
        "pipeline_id": None,
        "ref": "main",
        "name_glob": "build-*",
        "search": "script",
        "status": ["failed", "stuck"],
        "download": ["artifacts", "traces"],
        "limit": 500,
        "stuck_after": 600,
        "from": "2026-10-07T18:02:00+00:00",
        "to": "2026-10-07T18:02:00+00:00",
    }
    now = datetime(2026, 10, 7, 18, 10, tzinfo=UTC)
    for row, expected in (
        (_job(5), True),
        (_job(6, pipeline={"id": 79}), True),
        (_job(5, finished_at="2026-10-07T18:01:59Z"), False),
        (_job(5, finished_at="2026-10-07T18:02:01Z"), False),
        (_job(5, failure_reason=None), False),
        (_job(5, name="Build-app"), False),
        (_job(5, status="running"), False),
        (_job(5, ref="MAIN"), False),
    ):
        assert (
            query.matches(JOBS.JobRecord.from_api(row, "gitlab.example.test"), now)
            is expected
        )
    for status in ("pending", "created"):
        job = JOBS.JobRecord.from_api(
            _job(5, status=status, started_at=None, finished_at=""),
            "gitlab.example.test",
        )
        assert job.is_stuck(now, 600) and not job.is_stuck(now, 601)
        assert _query(
            "--from", "2026-10-07T18:00:00Z", "--to", "2026-10-07T18:00:00Z"
        ).matches(job, now)


def test_job_identity_and_nullable_fields() -> None:
    """Reject wrong identity types and preserve nulls, zero duration and UTC fields."""
    host = "gitlab.example.test"
    for field, values, reason in (
        (
            "pipeline",
            [None, [], {}, {"id": True}, {"id": 0}, {"id": "77"}],
            "job_response_invalid",
        ),
        ("web_url", [None, "http://gitlab.example.test/5"], "job_response_invalid"),
        ("duration", [True, -1, "1", float("inf")], "job_duration_invalid"),
        (
            "runner",
            [[], {}, {"id": False}, {"id": 0}, {"id": 1, "description": 42}],
            "job_runner_invalid",
        ),
        ("finished_at", [42, "invalid"], "job_timestamp_invalid"),
    ):
        for value in values:
            with pytest.raises(ValueError, match=f"^{reason}$"):
                JOBS.JobRecord.from_api(_job(5, **{field: value}), host)
    raw = _job(
        1,
        runner={"id": 1},
        duration=0,
        started_at="",
        finished_at=None,
        pipeline={"id": 1},
    )
    record = JOBS.JobRecord.from_api(raw, host).public(False)
    assert record == {
        "id": 1,
        "pipeline_id": 1,
        "name": "build-app",
        "stage": "test",
        "ref": "main",
        "created_at": "2026-10-07T18:00:00+00:00",
        "started_at": None,
        "finished_at": None,
        "status": "failed",
        "failure_reason": "script_failure",
        "stuck": False,
        "runner": {"id": 1, "description": None},
        "duration": 0.0,
        "web_url": "https://gitlab.example.test/unit/repo/-/jobs/1",
    }
    assert type(record["duration"]) is float
    unassigned = JOBS.JobRecord.from_api(_job(2, runner=None, duration=None), host)
    assert unassigned.runner is None and unassigned.duration is None


def test_job_range_stops_at_lower_id_and_reports_foreign_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop exactly at the lower ID even on a full page and reject foreign pipelines.

    :param tmp_path: Parent for both manifests.
    :param monkeypatch: Substitute provider pages.
    """
    page = [_job(i) for i in range(103, 3, -1)]
    result, calls = _collect_pages(tmp_path, monkeypatch, [page], "--job-range", "4:5")
    assert calls == ["projects/42/jobs?per_page=100&page=1"]
    assert [record["id"] for record in result.records] == [5, 4]
    assert not result.errors and result.collection["enumerated"]
    rows = [
        _job(6, pipeline={"id": 77, "project_id": 43}),
        _job(5, pipeline={"id": 77, "project_id": 42}),
    ]
    partial, _ = _collect_pages(tmp_path, monkeypatch, [rows], "--job-range", "5:6")
    assert partial.errors == [{"source": "jobs", "reason": "job_project_mismatch"}]
    assert partial.truncated and not partial.first_page_failed
    assert partial.collection["jobs"] == 1 and not partial.collection["enumerated"]
    assert partial.collection["continuation"] == (
        "Repeat without --limit or split the same inclusive range into disjoint smaller intervals."
    )
    for bad in (True, 0, -1):
        with pytest.raises(ValueError, match="^project_id_invalid$"):
            JOBS.list_jobs(SimpleNamespace(), bad, _query("--job-range", "1:2"))
    with pytest.raises(TypeError, match="^job_collection_transport_required$"):
        JOBS.list_jobs(SimpleNamespace(), 1, _query("--download", "traces"), object())


def test_artifact_routes_and_proven_absence() -> None:
    """Distinguish standalone reports, legacy archives and explicit absence evidence."""
    manifest = import_script_module("lib.python.core.gitlab.job_manifest")
    raw = {
        "artifacts_file": {"size": 99},
        "artifacts": [
            {"file_type": "trace"},
            {"file_type": "metadata"},
            {"file_type": "junit", "size": 0},
            {"file_type": "dotenv"},
        ],
    }
    assert list(manifest.payloads(raw, ("traces", "artifacts"))) == [
        manifest.Payload("trace", "trace", "/trace", None),
        manifest.Payload("report", "junit", "/artifacts?file_type=junit", 0),
        manifest.Payload("report", "dotenv", "/artifacts?file_type=dotenv", None),
        manifest.Payload("archive", "archive", "/artifacts", 99),
    ]
    assert not list(manifest.payloads(raw, ()))
    for identity in ("", "../x", "a" * 81, "Bad", "a-b"):
        with pytest.raises(ValueError, match="^job_artifact_identity_invalid$"):
            list(
                manifest.payloads(
                    {"artifacts": [{"file_type": identity}]}, ("artifacts",)
                )
            )
    for files, reason in (
        ([{"file_type": "archive"}] * 2, "job_artifact_identity_invalid"),
        ([{"file_type": "archive", "size": -1}], "job_artifact_size_invalid"),
        ([{"file_type": "archive"}] * 129, "job_artifacts_limit"),
    ):
        with pytest.raises(ValueError, match=f"^{reason}$"):
            list(manifest.payloads({"artifacts": files}, ("artifacts",)))
    for metadata, kind, reason, state in (
        ({}, "trace", "authentication", "denied"),
        ({"erased_at": "then"}, "archive", "transport", "failed"),
        ({"artifacts_expired": True}, "trace", "provider_404", "missing"),
        (
            {"status": "skipped", "started_at": "then"},
            "trace",
            "provider_404",
            "missing",
        ),
        ({"status": "skipped"}, "archive", "provider_404", "missing"),
        (
            {"erased_at": "then", "artifacts_expired": True},
            "archive",
            "provider_404",
            "erased",
        ),
        ({"artifacts_expired": 1}, "archive", "provider_404", "missing"),
    ):
        assert manifest.absence(metadata, kind, reason) == state


def test_transport_reuses_exact_origin_and_charges_every_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise connection reuse, a shared retry pause, gzip and the final read budget.

    :param monkeypatch: Substitute time and the underlying TLS connection.
    """
    import gzip
    from unittest.mock import MagicMock, Mock, call

    transport = import_script_module("lib.python.core.gitlab.job_transport")
    clock = Mock(return_value=40.0)
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=clock))
    client = transport.JobTransport(seconds=30)
    assert client.deadline is client.bound
    assert client.resume == 0.0 and client.stopped is False
    assert client.context.verify_mode == transport.ssl.CERT_REQUIRED
    assert client.context.check_hostname
    monkeypatch.setattr(client, "bound", SimpleNamespace(remaining=lambda: 12.0))

    def advance(delay: float) -> None:
        """Allow exactly the single pause requested by the rate-limited response.

        :param delay: Seconds before retrying the read.
        """
        assert clock.return_value == 40.0
        assert delay == 3.0
        clock.return_value += delay

    sleep = Mock(side_effect=advance)
    monkeypatch.setattr(client, "_sleep", sleep)
    session = SimpleNamespace(
        host="gitlab.example.test", environment={"GITLAB_TOKEN": "unit"}
    )
    first = MagicMock(host=session.host, port=443)
    second = MagicMock(host=session.host, port=444)
    connect = Mock(side_effect=[first, second])
    monkeypatch.setattr(transport, "HTTPSConnection", connect)
    endpoint = "projects/22/jobs?per_page=2&page=4"
    slow = MagicMock(status=429)
    slow.__enter__.return_value = slow
    slow.getheader.side_effect = {"Retry-After": "3"}.get
    body = gzip.compress(b'[{"id":2},{"id":1}]')
    ok = MagicMock(status=200, length=len(body))
    ok.__enter__.return_value = ok
    ok.getheader.side_effect = {
        "Content-Encoding": "gzip",
        "X-Page": "4",
        "X-Per-Page": "2",
        "X-Next-Page": "5",
    }.get
    ok.read.side_effect = [body[:7], body[7:], b""]
    first.getresponse.side_effect = [slow, ok]
    monkeypatch.setattr(transport, "MAX_REQUESTS", 3)
    try:
        deadline = Mock()
        assert client.get_json(session, endpoint, deadline=deadline) == [
            {"id": 2},
            {"id": 1},
        ]
        deadline.remaining.assert_called_once_with()
        sleep.assert_called_once_with(3.0)
        assert client.resume == 43.0 and client.received == len(body)
        assert (
            first.request.call_args_list
            == [
                call(
                    "GET",
                    "/api/v4/" + endpoint,
                    headers={"Authorization": "Bearer unit", "Accept-Encoding": "gzip"},
                )
            ]
            * 2
        )
        assert ok.read.call_args_list == [call(128 * 1024)] * 3
        first.sock.settimeout.assert_called_once_with(12.0)
        assert first.timeout == 12.0
        assert client.connections == {transport.threading.get_ident(): first}
        assert client._connection(session.host + ":444") is second
        assert connect.call_args_list == [
            call(host, timeout=min(12.0, client.timeout), context=client.context)
            for host in (session.host, session.host + ":444")
        ]
        assert client.attempts == 3
        with pytest.raises(API.GitLabAPIError, match="^job_request_budget$"):
            client._connection(session.host)
    finally:
        client.close()
    assert not client.connections and client.stopped
    assert first.close.call_count == 2
    second.sock.shutdown.assert_called_once_with(transport.socket.SHUT_RDWR)
    second.close.assert_called_once_with()


def test_job_transport_limits_and_page_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the exact byte ceiling, invalid lengths, missing credentials and offsets.

    :param monkeypatch: Lower the in-memory aggregate budget for a small binary body.
    """
    from unittest.mock import Mock

    transport = import_script_module("lib.python.core.gitlab.job_transport")
    client = transport.JobTransport()
    with pytest.raises(API.GitLabAPIError, match="^job_credential_missing$"):
        client.get_json(SimpleNamespace(environment={}), "projects/2/jobs")
    assert client.attempts == 0
    terminal = {"X-Page": "2", "X-Per-Page": "2", "X-Next-Page": ""}
    endpoint = "projects/2/jobs?per_page=2&page=2"
    for count in (0, 1, 2):
        client._page(SimpleNamespace(getheader=terminal.get), endpoint, count)
    for field, wrong in (("X-Page", "1"), ("X-Per-Page", "3"), ("X-Next-Page", "4")):
        missing = terminal.copy()
        del missing[field]
        with pytest.raises(API.GitLabAPIError, match="^job_page_headers_invalid$"):
            client._page(SimpleNamespace(getheader=missing.get), endpoint, 1)
        headers = {**terminal, field: wrong}
        with pytest.raises(API.GitLabAPIError, match="^job_page_headers_invalid$"):
            client._page(SimpleNamespace(getheader=headers.get), endpoint, 2)
    with pytest.raises(API.GitLabAPIError, match="^job_response_size$"):
        list(client._blocks(Mock(length=4), 3))
    monkeypatch.setattr(transport, "MAX_BYTES", 4)
    response = Mock(length=4)
    response.read.side_effect = [b"abc", b"d", b""]
    assert list(client._blocks(response, 4)) == [b"abc", b"d"]
    assert not client.stopped and client.received == 4
    response.length = None
    response.read.side_effect = [b"x", b""]
    with pytest.raises(API.GitLabAPIError, match="^job_transfer_budget$"):
        list(client._blocks(response, 4))
    assert client.received == 5 and client.stopped
    with pytest.raises(API.GitLabAPIError, match="^job_request_budget$"):
        client._connection("gitlab.example.test")


def test_manifest_preserves_failed_rows_and_aborts_unpublished_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check evidence rows and distinguish an I/O failure from invalid metadata.

    :param tmp_path: Directory for the published and interrupted collections.
    :param monkeypatch: Set a tiny manifest budget without writing large files.
    """
    from unittest.mock import Mock

    module = import_script_module("lib.python.core.gitlab.job_manifest")
    session = SimpleNamespace(host="gitlab.example.test")
    raw = _job(
        5, artifacts=[{"file_type": "junit", "size": 1}, {"file_type": "../bad"}]
    )
    record = JOBS.JobRecord.from_api(raw, session.host).public(False)
    client = Mock()
    client.download.side_effect = OSError("private failure")
    with module.JobManifest(
        session, 42, client, str(tmp_path / "parent" / "new"), ("traces", "artifacts")
    ) as manifest:
        manifest.add(raw, record)
        assert not manifest.path.exists()
    assert manifest.path.stat().st_mode & 0o777 == 0o600
    assert manifest.path.name == "manifest.csv" and not manifest.staging.exists()
    client.download.assert_called_once_with(
        session, "projects/42/jobs/5/trace", manifest.root / "42/77/5/trace", None
    )
    with manifest.path.open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 3 and all(
        None not in row and None not in row.values() for row in rows
    )
    assert [(row["project_id"], row["pipeline_id"], row["job_id"]) for row in rows] == [
        ("42", "77", "5")
    ] * 3
    assert [
        (row["kind"], row["identity"], row["state"], row["reason"]) for row in rows
    ] == [
        ("job", "job", "matched", ""),
        ("artifact", "unknown", "failed", "invalid_artifact_metadata"),
        ("trace", "trace", "failed", "job_file_io"),
    ]
    assert (rows[0]["runner_id"], rows[0]["runner_description"]) == ("9", "test-runner")
    assert all(
        (row["bytes"], row["sha256"], row["path"]) == ("0", "", "") for row in rows
    )
    assert manifest.public(True) == {
        "manifest": str(manifest.path),
        "jobs": 1,
        "files": 0,
        "bytes": 0,
        "unavailable": 2,
        "enumerated": True,
        "continuation": "Inspect unavailable rows in the manifest and retry the affected job IDs with --job-range.",
    }
    for budget in ("MAX_ROWS", "MAX_MANIFEST"):
        with monkeypatch.context() as patch:
            patch.setattr(module, budget, 1)
            with (
                pytest.raises(API.GitLabAPIError, match="^manifest_budget_exhausted$"),
                module.JobManifest(session, 42, client, str(tmp_path), ()) as aborted,
            ):
                aborted.add(raw, record)
            assert not aborted.path.exists() and aborted.stream.closed


def test_job_times_and_search_without_optional_fields() -> None:
    """Distinguish started, finished and relative selection times, even without a failure."""
    host = "gitlab.example.test"
    before = datetime.now(UTC)
    query = _query(
        "--last", "2h", "--pipeline-id", "1", "--stuck-after", "1", "--limit", "1"
    )
    assert before <= query.end <= datetime.now(UTC)
    assert (query.end - query.start).total_seconds() == 7200
    assert query.explicit_limit is True and _query().explicit_limit is False
    job = JOBS.JobRecord.from_api(_job(42, failure_reason=None), host)
    assert not query.matches(job, query.end)
    assert not _query("--pipeline-id", "78").matches(job, query.end)
    assert not _query("--search", "absent").matches(job, query.end)
    assert not _query("--search", "x").matches(job, query.end)
    assert job.public(False)["started_at"] == "2026-10-07T18:01:00+00:00"
    assert job.public(False)["finished_at"] == "2026-10-07T18:02:00+00:00"
    empty = JOBS.JobRecord.from_api(
        _job(41, started_at="", finished_at=None), host
    ).public(False)
    assert empty["started_at"] is None and empty["finished_at"] is None
    with pytest.raises(ValueError, match="^job_timestamp_invalid$") as invalid:
        JOBS.JobRecord.from_api(_job(40, started_at=3), host)
    assert str(invalid.value.__cause__) == "job_timestamp_invalid"
    with pytest.raises(ValueError, match="^job_response_invalid$"):
        JOBS.JobRecord.from_api(None, host)
    args = SCRIPT.build_parser().parse_args(["list"])
    args.status = ["unknown"]
    with pytest.raises(ValueError, match="^job_status_invalid$"):
        JOBS.JobQuery.from_args(args)


def test_job_cursor_request_and_failure_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve keyset controls, status expansion and separate first-page failures.

    :param monkeypatch: Stub the shared cursor reader and its continuation parser.
    """
    from unittest.mock import Mock, call

    session = SimpleNamespace(host="gitlab.example.test")
    client = Mock()
    client.get_json_with_headers.return_value = ([_job(7)], "")
    factory = Mock(return_value=client)
    monkeypatch.setattr(JOBS, "GlabAPIClient", factory)
    query = _query("--status", "stuck", "--status", "failed", "--status", "failed")
    ordinary = "projects/42/jobs?pagination=keyset&per_page=100&order_by=id&sort=desc"
    result = JOBS.list_jobs(session, 42, query)
    factory.assert_called_once_with()
    client.get_json_with_headers.assert_called_once_with(
        session,
        ordinary + "&scope%5B%5D=created&scope%5B%5D=failed&scope%5B%5D=pending",
    )
    assert [r["id"] for r in result.records] == [7] and not result.truncated
    client.get_json_with_headers.return_value = (
        [_job(i) for i in range(100, 0, -1)],
        "",
    )
    full = JOBS.list_jobs(session, 42, _query("--limit", "100"), client)
    assert not full.errors and not full.truncated and len(full.records) == 100
    client.get_json_with_headers.return_value = ([_job(7)], "")
    client.reset_mock()
    next_page = Mock(return_value=ordinary)
    monkeypatch.setattr(JOBS, "next_keyset_endpoint", next_page)
    result = JOBS.list_jobs(session, 42, _query(), client)
    assert result.errors == [{"source": "jobs", "reason": "pagination_cursor_repeated"}]
    assert result.truncated and not result.first_page_failed
    client.get_json_with_headers.assert_called_once_with(session, ordinary)
    next_page.assert_called_once_with(session, ordinary, "")
    monkeypatch.setattr(JOBS, "SCAN_PAGES", 2)
    next_page.side_effect = ["second", "third"]
    client.reset_mock()
    client.get_json_with_headers.side_effect = [([_job(4)], ""), ([_job(3)], "")]
    result = JOBS.list_jobs(session, 42, _query(), client)
    assert result.errors == [{"source": "jobs", "reason": "scan_limit_reached"}]
    assert result.truncated and not result.first_page_failed
    assert client.get_json_with_headers.call_args_list == [
        call(session, ordinary),
        call(session, "second"),
    ]
    for bad in ({}, [_job(i) for i in range(101, 0, -1)]):
        for first in (True, False):
            next_page.side_effect = ["second"]
            client.get_json_with_headers.side_effect = (
                [] if first else [([_job(200)], "")]
            ) + [(bad, "")]
            result = JOBS.list_jobs(session, 42, _query(), client)
            assert result.errors == [{"source": "jobs", "reason": "job_page_invalid"}]
            assert result.truncated and result.first_page_failed is first
            assert len(result.records) == int(not first)


def test_scan_record_ceiling_and_provider_order() -> None:
    """Protect the exact malformed-row limit and ordering across filtered rows."""
    from unittest.mock import Mock

    session = SimpleNamespace(host="gitlab.example.test")
    scan = JOBS.JobScan(session, _query(), Mock())
    assert scan.now.tzinfo is UTC
    assert scan._consume([None] * 31) is True
    assert scan._consume([None, _job(5)]) is False
    assert scan.errors == [
        {"source": "jobs", "reason": "job_response_invalid"}
    ] * 32 + [{"source": "jobs", "reason": "invalid_record_limit_reached"}]
    assert not scan.records
    boundary = JOBS.JobScan(session, _query(), Mock())
    boundary.previous_id = 9
    assert boundary._consume([_job(9)]) is False
    assert boundary.errors == [{"source": "jobs", "reason": "pagination_order_invalid"}]
    for invalid in (7, 8):
        scan = JOBS.JobScan(session, _query("--ref", "main"), Mock())
        assert scan._consume([_job(7, ref="other")]) is True
        assert scan.seen_ids == {7} and scan.previous_id == 7
        assert scan._consume([_job(invalid)]) is False
        assert scan.errors == [{"source": "jobs", "reason": "pagination_order_invalid"}]
    for explicit in (True, False):
        query = _query("--limit", "50") if explicit else _query()
        scan = JOBS.JobScan(session, query, Mock())
        assert scan._consume([_job(i) for i in range(51, 1, -1)]) is True
        assert scan._consume([_job(1)]) is False
        assert scan.errors == (
            [
                {
                    "source": "jobs",
                    "reason": "job_limit_exceeded_use_a_range_without_limit",
                }
            ]
            if explicit
            else []
        )
    scan = JOBS.JobScan(session, _query("--pipeline-id", "77"), Mock())
    error = API.GitLabAPIError("transport")
    error.args = ("provider detail",)
    scan.client.get_json.side_effect = error
    result = scan.paged(42, None)
    assert result.errors == [{"source": "jobs", "reason": "transport"}]
    assert result.first_page_failed and result.truncated


def test_manifest_reserves_in_flight_rows_and_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require full row padding, bounded file work and space for pending attempts.

    :param tmp_path: Private parent created on demand.
    :param monkeypatch: Select exact small row and byte boundaries.
    """
    from unittest.mock import Mock, call, patch

    module = import_script_module("lib.python.core.gitlab.job_manifest")
    session = SimpleNamespace(host="gitlab.example.test")
    raw = _job(
        7,
        runner=None,
        artifacts=[
            {"file_type": "archive", "size": 5},
            {"file_type": "junit", "size": 9},
        ],
    )
    record = JOBS.JobRecord.from_api(raw, session.host).public(False)
    parent = tmp_path / "one" / "two"
    client = Mock()
    client.download.side_effect = [(5, "a" * 64), (9, "b" * 64)]
    pool = Mock(wraps=module.ThreadPoolExecutor)
    monkeypatch.setattr(module, "ThreadPoolExecutor", pool)
    monkeypatch.setattr(module, "MAX_QUEUE", 1)
    with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
        manifest = module.JobManifest(session, 42, client, str(parent), ("artifacts",))
    with manifest as writer:
        opened.assert_any_call(writer.staging, "x", encoding="utf-8", newline="")
        shutdown = Mock(wraps=writer.pool.shutdown)
        monkeypatch.setattr(writer.pool, "shutdown", shutdown)
        pool.assert_called_once_with(max_workers=module.WORKERS)
        assert (
            writer.root.name.startswith("gitlab-jobs-")
            and writer.root.parent == parent.resolve()
        )
        assert parent.stat().st_mode & 0o777 == 0o700
        assert writer.staging == writer.root / ".manifest"
        assert writer.stream.encoding.lower() == "utf-8"
        assert writer.stream.mode == "x"
        assert writer.staging.exists() and not writer.path.exists()
        reserve = module.MAX_ARTIFACTS + 4
        monkeypatch.setattr(module, "MAX_ROWS", reserve)
        bound = (
            writer.stream.tell() + 1024 * (1 + reserve) + 2 * len(str(record).encode())
        )
        monkeypatch.setattr(module, "MAX_MANIFEST", bound)
        with pytest.raises(API.GitLabAPIError, match="^manifest_budget_exhausted$"):
            writer.add(raw, record)
        monkeypatch.setattr(module, "MAX_MANIFEST", bound + 1)
        writer.add(raw, record)
        assert writer.rows == 2 and len(writer.pending) == 1 and writer.files == 1
        monkeypatch.setattr(module, "MAX_MANIFEST", 10**6)
        monkeypatch.setattr(module, "MAX_ROWS", reserve + 2)
        with pytest.raises(API.GitLabAPIError, match="^manifest_budget_exhausted$"):
            writer.add(raw, record)
        monkeypatch.setattr(module, "MAX_ROWS", 3)
    shutdown.assert_called_once_with(wait=True, cancel_futures=True)
    assert (
        writer.rows == 3
        and writer.files == 2
        and writer.size == 14
        and writer.missing == 0
    )
    directory = writer.root / "42" / "77" / "7"
    assert directory.stat().st_mode & 0o777 == 0o700
    assert client.download.call_args_list == [
        call(session, "projects/42/jobs/7/artifacts", directory / "archive", 5),
        call(
            session,
            "projects/42/jobs/7/artifacts?file_type=junit",
            directory / "junit",
            9,
        ),
    ]
    with writer.path.open(encoding="utf-8", newline="") as stream:
        header, job, archive, report = csv.reader(stream)
    assert all(len(row) == len(header) for row in (job, archive, report))
    assert job[:10] == [
        "42",
        "77",
        "7",
        "job",
        "job",
        "matched",
        "0",
        "",
        "",
        "",
    ] and job[-2:] == ["", ""]
    assert archive[3:10] == [
        "archive",
        "archive",
        "downloaded",
        "5",
        "a" * 64,
        "42/77/7/archive",
        "",
    ]
    assert report[3:10] == [
        "report",
        "junit",
        "downloaded",
        "9",
        "b" * 64,
        "42/77/7/junit",
        "",
    ]
    assert not any(report[10:])


def test_manifest_row_and_metadata_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail on the first excess artifact, row or byte without publishing partial output.

    :param tmp_path: Approved test output directory.
    :param monkeypatch: Narrow the file budgets around one real CSV write.
    """
    from unittest.mock import Mock

    module = import_script_module("lib.python.core.gitlab.job_manifest")
    files = [{"file_type": f"report_{i}"} for i in range(128)]
    assert len(list(module.payloads({"artifacts": files}, ("artifacts",)))) == 128
    with pytest.raises(ValueError, match="^job_artifacts_limit$"):
        list(
            module.payloads(
                {"artifacts": [*files, {"file_type": "archive"}]}, ("artifacts",)
            )
        )
    assert list(module.payloads({}, ("artifacts",))) == []
    for limit in ("MAX_ROWS", "MAX_MANIFEST"):
        with monkeypatch.context() as patch:
            with (
                pytest.raises(API.GitLabAPIError, match="^manifest_budget_exhausted$"),
                module.JobManifest(Mock(), 42, Mock(), str(tmp_path), ()) as manifest,
            ):
                manifest._row(("one",))
                patch.setattr(
                    module, limit, 1 if limit == "MAX_ROWS" else manifest.stream.tell()
                )
                manifest._row(("two",))
            assert manifest.rows == 1 and not manifest.path.exists()


def test_collection_default_client_closes_after_missing_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind the default transport to the verified project for pages and evidence.

    :param tmp_path: Requested output location.
    :param monkeypatch: Substitute reads at the network boundary.
    """
    from unittest.mock import Mock

    session = SimpleNamespace(host="gitlab.example.test")
    page = Mock(return_value=[_job(8)])
    download = Mock(side_effect=API.GitLabAPIError("authorization"))
    close = Mock()
    monkeypatch.setattr(JOBS.JobTransport, "get_json", page)
    monkeypatch.setattr(JOBS.JobTransport, "download", download)
    monkeypatch.setattr(JOBS.JobTransport, "close", close)
    result = JOBS.list_jobs(
        session, 42, _query("--download", "traces", "--output-dir", str(tmp_path))
    )
    close.assert_called_once_with()
    page.assert_called_once_with(session, "projects/42/jobs?per_page=100&page=1")
    manifest = Path(result.collection["manifest"])
    assert manifest.parent.parent == tmp_path.resolve()
    download.assert_called_once_with(
        session, "projects/42/jobs/8/trace", manifest.parent / "42/77/8/trace", None
    )
    assert result.errors == [{"source": "jobs", "reason": "job_evidence_unavailable"}]
    assert (
        result.collection["unavailable"] == 1
        and result.collection["enumerated"] is True
    )
    with manifest.open(encoding="utf-8", newline="") as stream:
        job, trace = csv.DictReader(stream)
    assert job["job_id"] == trace["job_id"] == "8"
    assert trace["reason"] == "authorization" and trace["bytes"] == "0"
    assert trace["path"] == trace["sha256"] == ""


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_binary_redirect_chain_never_recovers_authorization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Follow signed URLs without reattaching private headers on a return redirect.

    :param tmp_path: Requested private file destination.
    :param monkeypatch: Supply TLS responses for the two hosts.
    :param status: Supported storage redirect.
    """
    from unittest.mock import MagicMock, Mock, call

    module = import_script_module("lib.python.core.gitlab.job_transport")
    session = SimpleNamespace(
        host="gitlab.example.test", environment={"GITLAB_TOKEN": "unit"}
    )
    client = module.JobTransport()
    assert client.stopped is False
    connection = MagicMock()
    first, second, third = (
        MagicMock(status=status),
        MagicMock(status=status),
        MagicMock(status=200, length=5),
    )
    for response in (first, second, third):
        response.__enter__.return_value = response
    first.getheader.side_effect = {"Location": "https://store.example.test/tmp?a=1"}.get
    second.getheader.side_effect = {"Location": "https://gitlab.example.test/tmp/b"}.get
    third.getheader.side_effect = {}.get
    third.read.side_effect = [b"he", b"llo", b""]
    connection.getresponse.side_effect = [first, second, third]
    acquire = Mock(return_value=connection)
    monkeypatch.setattr(client, "_connection", acquire)
    monkeypatch.setattr(module, "MAX_REDIRECTS", 2)
    temp = Mock(wraps=module.NamedTemporaryFile)
    monkeypatch.setattr(module, "NamedTemporaryFile", temp)
    digest = Mock(wraps=module.hashlib.file_digest)
    monkeypatch.setattr(module.hashlib, "file_digest", digest)
    dest = tmp_path / "trace"
    assert client.download(session, "projects/42/jobs/7/trace", dest, 5) == (
        5,
        hashlib.sha256(b"hello").hexdigest(),
    )
    assert dest.read_bytes() == b"hello"
    assert digest.call_count == 1 and digest.call_args.args[1] == "sha256"
    assert digest.call_args.args[0].closed
    temp.assert_called_once_with(dir=tmp_path, delete=False)
    assert acquire.call_args_list == [
        call(session.host),
        call("store.example.test"),
        call(session.host),
    ]
    assert connection.request.call_args_list == [
        call(
            "GET",
            "/api/v4/projects/42/jobs/7/trace",
            headers={"Accept-Encoding": "identity", "Authorization": "Bearer unit"},
        ),
        call("GET", "/tmp?a=1", headers={"Accept-Encoding": "identity"}),
        call("GET", "/tmp/b", headers={"Accept-Encoding": "identity"}),
    ]
    assert connection.close.call_count == 2
    third.getheader.assert_called_once_with("Content-Encoding", "identity")


def test_redirect_rejection_and_retry_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enforce redirect validation, global stop conditions and transient sleep bounds.

    :param monkeypatch: Replace the TLS boundary and record retry policy arguments.
    """
    from unittest.mock import MagicMock, Mock, call

    module = import_script_module("lib.python.core.gitlab.job_transport")
    session = SimpleNamespace(
        host="gitlab.example.test", environment={"GITLAB_TOKEN": "unit"}
    )
    client = module.JobTransport()
    endpoint = "projects/42/jobs/7/trace"
    connection = MagicMock()
    acquire = Mock(return_value=connection)
    monkeypatch.setattr(client, "_connection", acquire)
    monkeypatch.setattr(module, "MAX_REDIRECTS", 1)
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 302
    for location in (
        None,
        "https://user@host/path",
        "https://host:bad/path",
        "https://[broken",
        "https://host/path#fragment",
        "http://host/path",
        "/again",
    ):
        response.getheader.side_effect = {"Location": location}.get
        acquire.reset_mock()
        acquire.side_effect = [connection, connection]
        with pytest.raises(API.GitLabAPIError, match="^job_redirect_invalid$"):
            client._get(session, endpoint, pytest.fail, binary=True)
        assert acquire.call_count == (2 if location == "/again" else 1)
    acquire.reset_mock()
    acquire.side_effect = None
    with pytest.raises(API.GitLabAPIError, match="^job_redirect_invalid$"):
        client.get_json(session, endpoint)
    acquire.assert_called_once_with(session.host)
    monkeypatch.setattr(module, "MAX_REDIRECTS", 2)
    acquire.side_effect = [connection] * 3
    with pytest.raises(API.GitLabAPIError, match="^job_redirect_invalid$"):
        client._get(session, endpoint, pytest.fail, binary=True)
    acquire.side_effect = None
    connection.request.side_effect = ValueError("bad request path")
    with pytest.raises(API.GitLabAPIError, match="^job_redirect_invalid$"):
        client.get_json(session, endpoint)
    connection.request.side_effect = None
    pause = Mock()
    monkeypatch.setattr(client, "_sleep", pause)
    monkeypatch.setattr(client, "bound", SimpleNamespace(remaining=lambda: 0.1))
    policy = Mock(wraps=module.read_retry_delay)
    monkeypatch.setattr(module, "read_retry_delay", policy)
    response.status = 503
    response.getheader.side_effect = {}.get
    with pytest.raises(API.GitLabAPIError, match="^provider_5xx$"):
        client.get_json(session, endpoint)
    assert policy.call_args_list == [
        call("GET", "provider_5xx", "Retry-After: ", endpoint, i) for i in range(3)
    ]
    assert pause.call_args_list == [call(0.1), call(0.1)] and not client.stopped
    assert client.resume == 0.0
    response.getheader.side_effect = {"Retry-After": " "}.get
    pause.reset_mock()
    with pytest.raises(API.GitLabAPIError, match="^provider_5xx$"):
        client.get_json(session, endpoint)
    assert pause.call_args_list == [call(0.1), call(0.1)] and client.resume == 0.0
    response.status = 429
    response.getheader.side_effect = {}.get
    pause.reset_mock()
    with pytest.raises(API.GitLabAPIError, match="^rate_limited$"):
        client.get_json(session, endpoint)
    assert client.stopped is True and client.resume > 0.0
    pause.assert_not_called()
    for status, reason, stopped in (
        (401, "authentication", True),
        (403, "authorization", True),
        (404, "provider_404", False),
        (429, "retry_after_exceeds_budget", True),
        (503, "retry_after_exceeds_budget", True),
    ):
        client.stopped = False
        response.status = status
        response.getheader.side_effect = {"Retry-After": "999999"}.get
        with pytest.raises(API.GitLabAPIError, match=f"^{reason}$"):
            client.get_json(session, endpoint)
        assert client.stopped is stopped


def test_decoded_byte_ceiling_and_invalid_downloads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Charge compressed data and reject invalid, short or unexpectedly encoded responses.

    :param monkeypatch: Isolate network, decoder and byte limits.
    :param tmp_path: Download publication directory.
    """
    import gzip
    from unittest.mock import MagicMock, Mock

    module = import_script_module("lib.python.core.gitlab.job_transport")
    session = SimpleNamespace(
        host="gitlab.example.test", environment={"GITLAB_TOKEN": "unit"}
    )
    client = module.JobTransport()
    endpoint = "projects/42/jobs?per_page=100&page=2"
    connection = MagicMock()
    monkeypatch.setattr(client, "_connection", Mock(return_value=connection))
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 200
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", 128)
    decode = Mock(wraps=client._decode_response)
    page = Mock(wraps=client._page)
    monkeypatch.setattr(client, "_decode_response", decode)
    monkeypatch.setattr(client, "_page", page)
    text = '["' + "é" * 62 + '"]'
    compressed = gzip.compress(text.encode())
    response.length = len(compressed)
    response.getheader.side_effect = {
        "Content-Encoding": "gzip",
        "X-Page": "2",
        "X-Per-Page": "100",
        "X-Next-Page": "",
    }.get
    response.read.side_effect = [compressed, b""]
    original_read = gzip.GzipFile.read
    with monkeypatch.context() as patch:
        get = Mock(wraps=client._get)
        patch.setattr(client, "_get", get)

        decode_bytes = Mock()

        class Page(bytes):
            """Retain normal byte length and record which codec the client requests."""

            decode = decode_bytes

        def read_page(stream: gzip.GzipFile, size: int) -> bytes:
            """Observe the requested decompression limit and subsequent text decoding.

            :param stream: The actual compressed response stream.
            :param size: Requested decompressed bytes including the overflow probe.
            :returns: The decoded response bytes with the codec call recorded.
            """
            assert size == 129
            payload = original_read(stream, size)
            decode_bytes.side_effect = payload.decode
            return Page(payload)

        patch.setattr(module.gzip.GzipFile, "read", read_page)
        assert client.get_json(session, endpoint) == ["é" * 62]
        decode_bytes.assert_called_once_with("utf-8")
        assert get.call_args.kwargs["binary"] is False
    decode.assert_called_once_with(text, "GET")
    page.assert_called_once_with(response, endpoint, 1)
    for encoding, body, reason in (
        ("gzip", gzip.compress(text.encode() + b" "), "job_response_size"),
        ("gzip", b"invalid", "invalid_json"),
        ("identity", b"\xff", "invalid_json"),
    ):
        response.getheader.side_effect = {"Content-Encoding": encoding}.get
        response.length = len(body)
        response.read.side_effect = [body, b""]
        with pytest.raises(API.GitLabAPIError, match=f"^{reason}$"):
            client.get_json(session, endpoint)
    for encoding, length, expected, reason in (
        ("gzip", 3, 3, "job_content_encoding"),
        ("identity", 4, 3, "job_short_response"),
        ("identity", 3, 4, "job_metadata_length_mismatch"),
    ):
        response.getheader.side_effect = {"Content-Encoding": encoding}.get
        response.length = length
        response.read.side_effect = [b"ab", b"c", b""]
        with pytest.raises(API.GitLabAPIError, match=f"^{reason}$"):
            client.download(
                session, "projects/42/jobs/7/trace", tmp_path / "trace", expected
            )
        assert not list(tmp_path.iterdir())


def test_exact_pipeline_without_download_uses_paged_attempts() -> None:
    """Read all pipeline attempts without a manifest, using one caller-bound session."""
    from unittest.mock import Mock

    client = Mock()
    session = SimpleNamespace(host="gitlab.example.test")
    client.get_json.return_value = [_job(4), _job(3)]
    result = JOBS.list_jobs(session, 42, _query("--pipeline-id", "77"), client)
    client.get_json.assert_called_once_with(
        session,
        "projects/42/pipelines/77/jobs?per_page=100&page=1&include_retried=true",
    )
    client.get_json_with_headers.assert_not_called()
    assert not result.truncated and not result.errors and result.collection is None
    assert [row["id"] for row in result.records] == [4, 3]


def test_stuck_attempts_share_scan_time_and_stop_at_limit() -> None:
    """Evaluate pending age against a fixed clock before committing each manifest row."""
    from unittest.mock import Mock

    session = SimpleNamespace(host="gitlab.example.test")
    query = _query(
        "--job-range", "1:9", "--status", "stuck", "--stuck-after", "60", "--limit", "1"
    )
    scan = JOBS.JobScan(session, query, Mock())
    scan.now = datetime(2026, 10, 7, 18, 1, tzinfo=UTC)
    writer = Mock(jobs=0)
    first = _job(8, status="pending", started_at=None, finished_at=None)
    young = _job(
        9,
        status="pending",
        created_at="2026-10-07T18:00:01Z",
        started_at=None,
        finished_at=None,
    )
    assert scan._consume([young, first], writer, 42) is True
    assert len(scan.records) == 1 and scan.records[0]["stuck"] is True
    writer.add.assert_called_once_with(first, scan.records[0])
    writer.jobs = 1
    assert scan._consume([_job(7, status="created"), _job(6)], writer, 42) is False
    assert scan.errors == [{"source": "jobs", "reason": "job_limit_exceeded"}]
    assert scan.previous_id == 7 and writer.add.call_count == 1


def test_manifest_distinguishes_never_started_traces_from_bad_artifacts(
    tmp_path: Path,
) -> None:
    """Count each bad artifact separately and classify trace absence using job state.

    :param tmp_path: Root for the completed private manifest.
    """
    from unittest.mock import Mock

    session = SimpleNamespace(host="gitlab.example.test")
    client = Mock()
    client.download.side_effect = API.GitLabAPIError("provider_404")
    with JOBS.JobManifest(
        session, 42, client, str(tmp_path), ("traces", "artifacts")
    ) as manifest:
        for identifier in (9, 8):
            raw = _job(
                identifier,
                status="skipped",
                started_at=None,
                finished_at=None,
                artifacts=[{"file_type": "junit", "size": -1}],
            )
            manifest.add(raw, JOBS.JobRecord.from_api(raw, session.host).public(False))
    assert manifest.public(True)["unavailable"] == 4
    with manifest.path.open(encoding="utf-8", newline="") as stream:
        missing = [row for row in csv.DictReader(stream) if row["kind"] != "job"]
    assert [(row["job_id"], row["state"], row["reason"]) for row in missing] == [
        ("9", "failed", "invalid_artifact_metadata"),
        ("8", "failed", "invalid_artifact_metadata"),
        ("9", "never_produced", "provider_404"),
        ("8", "never_produced", "provider_404"),
    ]


def test_subsecond_retry_wait_precedes_origin_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not round away a shared rate-limit pause for a different worker.

    :param monkeypatch: Control monotonic time and observe the TLS origin.
    """
    from unittest.mock import Mock

    transport = import_script_module("lib.python.core.gitlab.job_transport")
    client = transport.JobTransport()
    now = Mock(side_effect=[10.75, 11.0])
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=now))
    monkeypatch.setattr(client, "bound", SimpleNamespace(remaining=lambda: 8))
    pause = Mock()
    parse = Mock(wraps=transport.urlsplit)
    connect = Mock()
    monkeypatch.setattr(client, "_sleep", pause)
    monkeypatch.setattr(transport, "urlsplit", parse)
    monkeypatch.setattr(transport, "HTTPSConnection", connect)
    client.resume = 11.0
    try:
        assert client._connection("store.example.test:443") is connect.return_value
        pause.assert_called_once_with(0.25)
        parse.assert_called_once_with("https://store.example.test:443")
        assert client.attempts == 1
    finally:
        client.close()
