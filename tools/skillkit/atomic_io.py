"""Atomic JSON file staging and publication shared by verification tools.

Every JSON write stages its formatted payload in a same-directory temporary file
with a ``.partial`` suffix, flushes and ``os.fsync``s the stream, and publishes
atomically via either ``os.link`` (fail if destination exists) or
``os.replace`` (atomically replace an existing destination). The staged file is
always unlinked in a ``finally`` block if not already moved.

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
    """Render one JSON object with sorted keys and a trailing newline.

    :param data: Mapping to serialize as formatted JSON.
    :returns: Pretty-printed JSON text ending with a newline.
    """
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


@contextlib.contextmanager
def staged_json_file(path: Path, data: Mapping[str, object]) -> Iterator[Path]:
    """Write one JSON object to a synced temporary file beside ``path``.

    Removes the staged temporary file on exit unless ``os.replace`` already
    moved it to ``path``.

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
    """Atomically publish one JSON object to ``path``.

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
