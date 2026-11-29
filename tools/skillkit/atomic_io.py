"""Atomic JSON file staging and publication shared by verification tools.

Verification and qualification tools (``mirror_qualification.py``,
``qualify_agent_cleanup.py``, ``live_smoke.py``) persist JSON acceptance
receipts, cleanup records, and live-smoke ownership ledgers whose truncation or
silent overwrite would corrupt audit evidence or orphan live provider fixtures.
Direct ``write_text`` calls can leave half-written JSON on disk if a process
crashes, fails mid-serialization, or receives ``SIGINT``/``SIGTERM``.

This module centralizes crash-safe JSON persistence so callers do not duplicate
ad-hoc temp-file writers:

- Serialization completes in memory before touching disk, preventing partial
  writes on ``TypeError``/``ValueError``.
- Payloads stage to a same-directory ``.partial`` file and flush via
  ``os.fsync`` before publication on the same filesystem.
- ``overwrite=False`` (default) publishes via ``os.link`` to fail closed when
  destination evidence already exists, protecting against accidental clobbering.
- ``overwrite=True`` publishes via ``os.replace`` for opt-in ``--overwrite``
  receipt refreshes and ledger updates without unsafe manual ``rm`` + re-run.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Final

STAGED_SUFFIX: Final = ".partial"
WRITE_MODE: Final = "w"


def json_text(data: Mapping[str, object]) -> str:
    """Render one JSON object deterministically before any disk write occurs.

    Serializing in memory with sorted keys and a trailing newline prevents a
    serialization failure from touching the destination file and keeps written
    receipts and ledgers byte-stable for diffs and hashing.

    :param data: Mapping to serialize as formatted JSON.
    :returns: Pretty-printed JSON text ending with a newline.
    """
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


@contextlib.contextmanager
def staged_json_file(path: Path, data: Mapping[str, object]) -> Iterator[Path]:
    """Write one JSON object to a synced temporary file beside ``path``.

    Staging in ``path.parent`` keeps the temporary file on the same filesystem
    so publication via ``os.link`` or ``os.replace`` is atomic, while flushing
    and ``os.fsync``ing guarantees readers never observe an empty or truncated
    payload on crash or signal interruption. Cleans up any unlinked ``.partial``
    file on exit.

    :param path: Destination file path; the staged file is created in its parent.
    :param data: JSON object mapping to serialize and sync.
    :yields: Path to the synced temporary file ready for ``os.link`` or ``os.replace``.
    :ytype: Path
    :raises OSError: If the staged temporary file cannot be created, written, or synced.
    """  # noqa: DOC502 - mkstemp, fdopen, write, and fsync raise OSError.
    rendered = json_text(data)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=STAGED_SUFFIX, dir=path.parent
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, WRITE_MODE, encoding="utf-8") as stream:
            stream.write(rendered)
            stream.flush()
            os.fsync(stream.fileno())
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def write_json_atomic(
    path: Path, data: Mapping[str, object], *, overwrite: bool = False
) -> None:
    """Atomically publish one JSON object to ``path`` without partial-write risk.

    Protects existing acceptance receipts and ledgers by default (``overwrite=False``
    uses ``os.link`` so concurrent or accidental writes fail with
    ``FileExistsError`` instead of clobbering prior evidence), while allowing
    explicit opt-in replacement (``overwrite=True`` uses ``os.replace``) for
    ``--overwrite`` receipt refreshes and ledger updates.

    :param path: Destination file path.
    :param data: JSON object mapping to serialize.
    :param overwrite: Replace an existing destination with ``os.replace`` when
        ``True``; otherwise publish with ``os.link`` and fail if ``path`` exists.
    :raises FileExistsError: If ``overwrite`` is ``False`` and ``path`` already exists.
    :raises OSError: If staging, syncing, linking, or replacing fails.
    """  # noqa: DOC502 - staged_json_file, os.link, and os.replace raise OSError.
    with staged_json_file(path, data) as temporary:
        if overwrite:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
