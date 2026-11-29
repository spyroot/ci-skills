"""Regression coverage for the deterministic live smoke fixture lifecycle.

The module under test is stdlib-only and is loaded by path; transports are
faked by replacing the module's ``_urlopen`` seam, so no test reaches a
provider. The five operator-specified lifecycle verbs, the ledger round-trip,
the stop-if-present apply guard and the identity-guarded cleanup are the
behaviors pinned here.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import io
import json
import signal
import sys
import threading
import urllib.error
import urllib.parse
from http import HTTPStatus
from importlib import import_module
from pathlib import Path
from typing import Self

import pytest
from conftest import REPO_ROOT, load_module

sys.path.insert(0, str(REPO_ROOT / "tools"))
sys.path.insert(0, str(REPO_ROOT / "ci-skills"))
live_smoke = import_module("skillkit.live_smoke")

GITHUB_HOST = "api.github.test"
GITLAB_HOST = "gitlab.dcloud.test"


class FakeHTTPError(urllib.error.HTTPError):
    """HTTPError stand-in carrying code, body and headers."""

    def __init__(self, code: int, body: bytes, headers: dict[str, str]) -> None:
        """Pin the response facts urlopen would expose."""
        super().__init__(
            url="",
            code=code,
            msg=str(code),
            hdrs=headers,
            fp=io.BytesIO(body),
        )


class FakeResponse:
    """urlopen response stand-in for the success path."""

    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        """Pin status, body and headers."""
        self.status = status
        self._body = body
        self.headers = headers

    def read(self) -> bytes:
        """Return the recorded response body."""
        return self._body

    def __enter__(self) -> Self:
        """Enter the response context."""
        return self

    def __exit__(self, *args: object) -> None:
        """Leave the response context."""


class FakeGitHub:
    """In-memory GitHub API answering the routes the smoke lifecycle uses."""

    def __init__(
        self, login: str = "spyroot", scopes: str = "repo, delete_repo"
    ) -> None:
        """Start with one authenticated user and no repositories."""
        self.login = login
        self.scopes = scopes
        self.user: dict[str, object] = {"login": login, "id": 11797329}
        self.repositories: dict[str, dict[str, object]] = {}
        self.by_id: dict[int, str] = {}
        self.next_id = 90000001

    def __call__(self, request: object, timeout_seconds: float = 0) -> FakeResponse:
        """Route one urllib request by method and path."""
        url = request.full_url
        method = request.get_method()
        path = urllib.parse.urlsplit(url).path
        body = (
            json.loads(request.data.decode("utf-8"))
            if getattr(request, "data", None)
            else None
        )
        if path == "/user" and method == "GET":
            return self._json(HTTPStatus.OK, self.user, {"X-OAuth-Scopes": self.scopes})
        if path == "/user/repos" and method == "POST":
            name = str(body["name"])
            full = f"{self.login}/{name}"
            if full in self.repositories:
                return self._error(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    "name already exists on this account",
                )
            record = {
                "id": self.next_id,
                "name": name,
                "full_name": full,
                "private": bool(body.get("private", True)),
            }
            self.next_id += 1
            self.repositories[full] = record
            self.by_id[int(record["id"])] = full
            return self._json(HTTPStatus.CREATED, record)
        if path.startswith("/repos/") and method == "GET":
            full = path[len("/repos/") :]
            record = self.repositories.get(full)
            if record is None:
                return self._error(HTTPStatus.NOT_FOUND, "Not Found")
            return self._json(HTTPStatus.OK, record)
        if path.startswith("/repos/") and method == "PATCH":
            full = path[len("/repos/") :]
            record = self.repositories.get(full)
            if record is None:
                return self._error(HTTPStatus.NOT_FOUND, "Not Found")
            new_name = str(body["name"])
            new_full = f"{self.login}/{new_name}"
            del self.repositories[full]
            record["name"] = new_name
            record["full_name"] = new_full
            self.repositories[new_full] = record
            self.by_id[int(record["id"])] = new_full
            return self._json(HTTPStatus.OK, record)
        if path.startswith("/repos/") and method == "DELETE":
            full = path[len("/repos/") :]
            record = self.repositories.get(full)
            if record is None:
                return self._error(HTTPStatus.NOT_FOUND, "Not Found")
            del self.repositories[full]
            self.by_id.pop(int(record["id"]), None)
            return self._json(HTTPStatus.NO_CONTENT, None)
        if path.startswith("/repositories/") and method == "GET":
            repo_id = int(path[len("/repositories/") :])
            full = self.by_id.get(repo_id)
            if full is None or full not in self.repositories:
                return self._error(HTTPStatus.NOT_FOUND, "Not Found")
            return self._json(HTTPStatus.OK, self.repositories[full])
        return self._error(HTTPStatus.NOT_FOUND, f"unrouted {method} {path}")

    def _json(
        self, status: int, payload: object, headers: dict[str, str] | None = None
    ) -> FakeResponse:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        return FakeResponse(status, body, headers or {})

    def _error(self, status: int, message: str) -> FakeHTTPError:
        return FakeHTTPError(
            int(status), json.dumps({"message": message}).encode("utf-8"), {}
        )


class FakeGitLab:
    """In-memory GitLab API answering the routes the smoke lifecycle uses."""

    def __init__(self, login: str = "spyroot") -> None:
        """Start with one authenticated user and no groups or projects."""
        self.user: dict[str, object] = {"username": login, "id": 7}
        self.groups: dict[str, dict[str, object]] = {}
        self.projects: dict[str, dict[str, object]] = {}
        self.next_group_id = 5001
        self.next_project_id = 6001
        self.delayed = False
        self.permanent_removals: list[tuple[int, str]] = []

    def __call__(self, request: object, timeout_seconds: float = 0) -> FakeResponse:
        """Route one urllib request by method and path."""
        url = request.full_url
        method = request.get_method()
        path = urllib.parse.urlsplit(url).path
        body = (
            json.loads(request.data.decode("utf-8"))
            if getattr(request, "data", None)
            else None
        )
        if path == "/api/v4/user" and method == "GET":
            return self._json(HTTPStatus.OK, self.user)
        if path == "/api/v4/groups" and method == "POST":
            name = str(body["path"])
            if name in self.groups:
                return self._error(HTTPStatus.BAD_REQUEST, "has already been taken")
            record = {"id": self.next_group_id, "full_path": name}
            self.next_group_id += 1
            self.groups[name] = record
            return self._json(HTTPStatus.CREATED, record)
        if path.startswith("/api/v4/groups/") and method == "GET":
            identifier = path[len("/api/v4/groups/") :]
            if "/" in identifier:
                return self._error(HTTPStatus.NOT_FOUND, "404 Group Not Found")
            name = urllib.parse.unquote(identifier)
            record = self.groups.get(name)
            if record is None:
                return self._error(HTTPStatus.NOT_FOUND, "404 Group Not Found")
            return self._json(HTTPStatus.OK, record)
        if path == "/api/v4/projects" and method == "POST":
            group = self._find_group(int(body["namespace_id"]))
            if group is None:
                return self._error(HTTPStatus.NOT_FOUND, "404 Group Not Found")
            full = f"{group['full_path']}/{body['name']}"
            if full in self.projects:
                return self._error(HTTPStatus.BAD_REQUEST, "has already been taken")
            record = {
                "id": self.next_project_id,
                "name": body["name"],
                "path_with_namespace": full,
            }
            self.next_project_id += 1
            self.projects[full] = record
            return self._json(HTTPStatus.CREATED, record)
        if path.startswith("/api/v4/projects/") and method == "GET":
            identifier = path[len("/api/v4/projects/") :]
            if "/" in identifier:
                return self._error(HTTPStatus.NOT_FOUND, "404 Project Not Found")
            key = urllib.parse.unquote(identifier)
            record = (
                self._find_project(int(key))
                if key.isdigit()
                else self.projects.get(key)
            )
            if record is None:
                return self._error(HTTPStatus.NOT_FOUND, "404 Project Not Found")
            return self._json(HTTPStatus.OK, record)
        if path.startswith("/api/v4/projects/") and method == "PUT":
            project_id = int(path[len("/api/v4/projects/") :])
            record = self._find_project(project_id)
            if record is None:
                return self._error(HTTPStatus.NOT_FOUND, "404 Project Not Found")
            record["name"] = body["name"]
            return self._json(HTTPStatus.OK, record)
        if path.startswith("/api/v4/projects/") and method == "DELETE":
            project_id = int(path[len("/api/v4/projects/") :])
            record = self._find_project(project_id)
            if record is None:
                return self._error(HTTPStatus.NOT_FOUND, "404 Project Not Found")
            full_path = str(record["path_with_namespace"])
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            if self.delayed and not query:
                marked_path = f"{full_path}-deletion_scheduled-{project_id}"
                record["marked_for_deletion_on"] = "2027-01-01"
                record["path_with_namespace"] = marked_path
                del self.projects[full_path]
                self.projects[marked_path] = record
                return self._json(HTTPStatus.ACCEPTED, None)
            if query:
                assert record["marked_for_deletion_on"]
                assert query == {
                    "permanently_remove": ["true"],
                    "full_path": [full_path],
                }
                self.permanent_removals.append((project_id, full_path))
            del self.projects[full_path]
            return self._json(HTTPStatus.ACCEPTED, None)
        return self._error(HTTPStatus.NOT_FOUND, f"unrouted {method} {path}")

    def _find_group(self, group_id: int) -> dict[str, object] | None:
        for record in self.groups.values():
            if record["id"] == group_id:
                return record
        return None

    def _find_project(self, project_id: int) -> dict[str, object] | None:
        for record in self.projects.values():
            if record["id"] == project_id:
                return record
        return None

    def _json(self, status: int, payload: object) -> FakeResponse:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        return FakeResponse(int(status), body, {})

    def _error(self, status: int, message: str) -> FakeHTTPError:
        return FakeHTTPError(
            int(status), json.dumps({"message": message}).encode("utf-8"), {}
        )


@pytest.fixture
def smoke(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab]:
    """Bind one smoke session over both fakes through the module seam."""
    github_fake = FakeGitHub()
    gitlab_fake = FakeGitLab()

    def router(request: object, timeout_seconds: float) -> object:
        host = urllib.parse.urlsplit(request.full_url).netloc
        if host == GITHUB_HOST:
            return github_fake(request, timeout_seconds)
        if host == GITLAB_HOST:
            return gitlab_fake(request, timeout_seconds)
        raise AssertionError(f"unexpected host {host}")

    monkeypatch.setattr(live_smoke, "_urlopen", router)
    session = live_smoke.LiveSmoke(
        live_smoke.GitHubSmoke(
            live_smoke.RestClient(f"https://{GITHUB_HOST}", {}),
            "spyroot",
            credential_source="file:/token",
            token_kind=live_smoke.TOKEN_KIND_FINE_GRAINED,
        ),
        live_smoke.GitLabSmoke(live_smoke.RestClient(f"https://{GITLAB_HOST}", {})),
        "spyroot",
        "ci-skills-smoke",
    )
    return session, github_fake, gitlab_fake


def _apply(
    session: live_smoke.LiveSmoke,
    phase: str,
    case: str,
    run_id: str,
    state_dir: Path,
) -> live_smoke.SmokeLedger:
    """Plan and confirm apply for lifecycle tests."""
    digest = str(session.plan(phase, case, run_id)["plan_digest"])
    return session.apply(phase, case, run_id, state_dir, confirm_plan=digest)


def _cleanup(
    session: live_smoke.LiveSmoke,
    state_dir: Path,
    run_id: str,
    *,
    reconcile: bool = False,
    repeat_noop: bool = False,
) -> live_smoke.SmokeLedger:
    """Plan and confirm cleanup for lifecycle tests."""
    digest = str(
        session.cleanup_plan(
            state_dir,
            run_id,
            reconcile=reconcile,
            repeat_noop=repeat_noop,
            observe=False,
        )["plan_digest"]
    )
    return session.cleanup(
        state_dir,
        run_id,
        reconcile=reconcile,
        confirm_plan=digest,
        repeat_noop=repeat_noop,
    )


def test_fixture_name_is_deterministic() -> None:
    """Same inputs give the same shared name; bad segments raise."""
    assert live_smoke.fixture_name("ci14", "mirror", "r1") == "smoke-ci14-mirror-r1"
    assert live_smoke.fixture_name("CI14", "mirror", "r1") == "smoke-ci14-mirror-r1"
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        live_smoke.fixture_name("bad_phase!", "mirror", "r1")
    assert excinfo.value.reason == "name_segment_invalid"


def test_plan_mutates_nothing(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
) -> None:
    """Plan output names both fixtures and never touches providers."""
    session, github_fake, gitlab_fake = smoke
    plan = session.plan("ci14", "mirror", "run1")
    assert plan["mutated"] is False
    assert plan["name"] == "smoke-ci14-mirror-run1"
    paths = [obj["path"] for obj in plan["objects"]]
    assert paths == [
        "spyroot/smoke-ci14-mirror-run1",
        "ci-skills-smoke/smoke-ci14-mirror-run1",
    ]
    assert github_fake.repositories == {}
    assert gitlab_fake.projects == {}


def test_apply_creates_ledger_and_fixtures(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """Apply creates both fixtures, records IDs, and writes the ledger."""
    session, github_fake, gitlab_fake = smoke
    ledger = _apply(session, "ci14", "mirror", "run1", tmp_path)
    assert ledger.status == live_smoke.LEDGER_STATUS_OPEN
    github_record = ledger.objects["github"]
    gitlab_record = ledger.objects["gitlab"]
    assert github_record["path"] == "spyroot/smoke-ci14-mirror-run1"
    assert gitlab_record["path"] == "ci-skills-smoke/smoke-ci14-mirror-run1"
    assert github_fake.repositories[github_record["path"]]["id"] == github_record["id"]
    assert gitlab_fake.projects[gitlab_record["path"]]["id"] == gitlab_record["id"]
    assert (tmp_path / "run1.json").is_file()
    parsed = json.loads((tmp_path / "run1.json").read_text(encoding="utf-8"))
    assert parsed["kind"] == live_smoke.LEDGER_KIND
    assert parsed["status"] == live_smoke.LEDGER_STATUS_OPEN
    assert parsed["github_owner"] == "spyroot"


def test_apply_stops_when_fixture_already_present(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """The inventory stop rule aborts apply before creating anything."""
    session, github_fake, _ = smoke
    github_fake.repositories["spyroot/smoke-ci14-mirror-run1"] = {
        "id": 1,
        "name": "smoke-ci14-mirror-run1",
        "full_name": "spyroot/smoke-ci14-mirror-run1",
    }
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        _apply(session, "ci14", "mirror", "run1", tmp_path)
    assert excinfo.value.reason == "fixture_already_present"
    assert not (tmp_path / "run1.json").exists()


def test_apply_refuses_second_open_run(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """A ledger for the run ID blocks a second apply."""
    session, _, _ = smoke
    _apply(session, "ci14", "mirror", "run1", tmp_path)
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        _apply(session, "ci14", "mirror", "run1", tmp_path)
    assert excinfo.value.reason == "run_already_open"


def test_cleanup_deletes_and_verifies_absence(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """Cleanup removes both fixtures, proves absence, and closes the ledger."""
    session, github_fake, gitlab_fake = smoke
    _apply(session, "ci14", "mirror", "run1", tmp_path)
    closed = _cleanup(session, tmp_path, "run1")
    assert closed.status == live_smoke.LEDGER_STATUS_CLOSED
    assert closed.closed_at is not None
    github_evidence = closed.cleanup["github"]
    assert github_evidence["http_status"] == int(HTTPStatus.NO_CONTENT)
    assert github_evidence["absent_by_path"] is True
    assert github_evidence["absent_by_id"] is True
    assert github_evidence["repeat_delete"]["action"] == "NO_OP"
    assert github_evidence["repeat_delete"]["mutated"] is False
    gitlab_evidence = closed.cleanup["gitlab"]
    assert gitlab_evidence["http_status"] == int(HTTPStatus.ACCEPTED)
    assert gitlab_evidence["absent_by_path"] is True
    assert gitlab_evidence["repeat_delete"]["action"] == "NO_OP"
    assert github_fake.repositories == {}
    assert gitlab_fake.projects == {}
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        session.cleanup(tmp_path, "run1", confirm_plan="ignored")
    assert excinfo.value.reason == "run_already_closed"


def test_cleanup_refuses_changed_identity(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """A squatting replacement at the same path is never deleted."""
    session, github_fake, _ = smoke
    _apply(session, "ci14", "mirror", "run1", tmp_path)
    squatter = 42424242
    github_fake.repositories["spyroot/smoke-ci14-mirror-run1"] = {
        "id": squatter,
        "name": "smoke-ci14-mirror-run1",
        "full_name": "spyroot/smoke-ci14-mirror-run1",
    }
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        _cleanup(session, tmp_path, "run1")
    assert excinfo.value.reason == "identity_changed"
    assert github_fake.repositories["spyroot/smoke-ci14-mirror-run1"]["id"] == squatter


def test_cleanup_reconcile_finishes_partial(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """Reconcile records an already-absent fixture instead of aborting."""
    session, github_fake, _ = smoke
    _apply(session, "ci14", "mirror", "run1", tmp_path)
    del github_fake.repositories["spyroot/smoke-ci14-mirror-run1"]
    closed = _cleanup(session, tmp_path, "run1", reconcile=True)
    assert closed.cleanup["github"]["already_absent"] is True
    assert closed.cleanup["github"]["mutated"] is False
    assert closed.cleanup["github"]["action"] == "NO_OP"
    assert closed.cleanup["gitlab"]["mutated"] is True
    assert closed.cleanup["gitlab"]["action"] == "APPLIED"
    assert closed.status == live_smoke.LEDGER_STATUS_CLOSED


@pytest.mark.parametrize("wrong_server", [None, "https://different.example"])
def test_cleanup_checks_recorded_gitlab_server_before_provider_calls(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrong_server: str | None,
) -> None:
    """Block legacy unbound or mismatched ledgers before making any requests."""
    session, _, _ = smoke
    _apply(session, "ci14", "mirror", "run1", tmp_path)
    path = tmp_path / "run1.json"
    document = json.loads(path.read_text())
    if wrong_server is None:
        document.pop("gitlab_server", None)
    else:
        document["gitlab_server"] = wrong_server
    path.write_text(json.dumps(document))
    before = path.read_bytes()

    def refuse_request(request: object, timeout_seconds: float) -> object:
        pytest.fail("cleanup contacted a provider with an unverified GitLab server")

    monkeypatch.setattr(live_smoke, "_urlopen", refuse_request)
    with pytest.raises(live_smoke.SmokeError, match="gitlab_server_mismatch"):
        session.cleanup(tmp_path, "run1", reconcile=True, confirm_plan="ignored")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("provider", "method", "route", "objects", "group_recorded"),
    [
        (GITHUB_HOST, "GET", "/repos/", ("github",), False),
        (GITLAB_HOST, "GET", "/api/v4/groups/", ("github",), False),
        (GITLAB_HOST, "POST", "/api/v4/projects", ("github",), True),
        (GITLAB_HOST, "GET", "/api/v4/projects/", ("github", "gitlab"), True),
    ],
)
def test_apply_journals_native_id_before_next_provider_call(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    method: str,
    route: str,
    objects: tuple[str, ...],
    group_recorded: bool,
) -> None:
    """Persist each creation before read-back or a later provider failure."""
    session, github, gitlab = smoke
    transport = live_smoke._urlopen

    def fail_after_create(request: object, timeout_seconds: float) -> object:
        url = urllib.parse.urlsplit(request.full_url)
        if (
            github.repositories
            and url.netloc == provider
            and request.get_method() == method
            and url.path.startswith(route)
            and (not route.startswith("/api/v4/projects/") or gitlab.projects)
        ):
            ledger = live_smoke.SmokeLedger.read(tmp_path, "run1").to_json()
            assert set(ledger["objects"]) == set(objects)
            assert ledger["gitlab_server"] == f"https://{GITLAB_HOST}"
            assert (
                ledger["objects"]["github"]["id"]
                == next(iter(github.repositories.values()))["id"]
            )
            if "gitlab" in objects:
                assert (
                    ledger["objects"]["gitlab"]["id"]
                    == next(iter(gitlab.projects.values()))["id"]
                )
            group = ledger["gitlab_group"]
            if group_recorded:
                assert group["id"] == next(iter(gitlab.groups.values()))["id"]
            else:
                assert group is None
            raise live_smoke.SmokeError("injected_provider_failure")
        return transport(request, timeout_seconds)

    with monkeypatch.context() as failure:
        failure.setattr(live_smoke, "_urlopen", fail_after_create)
        with pytest.raises(live_smoke.SmokeError, match="injected_provider_failure"):
            _apply(session, "ci14", "mirror", "run1", tmp_path)

    if method == "POST":
        with pytest.raises(live_smoke.SmokeError, match="create_outcome_unknown"):
            _cleanup(session, tmp_path, "run1", reconcile=True)
        assert github.repositories
        return

    assert _cleanup(session, tmp_path, "run1", reconcile=True).status == "closed"
    assert not github.repositories
    assert not gitlab.projects


@pytest.mark.parametrize(("action", "during"), [("apply", "GET"), ("cleanup", "POST")])
def test_same_run_mutation_is_exclusive(
    smoke, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, during: str
) -> None:
    """Reject a second mutation while the same run is already in progress."""
    session, _, _ = smoke
    lock = import_module("lib.python.core.resource_guard")
    monkeypatch.setattr(lock, "RESOURCE_LOCK_WAIT_SECONDS", 0)
    transport = live_smoke._urlopen
    attempted = False
    apply_digest = str(session.plan("ci14", "mirror", "run1")["plan_digest"])

    def overlap(request, timeout_seconds):
        nonlocal attempted
        if not attempted and request.get_method() == during:
            attempted = True
            with pytest.raises(live_smoke.SmokeError, match="resource_lock_timeout"):
                if action == "apply":
                    session.apply(
                        "ci14", "mirror", "run1", tmp_path, confirm_plan=apply_digest
                    )
                else:
                    session.cleanup(
                        tmp_path, "run1", reconcile=True, confirm_plan="ignored"
                    )
        return transport(request, timeout_seconds)

    with monkeypatch.context() as overlap_test:
        overlap_test.setattr(live_smoke, "_urlopen", overlap)
        assert set(_apply(session, "ci14", "mirror", "run1", tmp_path).objects) == {
            "github",
            "gitlab",
        }
    assert attempted


@pytest.mark.parametrize("provider", [GITHUB_HOST, GITLAB_HOST])
def test_unknown_create_cannot_close_ledger(
    smoke, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """Retain an unresolved create if the provider applied it without a usable response."""
    session, github, gitlab = smoke
    transport = live_smoke._urlopen

    def lose_create_response(request, timeout_seconds):
        url = urllib.parse.urlsplit(request.full_url)
        response = transport(request, timeout_seconds)
        if (
            url.netloc == provider
            and request.get_method() == "POST"
            and url.path in {"/user/repos", "/api/v4/projects"}
        ):
            raise live_smoke.SmokeError("response_not_json")
        return response

    with monkeypatch.context() as failure:
        failure.setattr(live_smoke, "_urlopen", lose_create_response)
        with pytest.raises(live_smoke.SmokeError, match="response_not_json"):
            _apply(session, "ci14", "mirror", "run1", tmp_path)
    with pytest.raises(live_smoke.SmokeError, match="create_outcome_unknown"):
        _cleanup(session, tmp_path, "run1", reconcile=True)
    assert live_smoke.SmokeLedger.read(tmp_path, "run1").status == "open"
    assert github.repositories if provider == GITHUB_HOST else gitlab.projects


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_reconcile_refuses_missing_path_when_id_remains(
    smoke, tmp_path: Path, provider: str
) -> None:
    """A fixture moved from the old path still resolves by its recorded ID."""
    session, github, gitlab = smoke
    ledger = _apply(session, "ci14", "mirror", "run1", tmp_path)
    path = str(ledger.objects[provider]["path"])
    moved = f"{path}-moved"
    if provider == "github":
        repo = github.repositories.pop(path)
        repo["full_name"] = moved
        github.repositories[moved] = repo
        github.by_id[repo["id"]] = moved
    else:
        project = gitlab.projects.pop(path)
        project["path_with_namespace"] = moved
        gitlab.projects[moved] = project
    with pytest.raises(live_smoke.SmokeError, match="absence_unproven"):
        _cleanup(session, tmp_path, "run1", reconcile=True)
    assert live_smoke.SmokeLedger.read(tmp_path, "run1").status == "open"


def test_delayed_project_is_removed_and_verified_by_both_selectors(
    smoke, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Permanently remove the exact marked project, then verify two absences."""
    session, _, gitlab = smoke
    gitlab.delayed = True
    monkeypatch.setattr(live_smoke, "PROJECT_DELETE_POLL_SECONDS", 0.03)
    monkeypatch.setattr(live_smoke, "PROJECT_DELETE_POLL_INTERVAL", 0.001)
    applied = _apply(session, "ci14", "mirror", "run1", tmp_path)
    project = applied.objects["gitlab"]
    result = _cleanup(session, tmp_path, "run1")
    marked_path = f"{project['path']}-deletion_scheduled-{project['id']}"
    assert gitlab.permanent_removals == [(project["id"], marked_path)]
    assert result.cleanup["gitlab"]["deletion_path"] == marked_path
    assert result.cleanup["gitlab"]["absent_by_deletion_path"] is True
    assert result.cleanup["gitlab"]["absent_by_path"] is True
    assert result.cleanup["gitlab"]["absent_by_id"] is True


def test_apply_refuses_github_owner_mismatch_before_creating(
    smoke, tmp_path: Path
) -> None:
    """A token for another account cannot create under that account by accident."""
    _, github, gitlab = smoke
    session = live_smoke.LiveSmoke(
        live_smoke.GitHubSmoke(
            live_smoke.RestClient(f"https://{GITHUB_HOST}", {}), "other"
        ),
        live_smoke.GitLabSmoke(live_smoke.RestClient(f"https://{GITLAB_HOST}", {})),
        "other",
        "ci-skills-smoke",
    )
    with pytest.raises(live_smoke.SmokeError, match="github_owner_mismatch"):
        _apply(session, "ci14", "mirror", "run1", tmp_path)
    assert not github.repositories
    assert not gitlab.projects


@pytest.mark.parametrize("route", ["private", "public", "legacy"])
def test_cli_binds_gitlab_route_and_its_credential(
    smoke, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Use the selected target URL and matching relative token file as a pair."""
    cli = load_module(
        "ci160_test_live_smoke_cli", REPO_ROOT / "tools" / "live-smoke.py"
    )
    target = tmp_path / "target.toml"
    for tier in ("private", "public", "legacy"):
        (tmp_path / f"{tier}.env").write_text(f"GITLAB_TOKEN=dummy-{tier}\n")
    if route == "legacy":
        target.write_text(
            '[gitlab]\nurl="https://legacy.example"\ntoken_file="legacy.env"\n'
        )
    else:
        contract = import_module("lib.python.core.endpoints")
        routing = contract.GITLAB_ROUTING_TABLE
        instances = {
            "private": contract.GITLAB_PRIVATE_TABLE,
            "public": contract.GITLAB_PUBLIC_TABLE,
        }
        content = [
            f"[{routing}]",
            f'{contract.GITLAB_ROUTING_DEFAULT_KEY}="{instances[route]}"',
        ]
        for tier, table in instances.items():
            content.extend(
                [
                    f"[{table}]",
                    f'url="https://{tier}.example"',
                    f'token_file="{tier}.env"',
                    f"[{routing}.{table}]",
                ]
            )
        target.write_text("\n".join(content) + "\n")
    monkeypatch.setenv("GH_TOKEN", "dummy-github")
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-unrelated")
    observed = []

    def provider(request, timeout_seconds):
        observed.append((request.full_url, request.get_header("Private-token")))
        return FakeResponse(200, b'{"username":"smoke"}', {})

    monkeypatch.setattr(live_smoke, "_urlopen", provider)
    args = cli.build_parser().parse_args(
        ["--target-file", str(target), "cleanup", "--run-id", "run1"]
    )
    cli.build_smoke(args)._gitlab.identity()
    assert observed == [(f"https://{route}.example/api/v4/user", f"dummy-{route}")]


def test_create_fine_grained_reports_without_token(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
) -> None:
    """The credential report carries provenance and never the token value."""
    session, _, _ = smoke
    github = session._github
    report = live_smoke.create_fine_grained(github)
    assert report["login"] == "spyroot"
    assert report["credential_source"] == "file:/token"
    assert report["token_kind"] == live_smoke.TOKEN_KIND_FINE_GRAINED
    assert report["reachable"] is True
    assert "ghp_" not in json.dumps(report)


def test_attach_and_detach_verbs(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
) -> None:
    """Attach verifies reachability; detach documents the PAT-mode no-op."""
    session, github_fake, _ = smoke
    github = session._github
    missing = live_smoke.attach_fine_grained_to_repo(github, "spyroot/none")
    assert missing["present"] is False
    assert missing["mutated"] is False
    github_fake.repositories["spyroot/exists"] = {
        "id": 77,
        "name": "exists",
        "full_name": "spyroot/exists",
    }
    present = live_smoke.attach_fine_grained_to_repo(github, "spyroot/exists")
    assert present["present"] is True
    assert present["repository_id"] == 77
    detached = live_smoke.detach_fine_grained_to_repo(github, "spyroot/exists")
    assert detached["operation"] == "not_applicable_pat_mode"
    assert detached["mutated"] is False


def test_resolve_token_prefers_explicit_file(tmp_path: Path) -> None:
    """Explicit file beats environment; environment beats the filed default."""
    token_file = tmp_path / "github.com.token.env"
    token_file.write_text("ghp_test_value_1234567890abcdef1234\n", encoding="utf-8")
    environment = {"GH_TOKEN": "ghp_env_value_1234567890abcdef1234"}
    token, source = live_smoke.resolve_token(
        token_file,
        live_smoke.GITHUB_TOKEN_VARIABLES,
        live_smoke.DEFAULT_GITHUB_TOKEN_FILE,
        environment,
        "github",
    )
    assert token == "ghp_test_value_1234567890abcdef1234"
    assert source.startswith("file:")
    token, source = live_smoke.resolve_token(
        None,
        live_smoke.GITHUB_TOKEN_VARIABLES,
        live_smoke.DEFAULT_GITHUB_TOKEN_FILE,
        environment,
        "github",
    )
    assert token == "ghp_env_value_1234567890abcdef1234"
    assert source == "env:GH_TOKEN"
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        live_smoke.resolve_token(
            None,
            live_smoke.GITHUB_TOKEN_VARIABLES,
            tmp_path / "absent.env",
            {},
            "github",
        )
    assert excinfo.value.reason == "github_token_unresolved"


def test_read_token_file_rejects_bad_shapes(tmp_path: Path) -> None:
    """Token files must hold exactly one raw token or one KEY=value pair."""
    multiline = tmp_path / "multi.env"
    multiline.write_text("a=1\nb=2\n", encoding="utf-8")
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        live_smoke.read_token_file(multiline)
    assert excinfo.value.reason == "token_file_multiline"
    empty = tmp_path / "empty.env"
    empty.write_text("\n", encoding="utf-8")
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        live_smoke.read_token_file(empty)
    assert excinfo.value.reason == "token_file_empty"
    paired = tmp_path / "paired.env"
    paired.write_text("GITHUB_TOKEN=ghp_pair_1234567890abcdef1234\n", encoding="utf-8")
    assert live_smoke.read_token_file(paired) == "ghp_pair_1234567890abcdef1234"


def test_classify_github_token_prefixes() -> None:
    """Token kind classification reads only the scheme prefix."""
    assert (
        live_smoke.classify_github_token("github_pat_abc")
        == live_smoke.TOKEN_KIND_FINE_GRAINED
    )
    assert live_smoke.classify_github_token("gho_abc") == live_smoke.TOKEN_KIND_OAUTH
    assert (
        live_smoke.classify_github_token("ghp_abc") == live_smoke.TOKEN_KIND_CLASSIC_PAT
    )
    assert live_smoke.classify_github_token("zzz") == live_smoke.TOKEN_KIND_UNKNOWN


def test_github_permission_error_names_administration(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403 on repo creation maps to the stable permission reason."""
    session, _, _ = smoke
    github = session._github

    def forbidden(request: object, timeout_seconds: float) -> FakeHTTPError:
        return FakeHTTPError(
            int(HTTPStatus.FORBIDDEN),
            json.dumps({"message": "Resource not accessible"}).encode("utf-8"),
            {},
        )

    assert github.login() == "spyroot"
    monkeypatch.setattr(live_smoke, "_urlopen", forbidden)
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        github.create_repository("smoke-ci14-mirror-x")
    assert excinfo.value.reason == "permission_missing"


def test_rename_preserves_identity(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
) -> None:
    """Renames move the name, keep the ID, and stay deletable by ledger path."""
    session, github_fake, _ = smoke
    github = session._github
    created = github.create_repository("smoke-ci14-mirror-rn")
    repository_id = int(created["id"])
    renamed = github.rename_repository(
        "spyroot/smoke-ci14-mirror-rn", "smoke-ci14-mirror-rn2", repository_id
    )
    assert int(renamed["id"]) == repository_id
    assert "spyroot/smoke-ci14-mirror-rn2" in github_fake.repositories
    evidence = github.delete_repository("spyroot/smoke-ci14-mirror-rn2", repository_id)
    assert evidence["absent_by_id"] is True


def test_ledger_round_trip(tmp_path: Path) -> None:
    """A written ledger parses back with identical content."""
    ledger = live_smoke.SmokeLedger(
        run_id="run9", phase="ci15", case="fleet", name="smoke-ci15-fleet-run9"
    )
    ledger.objects["github"] = {
        "system": "github",
        "kind": "repository",
        "id": 123,
        "name": ledger.name,
        "path": f"spyroot/{ledger.name}",
        "created": True,
    }
    path = ledger.write(tmp_path)
    parsed = live_smoke.SmokeLedger.read(tmp_path, "run9")
    assert parsed.to_json() == ledger.to_json()
    assert path.name == "run9.json"
    with pytest.raises(live_smoke.SmokeError) as excinfo:
        live_smoke.SmokeLedger.read(tmp_path, "missing")
    assert excinfo.value.reason == "ledger_missing"


@pytest.mark.parametrize("status_code", [400, 403, 422])
def test_deterministic_4xx_clears_pending_create_and_allows_cleanup(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    """Finding 1: deterministic 4xx on GitLab POST clears pending_create so GitHub cleans up."""
    session, github_fake, _ = smoke
    transport = live_smoke._urlopen

    def reject_gitlab_project(request: object, timeout_seconds: float) -> object:
        url = urllib.parse.urlsplit(request.full_url)
        if (
            url.netloc == GITLAB_HOST
            and request.get_method() == "POST"
            and url.path == "/api/v4/projects"
        ):
            raise FakeHTTPError(
                status_code,
                json.dumps({"message": "deterministic rejection"}).encode("utf-8"),
                {},
            )
        return transport(request, timeout_seconds)

    with monkeypatch.context() as reject_ctx:
        reject_ctx.setattr(live_smoke, "_urlopen", reject_gitlab_project)
        with pytest.raises(live_smoke.SmokeError) as excinfo:
            _apply(session, "ci14", "mirror", "run1", tmp_path)
    assert excinfo.value.status_code == status_code
    ledger = live_smoke.SmokeLedger.read(tmp_path, "run1")
    assert ledger.pending_create is None
    assert set(ledger.objects) == {"github"}
    closed = _cleanup(session, tmp_path, "run1")
    assert closed.status == live_smoke.LEDGER_STATUS_CLOSED
    assert github_fake.repositories == {}


@pytest.mark.parametrize(
    ("failure_mode", "expected_reason"),
    [
        ("http_408", "unexpected_status_408"),
        ("http_500", "unexpected_status_500"),
        ("http_502_html", "unexpected_status_502"),
        ("http_503_html", "unexpected_status_503"),
        ("http_504_html", "unexpected_status_504"),
        ("transport", "transport_failed"),
        ("not_json", "response_not_json"),
    ],
)
def test_ambiguous_post_failures_keep_pending_create_set(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
    expected_reason: str,
) -> None:
    """Finding 1 & 6: 408/5xx/HTML gateway/transport/non-JSON POST keeps pending_create set."""
    session, _, _ = smoke
    transport = live_smoke._urlopen

    def fail_post(request: object, timeout_seconds: float) -> object:
        url = urllib.parse.urlsplit(request.full_url)
        if (
            url.netloc == GITLAB_HOST
            and request.get_method() == "POST"
            and url.path == "/api/v4/projects"
        ):
            if failure_mode == "http_408":
                raise FakeHTTPError(408, b'{"message": "timeout"}', {})
            if failure_mode == "http_500":
                raise FakeHTTPError(500, b'{"message": "internal"}', {})
            if failure_mode.startswith("http_50"):
                code = int(failure_mode.split("_")[1])
                raise FakeHTTPError(
                    code, f"<html>{code} Bad Gateway</html>".encode(), {}
                )
            if failure_mode == "transport":
                raise urllib.error.URLError("connection reset")
            return FakeResponse(201, b"<html>unexpected</html>", {})
        return transport(request, timeout_seconds)

    with monkeypatch.context() as fail_ctx:
        fail_ctx.setattr(live_smoke, "_urlopen", fail_post)
        with pytest.raises(live_smoke.SmokeError) as excinfo:
            _apply(session, "ci14", "mirror", "run1", tmp_path)
    assert excinfo.value.reason == expected_reason
    ledger = live_smoke.SmokeLedger.read(tmp_path, "run1")
    assert ledger.pending_create == live_smoke.GITLAB_SYSTEM
    with pytest.raises(live_smoke.SmokeError, match="create_outcome_unknown"):
        _cleanup(session, tmp_path, "run1", reconcile=True)


def test_nested_subgroup_encode_path_encodes_gitlab_and_preserves_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 2: GitLab group/project routes use %2F while GitHub preserves /."""
    github_fake = FakeGitHub()
    gitlab_fake = FakeGitLab()
    gitlab_fake.groups["parent/subgroup"] = {"id": 5009, "full_path": "parent/subgroup"}
    seen_paths: list[tuple[str, str]] = []

    def router(request: object, timeout_seconds: float) -> object:
        parsed = urllib.parse.urlsplit(request.full_url)
        seen_paths.append((parsed.netloc, parsed.path))
        if parsed.netloc == GITHUB_HOST:
            return github_fake(request, timeout_seconds)
        return gitlab_fake(request, timeout_seconds)

    monkeypatch.setattr(live_smoke, "_urlopen", router)
    session = live_smoke.LiveSmoke(
        live_smoke.GitHubSmoke(
            live_smoke.RestClient(f"https://{GITHUB_HOST}", {}), "spyroot"
        ),
        live_smoke.GitLabSmoke(live_smoke.RestClient(f"https://{GITLAB_HOST}", {})),
        "spyroot",
        "parent/subgroup",
    )
    ledger = _apply(session, "ci14", "mirror", "run1", tmp_path)
    assert ledger.objects["gitlab"]["path"] == "parent/subgroup/smoke-ci14-mirror-run1"
    assert (GITLAB_HOST, "/api/v4/groups/parent%2Fsubgroup") in seen_paths
    assert (
        GITLAB_HOST,
        "/api/v4/projects/parent%2Fsubgroup%2Fsmoke-ci14-mirror-run1",
    ) in seen_paths
    assert (GITHUB_HOST, "/repos/spyroot/smoke-ci14-mirror-run1") in seen_paths
    closed = _cleanup(session, tmp_path, "run1")
    assert closed.status == live_smoke.LEDGER_STATUS_CLOSED


@pytest.mark.parametrize("bad_owner", [None, "other-owner"])
def test_cleanup_checks_github_owner_before_provider_calls(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_owner: str | None,
) -> None:
    """Finding 3: missing or mismatched github_owner fails offline before any _urlopen call."""
    session, _, _ = smoke
    _apply(session, "ci14", "mirror", "run1", tmp_path)
    path = tmp_path / "run1.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    if bad_owner is None:
        doc.pop("github_owner", None)
    else:
        doc["github_owner"] = bad_owner
    path.write_text(json.dumps(doc), encoding="utf-8")

    def refuse_request(request: object, timeout_seconds: float) -> object:
        pytest.fail("cleanup contacted a provider despite github_owner mismatch")

    monkeypatch.setattr(live_smoke, "_urlopen", refuse_request)
    with pytest.raises(live_smoke.SmokeError, match="github_owner_mismatch"):
        session.cleanup_plan(tmp_path, "run1", observe=False)
    with pytest.raises(live_smoke.SmokeError, match="github_owner_mismatch"):
        session.cleanup(tmp_path, "run1", confirm_plan="ignored")


def test_cleanup_blocks_when_authenticated_github_login_differs_from_ledger_owner(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """Finding 3: mismatched token login blocks before any DELETE call."""
    session, github_fake, _ = smoke
    _apply(session, "ci14", "mirror", "run1", tmp_path)
    github_fake.user["login"] = "different-user"
    session._github._identity = None
    with pytest.raises(live_smoke.SmokeError, match="github_owner_mismatch"):
        _cleanup(session, tmp_path, "run1")
    assert github_fake.repositories


def test_sigterm_handler_persists_ledger_emits_blocked_json_and_restores_handlers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Finding 4: SIGTERM produces structured BLOCKED JSON (exit 2) and restores handlers."""
    cli = load_module(
        "ci167_test_live_smoke_cli_sig", REPO_ROOT / "tools" / "live-smoke.py"
    )
    github_fake = FakeGitHub()
    gitlab_fake = FakeGitLab()

    def router_with_sigterm(request: object, timeout_seconds: float) -> object:
        url = urllib.parse.urlsplit(request.full_url)
        if url.netloc == GITLAB_HOST and request.get_method() == "POST":
            signal.raise_signal(signal.SIGTERM)
        if url.netloc in {GITHUB_HOST, live_smoke.GITHUB_API_HOST}:
            return github_fake(request, timeout_seconds)
        return gitlab_fake(request, timeout_seconds)

    monkeypatch.setattr(live_smoke, "_urlopen", router_with_sigterm)
    monkeypatch.setenv("GH_TOKEN", "dummy-gh")
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-gl")
    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)

    plan_code = cli.main(
        [
            "--gitlab-url",
            f"https://{GITLAB_HOST}",
            "--state-dir",
            str(tmp_path),
            "apply",
            "--phase",
            "ci14",
            "--case",
            "mirror",
            "--run-id",
            "runsig",
            "--plan",
        ]
    )
    assert plan_code == 0
    plan_doc = json.loads(capsys.readouterr().out)

    code = cli.main(
        [
            "--gitlab-url",
            f"https://{GITLAB_HOST}",
            "--state-dir",
            str(tmp_path),
            "apply",
            "--phase",
            "ci14",
            "--case",
            "mirror",
            "--run-id",
            "runsig",
            "--apply",
            "--confirm-plan",
            plan_doc["plan_digest"],
        ]
    )
    assert code == 2
    assert signal.getsignal(signal.SIGINT) == prev_int
    assert signal.getsignal(signal.SIGTERM) == prev_term
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["status"] == "BLOCKED"
    assert blocked["reason"] == "interrupted"
    assert blocked["signal"] == "SIGTERM"
    assert blocked["ledger"]["objects"]["github"]["id"] > 0

    # Safe from non-main threads
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with live_smoke.interrupt_guard():
                pass
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert errors == []


@pytest.mark.parametrize("failure_stage", ("delete", "reconcile", "repeat"))
def test_cleanup_attempts_all_objects_when_one_delete_fails(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    """Continue cleanup after a failed delete or absence check and retain evidence."""
    session, github_fake, gitlab_fake = smoke
    opened = _apply(session, "ci14", "mirror", "run1", tmp_path)
    if failure_stage == "reconcile":
        repository = opened.objects["github"]
        del github_fake.repositories[str(repository["path"])]
        del github_fake.by_id[int(repository["id"])]
    transport = live_smoke._urlopen
    absence_reads = 0

    def fail_github_cleanup(request: object, timeout_seconds: float) -> object:
        nonlocal absence_reads
        url = urllib.parse.urlsplit(request.full_url)
        if url.netloc == GITHUB_HOST:
            if failure_stage == "delete" and request.get_method() == "DELETE":
                raise FakeHTTPError(500, b'{"message": "boom"}', {})
            if url.path.startswith("/repositories/") and request.get_method() == "GET":
                absence_reads += 1
                if failure_stage == "reconcile" or (
                    # The initial absence proof checks by native ID twice.
                    failure_stage == "repeat" and absence_reads == 3
                ):
                    if failure_stage == "repeat":
                        stored = live_smoke.SmokeLedger.read(tmp_path, "run1")
                        assert stored.cleanup["github"]["absent_by_id"] is True
                    raise FakeHTTPError(500, b'{"message": "boom"}', {})
        return transport(request, timeout_seconds)

    with monkeypatch.context() as fail_ctx:
        fail_ctx.setattr(live_smoke, "_urlopen", fail_github_cleanup)
        with pytest.raises(live_smoke.SmokeError, match="unexpected_status_500"):
            _cleanup(session, tmp_path, "run1", reconcile=failure_stage == "reconcile")

    ledger = live_smoke.SmokeLedger.read(tmp_path, "run1")
    assert ledger.status == live_smoke.LEDGER_STATUS_OPEN
    github_evidence = ledger.cleanup["github"]
    if failure_stage == "repeat":
        assert github_evidence["action"] == "APPLIED"
        assert github_evidence["absent_by_id"] is True
        assert github_evidence["repeat_delete"]["error"] == "unexpected_status_500"
    else:
        assert github_evidence["error"] == "unexpected_status_500"
    assert ledger.cleanup["gitlab"]["absent_by_id"] is True
    assert bool(github_fake.repositories) == (failure_stage == "delete")
    assert gitlab_fake.projects == {}


def test_fixture_name_length_boundary_100_vs_101(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """Finding 5: 100-char fixture name passes; 101-char fails closed everywhere."""
    session, _, _ = smoke
    # "smoke-" (6) + "p" (1) + "-" (1) + "c" (1) + "-" (1) = 10 prefix chars -> 90-char?
    # Note NAME_PATTERN caps each segment at 64, so 30 + 30 + 28 = 88 + 12 = 100 chars!
    ok_name = live_smoke.fixture_name("a" * 30, "b" * 30, "c" * 32)
    assert len(ok_name) == 100
    assert len(session.plan("a" * 30, "b" * 30, "c" * 32)["name"]) == 100

    with pytest.raises(live_smoke.SmokeError, match="fixture_name_too_long"):
        live_smoke.fixture_name("a" * 30, "b" * 30, "c" * 33)
    with pytest.raises(live_smoke.SmokeError, match="fixture_name_too_long"):
        session.plan("a" * 30, "b" * 30, "c" * 33)
    with pytest.raises(live_smoke.SmokeError, match="fixture_name_too_long"):
        session.apply("a" * 30, "b" * 30, "c" * 33, tmp_path, confirm_plan="x")


def test_rest_client_checks_http_status_before_json_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 6: 502 HTML yields unexpected_status_502; 201 non-JSON yields response_not_json."""
    client = live_smoke.RestClient("https://api.example.test", {})

    monkeypatch.setattr(
        live_smoke,
        "_urlopen",
        lambda _req, _t: FakeResponse(502, b"<html>502 Bad Gateway</html>", {}),
    )
    with pytest.raises(live_smoke.SmokeError) as exc502:
        client.request("GET", "/test")
    assert exc502.value.reason == "unexpected_status_502"
    assert exc502.value.status_code == 502

    monkeypatch.setattr(
        live_smoke,
        "_urlopen",
        lambda _req, _t: FakeResponse(403, b'{"message": "denied"}', {}),
    )
    with pytest.raises(live_smoke.SmokeError) as exc403:
        client.request("GET", "/test")
    assert exc403.value.reason == "unexpected_status_403"
    assert "denied" in exc403.value.detail

    monkeypatch.setattr(
        live_smoke,
        "_urlopen",
        lambda _req, _t: FakeResponse(201, b"not-json", {}),
    )
    with pytest.raises(live_smoke.SmokeError) as exc201:
        client.request("POST", "/test", expected=(201,))
    assert exc201.value.reason == "response_not_json"


def test_empty_ledger_refuses_to_close(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab], tmp_path: Path
) -> None:
    """Finding 7: empty objects={} ledger cannot close under reconcile=False or True."""
    session, _, _ = smoke
    ledger = live_smoke.SmokeLedger(
        run_id="empty1",
        phase="ci14",
        case="mirror",
        name="smoke-ci14-mirror-empty1",
        github_owner="spyroot",
        gitlab_server=f"https://{GITLAB_HOST}",
    )
    ledger.write(tmp_path)
    for reconcile in (False, True):
        with pytest.raises(live_smoke.SmokeError, match="ledger_empty"):
            session.cleanup_plan(tmp_path, "empty1", reconcile=reconcile, observe=False)
        with pytest.raises(live_smoke.SmokeError, match="ledger_empty"):
            session.cleanup(
                tmp_path, "empty1", reconcile=reconcile, confirm_plan="ignored"
            )
    assert live_smoke.SmokeLedger.read(tmp_path, "empty1").status == "open"


def test_rename_expected_id_guards_both_providers(
    smoke: tuple[live_smoke.LiveSmoke, FakeGitHub, FakeGitLab],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 8: rename_repository and rename_project enforce expected_id before PATCH/PUT."""
    session, github_fake, gitlab_fake = smoke
    github = session._github
    gitlab = session._gitlab

    # GitHub negative paths
    with pytest.raises(live_smoke.SmokeError, match="repository_absent_before_rename"):
        github.rename_repository("spyroot/missing", "new-name", 123)
    created_gh = github.create_repository("smoke-ci14-mirror-rn-a")
    real_gh_id = int(created_gh["id"])
    with pytest.raises(live_smoke.SmokeError, match="identity_changed"):
        github.rename_repository(
            "spyroot/smoke-ci14-mirror-rn-a", "new-name", real_gh_id + 1
        )
    assert "spyroot/smoke-ci14-mirror-rn-a" in github_fake.repositories

    # GitLab positive and negative paths
    with pytest.raises(live_smoke.SmokeError, match="project_absent_before_rename"):
        gitlab.rename_project("ci-skills-smoke/missing", "new-name", 999)
    grp, _ = gitlab.ensure_group("ci-skills-smoke", "ci-skills-smoke")
    created_gl = gitlab.create_project(int(grp["id"]), "smoke-ci14-mirror-rn-gl")
    gl_id = int(created_gl["id"])
    gl_path = str(created_gl["path_with_namespace"])
    with pytest.raises(live_smoke.SmokeError, match="identity_changed"):
        gitlab.rename_project(gl_path, "renamed-gl", gl_id + 1)
    renamed_gl = gitlab.rename_project(gl_path, "renamed-gl", gl_id)
    assert renamed_gl["id"] == gl_id
    assert renamed_gl["name"] == "renamed-gl"

    gitlab_fake.projects[gl_path]["marked_for_deletion_on"] = "2027-01-01"
    with pytest.raises(live_smoke.SmokeError, match="identity_changed"):
        gitlab.rename_project(gl_path, "renamed-again", gl_id)


def test_cli_confirm_plan_and_repeat_noop_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Finding 9: --plan, --apply --confirm-plan, cleanup --plan, and --repeat NO_OP."""
    cli = load_module(
        "ci167_test_live_smoke_cli_plan", REPO_ROOT / "tools" / "live-smoke.py"
    )
    github_fake = FakeGitHub()
    gitlab_fake = FakeGitLab()
    calls: list[tuple[str, str]] = []

    def router(request: object, timeout_seconds: float) -> object:
        parsed = urllib.parse.urlsplit(request.full_url)
        calls.append((request.get_method(), parsed.path))
        if parsed.netloc in {GITHUB_HOST, live_smoke.GITHUB_API_HOST}:
            return github_fake(request, timeout_seconds)
        return gitlab_fake(request, timeout_seconds)

    monkeypatch.setattr(live_smoke, "_urlopen", router)
    monkeypatch.setenv("GH_TOKEN", "dummy-gh")
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-gl")

    def assert_apply_required(command: str, *options: str) -> None:
        transport_calls = len(calls)
        with monkeypatch.context() as guard:
            guard.setattr(
                cli, "build_smoke", lambda _: pytest.fail("opened live session")
            )
            assert (
                cli.main(
                    [
                        "--gitlab-url",
                        f"https://{GITLAB_HOST}",
                        "--state-dir",
                        str(tmp_path),
                        command,
                        "--run-id",
                        "runp1",
                        *options,
                    ]
                )
                == 2
            )
        assert "apply_required" in capsys.readouterr().err
        assert len(calls) == transport_calls

    # 1. Missing --confirm-plan fails closed with zero HTTP calls
    assert (
        cli.main(
            [
                "--gitlab-url",
                f"https://{GITLAB_HOST}",
                "--state-dir",
                str(tmp_path),
                "apply",
                "--phase",
                "ci14",
                "--case",
                "mirror",
                "--run-id",
                "runp1",
                "--apply",
            ]
        )
        == 2
    )
    assert "confirm_plan_required" in capsys.readouterr().err
    assert calls == []

    # 2. apply --plan produces deterministic plan_digest with zero HTTP calls
    assert (
        cli.main(
            [
                "--gitlab-url",
                f"https://{GITLAB_HOST}",
                "--state-dir",
                str(tmp_path),
                "apply",
                "--phase",
                "ci14",
                "--case",
                "mirror",
                "--run-id",
                "runp1",
                "--plan",
            ]
        )
        == 0
    )
    plan_doc = json.loads(capsys.readouterr().out)
    assert calls == []
    assert_apply_required(
        "apply",
        "--phase",
        "ci14",
        "--case",
        "mirror",
        "--confirm-plan",
        plan_doc["plan_digest"],
    )
    assert not github_fake.repositories and not gitlab_fake.projects
    assert not (tmp_path / "runp1.json").exists()

    # 3. Wrong --confirm-plan fails closed with zero mutations
    assert (
        cli.main(
            [
                "--gitlab-url",
                f"https://{GITLAB_HOST}",
                "--state-dir",
                str(tmp_path),
                "apply",
                "--phase",
                "ci14",
                "--case",
                "mirror",
                "--run-id",
                "runp1",
                "--apply",
                "--confirm-plan",
                "0" * 64,
            ]
        )
        == 2
    )
    assert "confirm_plan_mismatch" in capsys.readouterr().err
    assert not github_fake.repositories

    # 4. Confirmed apply succeeds
    assert (
        cli.main(
            [
                "--gitlab-url",
                f"https://{GITLAB_HOST}",
                "--state-dir",
                str(tmp_path),
                "apply",
                "--phase",
                "ci14",
                "--case",
                "mirror",
                "--run-id",
                "runp1",
                "--apply",
                "--confirm-plan",
                plan_doc["plan_digest"],
            ]
        )
        == 0
    )
    capsys.readouterr()

    # 5. Cleanup without --confirm-plan fails closed
    assert (
        cli.main(
            [
                "--gitlab-url",
                f"https://{GITLAB_HOST}",
                "--state-dir",
                str(tmp_path),
                "cleanup",
                "--run-id",
                "runp1",
                "--apply",
            ]
        )
        == 2
    )
    assert "confirm_plan_required" in capsys.readouterr().err

    # 6. Cleanup --plan + confirmed cleanup --apply
    assert (
        cli.main(
            [
                "--gitlab-url",
                f"https://{GITLAB_HOST}",
                "--state-dir",
                str(tmp_path),
                "cleanup",
                "--run-id",
                "runp1",
                "--plan",
            ]
        )
        == 0
    )
    cleanup_plan_doc = json.loads(capsys.readouterr().out)
    assert_apply_required("cleanup", "--confirm-plan", cleanup_plan_doc["plan_digest"])
    assert github_fake.repositories and gitlab_fake.projects
    assert (
        cli.main(
            [
                "--gitlab-url",
                f"https://{GITLAB_HOST}",
                "--state-dir",
                str(tmp_path),
                "cleanup",
                "--run-id",
                "runp1",
                "--apply",
                "--confirm-plan",
                cleanup_plan_doc["plan_digest"],
            ]
        )
        == 0
    )
    closed_doc = json.loads(capsys.readouterr().out)
    assert closed_doc["cleanup_action"] == "APPLIED"

    # 7. Repeat cleanup with --repeat executes zero DELETEs and returns NO_OP
    calls.clear()
    assert (
        cli.main(
            [
                "--gitlab-url",
                f"https://{GITLAB_HOST}",
                "--state-dir",
                str(tmp_path),
                "cleanup",
                "--run-id",
                "runp1",
                "--apply",
                "--repeat",
                "--confirm-plan",
                cleanup_plan_doc["plan_digest"],
            ]
        )
        == 0
    )
    repeat_doc = json.loads(capsys.readouterr().out)
    assert repeat_doc["cleanup_action"] == "NO_OP"
    assert all(method == "GET" for method, _ in calls)
