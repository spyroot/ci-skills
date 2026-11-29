"""Deterministic lifecycle for live smoke fixtures across GitHub and GitLab.

The operator's live smoke allocations live in ``docs/2026-10-31/live-smoke-inventory.md``.
This module is the fixture manager those scenarios share: it creates, renames and
removes only the run-owned disposable repositories and projects, and it records a
JSON ledger so ``cleanup`` removes exactly what ``apply`` created. Nothing here
adopts a pre-existing object: every delete re-reads the object by path and refuses
to continue when the identity differs from the recorded one.

The five lifecycle verbs the operator specified are module functions:

- ``create_fine_grained`` — PAT-manage mode: bind the filed fine-grained PAT,
  report its identity, kind and (for classic tokens) scopes, and prove reachability.
  GitHub exposes no API to create or edit PATs, so creation stays a one-time web
  step; this verb verifies what was filed. The token is never reportable.
- ``attach_fine_grained_to_repo`` — PAT-manage mode: verify the filed PAT reaches
  one repository. A fine-grained PAT with all-repository access needs no attach.
- ``detach_fine_grained_to_repo`` — PAT-manage mode: documented no-op; a PAT has
  no per-repository attachment to remove.
- ``create_test_gitlab_repo`` — create one disposable project under the smoke
  group on the selected GitLab, with read-back.
- ``create_test_github_repo`` — create one disposable repository for the selected
  owner, with read-back.

Naming is deterministic: ``smoke-<phase>-<case>-<run_id>`` on both systems. ``plan``
needs no credentials and mutates nothing. Deletion is identity-guarded and verified
absent by path and by native ID, then repeated once; GitLab project removal is
asynchronous (HTTP 202) and is polled to absence.

Why the ``#167`` lifecycle safeguards exist and what problems they solve:

- **Pending-create triage:** Persisting ``pending_create`` before ``POST`` avoids
  orphaning fixtures if a crash or 5xx/408 happens mid-request, while clearing it
  on deterministic 4xx client rejections (except 408) prevents wedging the ledger
  when no provider resource was created.
- **Nested GitLab subgroup encoding:** ``encode_path(..., safe="")`` percent-encodes
  ``/`` as ``%2F`` so subgroup paths work on GitLab REST routes while GitHub
  ``/repos/{owner}/{repo}`` keeps ``safe="/"``.
- **Owner continuity:** Binding ``github_owner`` into the ledger and verifying it
  offline and before ``DELETE`` prevents cross-owner deletion accidents if
  credentials change between runs.
- **Signal safety & atomic ledgers:** ``interrupt_guard`` translates ``SIGINT``
  and ``SIGTERM`` into ``SmokeInterrupted`` and masks re-entrant signals so the
  ledger flushes via ``atomic_io.write_json_atomic`` rather than truncating or
  aborting silently.
- **Name limits & HTTP-first parsing:** Enforcing GitHub's 100-character limit
  before creating cross-provider state avoids half-created fixtures, and checking
  HTTP status before ``json.loads`` prevents HTML 502/503/504 gateway errors from
  being misclassified as ``response_not_json``.
- **Identity-bound plans & close guards:** ``rename_repository``/``rename_project``
  verify ``expected_id`` before and after mutation against squatting or drift,
  empty-ledger closes refuse to fabricate absence proofs, ``--confirm-plan`` binds
  mutations to an exact SHA-256 ``plan_digest``, and ``--repeat`` proves idempotent
  ``NO_OP`` absence with zero ``DELETE`` calls.

The checkout provides the shared provider resource lock.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from types import FrameType
from typing import Final, Optional, TypeAlias

from skillkit.atomic_io import write_json_atomic

SCHEMA_VERSION: Final = 1
LEDGER_KIND: Final = "ci_skills_live_smoke_ledger"
PLAN_KIND: Final = "ci_skills_live_smoke_plan"
CLEANUP_PLAN_KIND: Final = "ci_skills_live_smoke_cleanup_plan"
LEDGER_STATUS_OPEN: Final = "open"
LEDGER_STATUS_CLOSED: Final = "closed"
STATUS_PLANNED: Final = "PLANNED"
STATUS_BLOCKED: Final = "BLOCKED"
ACTION_APPLIED: Final = "APPLIED"
ACTION_NO_OP: Final = "NO_OP"

REASON_APPLY_REQUIRED: Final = "apply_required"
REASON_CONFIRM_PLAN_REQUIRED: Final = "confirm_plan_required"
REASON_CONFIRM_PLAN_MISMATCH: Final = "confirm_plan_mismatch"
REASON_CONFLICTING_MODE_FLAGS: Final = "conflicting_mode_flags"
REASON_RUN_ID_REQUIRED: Final = "run_id_required"
REASON_INTERRUPTED: Final = "interrupted"
REASON_LEDGER_EMPTY: Final = "ledger_empty"
REASON_IDENTITY_CHANGED: Final = "identity_changed"
REASON_GITHUB_OWNER_MISMATCH: Final = "github_owner_mismatch"

GITHUB_SYSTEM: Final = "github"
GITLAB_SYSTEM: Final = "gitlab"
REPOSITORY_KIND: Final = "repository"
PROJECT_KIND: Final = "project"
GROUP_KIND: Final = "group"

# Credential read order for a fixture run: an explicit token file wins over the
# ambient environment, and the environment wins over the filed default. That is
# the deterministic order a deliberate smoke run wants; it differs from the skill
# binding order, which must stay target-driven.
GITHUB_TOKEN_VARIABLES: Final = ("GH_TOKEN", "GITHUB_TOKEN")
GITLAB_TOKEN_VARIABLES: Final = ("GITLAB_TOKEN", "GITLAB_PRIVATE_TOKEN")
DEFAULT_GITHUB_TOKEN_FILE: Final = Path(
    "~/.ci-skills/github.com.token.env"
).expanduser()
GITHUB_API_HOST: Final = "api.github.com"
DEFAULT_GITHUB_OWNER: Final = "spyroot"
DEFAULT_GITLAB_GROUP: Final = "ci-skills-smoke"
NAME_PATTERN: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
NAME_TEMPLATE: Final = "smoke-{phase}-{case}-{run_id}"
MAX_FIXTURE_NAME_LENGTH: Final = 100
PROJECT_DELETE_POLL_SECONDS: Final = 30.0
PROJECT_DELETE_POLL_INTERVAL: Final = 1.0

JSONValue: TypeAlias = (
    None | bool | int | float | str | Sequence["JSONValue"] | Mapping[str, "JSONValue"]
)
JSONObject: TypeAlias = MutableMapping[str, JSONValue]
CreationObserver: TypeAlias = Callable[[JSONObject], None]
BeforeCreate: TypeAlias = Callable[[], None]

TOKEN_KIND_FINE_PREFIX: Final = "github_pat_"
TOKEN_KIND_OAUTH_PREFIX: Final = "gho_"
TOKEN_KIND_CLASSIC_PREFIX: Final = "ghp_"
TOKEN_KIND_FINE_GRAINED: Final = "fine_grained"
TOKEN_KIND_OAUTH: Final = "oauth"
TOKEN_KIND_CLASSIC_PAT: Final = "classic_pat"
TOKEN_KIND_UNKNOWN: Final = "unknown"


class SmokeError(Exception):
    """One failed smoke lifecycle step with a reportable reason.

    Carries a stable machine ``reason`` and optional ``status_code`` so callers
    and retry/pending-create guards can distinguish deterministic 4xx rejections
    from ambiguous 408/5xx/transport failures without parsing prose messages.
    """

    def __init__(
        self,
        reason: str,
        detail: str = "",
        *,
        status_code: Optional[int] = None,
    ) -> None:
        """Carry the machine reason, public detail, and optional HTTP status.

        :param reason: Stable snake-case identifier for receipts and tests.
        :param detail: Human-readable context safe to print.
        :param status_code: Optional HTTP status code associated with the failure.
        """
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail
        self.status_code = status_code


class SmokeInterrupted(KeyboardInterrupt):
    """Raised when ``SIGINT`` or ``SIGTERM`` interrupts a smoke lifecycle run.

    Subclassing ``KeyboardInterrupt`` with the caught signal's canonical name
    lets CLI handlers separate external signal aborts from ``SmokeError``
    validation failures and emit structured ``BLOCKED`` JSON with the latest
    persisted ledger.
    """

    def __init__(self, signum: int) -> None:
        """Record the signal number and canonical signal name.

        :param signum: Numeric signal caught by :func:`interrupt_guard`.
        """
        self.signum = signum
        self.signal_name = signal.Signals(signum).name
        super().__init__(self.signal_name)


@contextlib.contextmanager
def interrupt_guard() -> Iterator[None]:
    """Translate ``SIGINT`` and ``SIGTERM`` into :class:`SmokeInterrupted`.

    Default ``SIGTERM`` handling terminates Python immediately without running
    ``finally`` or ledger-flush blocks. Installing a main-thread handler that
    masks subsequent signals during unwind and raises :class:`SmokeInterrupted`
    ensures ledgers persist cleanly and previous handlers are restored on exit.
    Safe to enter from non-main threads, where signal installation is skipped.

    :yields: Control while signal handlers are active.
    :ytype: None
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    signals = (signal.SIGINT, signal.SIGTERM)
    previous = {sig: signal.getsignal(sig) for sig in signals}

    def _handle(signum: int, _frame: Optional[FrameType]) -> None:
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        raise SmokeInterrupted(signum)

    for sig in signals:
        signal.signal(sig, _handle)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler if handler is not None else signal.SIG_DFL)


def _is_deterministic_client_rejection(exc: SmokeError) -> bool:
    """Return whether ``exc`` proves a ``POST`` created nothing on the provider.

    Deterministic 4xx responses (excluding 408 Request Timeout) guarantee the
    provider rejected the creation request, so clearing ``pending_create`` keeps
    partial-create ledgers cleanable instead of wedging them permanently.

    :param exc: Smoke failure raised during a provider creation request.
    :returns: ``True`` for 4xx HTTP statuses other than 408; ``False`` otherwise.
    """
    return (
        exc.status_code is not None
        and 400 <= exc.status_code < 500
        and exc.status_code != int(HTTPStatus.REQUEST_TIMEOUT)
    )


def _plan_digest(document: Mapping[str, JSONValue]) -> str:
    """Compute the canonical SHA-256 digest of a plan payload.

    Binds ``apply`` and ``cleanup`` mutations via ``--confirm-plan`` to the
    exact targets and parameters produced by ``--plan`` so plans cannot drift
    silently between preview and execution.

    :param document: Deterministic plan payload without volatile status fields.
    :returns: Lowercase 64-character hexadecimal SHA-256 digest.
    """
    encoded = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def utc_now() -> str:
    """Return the current UTC time in ISO 8601 for ledger timestamps.

    :returns: Timezone-aware timestamp string.
    """
    return datetime.now(UTC).isoformat()


def read_token_file(path: Path) -> str:
    """Read one raw token or ``KEY=value`` pair without reporting the value.

    :param path: Token file the operator filed.
    :returns: Stripped token text.
    :raises SmokeError: If the file is missing, empty or holds more than one pair.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SmokeError("token_file_unreadable", str(path)) from exc
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise SmokeError("token_file_empty", str(path))
    if len(lines) != 1:
        raise SmokeError("token_file_multiline", str(path))
    line = lines[0]
    if "=" in line:
        _, _, value = line.partition("=")
        token = value.strip().strip('"').strip("'")
    else:
        token = line
    if not token:
        raise SmokeError("token_file_empty", str(path))
    if any(char.isspace() for char in token):
        raise SmokeError("token_file_whitespace", str(path))
    return token


def resolve_token(
    explicit_file: Optional[Path],
    variable_names: Sequence[str],
    default_file: Optional[Path],
    environment: Mapping[str, str],
    purpose: str,
) -> tuple[str, str]:
    """Resolve one credential in fixture order: file, environment, default file.

    :param explicit_file: Token file named by the caller; wins when given.
    :param variable_names: Environment variables accepted for this system.
    :param default_file: Filed default consulted last.
    :param environment: Environment mapping, injected for tests.
    :param purpose: System name used in the unresolved error.
    :returns: Token and a reportable source reference; the token is never printed.
    :raises SmokeError: If no source yields a usable token.
    """
    if explicit_file is not None:
        return read_token_file(explicit_file), f"file:{explicit_file.resolve()}"
    for name in variable_names:
        value = environment.get(name)
        if value is not None:
            if not value:
                raise SmokeError(f"{name}_empty")
            return value, f"env:{name}"
    if default_file is not None and default_file.is_file():
        return read_token_file(default_file), f"file:{default_file.resolve()}"
    raise SmokeError(f"{purpose}_token_unresolved")


def sanitize_segment(value: str, label: str) -> str:
    """Normalize one name segment and require the smoke name grammar.

    :param value: Raw phase, case or run identifier.
    :param label: Segment name used in the error.
    :returns: Lowercased segment with underscores folded to dashes.
    :raises SmokeError: If the segment is empty or outside the grammar.
    """
    segment = value.strip().lower().replace("_", "-")
    if not NAME_PATTERN.fullmatch(segment):
        raise SmokeError(
            "name_segment_invalid",
            f"{label}={value!r} must match {NAME_PATTERN.pattern}",
        )
    return segment


def _validate_fixture_name_length(name: str) -> None:
    """Fail closed when a fixture name exceeds GitHub's 100-character limit.

    Each individual segment matches ``NAME_PATTERN`` (up to 64 chars), so their
    combined ``smoke-<phase>-<case>-<run_id>`` name can exceed GitHub's 100-char
    repository limit and fail partway through cross-provider ``apply`` if not
    checked up front.

    :param name: Candidate fixture or renamed repository/project name.
    :raises SmokeError: With ``fixture_name_too_long`` when length exceeds 100.
    """
    if len(name) > MAX_FIXTURE_NAME_LENGTH:
        raise SmokeError(
            "fixture_name_too_long",
            f"{name!r} is {len(name)} chars; maximum is {MAX_FIXTURE_NAME_LENGTH}",
        )


def fixture_name(phase: str, case: str, run_id: str) -> str:
    """Build the deterministic fixture name shared by GitHub and GitLab.

    Enforces ``NAME_PATTERN`` per segment and GitHub's 100-character total cap
    before either provider is contacted so ``apply`` cannot create an orphaned
    project on one provider before failing validation on the other.

    :param phase: Phase bucket, e.g. ``ci14``.
    :param case: Smoke case, e.g. ``mirror``.
    :param run_id: Run identifier the caller chose for this fixture set.
    :returns: The ``smoke-<phase>-<case>-<run_id>`` name both systems use.
    :raises SmokeError: If any segment is invalid or total length exceeds 100.
    """  # noqa: DOC502 - sanitize_segment and _validate_fixture_name_length raise SmokeError.
    name = NAME_TEMPLATE.format(
        phase=sanitize_segment(phase, "phase"),
        case=sanitize_segment(case, "case"),
        run_id=sanitize_segment(run_id, "run_id"),
    )
    _validate_fixture_name_length(name)
    return name


def _urlopen(request: urllib.request.Request, timeout_seconds: float) -> object:
    """Open one request; the single seam tests replace with fakes.

    :param request: Prepared urllib request.
    :param timeout_seconds: Per-request timeout.
    :returns: The provider response object.
    """
    return urllib.request.urlopen(request, timeout=timeout_seconds)


@dataclass(frozen=True, slots=True)
class ApiResponse:
    """One REST response with the headers the smoke evidence needs.

    .. attribute :: status
        :type: int

        HTTP response status code.

    .. attribute :: body
        :type: JSONValue

        Decoded JSON body, or ``None`` when the response payload is empty.

    .. attribute :: headers
        :type: Mapping[str, str]

        Lowercased HTTP response headers.
    """

    status: int
    body: JSONValue
    headers: Mapping[str, str]


class RestClient:
    """Minimal JSON REST transport with the error mapping smoke steps share."""

    def __init__(
        self,
        base_url: str,
        headers: Mapping[str, str],
        timeout_seconds: float = 30.0,
    ) -> None:
        """Pin the base URL, default headers and timeout.

        :param base_url: Scheme and authority, without a trailing slash.
        :param headers: Headers sent on every request, including authorization.
        :param timeout_seconds: Per-request timeout.
        """
        self._base_url = base_url.rstrip("/")
        self._headers = dict(headers)
        self._timeout = timeout_seconds

    @property
    def base_url(self) -> str:
        """Return the bound URL without its trailing slash."""
        return self._base_url

    def request(
        self,
        method: str,
        path: str,
        body: Optional[JSONObject] = None,
        expected: Sequence[int] = (HTTPStatus.OK,),
    ) -> ApiResponse:
        """Send one JSON request and check HTTP status before JSON decoding.

        Validating ``status in expected`` prior to ``json.loads`` prevents HTML
        502/503/504 gateway error pages from being misclassified as
        ``response_not_json``, while preserving ``status_code`` on the raised
        ``SmokeError`` for deterministic-rejection triage.

        :param method: HTTP method name.
        :param path: Absolute path beginning with ``/``.
        :param body: Optional JSON object sent as the request body.
        :param expected: Status codes treated as success.
        :returns: Response with lowercased header names.
        :raises SmokeError: On transport failure, unexpected HTTP status, or
            non-JSON body on an expected status.
        """
        url = f"{self._base_url}{path}"
        data: Optional[bytes] = None
        headers = dict(self._headers)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _urlopen(request, self._timeout) as response:
                payload = response.read()
                status = response.status
                response_headers = {k.lower(): v for k, v in response.headers.items()}
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            status = exc.code
            response_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        except urllib.error.URLError as exc:
            raise SmokeError(
                "transport_failed", f"{method} {path}: {exc.reason}"
            ) from exc
        if status not in expected:
            message = _extract_error_message(payload)
            raise SmokeError(
                f"unexpected_status_{status}",
                f"{method} {path}: {message or 'no provider message'}",
                status_code=status,
            )
        parsed: JSONValue = None
        if payload:
            try:
                parsed = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise SmokeError(
                    "response_not_json", f"{method} {path}", status_code=status
                ) from exc
        return ApiResponse(status, parsed, response_headers)


def _extract_error_message(payload: bytes) -> str:
    """Best-effort extract a provider JSON ``message`` string from an error body.

    Gracefully returns ``""`` for HTML gateway error pages or non-UTF-8 payloads
    so ``RestClient.request`` still surfaces the HTTP status code.

    :param payload: Raw HTTP error response bytes.
    :returns: Provider error message string if present and JSON, else ``""``.
    """
    if not payload:
        return ""
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    if isinstance(parsed, Mapping):
        raw = parsed.get("message")
        if isinstance(raw, str):
            return raw
    return ""


def encode_path(value: str, *, safe: str = "") -> str:
    """URL-encode one provider path parameter with explicit slash handling.

    GitLab REST endpoints require nested subgroup and project path segments
    (e.g. ``parent/subgroup/project``) to encode ``/`` as ``%2F`` (``safe=""``),
    whereas GitHub ``/repos/{owner}/{repo}`` routes require literal ``/``
    (``safe="/"``).

    :param value: Raw path, e.g. ``parent/subgroup`` or ``owner/repo``.
    :param safe: Characters preserved unencoded; use ``"/"`` for GitHub
        ``/repos/{owner}/{repo}`` routes and ``""`` for GitLab URL-encoded paths.
    :returns: URL-encoded path string.
    """
    return urllib.parse.quote(value, safe=safe)


def _record_identifier(record: JSONValue) -> int:
    """Extract the numeric native ID a provider record must carry.

    :param record: Provider object decoded from JSON.
    :returns: Positive integer ID.
    :raises SmokeError: If the ID is missing or not a positive integer.
    """
    if not isinstance(record, Mapping):
        raise SmokeError("record_not_object")
    raw = record.get("id")
    if type(raw) is not int or raw <= 0:
        raise SmokeError("record_id_invalid", str(raw))
    return raw


class GitHubSmoke:
    """Identity-guarded GitHub repository lifecycle for smoke fixtures."""

    def __init__(
        self,
        client: RestClient,
        owner: str,
        credential_source: str = "unknown",
        token_kind: str = TOKEN_KIND_UNKNOWN,
    ) -> None:
        """Pin the authenticated client, owner and credential provenance.

        :param client: REST client already carrying the GitHub credential.
        :param owner: Repository owner the fixtures are created under.
        :param credential_source: Reportable reference from token resolution.
        :param token_kind: Classified token kind; the token value stays private.
        """
        self._client = client
        self._owner = owner
        self._credential_source = credential_source
        self._token_kind = token_kind
        self._identity: Optional[JSONObject] = None
        self._scopes: tuple[str, ...] = ()

    def identity(self) -> JSONObject:
        """Read and cache the authenticated GitHub user.

        :returns: The ``/user`` record; never holds credential material.
        :raises SmokeError: If the ``/user`` payload is not a JSON object.
        """
        if self._identity is None:
            response = self._client.request("GET", "/user")
            if not isinstance(response.body, MutableMapping):
                raise SmokeError("identity_not_object")
            self._identity = dict(response.body)
            raw = response.headers.get("x-oauth-scopes", "")
            self._scopes = tuple(
                scope.strip() for scope in raw.split(",") if scope.strip()
            )
        return self._identity

    def scopes(self) -> tuple[str, ...]:
        """Report the classic token scopes, empty for fine-grained tokens.

        :returns: Sorted unique scope names from the ``/user`` response header.
        """
        self.identity()
        return tuple(sorted(set(self._scopes)))

    def login(self) -> str:
        """Report the authenticated account login.

        :returns: Login of the token owner; the token itself stays private.
        :raises SmokeError: If the authenticated user record lacks a ``login``.
        """
        record = self.identity()
        login = record.get("login")
        if not isinstance(login, str) or not login:
            raise SmokeError("identity_login_missing")
        return login

    def require_owner(self, owner: str) -> None:
        """Check that GitHub creates fixtures under the selected owner.

        :param owner: Requested repository owner.
        :raises SmokeError: The authenticated login differs from the selected owner.
        """
        if (
            owner.casefold() != self._owner.casefold()
            or owner.casefold() != self.login().casefold()
        ):
            raise SmokeError(REASON_GITHUB_OWNER_MISMATCH, owner)

    def repository(self, path: str) -> Optional[JSONObject]:
        """Read one repository by ``owner/name``.

        :param path: Full repository path.
        :returns: Repository record, or ``None`` when GitHub answers 404.
        :raises SmokeError: If the API returns an unexpected non-404 status or a
            non-object JSON body.
        """
        encoded = encode_path(path, safe="/")
        try:
            response = self._client.request("GET", f"/repos/{encoded}")
        except SmokeError as exc:
            if exc.reason == f"unexpected_status_{HTTPStatus.NOT_FOUND}":
                return None
            raise
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("repository_not_object", path)
        return dict(response.body)

    def repository_present_by_id(self, repository_id: int) -> bool:
        """Read repository existence by native ID, independent of the name.

        :param repository_id: Numeric GitHub repository ID.
        :returns: Whether the ID still resolves.
        :raises SmokeError: If GitHub answers with an unexpected non-404 status.
        """
        try:
            self._client.request("GET", f"/repositories/{repository_id}")
        except SmokeError as exc:
            if exc.reason == f"unexpected_status_{HTTPStatus.NOT_FOUND}":
                return False
            raise
        return True

    def create_repository(
        self,
        name: str,
        private: bool = True,
        *,
        before_create: Optional[BeforeCreate] = None,
        on_created: Optional[CreationObserver] = None,
        on_rejected: Optional[BeforeCreate] = None,
    ) -> JSONObject:
        """Create one disposable repository and read it back.

        :param name: Repository name for the authenticated owner.
        :param private: Whether the fixture stays private.
        :param before_create: Persist intent immediately before sending the create.
        :param on_created: Record the create response before the read-back.
        :param on_rejected: Clear pending intent when POST is deterministically rejected.
        :returns: The created repository record with its native ID.
        :raises SmokeError: With ``permission_missing`` when the token cannot
            create repositories (fine-grained PAT without Administration write).
        """
        _validate_fixture_name_length(name)
        self.require_owner(self._owner)
        if before_create is not None:
            before_create()
        try:
            response = self._client.request(
                "POST",
                "/user/repos",
                {"name": name, "private": private, "auto_init": False},
                expected=(HTTPStatus.CREATED,),
            )
        except SmokeError as exc:
            if _is_deterministic_client_rejection(exc) and on_rejected is not None:
                on_rejected()
            if exc.reason == f"unexpected_status_{HTTPStatus.FORBIDDEN}":
                raise SmokeError(
                    "permission_missing",
                    "token cannot create repositories; grant Administration: write",
                    status_code=exc.status_code,
                ) from exc
            if exc.reason == f"unexpected_status_{HTTPStatus.UNPROCESSABLE_ENTITY}":
                raise SmokeError(
                    "repository_already_present", name, status_code=exc.status_code
                ) from exc
            raise
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("repository_not_object", name)
        created = dict(response.body)
        if on_created is not None:
            on_created(created)
        path = f"{self._owner}/{name}"
        actual_path = created.get("full_name")
        if (
            not isinstance(actual_path, str)
            or actual_path.casefold() != path.casefold()
        ):
            raise SmokeError("repository_readback_mismatch", path)
        readback = self.repository(path)
        if readback is None or readback.get("id") != created.get("id"):
            raise SmokeError("repository_readback_mismatch", name)
        return created

    def rename_repository(
        self, path: str, new_name: str, expected_id: int
    ) -> JSONObject:
        """Rename one repository after verifying its exact native identity.

        Because repository names can be recreated or squatted after deletion or
        drift, verifying ``expected_id`` and ``full_name`` both before ``PATCH``
        and on the returned record prevents mutating an unrelated repository.

        :param path: Current full repository path.
        :param new_name: New repository name segment.
        :param expected_id: Native repository ID that must match before and after rename.
        :returns: The renamed repository record.
        :raises SmokeError: If the repository is absent, exceeds the name limit, or
            identity verification fails before or after the rename.
        """
        _validate_fixture_name_length(new_name)
        current = self.repository(path)
        if current is None:
            raise SmokeError("repository_absent_before_rename", path)
        current_path = current.get("full_name")
        if (
            current.get("id") != expected_id
            or not isinstance(current_path, str)
            or current_path.casefold() != path.casefold()
        ):
            raise SmokeError(REASON_IDENTITY_CHANGED, path)
        owner = current_path.split("/", 1)[0]
        expected_new_path = f"{owner}/{new_name}"
        encoded = encode_path(path, safe="/")
        response = self._client.request(
            "PATCH", f"/repos/{encoded}", {"name": new_name}
        )
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("repository_not_object", path)
        renamed = dict(response.body)
        renamed_path = renamed.get("full_name")
        if (
            renamed.get("id") != expected_id
            or not isinstance(renamed_path, str)
            or renamed_path.casefold() != expected_new_path.casefold()
        ):
            raise SmokeError(REASON_IDENTITY_CHANGED, path)
        return renamed

    def delete_repository(self, path: str, expected_id: int) -> JSONObject:
        """Delete one repository after re-reading and matching its exact ID.

        The repository is re-read by path; a missing object or any ID mismatch
        aborts with ``identity_changed`` and deletes nothing. After the delete
        the absence is verified by path and by native ID, then repeated once.

        :param path: Full repository path recorded in the ledger.
        :param expected_id: Native ID the run created.
        :returns: Cleanup evidence with statuses for the ledger.
        :raises SmokeError: If the repository is absent before delete, its native
            ID or path drifted, or deletion/absence verification fails.
        """
        current = self.repository(path)
        if current is None:
            raise SmokeError("repository_absent_before_delete", path)
        current_path = current.get("full_name")
        if (
            current.get("id") != expected_id
            or not isinstance(current_path, str)
            or current_path.casefold() != path.casefold()
        ):
            raise SmokeError(REASON_IDENTITY_CHANGED, path)
        self._client.request(
            "DELETE",
            f"/repos/{encode_path(path, safe='/')}",
            expected=(HTTPStatus.NO_CONTENT,),
        )
        return {
            "http_status": int(HTTPStatus.NO_CONTENT),
            **self.verify_absence(path, expected_id),
            "mutated": True,
        }

    def verify_absence(self, path: str, expected_id: int) -> JSONObject:
        """Independently verify path and ID absence twice.

        :param path: Ledger repository path.
        :param expected_id: Native repository ID.
        :returns: Verified absence evidence.
        :raises SmokeError: Either selector still resolves.
        """
        for _ in range(2):
            absent_by_path = self.repository(path) is None
            absent_by_id = not self.repository_present_by_id(expected_id)
            if not (absent_by_path and absent_by_id):
                raise SmokeError("repository_absence_unproven", path)
        return {
            "path": path,
            "repository_id": expected_id,
            "absent_by_path": True,
            "absent_by_id": True,
        }


class GitLabSmoke:
    """Identity-guarded GitLab group and project lifecycle for smoke fixtures."""

    def __init__(self, client: RestClient) -> None:
        """Pin the authenticated client for one GitLab base URL.

        :param client: REST client already carrying the GitLab credential.
        """
        self._client = client
        self._server = self._validated_server(client.base_url)

    @staticmethod
    def _validated_server(url: str) -> str:
        """Validate the URL before storing it as a ledger authority.

        :param url: Configured GitLab base URL, including any relative root.
        :returns: The exact credential-free base URL used for requests.
        :raises SmokeError: The URL is invalid or contains private components.
        """
        try:
            parsed = urllib.parse.urlsplit(url)
            valid = (
                parsed.scheme in {"http", "https"}
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and not parsed.fragment
                and not parsed.query
            )
        except ValueError:
            valid = False
        if not valid:
            raise SmokeError("gitlab_server_invalid")
        return url

    @property
    def server(self) -> str:
        """Return the GitLab server this client is bound to."""
        return self._server

    def identity(self) -> JSONObject:
        """Read the authenticated GitLab user.

        :returns: The ``/user`` record; never holds credential material.
        :raises SmokeError: If the ``/user`` payload is not a JSON object.
        """
        response = self._client.request("GET", "/api/v4/user")
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("identity_not_object")
        return dict(response.body)

    def group(self, full_path: str) -> Optional[JSONObject]:
        """Read one group by its full path.

        Uses ``encode_path(..., safe="")`` so nested subgroup paths (such as
        ``parent/subgroup``) encode ``/`` as ``%2F`` as GitLab's REST API
        requires.

        :param full_path: Group path, e.g. ``ci-skills-smoke`` or ``parent/subgroup``.
        :returns: Group record, or ``None`` when absent.
        :raises SmokeError: If GitLab returns an unexpected non-404 status or a
            non-object JSON body.
        """
        try:
            response = self._client.request(
                "GET", f"/api/v4/groups/{encode_path(full_path, safe='')}"
            )
        except SmokeError as exc:
            if exc.reason == f"unexpected_status_{HTTPStatus.NOT_FOUND}":
                return None
            raise
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("group_not_object", full_path)
        return dict(response.body)

    def ensure_group(
        self,
        name: str,
        full_path: str,
        *,
        before_create: Optional[BeforeCreate] = None,
        on_rejected: Optional[BeforeCreate] = None,
    ) -> tuple[JSONObject, bool]:
        """Return the smoke group, creating it only when absent.

        :param name: Group display name.
        :param full_path: Group path to create or read.
        :param before_create: Persist intent immediately before sending the create.
        :param on_rejected: Clear pending intent when POST is deterministically rejected.
        :returns: Group record and whether this call created it.
        :raises SmokeError: If group creation is forbidden, returns an unexpected
            status, or yields a non-object body.
        """
        existing = self.group(full_path)
        if existing is not None:
            return existing, False
        if before_create is not None:
            before_create()
        try:
            response = self._client.request(
                "POST",
                "/api/v4/groups",
                {"name": name, "path": full_path, "visibility": "private"},
                expected=(HTTPStatus.CREATED,),
            )
        except SmokeError as exc:
            if _is_deterministic_client_rejection(exc) and on_rejected is not None:
                on_rejected()
            if exc.reason == f"unexpected_status_{HTTPStatus.FORBIDDEN}":
                raise SmokeError(
                    "permission_missing",
                    f"token cannot create group {full_path}; grant group creation "
                    "or pass --group under an existing namespace",
                    status_code=exc.status_code,
                ) from exc
            raise
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("group_not_object", full_path)
        return dict(response.body), True

    def project(self, full_path: str) -> Optional[JSONObject]:
        """Read one project by its full path.

        Uses ``encode_path(..., safe="")`` so projects under nested subgroups
        resolve unambiguously through ``/api/v4/projects/{encoded}``.

        :param full_path: Project path with namespace.
        :returns: Project record, or ``None`` when absent.
        :raises SmokeError: If GitLab returns an unexpected non-404 status or a
            non-object JSON body.
        """
        encoded = encode_path(full_path, safe="")
        try:
            response = self._client.request("GET", f"/api/v4/projects/{encoded}")
        except SmokeError as exc:
            if exc.reason == f"unexpected_status_{HTTPStatus.NOT_FOUND}":
                return None
            raise
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("project_not_object", full_path)
        return dict(response.body)

    def create_project(
        self,
        group_id: int,
        name: str,
        *,
        before_create: Optional[BeforeCreate] = None,
        on_created: Optional[CreationObserver] = None,
        on_rejected: Optional[BeforeCreate] = None,
    ) -> JSONObject:
        """Create one disposable project inside the smoke group and read it back.

        :param group_id: Native group ID the project is created under.
        :param name: Project name; GitLab derives the path from it.
        :param before_create: Persist intent immediately before sending the create.
        :param on_created: Record the create response before the read-back.
        :param on_rejected: Clear pending intent when POST is deterministically rejected.
        :returns: The created project record with its native ID.
        :raises SmokeError: If name length exceeds 100, creation is forbidden or
            fails, or read-back does not match the created project ID.
        """
        _validate_fixture_name_length(name)
        if before_create is not None:
            before_create()
        try:
            response = self._client.request(
                "POST",
                "/api/v4/projects",
                {
                    "name": name,
                    "namespace_id": group_id,
                    "visibility": "private",
                    "initialize": False,
                },
                expected=(HTTPStatus.CREATED,),
            )
        except SmokeError as exc:
            if _is_deterministic_client_rejection(exc) and on_rejected is not None:
                on_rejected()
            if exc.reason == f"unexpected_status_{HTTPStatus.FORBIDDEN}":
                raise SmokeError(
                    "permission_missing",
                    "token cannot create projects in the smoke group",
                    status_code=exc.status_code,
                ) from exc
            raise
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("project_not_object", name)
        created = dict(response.body)
        if on_created is not None:
            on_created(created)
        path_with_namespace = created.get("path_with_namespace")
        if not isinstance(path_with_namespace, str):
            raise SmokeError("project_path_missing", name)
        readback = self.project(path_with_namespace)
        if readback is None or readback.get("id") != created.get("id"):
            raise SmokeError("project_readback_mismatch", name)
        return created

    def rename_project(
        self, full_path: str, new_name: str, expected_id: int
    ) -> JSONObject:
        """Rename one project after verifying its exact native identity.

        Verifies ``expected_id``, path consistency, and absence of a
        ``marked_for_deletion_on`` state before ``PUT`` and re-reads by native
        ID afterward so renamed projects cannot collide with squatted or
        pending-deletion entries.

        :param full_path: Current project path with namespace.
        :param new_name: New project display name.
        :param expected_id: Native project ID that must match before and after rename.
        :returns: The updated project record.
        :raises SmokeError: If the project is absent, exceeds the name limit, or
            identity verification fails before or after the rename.
        """
        _validate_fixture_name_length(new_name)
        current = self._cleanup_project(full_path, expected_id, allow_marked=False)
        if current is None:
            raise SmokeError("project_absent_before_rename", full_path)
        if current.get("marked_for_deletion_on"):
            raise SmokeError(REASON_IDENTITY_CHANGED, full_path)
        response = self._client.request(
            "PUT", f"/api/v4/projects/{expected_id}", {"name": new_name}
        )
        if not isinstance(response.body, MutableMapping):
            raise SmokeError("project_not_object", str(expected_id))
        updated = dict(response.body)
        readback = self.project(str(expected_id))
        if (
            updated.get("id") != expected_id
            or updated.get("name") != new_name
            or readback is None
            or readback.get("id") != expected_id
            or readback.get("name") != new_name
        ):
            raise SmokeError(REASON_IDENTITY_CHANGED, full_path)
        return updated

    def _cleanup_project(
        self, full_path: str, expected_id: int, *, allow_marked: bool
    ) -> Optional[JSONObject]:
        """Read both selectors and verify the exact project before any mutation.

        :param full_path: Ledger project path.
        :param expected_id: Native project ID.
        :param allow_marked: Recognize GitLab's pending-deletion rename.
        :returns: The verified project, or None if both selectors are absent.
        :raises SmokeError: The selectors resolve to inconsistent identities.
        """
        by_path = self.project(full_path)
        by_id = self.project(str(expected_id))
        if by_path is None and by_id is None:
            return None
        if by_path is not None and by_path.get("id") != expected_id:
            raise SmokeError(REASON_IDENTITY_CHANGED, full_path)
        if by_id is None or by_id.get("id") != expected_id:
            raise SmokeError(REASON_IDENTITY_CHANGED, full_path)
        actual_path = by_id.get("path_with_namespace")
        if actual_path == full_path and by_path is not None:
            if by_path.get("path_with_namespace") == full_path:
                return by_id
            raise SmokeError(REASON_IDENTITY_CHANGED, full_path)
        if (
            allow_marked
            and by_id.get("marked_for_deletion_on")
            and isinstance(actual_path, str)
            and actual_path
            in {
                f"{full_path}-deletion_scheduled-{expected_id}",
                f"{full_path}-deleted-{expected_id}",
            }
        ):
            marked = self.project(actual_path)
            if (
                marked is not None
                and marked.get("id") == expected_id
                and marked.get("path_with_namespace") == actual_path
                and marked.get("marked_for_deletion_on")
            ):
                return by_id
        if by_path is None:
            raise SmokeError("project_absence_unproven", full_path)
        raise SmokeError(REASON_IDENTITY_CHANGED, full_path)

    def verify_absence(
        self, full_path: str, expected_id: int, *, deletion_path: Optional[str] = None
    ) -> JSONObject:
        """Independently verify path and ID absence twice.

        :param full_path: Ledger project path.
        :param expected_id: Native project ID.
        :param deletion_path: Provider-generated path observed when marked.
        :returns: Verified absence evidence.
        :raises SmokeError: A selector still resolves.
        """
        paths = (full_path, deletion_path) if deletion_path else (full_path,)
        for _ in range(2):
            absent_paths = [self.project(path) is None for path in paths]
            absent_by_id = self.project(str(expected_id)) is None
            if not (all(absent_paths) and absent_by_id):
                raise SmokeError("project_absence_unproven", full_path)
        evidence: JSONObject = {
            "path": full_path,
            "project_id": expected_id,
            "absent_by_path": True,
            "absent_by_id": True,
        }
        if deletion_path:
            evidence["deletion_path"] = deletion_path
            evidence["absent_by_deletion_path"] = True
        return evidence

    def delete_project(
        self, full_path: str, expected_id: int, *, allow_permanent: bool = False
    ) -> JSONObject:
        """Delete the exact project and verify absence by path and native ID.

        :param full_path: Full project path recorded in the ledger.
        :param expected_id: Native ID the run created.
        :param allow_permanent: Permit final removal of a verified marked project.
        :returns: Cleanup evidence with statuses for the ledger.
        :raises SmokeError: If identity or absence cannot be verified.
        """
        allow_marked = (
            allow_permanent
            and urllib.parse.urlsplit(self.server).hostname != "gitlab.com"
        )
        current = self._cleanup_project(
            full_path, expected_id, allow_marked=allow_marked
        )
        if current is None:
            raise SmokeError("project_absent_before_delete", full_path)
        endpoint = f"/api/v4/projects/{expected_id}"
        if not current.get("marked_for_deletion_on"):
            self._client.request("DELETE", endpoint, expected=(HTTPStatus.ACCEPTED,))
        permanent = False
        deletion_path: Optional[str] = None
        deadline = time.monotonic() + PROJECT_DELETE_POLL_SECONDS
        while time.monotonic() < deadline:
            current = (
                None
                if permanent
                else self._cleanup_project(
                    full_path, expected_id, allow_marked=allow_marked
                )
            )
            if current is None:
                try:
                    absence = self.verify_absence(
                        full_path, expected_id, deletion_path=deletion_path
                    )
                except SmokeError as exc:
                    if not permanent or exc.reason != "project_absence_unproven":
                        raise
                else:
                    return {
                        "http_status": int(HTTPStatus.ACCEPTED),
                        **absence,
                        "permanently_removed": permanent,
                        "mutated": True,
                    }
            elif allow_marked and current.get("marked_for_deletion_on"):
                native_path = str(current["path_with_namespace"])
                if native_path != full_path:
                    deletion_path = native_path
                query = urllib.parse.urlencode(
                    {"permanently_remove": "true", "full_path": native_path}
                )
                self._client.request(
                    "DELETE", f"{endpoint}?{query}", expected=(HTTPStatus.ACCEPTED,)
                )
                permanent = True
            time.sleep(PROJECT_DELETE_POLL_INTERVAL)
        raise SmokeError("project_absence_unproven", full_path)


def classify_github_token(token: str) -> str:
    """Classify one GitHub token from its prefix, never reporting the value.

    :param token: Resolved credential; only its scheme prefix is inspected.
    :returns: One of the ``TOKEN_KIND_*`` labels.
    """
    if token.startswith(TOKEN_KIND_FINE_PREFIX):
        return TOKEN_KIND_FINE_GRAINED
    if token.startswith(TOKEN_KIND_OAUTH_PREFIX):
        return TOKEN_KIND_OAUTH
    if token.startswith(TOKEN_KIND_CLASSIC_PREFIX):
        return TOKEN_KIND_CLASSIC_PAT
    return TOKEN_KIND_UNKNOWN


def create_fine_grained(github: GitHubSmoke) -> JSONObject:
    """Bind and verify the filed fine-grained PAT without exposing it.

    PAT-manage mode: GitHub offers no API to create or edit PATs, so the operator
    creates the token on the web and files it; this verb proves what was filed is
    usable. Classic tokens additionally report their OAuth scopes; fine-grained
    tokens report their kind only, because GitHub publishes no scope header for
    them and their permissions are not API-readable.

    :param github: Client carrying the filed credential.
    :returns: Credential report: login, source, token kind and classic scopes.
    """
    report: JSONObject = {
        "login": github.login(),
        "credential_source": github._credential_source,
        "token_kind": github._token_kind,
        "classic_scopes": list(github.scopes()),
        "reachable": True,
    }
    return report


def attach_fine_grained_to_repo(github: GitHubSmoke, path: str) -> JSONObject:
    """Verify the filed PAT reaches one repository (PAT-manage attach).

    A fine-grained PAT with all-repository access needs no per-repository
    attachment, so this verb verifies reachability instead of mutating access.

    :param github: Client carrying the filed credential.
    :param path: Full repository path to check.
    :returns: Attachment report with presence and the repository ID when found.
    """
    repository = github.repository(path)
    report: JSONObject = {
        "path": path,
        "present": repository is not None,
        "repository_id": repository.get("id") if repository else None,
        "operation": "verify",
        "mutated": False,
    }
    return report


def detach_fine_grained_to_repo(github: GitHubSmoke, path: str) -> JSONObject:
    """Document the PAT-manage no-op detach.

    Personal access tokens have no per-repository attachment to remove; only the
    GitHub App mode this tool may grow into would implement a real detach.

    :param github: Client carrying the filed credential.
    :param path: Full repository path the caller asked to detach from.
    :returns: No-op report naming the reason.
    """
    _ = github
    return {
        "path": path,
        "operation": "not_applicable_pat_mode",
        "mutated": False,
    }


def create_test_github_repo(
    github: GitHubSmoke,
    owner: str,
    name: str,
    *,
    before_create: Optional[BeforeCreate] = None,
    on_created: Optional[CreationObserver] = None,
    on_rejected: Optional[BeforeCreate] = None,
) -> JSONObject:
    """Create the disposable GitHub repository for one smoke run.

    :param github: Client carrying the GitHub credential.
    :param owner: Repository owner, recorded for the ledger.
    :param name: Deterministic fixture name.
    :param before_create: Persist fixture creation intent before its provider request.
    :param on_created: Persist the ownership record before provider read-back.
    :param on_rejected: Clear pending intent when POST is deterministically rejected.
    :returns: Created object record for the ledger.
    """

    github.require_owner(owner)

    def ownership(created: JSONObject) -> JSONObject:
        return {
            "system": GITHUB_SYSTEM,
            "kind": REPOSITORY_KIND,
            "id": _record_identifier(created),
            "name": name,
            "path": created.get("full_name") or f"{owner}/{name}",
            "created": True,
        }

    def observe(created: JSONObject) -> None:
        if on_created is not None:
            on_created(ownership(created))

    return ownership(
        github.create_repository(
            name,
            before_create=before_create,
            on_created=observe,
            on_rejected=on_rejected,
        )
    )


def create_test_gitlab_repo(
    gitlab: GitLabSmoke,
    group_full_path: str,
    name: str,
    *,
    before_create: Optional[BeforeCreate] = None,
    on_created: Optional[CreationObserver] = None,
    on_rejected: Optional[BeforeCreate] = None,
    before_group_create: Optional[BeforeCreate] = None,
    on_group_created: Optional[CreationObserver] = None,
    on_group_rejected: Optional[BeforeCreate] = None,
) -> tuple[JSONObject, JSONObject]:
    """Create the disposable GitLab project for one smoke run.

    :param gitlab: Client carrying the GitLab credential.
    :param group_full_path: Smoke group the project lives under.
    :param name: Deterministic fixture name.
    :param before_create: Persist fixture creation intent before its provider request.
    :param on_created: Persist the project ownership record before read-back.
    :param on_rejected: Clear pending intent when project POST is rejected.
    :param before_group_create: Persist group creation intent before its provider request.
    :param on_group_created: Persist a newly created infrastructure group's ID.
    :param on_group_rejected: Clear pending intent when group POST is rejected.
    :returns: Created object record and the group record (created or existing).
    """
    group, group_created = gitlab.ensure_group(
        group_full_path,
        group_full_path,
        before_create=before_group_create,
        on_rejected=on_group_rejected,
    )
    group_id = _record_identifier(group)
    if group_created and on_group_created is not None:
        on_group_created({"id": group_id, "path": group_full_path})

    def ownership(created: JSONObject) -> JSONObject:
        path = created.get("path_with_namespace")
        return {
            "system": GITLAB_SYSTEM,
            "kind": PROJECT_KIND,
            "id": _record_identifier(created),
            "name": name,
            "path": path if isinstance(path, str) else f"{group_full_path}/{name}",
            "created": True,
            "group_id": group_id,
            "group_path": group_full_path,
            "group_created": group_created,
        }

    def observe(created: JSONObject) -> None:
        if on_created is not None:
            on_created(ownership(created))

    return ownership(
        gitlab.create_project(
            group_id,
            name,
            before_create=before_create,
            on_created=observe,
            on_rejected=on_rejected,
        )
    ), group


@dataclass
class SmokeLedger:
    """JSON ledger binding one apply run to the objects it created.

    Persists ``github_owner``, ``gitlab_server``, ``pending_create``, and exact
    native IDs atomically so crashes, ``SIGTERM``, or credential changes never
    orphan fixtures or allow cross-owner deletions.

    .. attribute :: run_id
        :type: str

        Run identifier isolating this fixture set and ledger file.

    .. attribute :: phase
        :type: str

        Normalized phase segment used in the fixture name.

    .. attribute :: case
        :type: str

        Normalized smoke case segment used in the fixture name.

    .. attribute :: name
        :type: str

        Deterministic ``smoke-<phase>-<case>-<run_id>`` fixture name.

    .. attribute :: objects
        :type: MutableMapping[str, JSONObject]

        Created provider object records keyed by system (``github``, ``gitlab``).

    .. attribute :: status
        :type: str

        Ledger lifecycle state (``open`` or ``closed``).

    .. attribute :: created_at
        :type: str

        ISO 8601 UTC timestamp when the ledger was created.

    .. attribute :: closed_at
        :type: Optional[str]

        ISO 8601 UTC timestamp when cleanup closed the ledger, or ``None``.

    .. attribute :: cleanup
        :type: MutableMapping[str, JSONObject]

        Per-system cleanup and repeat-absence verification evidence.

    .. attribute :: github_owner
        :type: Optional[str]

        GitHub owner login bound at apply time for offline cleanup checks.

    .. attribute :: gitlab_server
        :type: Optional[str]

        Credential-free GitLab base URL bound at apply time.

    .. attribute :: gitlab_group
        :type: Optional[JSONObject]

        Created smoke group record when apply created the namespace, else ``None``.

    .. attribute :: pending_create
        :type: Optional[str]

        System/kind currently in flight during ``POST`` creation, or ``None``.

    .. attribute :: cleanup_action
        :type: Optional[str]

        Final cleanup outcome token (``APPLIED`` or ``NO_OP``), or ``None``.
    """

    run_id: str
    phase: str
    case: str
    name: str
    objects: MutableMapping[str, JSONObject] = field(default_factory=dict)
    status: str = LEDGER_STATUS_OPEN
    created_at: str = field(default_factory=utc_now)
    closed_at: Optional[str] = None
    cleanup: MutableMapping[str, JSONObject] = field(default_factory=dict)
    github_owner: Optional[str] = None
    gitlab_server: Optional[str] = None
    gitlab_group: Optional[JSONObject] = None
    pending_create: Optional[str] = None
    cleanup_action: Optional[str] = None

    def to_json(self) -> JSONObject:
        """Serialize the ledger in its on-disk shape.

        :returns: JSON object matching the smoke ledger shape.
        """
        document: JSONObject = {
            "schema_version": SCHEMA_VERSION,
            "kind": LEDGER_KIND,
            "run_id": self.run_id,
            "phase": self.phase,
            "case": self.case,
            "name": self.name,
            "status": self.status,
            "created_at": self.created_at,
            "closed_at": self.closed_at,
            "objects": dict(self.objects),
            "cleanup": dict(self.cleanup),
            "github_owner": self.github_owner,
            "gitlab_server": self.gitlab_server,
            "gitlab_group": self.gitlab_group,
            "pending_create": self.pending_create,
            "cleanup_action": self.cleanup_action,
        }
        return document

    @classmethod
    def from_json(cls, document: Mapping[str, JSONValue]) -> SmokeLedger:
        """Parse one ledger document written by :meth:`to_json`.

        :param document: Decoded ledger JSON.
        :returns: The ledger value object.
        :raises SmokeError: If a required field is missing or mistyped.
        """
        try:
            run_id = str(document["run_id"])
            phase = str(document["phase"])
            case = str(document["case"])
            name = str(document["name"])
            status = str(document["status"])
            created_at = str(document["created_at"])
            raw_objects = document["objects"]
        except (KeyError, TypeError) as exc:
            raise SmokeError("ledger_invalid", str(exc)) from exc
        if not isinstance(raw_objects, Mapping):
            raise SmokeError("ledger_invalid", "objects")
        objects: MutableMapping[str, JSONObject] = {}
        for key, value in raw_objects.items():
            if not isinstance(value, MutableMapping):
                raise SmokeError("ledger_invalid", f"objects.{key}")
            objects[str(key)] = dict(value)
        github_owner = document.get("github_owner")
        if github_owner is not None and not isinstance(github_owner, str):
            raise SmokeError("ledger_invalid", "github_owner")
        server = document.get("gitlab_server")
        group = document.get("gitlab_group")
        if server is not None and not isinstance(server, str):
            raise SmokeError("ledger_invalid", "gitlab_server")
        if group is not None and not isinstance(group, Mapping):
            raise SmokeError("ledger_invalid", "gitlab_group")
        pending = document.get("pending_create")
        if pending is not None and pending not in (
            GITHUB_SYSTEM,
            GITLAB_SYSTEM,
            GROUP_KIND,
        ):
            raise SmokeError("ledger_invalid", "pending_create")
        cleanup_action = document.get("cleanup_action")
        if cleanup_action is not None and not isinstance(cleanup_action, str):
            raise SmokeError("ledger_invalid", "cleanup_action")
        ledger = cls(
            run_id=run_id,
            phase=phase,
            case=case,
            name=name,
            objects=objects,
            status=status,
            created_at=created_at,
            github_owner=github_owner,
            gitlab_server=server,
            gitlab_group=dict(group) if group is not None else None,
            pending_create=pending if isinstance(pending, str) else None,
            cleanup_action=cleanup_action,
        )
        closed = document.get("closed_at")
        ledger.closed_at = str(closed) if closed is not None else None
        raw_cleanup = document.get("cleanup")
        if isinstance(raw_cleanup, Mapping):
            for key, value in raw_cleanup.items():
                if isinstance(value, MutableMapping):
                    ledger.cleanup[str(key)] = dict(value)
        return ledger

    @staticmethod
    def path_for(state_dir: Path, run_id: str) -> Path:
        """Return the ledger file for one run identifier.

        :param state_dir: Directory that holds smoke ledgers.
        :param run_id: Run identifier the ledger belongs to.
        :returns: Deterministic ledger path.
        """
        return state_dir / f"{sanitize_segment(run_id, 'run_id')}.json"

    def write(self, state_dir: Path) -> Path:
        """Replace the ledger atomically after syncing its contents to disk.

        Uses ``atomic_io.write_json_atomic(..., overwrite=True)`` so a crash or
        ``SIGTERM`` during incremental ``pending_create``/``cleanup`` updates
        never truncates the existing on-disk ledger.

        :param state_dir: Directory that holds smoke ledgers.
        :returns: The ledger path written.
        :raises SmokeError: The ledger cannot be saved.
        """
        path = self.path_for(state_dir, self.run_id)
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            write_json_atomic(path, self.to_json(), overwrite=True)
        except (OSError, TypeError, ValueError) as exc:
            raise SmokeError("ledger_write_failed", str(path)) from exc
        return path

    @classmethod
    def read(cls, state_dir: Path, run_id: str) -> SmokeLedger:
        """Read one ledger, requiring it to exist.

        :param state_dir: Directory that holds smoke ledgers.
        :param run_id: Run identifier to read.
        :returns: The parsed ledger.
        :raises SmokeError: If the ledger is missing or malformed.
        """
        path = cls.path_for(state_dir, run_id)
        if not path.is_file():
            raise SmokeError("ledger_missing", str(path))
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SmokeError("ledger_unreadable", str(path)) from exc
        if not isinstance(document, Mapping):
            raise SmokeError("ledger_invalid", "root")
        return cls.from_json(document)


@contextmanager
def _locked_run(state_dir: Path, run_id: str) -> Iterator[Path]:
    """Serialize local mutations for one canonical ledger path.

    :param state_dir: Directory for ownership ledgers and their private locks.
    :param run_id: Identifier normalized the same way as its ledger filename.
    :yields: Canonical state directory while the run lock is held.
    :raises SmokeError: If the run lock cannot be acquired safely.
    """
    from lib.python.core.cli_api import APIError
    from lib.python.core.resource_guard import locked_resource

    try:
        directory = state_dir.expanduser().resolve()
        identity = ("live-smoke", sanitize_segment(run_id, "run_id"))
        with locked_resource(directory / ".locks", identity):
            yield directory
    except APIError as exc:
        raise SmokeError(exc.reason) from exc
    except OSError as exc:
        raise SmokeError("run_lock_io_error", str(state_dir)) from exc


def _require_confirmed_plan(
    expected_digest: str, confirm_plan: Optional[str], run_id: str, action: str
) -> None:
    """Enforce exact ``--confirm-plan`` SHA-256 binding before mutating providers.

    Requiring ``confirm_plan == expected_digest`` guarantees operators previewed
    and confirmed the exact target plan rather than mutating with stale or
    arbitrary parameters.

    :param expected_digest: Canonical SHA-256 digest of the computed plan body.
    :param confirm_plan: Caller-supplied confirmation digest.
    :param run_id: Run identifier reported in mismatch diagnostics.
    :param action: Lifecycle action name (``apply`` or ``cleanup``).
    :raises SmokeError: If ``confirm_plan`` is missing or differs from ``expected_digest``.
    """
    if not confirm_plan:
        raise SmokeError(
            REASON_CONFIRM_PLAN_REQUIRED, f"{action} requires confirm_plan"
        )
    if confirm_plan != expected_digest:
        raise SmokeError(REASON_CONFIRM_PLAN_MISMATCH, run_id)


def _repeat_delete_record(repeat_absence: Mapping[str, JSONValue]) -> JSONObject:
    """Build the canonical idempotent repeat-delete NO_OP verification record.

    :param repeat_absence: Absence evidence returned by ``verify_absence``.
    :returns: Structured repeat-delete record with ``mutated=False``.
    """
    return {
        "action": ACTION_NO_OP,
        "mutated": False,
        "absent_by_path": bool(repeat_absence.get("absent_by_path")),
        "absent_by_id": bool(repeat_absence.get("absent_by_id")),
    }


class LiveSmoke:
    """Plan, create and remove one deterministic fixture set for a smoke case.

    One instance binds both provider lifecycles for one run. ``plan`` is pure and
    needs no reachable provider. ``apply`` enforces the inventory stop rule: if
    either fixture name is already present on its provider, nothing is created
    and the run aborts. ``cleanup`` removes exactly the ledger objects after
    re-checking their native IDs, and repeats the absence read-back.
    """

    def __init__(
        self,
        github: GitHubSmoke,
        gitlab: GitLabSmoke,
        owner: str,
        group_path: str,
    ) -> None:
        """Pin both provider lifecycles and the allocation identities.

        :param github: GitHub lifecycle bound to the smoke owner.
        :param gitlab: GitLab lifecycle bound to the smoke group.
        :param owner: GitHub owner the repositories are created under.
        :param group_path: GitLab group path the projects are created under.
        """
        self._github = github
        self._gitlab = gitlab
        self._owner = owner
        self._group_path = group_path

    def plan(self, phase: str, case: str, run_id: str) -> JSONObject:
        """Describe the fixture set and its ``plan_digest`` without provider I/O.

        Validates segment syntax and GitHub's 100-character length limit offline
        and hashes the deterministic plan body into ``plan_digest`` so
        ``apply`` can bind mutations to the previewed plan.

        :param phase: Phase bucket, e.g. ``ci14``.
        :param case: Smoke case, e.g. ``mirror``.
        :param run_id: Run identifier; empty prints the naming template.
        :returns: Plan document with deterministic names, object kinds, and ``plan_digest``.
        """
        phase_seg = sanitize_segment(phase, "phase")
        case_seg = sanitize_segment(case, "case")
        if run_id:
            name = fixture_name(phase_seg, case_seg, run_id)
            resolved_run_id = run_id
        else:
            _validate_fixture_name_length(
                NAME_TEMPLATE.format(phase=phase_seg, case=case_seg, run_id="x")
            )
            name = NAME_TEMPLATE.format(
                phase=phase_seg, case=case_seg, run_id="<run_id>"
            )
            resolved_run_id = "<run_id>"
        plan_body: JSONObject = {
            "schema_version": SCHEMA_VERSION,
            "kind": PLAN_KIND,
            "operation": "apply",
            "name": name,
            "phase": phase_seg,
            "case": case_seg,
            "run_id": resolved_run_id,
            "github_owner": self._owner,
            "gitlab_server": self._gitlab.server,
            "mutated": False,
            "objects": [
                {
                    "system": GITHUB_SYSTEM,
                    "kind": REPOSITORY_KIND,
                    "path": f"{self._owner}/{name}",
                },
                {
                    "system": GITLAB_SYSTEM,
                    "kind": PROJECT_KIND,
                    "path": f"{self._group_path}/{name}",
                },
            ],
            "group": {
                "system": GITLAB_SYSTEM,
                "kind": GROUP_KIND,
                "path": self._group_path,
                "created_by_apply": "when absent",
            },
            "protected_survivors": [
                {
                    "system": GITLAB_SYSTEM,
                    "kind": GROUP_KIND,
                    "path": self._group_path,
                }
            ],
            "cleanup_policy": "delete_same_run_native_ids_only",
        }
        return {
            **plan_body,
            "status": STATUS_PLANNED,
            "plan_digest": _plan_digest(plan_body),
        }

    def _validate_cleanup_ledger(
        self, ledger: SmokeLedger, run_id: str, *, repeat_noop: bool
    ) -> None:
        """Validate local ledger invariants offline before provider calls.

        Checking ledger status, GitLab server, ``github_owner``, unresolved
        ``pending_create``, and non-empty ``objects`` prior to any HTTP request
        prevents cross-owner deletion attempts or fabricating absence proofs for
        empty ledgers.

        :param ledger: Loaded ledger for ``run_id``.
        :param run_id: Run identifier requested for cleanup.
        :param repeat_noop: Allow closed ledgers when re-verifying absence.
        :raises SmokeError: If any ownership, server, status, pending-create, or
            non-empty-ledger invariant fails.
        """
        if repeat_noop:
            if ledger.status not in (LEDGER_STATUS_OPEN, LEDGER_STATUS_CLOSED):
                raise SmokeError("ledger_invalid", "status")
        elif ledger.status != LEDGER_STATUS_OPEN:
            raise SmokeError("run_already_closed", run_id)
        if ledger.gitlab_server != self._gitlab.server:
            raise SmokeError(
                "gitlab_server_mismatch", "select the original GitLab server"
            )
        if (
            not ledger.github_owner
            or ledger.github_owner.casefold() != self._owner.casefold()
        ):
            raise SmokeError(
                REASON_GITHUB_OWNER_MISMATCH,
                ledger.github_owner or "missing",
            )
        if ledger.pending_create is not None:
            raise SmokeError("create_outcome_unknown", ledger.pending_create)
        if not ledger.objects:
            raise SmokeError(REASON_LEDGER_EMPTY, run_id)

    def _cleanup_plan_body(self, ledger: SmokeLedger, *, reconcile: bool) -> JSONObject:
        """Build the canonical deterministic cleanup plan payload.

        Separates the immutable, native-ID-bound deletion targets and
        ``protected_survivors`` from volatile ``observed`` state so
        ``plan_digest`` remains stable across preview and confirmed ``cleanup``.

        :param ledger: Validated smoke ledger.
        :param reconcile: Whether already-absent objects are tolerated on cleanup.
        :returns: Canonical cleanup plan mapping ready for hashing.
        :raises SmokeError: If any ledger object record lacks valid ``id``/``path``/``created``.
        """
        targets: list[JSONObject] = []
        for key in sorted(ledger.objects):
            record = ledger.objects[key]
            system = record.get("system")
            path = record.get("path")
            raw_id = record.get("id")
            if (
                system not in (GITHUB_SYSTEM, GITLAB_SYSTEM)
                or not isinstance(path, str)
                or type(raw_id) is not int
                or record.get("created") is not True
            ):
                raise SmokeError("ledger_invalid", f"objects.{key}")
            targets.append(
                {
                    "key": key,
                    "system": system,
                    "kind": record.get("kind"),
                    "id": raw_id,
                    "path": path,
                }
            )
        protected: list[JSONObject] = []
        if ledger.gitlab_group is not None:
            protected.append(
                {
                    "system": GITLAB_SYSTEM,
                    "kind": GROUP_KIND,
                    "id": ledger.gitlab_group.get("id"),
                    "path": ledger.gitlab_group.get("path"),
                }
            )
        elif self._group_path:
            protected.append(
                {
                    "system": GITLAB_SYSTEM,
                    "kind": GROUP_KIND,
                    "path": self._group_path,
                }
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": CLEANUP_PLAN_KIND,
            "operation": "cleanup",
            "run_id": ledger.run_id,
            "phase": ledger.phase,
            "case": ledger.case,
            "name": ledger.name,
            "github_owner": ledger.github_owner,
            "gitlab_server": ledger.gitlab_server,
            "reconcile": reconcile,
            "mutated": False,
            "targets": targets,
            "protected_survivors": protected,
        }

    def cleanup_plan(
        self,
        state_dir: Path,
        run_id: str,
        *,
        reconcile: bool = False,
        repeat_noop: bool = False,
        observe: bool = True,
    ) -> JSONObject:
        """Build a read-only cleanup plan bound to the ledger's owned native IDs.

        Computes ``plan_digest`` over the deterministic ledger targets so
        operators can verify exact targets and ``protected_survivors`` (the
        smoke group) before confirming ``cleanup --apply``. Optional live
        ``observed`` checks stay outside the hashed plan body so planning works
        both online and offline.

        :param state_dir: Directory that holds smoke ledgers.
        :param run_id: Run identifier whose ledger is inspected.
        :param reconcile: Whether absence during cleanup will be tolerated.
        :param repeat_noop: Allow planning repeat absence verification on a closed ledger.
        :param observe: Read current provider state outside the hashed plan payload.
        :returns: Cleanup plan document with ``plan_digest``.
        :raises SmokeError: If the ledger is missing, invalid, mismatched, or empty.
        """  # noqa: DOC502 - SmokeLedger.read and _validate_cleanup_ledger raise SmokeError.
        ledger = SmokeLedger.read(state_dir, run_id)
        self._validate_cleanup_ledger(ledger, run_id, repeat_noop=repeat_noop)
        plan_body = self._cleanup_plan_body(ledger, reconcile=reconcile)
        digest = _plan_digest(plan_body)
        result: JSONObject = {
            **plan_body,
            "status": STATUS_PLANNED,
            "plan_digest": digest,
        }
        if observe:
            observed: JSONObject = {}
            for key in sorted(ledger.objects):
                record = ledger.objects[key]
                system = record["system"]
                path = str(record["path"])
                if system == GITHUB_SYSTEM:
                    current = self._github.repository(path)
                else:
                    current = self._gitlab.project(path)
                observed[key] = {
                    "present": current is not None,
                    "id": current.get("id") if current is not None else None,
                }
            result["observed"] = observed
        return result

    def apply(
        self,
        phase: str,
        case: str,
        run_id: str,
        state_dir: Path,
        *,
        confirm_plan: Optional[str] = None,
    ) -> SmokeLedger:
        """Create the fixture set, enforcing stop-if-present and plan binding.

        Validates ``confirm_plan`` against ``plan()`` before acquiring the run
        lock or creating any provider resource, so unconfirmed or mismatched
        apply requests fail with zero mutations.

        :param phase: Phase bucket for the fixture name.
        :param case: Smoke case for the fixture name.
        :param run_id: Run identifier for the fixture name and the ledger.
        :param state_dir: Directory that holds smoke ledgers.
        :param confirm_plan: Exact ``plan_digest`` returned by :meth:`plan`.
        :returns: The open ledger recording both created objects.
        :raises SmokeError: If confirmation is missing/mismatched, a ledger for
            ``run_id`` already exists, either fixture is present, or creation fails.
        """  # noqa: DOC502 - _require_confirmed_plan and _apply raise SmokeError.
        expected_digest = str(self.plan(phase, case, run_id)["plan_digest"])
        _require_confirmed_plan(expected_digest, confirm_plan, run_id, "apply")
        with _locked_run(state_dir, run_id) as directory:
            return self._apply(
                phase, case, run_id, directory, confirm_plan=confirm_plan
            )

    def _apply(
        self,
        phase: str,
        case: str,
        run_id: str,
        state_dir: Path,
        *,
        confirm_plan: Optional[str] = None,
    ) -> SmokeLedger:
        """Create a fixture pair while holding the run lock.

        Persists ``pending_create`` before each ``POST`` and clears it only on
        completion or deterministic 4xx client rejections (via ``on_rejected``)
        so ambiguous 408/5xx/network failures preserve recovery evidence while
        deterministic rejections never wedge subsequent cleanup.

        :param phase: Fixture phase.
        :param case: Fixture case.
        :param run_id: Operation ID.
        :param state_dir: Canonical ledger directory.
        :param confirm_plan: Exact ``plan_digest`` returned by :meth:`plan`.
        :returns: The open ledger.
        :raises SmokeError: If a fixture or ledger already exists or creation fails.
        """
        expected_digest = str(self.plan(phase, case, run_id)["plan_digest"])
        _require_confirmed_plan(expected_digest, confirm_plan, run_id, "apply")
        name = fixture_name(phase, case, run_id)
        if SmokeLedger.path_for(state_dir, run_id).is_file():
            raise SmokeError("run_already_open", run_id)
        self._github.require_owner(self._owner)
        github_path = f"{self._owner}/{name}"
        gitlab_path = f"{self._group_path}/{name}"
        if self._github.repository(github_path) is not None:
            raise SmokeError("fixture_already_present", github_path)
        if self._gitlab.project(gitlab_path) is not None:
            raise SmokeError("fixture_already_present", gitlab_path)
        ledger = SmokeLedger(
            run_id=run_id,
            phase=sanitize_segment(phase, "phase"),
            case=sanitize_segment(case, "case"),
            name=name,
            github_owner=self._owner,
            gitlab_server=self._gitlab.server,
        )
        ledger.write(state_dir)

        def record_intent(kind: str) -> None:
            ledger.pending_create = kind
            ledger.write(state_dir)

        def clear_intent() -> None:
            ledger.pending_create = None
            ledger.write(state_dir)

        def record_fixture(record: JSONObject) -> None:
            system = str(record["system"])
            ledger.objects[system] = record
            ledger.pending_create = None
            ledger.write(state_dir)

        def record_group(record: JSONObject) -> None:
            ledger.gitlab_group = record
            ledger.pending_create = None
            ledger.write(state_dir)

        try:
            create_test_github_repo(
                self._github,
                self._owner,
                name,
                before_create=lambda: record_intent(GITHUB_SYSTEM),
                on_created=record_fixture,
                on_rejected=clear_intent,
            )
            create_test_gitlab_repo(
                self._gitlab,
                self._group_path,
                name,
                on_created=record_fixture,
                before_create=lambda: record_intent(GITLAB_SYSTEM),
                on_rejected=clear_intent,
                before_group_create=lambda: record_intent(GROUP_KIND),
                on_group_created=record_group,
                on_group_rejected=clear_intent,
            )
        except (SmokeError, KeyboardInterrupt):
            ledger.write(state_dir)
            raise
        return ledger

    def _verify_object_absence(
        self,
        system: object,
        path: str,
        expected_id: int,
        deletion_path: Optional[str] = None,
    ) -> JSONObject:
        """Verify absence on the owning provider by both path and native ID."""
        if system == GITHUB_SYSTEM:
            return self._github.verify_absence(path, expected_id)
        return self._gitlab.verify_absence(
            path, expected_id, deletion_path=deletion_path
        )

    def cleanup(
        self,
        state_dir: Path,
        run_id: str,
        reconcile: bool = False,
        *,
        confirm_plan: Optional[str] = None,
        repeat_noop: bool = False,
    ) -> SmokeLedger:
        """Delete the ledger objects with identity guards and absence read-back.

        Objects are deleted in ledger key order after verifying owner continuity
        and ``confirm_plan`` against ``cleanup_plan``. Each delete re-reads the
        object and refuses a changed ID. With ``reconcile``, an object that is
        already absent is verified absent and recorded without aborting. With
        ``repeat_noop``, a closed ledger re-verifies absence with zero ``DELETE``
        calls and records ``cleanup_action="NO_OP"``.

        :param state_dir: Directory that holds smoke ledgers.
        :param run_id: Run identifier whose ledger is closed.
        :param reconcile: Tolerate objects already absent instead of aborting.
        :param confirm_plan: Exact ``plan_digest`` returned by :meth:`cleanup_plan`.
        :param repeat_noop: Re-verify absence as ``NO_OP`` on an already-closed ledger.
        :returns: The closed ledger with per-object cleanup evidence.
        :raises SmokeError: If confirmation is missing/mismatched, the ledger is
            missing, already closed, empty, mismatched, an object identity changed,
            or an absence read-back fails.
        """  # noqa: DOC502 - _cleanup raises SmokeError for validation/delete failures.
        with _locked_run(state_dir, run_id) as directory:
            return self._cleanup(
                directory,
                run_id,
                reconcile,
                confirm_plan=confirm_plan,
                repeat_noop=repeat_noop,
            )

    def _cleanup(
        self,
        state_dir: Path,
        run_id: str,
        reconcile: bool,
        *,
        confirm_plan: Optional[str] = None,
        repeat_noop: bool = False,
    ) -> SmokeLedger:
        """Close a verified ledger while holding its run lock.

        Persists per-object cleanup evidence or error diagnostics after every
        step and continues attempting remaining owned objects if one delete
        fails so partial cleanups do not leave the second provider orphaned.

        :param state_dir: Canonical ledger directory.
        :param run_id: Operation ID.
        :param reconcile: Verify prior absences as cleanup evidence.
        :param confirm_plan: Exact ``plan_digest`` returned by :meth:`cleanup_plan`.
        :param repeat_noop: Re-verify absence as ``NO_OP`` on an already-closed ledger.
        :returns: Closed ledger.
        :raises SmokeError: If ownership, confirmation, or absence cannot be verified.
        """
        ledger = SmokeLedger.read(state_dir, run_id)
        self._validate_cleanup_ledger(ledger, run_id, repeat_noop=repeat_noop)
        plan_body = self._cleanup_plan_body(ledger, reconcile=reconcile)
        _require_confirmed_plan(
            _plan_digest(plan_body), confirm_plan, run_id, "cleanup"
        )
        if ledger.github_owner is None:
            raise SmokeError(REASON_GITHUB_OWNER_MISMATCH, "missing")
        self._github.require_owner(ledger.github_owner)
        if repeat_noop and ledger.status == LEDGER_STATUS_CLOSED:
            return self._repeat_closed_cleanup(ledger, state_dir)

        errors: list[SmokeError] = []
        all_already_absent = True
        try:
            for key in sorted(ledger.objects):
                record = ledger.objects[key]
                system = record["system"]
                path = str(record["path"])
                raw_id = int(record["id"])
                try:
                    if system == GITHUB_SYSTEM:
                        evidence = self._github.delete_repository(path, raw_id)
                    else:
                        evidence = self._gitlab.delete_project(
                            path, raw_id, allow_permanent=True
                        )
                    all_already_absent = False
                except SmokeError as exc:
                    if not reconcile or exc.reason not in (
                        "repository_absent_before_delete",
                        "project_absent_before_delete",
                    ):
                        ledger.cleanup[key] = {
                            "mutated": False,
                            "error": exc.reason,
                            "detail": exc.detail,
                        }
                        ledger.write(state_dir)
                        errors.append(exc)
                        continue
                    evidence = {
                        **self._verify_object_absence(system, path, raw_id),
                        "already_absent": True,
                        "mutated": False,
                    }
                deletion_path = (
                    str(evidence["deletion_path"])
                    if evidence.get("deletion_path")
                    else None
                )
                repeat_absence = self._verify_object_absence(
                    system, path, raw_id, deletion_path=deletion_path
                )
                evidence["action"] = (
                    ACTION_NO_OP if evidence.get("already_absent") else ACTION_APPLIED
                )
                evidence["repeat_delete"] = _repeat_delete_record(repeat_absence)
                ledger.cleanup[key] = evidence
                ledger.write(state_dir)
        except KeyboardInterrupt:
            ledger.write(state_dir)
            raise
        if errors:
            raise errors[0]
        ledger.cleanup_action = ACTION_NO_OP if all_already_absent else ACTION_APPLIED
        ledger.status = LEDGER_STATUS_CLOSED
        ledger.closed_at = utc_now()
        ledger.write(state_dir)
        return ledger

    def _repeat_closed_cleanup(
        self, ledger: SmokeLedger, state_dir: Path
    ) -> SmokeLedger:
        """Re-verify absence with zero ``DELETE`` calls on a closed ledger.

        Implements idempotent ``cleanup --repeat`` so re-running cleanup after
        closure proves absence without issuing destructive ``DELETE`` requests.

        :param ledger: Closed smoke ledger whose objects must remain absent.
        :param state_dir: Canonical ledger directory.
        :returns: Updated ledger with ``cleanup_action="NO_OP"``.
        :raises SmokeError: If any object is unexpectedly present again.
        """
        errors: list[SmokeError] = []
        try:
            for key in sorted(ledger.objects):
                record = ledger.objects[key]
                system = record["system"]
                path = str(record["path"])
                raw_id = int(record["id"])
                prior = ledger.cleanup.get(key, {})
                deletion_path = (
                    str(prior["deletion_path"])
                    if isinstance(prior, Mapping) and prior.get("deletion_path")
                    else None
                )
                try:
                    repeat_absence = self._verify_object_absence(
                        system, path, raw_id, deletion_path=deletion_path
                    )
                except SmokeError as exc:
                    errors.append(exc)
                    continue
                existing_entry = dict(prior) if isinstance(prior, Mapping) else {}
                existing_entry["repeat_delete"] = _repeat_delete_record(repeat_absence)
                ledger.cleanup[key] = existing_entry
                ledger.write(state_dir)
        except KeyboardInterrupt:
            ledger.write(state_dir)
            raise
        if errors:
            raise errors[0]
        ledger.cleanup_action = ACTION_NO_OP
        ledger.write(state_dir)
        return ledger
