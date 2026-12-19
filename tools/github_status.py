#!/usr/bin/env python3
"""Publish and read back GitHub commit statuses with bounded transient retries.

Retries only transient network, DNS, timeout, and retryable HTTP errors (408,
429, 5xx) with bounded exponential backoff and jitter. Terminal HTTP responses
(such as 401, 403, 404, and 422) fail immediately on the first attempt without
retry.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import email.utils
import hashlib
import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC
from enum import StrEnum
from typing import Final, Protocol, Self


class CommitStatusState(StrEnum):
    """Supported GitHub commit status states.

    .. attribute :: ERROR
        Error status state.

    .. attribute :: FAILURE
        Failure status state.

    .. attribute :: PENDING
        Pending status state.

    .. attribute :: SUCCESS
        Success status state.
    """

    ERROR = "error"
    FAILURE = "failure"
    PENDING = "pending"
    SUCCESS = "success"


DEFAULT_API_URL: Final = "https://api.github.com"
GITHUB_ACCEPT_HEADER: Final = "application/vnd.github+json"
GITHUB_API_VERSION: Final = "2022-11-28"
USER_AGENT: Final = "ci-skills-github-status/1.0"
TRANSIENT_HTTP_STATUSES: Final[frozenset[int]] = frozenset(
    {408, 429, 500, 502, 503, 504}
)
VALID_STATES: Final[frozenset[str]] = frozenset(CommitStatusState)
DEFAULT_HTTP_ATTEMPTS: Final = 5
DEFAULT_HTTP_BACKOFF_SECONDS: Final = 1.0
DEFAULT_HTTP_MAX_DELAY_SECONDS: Final = 16.0
DEFAULT_HTTP_TIMEOUT_SECONDS: Final = 30.0
DEFAULT_READBACK_ATTEMPTS: Final = 5
DEFAULT_READBACK_DELAY_SECONDS: Final = 1.0
JITTER_RATIO: Final = 0.25


class ResponseProtocol(Protocol):
    """Minimal context-managed HTTP response contract for transport calls."""

    def read(self) -> bytes:
        """Read the full response payload bytes.

        :returns: Raw UTF-8 response bytes.
        """

    def __enter__(self) -> Self:
        """Enter the response context.

        :returns: This response instance.
        """

    def __exit__(self, *_exc: object) -> bool | None:
        """Close the response context.

        :param *_exc: Exception triple supplied by the context manager protocol.
        :returns: ``None`` or ``False`` to propagate any exception.
        """


class OpenerProtocol(Protocol):
    """Minimal callable contract matching ``urllib.request.urlopen``."""

    def __call__(
        self, request: urllib.request.Request, *, timeout: float
    ) -> ResponseProtocol:
        """Send one HTTP request with an explicit socket timeout.

        :param request: Prepared HTTP request object.
        :param timeout: Per-request socket timeout in seconds.
        :returns: Context-managed HTTP response.
        """


class StatusPublishError(RuntimeError):
    """Raised when publishing or reading back a GitHub commit status fails."""


def _parse_retry_after(
    header_value: str | None, *, max_delay: float, now: Callable[[], float]
) -> float | None:
    """Parse an HTTP Retry-After header into a bounded sleep duration."""
    if not header_value:
        return None
    stripped = header_value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(stripped)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            seconds = parsed.timestamp() - now()
        except (TypeError, ValueError, OverflowError, OSError):
            return None
        if not math.isfinite(seconds):
            return None
        return max(0.0, min(max_delay, seconds))
    if not math.isfinite(seconds) or seconds < 0.0:
        return None
    return min(max_delay, seconds)


def _deterministic_jitter(url: str, attempt: int, delay: float) -> float:
    """Compute bounded deterministic jitter in ``[0, delay * JITTER_RATIO]``."""
    if delay <= 0.0:
        return 0.0
    digest = hashlib.sha256(f"{url}:{attempt}".encode()).digest()
    fraction = int.from_bytes(digest[:4], "big") / 0xFFFFFFFF
    return delay * JITTER_RATIO * fraction


def _compute_backoff(
    url: str,
    attempt: int,
    base_delay: float,
    max_delay: float,
    retry_after: float | None,
    *,
    jitter: Callable[[str, int, float], float] | None = None,
) -> float:
    """Compute bounded exponential backoff with jitter or honor Retry-After."""
    if retry_after is not None:
        return max(0.0, min(max_delay, retry_after))
    base = max(0.0, min(max_delay, base_delay * (2 ** (attempt - 1))))
    jitter_fn = _deterministic_jitter if jitter is None else jitter
    extra = max(0.0, jitter_fn(url, attempt, base))
    return min(max_delay, base + extra)


def _request_json(
    method: str,
    url: str,
    *,
    token: str,
    payload: Mapping[str, object] | None = None,
    attempts: int = DEFAULT_HTTP_ATTEMPTS,
    base_delay: float = DEFAULT_HTTP_BACKOFF_SECONDS,
    max_delay: float = DEFAULT_HTTP_MAX_DELAY_SECONDS,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: OpenerProtocol | None = None,
    sleep: Callable[[float], None] | None = None,
    now: Callable[[], float] | None = None,
    jitter: Callable[[str, int, float], float] | None = None,
) -> Mapping[str, object]:
    """Perform one GitHub API JSON request with bounded transient retries."""
    if attempts < 1:
        raise StatusPublishError("http attempts must be >= 1")
    sleep_fn = time.sleep if sleep is None else sleep
    now_fn = time.time if now is None else now
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": GITHUB_ACCEPT_HEADER,
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": USER_AGENT,
    }
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    send: OpenerProtocol = urllib.request.urlopen if opener is None else opener
    last_error = "request failed"

    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with send(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StatusPublishError(
                f"{method} {url} returned non-UTF-8 response: {exc}"
            ) from exc
        except urllib.error.HTTPError as exc:
            status_code = exc.code
            retry_after_header = (
                exc.headers.get("Retry-After") if exc.headers is not None else None
            )
            exc.close()
            if status_code not in TRANSIENT_HTTP_STATUSES:
                raise StatusPublishError(
                    f"{method} {url} failed with terminal HTTP {status_code}"
                ) from exc
            last_error = f"{method} {url} failed with transient HTTP {status_code}"
            if attempt >= attempts:
                break
            retry_after = _parse_retry_after(
                retry_after_header, max_delay=max_delay, now=now_fn
            )
            delay = _compute_backoff(
                url, attempt, base_delay, max_delay, retry_after, jitter=jitter
            )
            print(
                f"github_status: retry {method} {url} attempt={attempt}/{attempts} "
                f"reason=http_{status_code} sleep={delay:.3f}s",
                file=sys.stderr,
            )
            sleep_fn(delay)
            continue
        except (
            urllib.error.URLError,
            TimeoutError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            last_error = f"{method} {url} failed with transport error: {exc}"
            if attempt >= attempts:
                break
            delay = _compute_backoff(
                url, attempt, base_delay, max_delay, None, jitter=jitter
            )
            print(
                f"github_status: retry {method} {url} attempt={attempt}/{attempts} "
                f"reason={type(exc).__name__} sleep={delay:.3f}s",
                file=sys.stderr,
            )
            sleep_fn(delay)
            continue

        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StatusPublishError(
                f"{method} {url} returned invalid JSON: {exc}"
            ) from exc
        if not isinstance(decoded, dict):
            raise StatusPublishError(f"{method} {url} returned non-object JSON payload")
        return decoded

    raise StatusPublishError(f"{last_error} after {attempts} attempt(s)")


def _status_matches(
    payload: Mapping[str, object],
    *,
    sha: str,
    context: str,
    state: str,
    target_url: str,
) -> bool:
    """Return whether the combined commit status matches the expected entry."""
    if payload.get("sha") != sha:
        return False
    statuses = payload.get("statuses")
    if not isinstance(statuses, list):
        return False
    for entry in statuses:
        if isinstance(entry, Mapping) and entry.get("context") == context:
            return entry.get("state") == state and entry.get("target_url") == target_url
    return False


def _validate_inputs(
    *,
    repo: str,
    sha: str,
    context: str,
    state: str,
    description: str,
    target_url: str,
    api_url: str,
    readback_attempts: int,
    readback_delay: float,
    http_attempts: int,
    http_backoff: float,
    http_max_delay: float,
    timeout: float,
    token: str | None,
) -> tuple[CommitStatusState, str, str, dict[str, str]]:
    """Validate status parameters and return normalized state, URLs, and body."""
    try:
        normalized_state = CommitStatusState(state)
    except ValueError as exc:
        raise StatusPublishError(f"unsupported commit status state: {state!r}") from exc
    fields: list[tuple[str, str]] = [
        ("repo", repo),
        ("sha", sha),
        ("context", context),
        ("description", description),
        ("target_url", target_url),
        ("api_url", api_url),
    ]
    if token is not None:
        fields.append(("token", token))
    for field_name, value in fields:
        if not value.strip():
            raise StatusPublishError(f"{field_name} must be non-empty")
    if readback_attempts < 1:
        raise StatusPublishError("readback attempts must be >= 1")
    if not math.isfinite(readback_delay) or readback_delay < 0:
        raise StatusPublishError("readback delay must be finite and >= 0")
    if http_attempts < 1:
        raise StatusPublishError("http attempts must be >= 1")
    if (
        not math.isfinite(http_backoff)
        or http_backoff < 0
        or not math.isfinite(http_max_delay)
        or http_max_delay < 0
    ):
        raise StatusPublishError("http backoff delays must be finite and >= 0")
    if not math.isfinite(timeout) or timeout <= 0:
        raise StatusPublishError("http timeout must be finite and > 0")

    base = api_url.rstrip("/")
    post_url = f"{base}/repos/{repo}/statuses/{sha}"
    status_url = f"{base}/repos/{repo}/commits/{sha}/status"
    body = {
        "state": str(normalized_state),
        "context": context,
        "description": description,
        "target_url": target_url,
    }
    return normalized_state, post_url, status_url, body


def plan_publish(
    *,
    repo: str,
    sha: str,
    context: str,
    state: str,
    description: str,
    target_url: str,
    api_url: str = DEFAULT_API_URL,
    readback_attempts: int = DEFAULT_READBACK_ATTEMPTS,
    readback_delay: float = DEFAULT_READBACK_DELAY_SECONDS,
    http_attempts: int = DEFAULT_HTTP_ATTEMPTS,
    http_backoff: float = DEFAULT_HTTP_BACKOFF_SECONDS,
    http_max_delay: float = DEFAULT_HTTP_MAX_DELAY_SECONDS,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """Validate inputs and build a dry-run publication plan without credentials.

    :param repo: Repository slug in ``owner/name`` form.
    :param sha: Full commit SHA receiving the status.
    :param context: GitHub commit status context name.
    :param state: Status state (``error``, ``failure``, ``pending``, ``success``).
    :param description: Human-readable status description.
    :param target_url: Workflow run URL recorded on the status.
    :param api_url: GitHub REST API base URL.
    :param readback_attempts: Maximum visibility read-back attempts after posting.
    :param readback_delay: Delay in seconds between visibility read-back polls.
    :param http_attempts: Maximum attempts per HTTP request on transient errors.
    :param http_backoff: Initial exponential backoff delay in seconds.
    :param http_max_delay: Upper bound in seconds for any HTTP retry delay.
    :param timeout: Per-request socket timeout in seconds.
    :returns: JSON-serializable dry-run plan describing endpoints and payload.
    :raises StatusPublishError: Input validation fails.
    """  # noqa: DOC502 - _validate_inputs raises StatusPublishError.
    _state, post_url, status_url, body = _validate_inputs(
        repo=repo,
        sha=sha,
        context=context,
        state=state,
        description=description,
        target_url=target_url,
        api_url=api_url,
        readback_attempts=readback_attempts,
        readback_delay=readback_delay,
        http_attempts=http_attempts,
        http_backoff=http_backoff,
        http_max_delay=http_max_delay,
        timeout=timeout,
        token=None,
    )
    return {
        "mode": "dry-run",
        "post_url": post_url,
        "status_url": status_url,
        "body": body,
        "readback_attempts": readback_attempts,
        "http_attempts": http_attempts,
    }


def publish_and_verify(
    *,
    repo: str,
    sha: str,
    context: str,
    state: str,
    description: str,
    target_url: str,
    token: str,
    api_url: str = DEFAULT_API_URL,
    readback_attempts: int = DEFAULT_READBACK_ATTEMPTS,
    readback_delay: float = DEFAULT_READBACK_DELAY_SECONDS,
    http_attempts: int = DEFAULT_HTTP_ATTEMPTS,
    http_backoff: float = DEFAULT_HTTP_BACKOFF_SECONDS,
    http_max_delay: float = DEFAULT_HTTP_MAX_DELAY_SECONDS,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: OpenerProtocol | None = None,
    sleep: Callable[[float], None] | None = None,
    now: Callable[[], float] | None = None,
    jitter: Callable[[str, int, float], float] | None = None,
) -> None:
    """Publish a commit status once and verify it becomes visible on read-back.

    :param repo: Repository slug in ``owner/name`` form.
    :param sha: Full commit SHA receiving the status.
    :param context: GitHub commit status context name.
    :param state: Status state (``error``, ``failure``, ``pending``, ``success``).
    :param description: Human-readable status description.
    :param target_url: Workflow run URL recorded on the status.
    :param token: Bearer token authorized to write commit statuses.
    :param api_url: GitHub REST API base URL.
    :param readback_attempts: Maximum visibility read-back attempts after posting.
    :param readback_delay: Delay in seconds between visibility read-back polls.
    :param http_attempts: Maximum attempts per HTTP request on transient errors.
    :param http_backoff: Initial exponential backoff delay in seconds.
    :param http_max_delay: Upper bound in seconds for any HTTP retry delay.
    :param timeout: Per-request socket timeout in seconds.
    :param opener: Optional HTTP opener override for offline tests.
    :param sleep: Sleep callable for retry and read-back delays.
    :param now: Epoch clock callable used when parsing HTTP-date Retry-After.
    :param jitter: Optional jitter callable taking ``(url, attempt, base_delay)``.
    :raises StatusPublishError: Validation, publish, or read-back verification fails.
    """
    normalized_state, post_url, status_url, body = _validate_inputs(
        repo=repo,
        sha=sha,
        context=context,
        state=state,
        description=description,
        target_url=target_url,
        api_url=api_url,
        readback_attempts=readback_attempts,
        readback_delay=readback_delay,
        http_attempts=http_attempts,
        http_backoff=http_backoff,
        http_max_delay=http_max_delay,
        timeout=timeout,
        token=token,
    )
    sleep_fn = time.sleep if sleep is None else sleep
    _request_json(
        "POST",
        post_url,
        token=token,
        payload=body,
        attempts=http_attempts,
        base_delay=http_backoff,
        max_delay=http_max_delay,
        timeout=timeout,
        opener=opener,
        sleep=sleep_fn,
        now=now,
        jitter=jitter,
    )

    for attempt in range(1, readback_attempts + 1):
        combined = _request_json(
            "GET",
            status_url,
            token=token,
            attempts=http_attempts,
            base_delay=http_backoff,
            max_delay=http_max_delay,
            timeout=timeout,
            opener=opener,
            sleep=sleep_fn,
            now=now,
            jitter=jitter,
        )
        if _status_matches(
            combined,
            sha=sha,
            context=context,
            state=str(normalized_state),
            target_url=target_url,
        ):
            return
        if attempt < readback_attempts:
            print(
                f"github_status: readback pending {status_url} "
                f"attempt={attempt}/{readback_attempts} sleep={readback_delay:.3f}s",
                file=sys.stderr,
            )
            sleep_fn(readback_delay)

    raise StatusPublishError(
        f"commit status {context!r} state={str(normalized_state)!r} not visible "
        f"for {sha} after {readback_attempts} read-back attempt(s)"
    )


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for commit status publication."""
    parser = argparse.ArgumentParser(
        description="Publish and read back a GitHub commit status."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    publish = subparsers.add_parser(
        "publish",
        help="Post a commit status and verify read-after-write visibility.",
    )
    publish.add_argument("--repo", required=True)
    publish.add_argument("--sha", required=True)
    publish.add_argument("--context", required=True)
    publish.add_argument(
        "--state", required=True, choices=[state.value for state in CommitStatusState]
    )
    publish.add_argument("--description", required=True)
    publish.add_argument("--target-url", required=True)
    publish.add_argument(
        "--api-url",
        default=os.environ.get("GITHUB_API_URL") or DEFAULT_API_URL,
    )
    publish.add_argument("--token-env", default="GH_TOKEN")
    publish.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate inputs and print the planned endpoints without writing.",
    )
    publish.add_argument(
        "--readback-attempts", type=int, default=DEFAULT_READBACK_ATTEMPTS
    )
    publish.add_argument(
        "--readback-delay", type=float, default=DEFAULT_READBACK_DELAY_SECONDS
    )
    publish.add_argument("--http-attempts", type=int, default=DEFAULT_HTTP_ATTEMPTS)
    publish.add_argument(
        "--http-backoff", type=float, default=DEFAULT_HTTP_BACKOFF_SECONDS
    )
    publish.add_argument(
        "--http-max-delay", type=float, default=DEFAULT_HTTP_MAX_DELAY_SECONDS
    )
    publish.add_argument("--timeout", type=float, default=DEFAULT_HTTP_TIMEOUT_SECONDS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for publishing and verifying a GitHub commit status.

    :param argv: Optional argument vector; defaults to ``sys.argv[1:]``.
    :returns: Process exit code (``0`` on verified publish or dry-run, ``1`` on error).
    """
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.dry_run:
            plan = plan_publish(
                repo=args.repo,
                sha=args.sha,
                context=args.context,
                state=args.state,
                description=args.description,
                target_url=args.target_url,
                api_url=args.api_url,
                readback_attempts=args.readback_attempts,
                readback_delay=args.readback_delay,
                http_attempts=args.http_attempts,
                http_backoff=args.http_backoff,
                http_max_delay=args.http_max_delay,
                timeout=args.timeout,
            )
            print(json.dumps(plan, sort_keys=True))
            return 0
        token = os.environ.get(args.token_env, "")
        publish_and_verify(
            repo=args.repo,
            sha=args.sha,
            context=args.context,
            state=args.state,
            description=args.description,
            target_url=args.target_url,
            token=token,
            api_url=args.api_url,
            readback_attempts=args.readback_attempts,
            readback_delay=args.readback_delay,
            http_attempts=args.http_attempts,
            http_backoff=args.http_backoff,
            http_max_delay=args.http_max_delay,
            timeout=args.timeout,
        )
    except StatusPublishError as exc:
        print(f"github_status: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
