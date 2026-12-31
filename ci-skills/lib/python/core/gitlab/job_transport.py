"""Bounded HTTPS reads for complete GitLab collections, including binary payloads."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Final, Optional, TypeVar
from urllib.parse import parse_qs, urljoin, urlsplit

from lib.python.core.cli_api import (
    MAX_RESPONSE_BYTES,
    APIError,
    APISession,
    RequestDeadline,
    http_failure,
    read_retry_delay,
    validate_endpoint,
)
from lib.python.core.gitlab.gitlab_api import GlabAPIClient
from lib.python.core.json_types import JSONDocument

T = TypeVar("T")
WORKERS: Final = 4
MAX_REQUESTS: Final = 4096
MAX_BYTES: Final = 4 * 1024**3
MAX_FILE: Final = 512 * 1024**2
MAX_REDIRECTS: Final = 5
TIMEOUT: Final = 900
BLOCK: Final = 128 * 1024


class JobTransport(GlabAPIClient):
    """Use a reusable TLS connection per worker and one rate and transfer budget."""

    def __init__(self, *, seconds: float = TIMEOUT):
        """Bound access and collection with the same deadline.

        :param seconds: Total operation time.
        """
        self.bound = RequestDeadline(time.monotonic() + seconds)
        super().__init__(deadline=self.bound)
        self.context = ssl.create_default_context()
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(WORKERS)
        self.connections: dict[int, HTTPSConnection] = {}
        self.attempts = 0
        self.received = 0
        self.resume = 0.0
        self.stopped = False

    def close(self) -> None:
        """Release every connection owned by this collection."""
        with self.lock:
            self.stopped = True
            sockets = list(self.connections.values())
            self.connections.clear()
        for connection in sockets:
            if connection.sock:
                try:
                    connection.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    # The server may already have closed the connection.
                    pass
            connection.close()

    @contextmanager
    def active(self) -> Iterator[JobTransport]:
        """Interrupt active reads at the absolute deadline and close on all exits.

        :yields: This client for one verified invocation.
        """
        timer = threading.Timer(self.bound.remaining(), self.close)
        timer.daemon = True
        timer.start()
        try:
            yield self
        finally:
            timer.cancel()
            self.close()

    def _connection(self, authority: str) -> HTTPSConnection:
        """Acquire one request slot and reuse only this worker's exact origin.

        :param authority: GitLab or redirected HTTPS authority.
        :returns: Connection owned by the calling thread.
        :raises APIError: Invocation or request ceiling is exhausted.
        """
        key = threading.get_ident()
        while True:
            with self.lock:
                left = self.bound.remaining()
                if self.stopped or self.attempts >= MAX_REQUESTS:
                    raise APIError("job_request_budget")
                wait = self.resume - time.monotonic()
                if wait <= 0:
                    self.attempts += 1
                    connection = self.connections.get(key)
                    target = urlsplit("https://" + authority)
                    if connection and (
                        connection.host != target.hostname
                        or connection.port != (target.port or 443)
                    ):
                        connection.close()
                        connection = None
                    timeout = min(left, self.timeout)
                    if connection is None:
                        connection = HTTPSConnection(
                            authority, timeout=timeout, context=self.context
                        )
                        self.connections[key] = connection
                    elif connection.sock:
                        connection.sock.settimeout(timeout)
                    connection.timeout = timeout
                    return connection
            self._sleep(min(left, wait))

    def _blocks(self, response: HTTPResponse, maximum: int) -> Iterator[bytes]:
        """Charge compressed or raw response bytes before exposing any chunk.

        :param response: One successful HTTP response.
        :param maximum: Per-response upper bound.
        :yields: Unmodified response payload chunks.
        :raises APIError: A declared length or budget is violated.
        """
        expected = response.length
        if expected is not None and expected > maximum:
            raise APIError("job_response_size")
        total = 0
        while chunk := response.read(BLOCK):
            self.bound.remaining()
            total += len(chunk)
            with self.lock:
                self.received += len(chunk)
                if total > maximum or self.received > MAX_BYTES:
                    self.stopped = True
                    raise APIError("job_transfer_budget")
            yield chunk
        if expected is not None and expected != total:
            raise APIError("job_short_response")

    def _get(
        self,
        session: APISession,
        endpoint: str,
        consume: Callable[[HTTPResponse], T],
        *,
        binary: bool,
    ) -> T:
        """Retry safe reads and strip authentication on every storage redirect.

        :param session: Caller-bound access identity.
        :param endpoint: Validated relative GitLab REST path.
        :param consume: Complete response processor, restarted after transport failure.
        :param binary: Permit bounded HTTPS storage redirects for file reads only.
        :returns: The processor's verified result.
        :raises APIError: Unsafe redirect, HTTP failure or exhausted read budget.
        """
        token = session.environment.get("GITLAB_TOKEN")
        if not token:
            raise APIError("job_credential_missing")
        first = f"https://{session.host}/api/v4/{validate_endpoint(endpoint)}"
        url = first
        redirects = attempt = 0
        private = True
        while True:
            try:
                target = urlsplit(url)
                _ = target.port
            except ValueError:
                raise APIError("job_redirect_invalid") from None
            if (
                target.scheme != "https"
                or not target.hostname
                or target.username is not None
                or target.fragment
            ):
                raise APIError("job_redirect_invalid")
            private = private and target.netloc.lower() == session.host
            headers = {"Accept-Encoding": "identity" if binary else "gzip"}
            if private:
                headers["Authorization"] = f"Bearer {token}"
            connection = self._connection(target.netloc)
            path = target.path + (f"?{target.query}" if target.query else "")
            retry_after = ""
            try:
                connection.request("GET", path, headers=headers)
                with connection.getresponse() as response:
                    status = response.status
                    if status == 200:
                        return consume(response)
                    connection.close()
                    if status in {301, 302, 303, 307, 308}:
                        location = response.getheader("Location")
                        if not binary or not location or redirects >= MAX_REDIRECTS:
                            raise APIError("job_redirect_invalid")
                        redirects += 1
                        try:
                            url = urljoin(url, location)
                        except ValueError:
                            raise APIError("job_redirect_invalid") from None
                        continue
                    reason = http_failure(status) or f"provider_{status}"
                    retry_after = "Retry-After: " + (
                        response.getheader("Retry-After") or ""
                    )
            except (OSError, HTTPException):
                connection.close()
                reason = "transport"
            except ValueError:
                connection.close()
                raise APIError("job_redirect_invalid") from None
            except APIError:
                connection.close()
                raise
            try:
                delay = read_retry_delay("GET", reason, retry_after, endpoint, attempt)
            except APIError as exc:
                if (
                    reason in ("authentication", "authorization", "rate_limited")
                    or exc.reason == "retry_after_exceeds_budget"
                ):
                    with self.lock:
                        self.stopped = True
                raise
            attempt += 1
            if (
                reason == "rate_limited"
                or retry_after.removeprefix("Retry-After: ").strip()
            ):
                with self.lock:
                    self.resume = max(self.resume, time.monotonic() + delay)
            else:
                self._sleep(min(delay, self.bound.remaining()))

    def get_json(
        self,
        session: APISession,
        endpoint: str,
        *,
        deadline: Optional[RequestDeadline] = None,
    ) -> JSONDocument:
        """Decode bounded pages and access objects using the shared API decoder.

        :param session: Selected access context.
        :param endpoint: Relative API route.
        :param deadline: Optional caller deadline.
        :returns: Validated JSON object or array.
        :raises APIError: Invalid body or failed read.
        """
        if deadline:
            deadline.remaining()

        def decode(response: HTTPResponse) -> JSONDocument:
            """Limit JSON size both before and after HTTP decompression."""
            body = b"".join(self._blocks(response, MAX_RESPONSE_BYTES))
            try:
                if response.getheader("Content-Encoding") == "gzip":
                    with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                        body = stream.read(MAX_RESPONSE_BYTES + 1)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise APIError("job_response_size")
                data = self._decode_response(body.decode("utf-8"), "GET")
                if isinstance(data, dict) and data.get("errors"):
                    raise APIError("job_response_errors")
                if isinstance(data, list):
                    self._page(response, endpoint, len(data))
                return data
            except (UnicodeError, gzip.BadGzipFile, EOFError):
                raise APIError("invalid_json") from None

        with self.slots:
            return self._get(session, endpoint, decode, binary=False)

    @staticmethod
    def _page(response: HTTPResponse, endpoint: str, count: int) -> None:
        """Require offset headers and distinguish an empty next page from a missing one.

        :param response: GitLab page response.
        :param endpoint: Relative requested page.
        :param count: Number of returned rows.
        :raises APIError: Pagination headers are missing or inconsistent.
        """
        params = parse_qs(urlsplit(endpoint).query)
        if not {"page", "per_page"} <= params.keys():
            return
        page, size = params["page"][0], params["per_page"][0]
        next_page = response.getheader("X-Next-Page")
        if (
            response.getheader("X-Page") != page
            or response.getheader("X-Per-Page") != size
            or next_page is None
            or (next_page and (next_page != str(int(page) + 1) or count != int(size)))
        ):
            raise APIError("job_page_headers_invalid")

    def download(
        self,
        session: APISession,
        endpoint: str,
        dest: Path,
        expected: Optional[int],
    ) -> tuple[int, str]:
        """Verify an entire private file before atomically publishing it.

        :param session: Verified project access.
        :param endpoint: Relative trace, archive or report route.
        :param dest: New file below the run-owned directory.
        :param expected: Advertised bytes when available.
        :returns: Read-back length and SHA-256.
        :raises APIError: Transfer, length or on-disk checksum failed.
        """

        def save(response: HTTPResponse) -> tuple[int, str]:
            """Read back the temporary bytes before making the result visible."""
            if response.getheader("Content-Encoding", "identity") != "identity":
                raise APIError("job_content_encoding")
            digest = hashlib.sha256()
            size = 0
            with NamedTemporaryFile(dir=dest.parent, delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    for block in self._blocks(response, MAX_FILE):
                        stream.write(block)
                        digest.update(block)
                        size += len(block)
                    stream.flush()
                    os.fsync(stream.fileno())
                    if expected is not None and size != expected:
                        raise APIError("job_metadata_length_mismatch")
                    with temporary.open("rb") as check:
                        observed = hashlib.file_digest(check, "sha256").hexdigest()
                    if (
                        observed != digest.hexdigest()
                        or temporary.stat().st_size != size
                    ):
                        raise APIError("job_checksum_mismatch")
                    temporary.replace(dest)
                    return size, observed
                finally:
                    temporary.unlink(missing_ok=True)

        with self.slots:
            return self._get(session, endpoint, save, binary=True)
