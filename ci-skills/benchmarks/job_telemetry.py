"""Count client attempts without collecting URLs, credentials, headers or bodies."""

from __future__ import annotations

import csv
import http.client as http
import socket
import struct
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from pathlib import Path
from typing import Optional
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit


def phase(url: str) -> str:
    """Classify a request in memory and discard all query parameters.

    :param url: Relative HTTP target, never written to the evidence stream.
    :returns: Fixed phase label without provider data.
    """
    target = urlsplit(url)
    path = target.path.removeprefix("/api/v4/").strip("/")
    if path.endswith("/trace"):
        return "trace"
    if path.endswith("/artifacts"):
        return "artifact"
    if path == "user" or (path.startswith("projects/") and path.count("/") == 1):
        return "access"
    query = parse_qs(target.query)
    if query.get("page", ["1"]) != ["1"] or any(
        k in query for k in ("cursor", "id_before", "page_token")
    ):
        return "pagination"
    return "discovery"


def transport_rtt(peer: socket.socket) -> Optional[float]:
    """Read kernel TCP telemetry for this connection, never a substitute timer.

    :param peer: Connected TLS socket before response close.
    :returns: Darwin current RTT or Linux smoothed RTT in milliseconds, if exposed.
    """
    try:
        if sys.platform == "darwin":
            # netinet/tcp.h, tcp_connection_info.tcpi_rttcur (milliseconds).
            info = peer.getsockopt(socket.IPPROTO_TCP, 0x106, 256)
            return float(struct.unpack_from("=I", info, 40)[0]) or None
        if sys.platform.startswith("linux") and hasattr(socket, "TCP_INFO"):
            # linux/tcp.h, tcp_info.tcpi_rtt (microseconds).
            info = peer.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 104)
            return struct.unpack_from("=I", info, 68)[0] / 1000 or None
    except (OSError, struct.error):
        return None
    return None


@dataclass
class Attempt:
    """Record one operation on a client socket with monotonic timestamps."""

    phase: str
    peer: str
    start: float
    thread: int
    retry: bool = False
    redirected: bool = False
    sent: bool = False
    status: int = 0
    size: int = 0
    first: Optional[float] = None
    end: Optional[float] = None
    rtt_ms: Optional[float] = None
    failure: bool = False


class Traffic:
    """Observe native response events and direct HTTPS sends in one worker process."""

    def __init__(self, authority: str, attempts: int, transfer: int, end: float):
        """Initialize a shared, bounded counter.

        :param authority: Selected GitLab authority, used only for peer classification.
        :param attempts: Remaining request budget.
        :param transfer: Remaining response-body budget, in bytes.
        :param end: Absolute monotonic deadline.
        """
        self.authority = urlsplit(authority).hostname
        self.limit = attempts
        self.left = transfer
        self.deadline = end
        self.rows: list[Attempt] = []
        self.local = threading.local()
        self.lock = threading.Lock()

    def _budget(self, size: int = 0, new: bool = False) -> None:
        """Enforce the shared ceiling across concurrent transfers.

        :param size: Newly observed response bytes.
        :param new: Whether the caller is starting one more request.
        :raises RuntimeError: The request, transfer or time budget is exhausted.
        """
        self.left -= size
        if (
            self.left < 0
            or (new and len(self.rows) >= self.limit)
            or time.monotonic() >= self.deadline
        ):
            raise RuntimeError("measurement_budget_exhausted")

    def native(self, event: str, details: Mapping[str, object]) -> None:
        """Capture each installed native CLI attempt and flag its visibility gap.

        :param event: Installed runtime event type.
        :param details: Runtime fields. Only numeric observations and a phase are retained.
        """
        if event != "http.completed":
            return
        with self.lock:
            self._budget(new=True)
            status = details.get("status_code")
            now = time.monotonic()
            self.rows.append(
                Attempt(
                    phase(str(details["path"])),
                    "native-opaque",
                    now,
                    threading.get_ident(),
                    retry=details.get("attempt") != 1,
                    status=status if isinstance(status, int) else 0,
                    end=now,
                    failure=details.get("returncode") != 0,
                )
            )

    @contextmanager
    def observe(self) -> Iterator[None]:
        """Observe the selected worker's standard HTTPS client through final reads.

        :yields: Control to one isolated invocation. Restore methods even on error.
        """
        request = http.HTTPConnection.request
        send = http.HTTPConnection.send
        begin = http.HTTPResponse.begin
        read = http.HTTPResponse.read
        close = http.HTTPResponse.close
        owner = self

        def on_request(
            connection: http.HTTPConnection,
            method: str,
            url: str,
            *args: object,
            **kwargs: object,
        ) -> None:
            """Record the phase before a client send, including connection setup."""
            previous: Optional[Attempt] = getattr(owner.local, "current", None)
            redirect = previous is not None and previous.status in (
                301,
                302,
                303,
                307,
                308,
            )
            peer = "gitlab" if connection.host.lower() == owner.authority else "storage"
            label = previous.phase if previous and redirect else phase(url)
            retry = bool(
                previous
                and previous.failure
                and previous.phase == label
                and previous.status in (0, 408, 429, 500, 502, 503, 504)
            )
            with owner.lock:
                owner._budget(new=True)
                row = Attempt(
                    label,
                    peer,
                    time.monotonic(),
                    threading.get_ident(),
                    retry,
                    redirect,
                )
                owner.rows.append(row)
            owner.local.current = row
            owner.local.connection = connection
            try:
                request(connection, method, url, *args, **kwargs)
            except (OSError, http.HTTPException):
                row.end, row.failure = time.monotonic(), True
                raise

        def on_send(connection: http.HTTPConnection, data: object) -> None:
            """Mark one request as sent even when the body spans multiple writes."""
            send(connection, data)
            owner.local.current.sent = True

        def on_begin(response: http.HTTPResponse) -> None:
            """Observe the first buffered response byte before header decoding."""
            row = owner.local.current
            try:
                if response.fp.peek(1):
                    row.first = time.monotonic()
                    peer = owner.local.connection.sock
                    if peer is not None:
                        row.rtt_ms = transport_rtt(peer)
                begin(response)
                row.status = response.status
                row.failure = response.status >= 400
            except (OSError, http.HTTPException):
                row.failure = True
                raise
            finally:
                row.end = time.monotonic()

        def on_read(response: http.HTTPResponse, amt: Optional[int] = None) -> bytes:
            """Measure payload bytes without retaining a copy of the data."""
            row = owner.local.current
            try:
                block = read(response, amt)
                row.size += len(block)
                with owner.lock:
                    owner._budget(len(block))
                return block
            except (OSError, http.HTTPException):
                row.failure = True
                raise
            finally:
                row.end = time.monotonic()

        def on_close(response: http.HTTPResponse) -> None:
            """Include final response close without counting object destruction twice."""
            if (
                not response.closed
                and getattr(owner.local, "current", None) is not None
            ):
                owner.local.current.end = time.monotonic()
            close(response)

        with (
            patch.object(http.HTTPConnection, "request", on_request),
            patch.object(http.HTTPConnection, "send", on_send),
            patch.object(http.HTTPResponse, "begin", on_begin),
            patch.object(http.HTTPResponse, "read", on_read),
            patch.object(http.HTTPResponse, "close", on_close),
        ):
            yield

    def write(self, destination: Path) -> None:
        """Preserve every observed attempt, including failed and excluded samples.

        :param destination: Fresh private CSV path.
        :raises OSError: Evidence cannot be written.
        """
        with destination.open("x", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(Attempt.__dataclass_fields__)
            writer.writerows(astuple(row) for row in self.rows)
