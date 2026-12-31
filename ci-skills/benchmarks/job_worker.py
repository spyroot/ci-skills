"""Execute one fresh instrumented GitLab job measurement on an installed tree."""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import runpy
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import Optional

from job_telemetry import Traffic


def bounds(value: str) -> tuple[int, int]:
    """Parse an inclusive ID interval independently of the CLI.

    :param value: A positive lower and upper endpoint.
    :returns: Ordered numeric bounds.
    :raises ValueError: Invalid or reversed endpoints.
    """
    low, high = value.split(":")
    if not all(x.isascii() and x.isdecimal() for x in (low, high)) or not 0 < int(
        low
    ) <= int(high):
        raise ValueError("invalid_interval")
    return int(low), int(high)


def _time(value: str) -> datetime:
    """Require a fixed, timezone-aware instant.

    :param value: ISO 8601 timestamp.
    :returns: The selected instant.
    :raises ValueError: Missing timezone or malformed input.
    """
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("timezone_required")
    return result


def workload(parser: argparse.ArgumentParser) -> None:
    """Share the benchmark's fixed workload arguments between parent and worker.

    :param parser: Existing comparison or worker parser.
    """
    parser.add_argument(
        "--pipeline-range", type=bounds, help="inclusive pipeline IDs A:B"
    )
    parser.add_argument("--job-range", type=bounds, help="inclusive job IDs A:B")
    parser.add_argument("--name-glob", required=True, help="job-name pattern")
    parser.add_argument("--ref", help="exact ref")
    parser.add_argument("--status", action="append", help="repeatable job state")
    parser.add_argument("--search", help="case-insensitive search")
    parser.add_argument(
        "--from", type=_time, dest="start", help="fixed inclusive start"
    )
    parser.add_argument("--to", type=_time, dest="end", help="fixed inclusive end")
    parser.add_argument(
        "--download",
        choices=("traces", "artifacts", "traces,artifacts"),
        help="omit for discovery-only measurements",
    )


def arguments(args: argparse.Namespace) -> list[str]:
    """Rebuild comparable workload flags, excluding runner state.

    :param args: Validated workload.
    :returns: Fixed flags in invocation order.
    """
    flags: list[str] = []
    for field, interval in (
        ("--pipeline-range", args.pipeline_range),
        ("--job-range", args.job_range),
    ):
        if interval:
            flags.extend([field, f"{interval[0]}:{interval[1]}"])
    flags.extend(["--name-glob", args.name_glob])
    for key, value in (
        ("--ref", args.ref),
        ("--search", args.search),
        ("--from", args.start),
        ("--to", args.end),
        ("--download", args.download),
    ):
        if value is not None:
            flags.extend(
                [key, value.isoformat() if isinstance(value, datetime) else value]
            )
    for status in args.status or ():
        flags.extend(["--status", status])
    return flags


def _installed(args: argparse.Namespace) -> tuple[int, Optional[int], Optional[str]]:
    """Call the real installed entrypoint and preserve the private console result.

    :param args: Single-run controls and fixed workload.
    :returns: Process status, verified project ID and private manifest path if applicable.
    """
    flags = arguments(args)
    if args.variant.startswith("legacy"):
        flags = ["--name-glob", args.name_glob, "--limit", "500"]
        if args.variant == "legacy-exact":
            flags.extend(["--pipeline-id", str(args.pipeline_range[0])])
    elif args.variant == "exact":
        flags[:2] = ["--pipeline-id", str(args.pipeline_range[0])]
    cli = args.install / "bin/gitlab_job.py"
    sys.path.insert(0, str(cli.parent))
    sys.argv = [str(cli), "list", *flags]
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            runpy.run_path(str(cli), run_name="__main__")
        except SystemExit as exc:
            code = int(exc.code or 0)
        else:
            code = 0
    result = json.loads(out.getvalue())
    project = (result.get("access", {}).get("target") or {}).get("id")
    manifest = result.get("collection", {}).get("manifest")
    if args.variant.startswith("legacy") or args.variant == "exact":
        with (args.output_dir / "selected.csv").open("x") as stream:
            writer = csv.writer(stream)
            writer.writerow(("pipeline_id", "id"))
            for row in result.get("records", ()):
                if (
                    args.pipeline_range[0]
                    <= row["pipeline_id"]
                    <= args.pipeline_range[1]
                ):
                    writer.writerow((row["pipeline_id"], row["id"]))
    with (args.output_dir / "result.csv").open("x") as stream:
        csv.writer(stream).writerow(
            (
                result["status"],
                result.get("truncated"),
                len(result.get("records", ())),
                ",".join(error["reason"] for error in result.get("errors", [])),
            )
        )
    if not code and args.variant == "candidate" and not manifest:
        raise ValueError("candidate_manifest_missing")
    return code, project, manifest


def main() -> int:
    """Run one bounded sample with the chosen installation in a dedicated process.

    :returns: Zero for dry run or complete collection, two for incomplete evidence.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    workload(parser)
    parser.add_argument(
        "--variant",
        choices=(
            "legacy-exact",
            "legacy-scan",
            "baseline",
            "reference",
            "candidate",
            "exact",
        ),
        required=True,
        help="installed operation or independent REST traversal",
    )
    parser.add_argument(
        "--install", type=Path, required=True, help="installed skill root"
    )
    parser.add_argument(
        "--revision", required=True, help="expected installed source SHA"
    )
    parser.add_argument(
        "--output-dir", type=Path, required=True, help="fresh private run directory"
    )
    parser.add_argument(
        "--attempts", type=int, required=True, help="remaining HTTP attempt ceiling"
    )
    parser.add_argument(
        "--bytes", type=int, required=True, help="remaining transfer ceiling"
    )
    parser.add_argument(
        "--timeout", type=float, required=True, help="remaining elapsed seconds"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show the variant without reading GitLab or writing files",
    )
    args = parser.parse_args()
    if not args.pipeline_range and not args.job_range:
        parser.error("select a range")
    if (
        args.variant in ("legacy-scan", "legacy-exact", "exact")
        and not args.pipeline_range
    ):
        parser.error("this variant requires a pipeline interval")
    if args.start and args.end and args.start > args.end:
        parser.error("reversed time window")
    if not (
        0 < args.attempts <= 6000
        and 0 < args.bytes <= 12 * 1024**3
        and 0 < args.timeout <= 5400
    ):
        parser.error("invalid remaining budget")
    if args.dry_run:
        print("DRY_RUN", args.variant)
        return 0
    end = time.monotonic() + args.timeout
    os.umask(0o077)
    args.output_dir.mkdir(mode=0o700)
    # Temporary manifests stay on the same filesystem as the private run.
    os.environ["TMPDIR"] = str(args.output_dir.resolve())
    sys.path.insert(0, str(args.install.resolve()))
    from lib.python.core.cli_api import RequestDeadline
    from lib.python.core.gitlab.cli import resolve_gitlab_target
    from lib.python.core.provenance import skill_identity
    from lib.python.core.runtime import execution_trace

    identity = skill_identity(args.install)
    if (
        not identity["revision"]["verified"]
        or identity["revision"]["value"] != args.revision
    ):
        raise ValueError("unverified_installation")
    target, _ = resolve_gitlab_target(None, None, dry_run=True)
    traffic = Traffic(target.gitlab.url, args.attempts, args.bytes, end)
    code, project, manifest = 2, None, None
    failure = ""
    try:
        with traffic.observe(), execution_trace(traffic.native):
            if args.variant in ("baseline", "reference"):
                from job_reference import Selection, collect

                selection = Selection(
                    args.pipeline_range,
                    args.job_range,
                    args.name_glob,
                    args.ref,
                    args.search,
                    tuple(args.status or ()),
                    args.start,
                    args.end,
                )
                categories = args.download.split(",") if args.download else ()
                project, missing = collect(
                    selection, categories, args.output_dir, RequestDeadline(end)
                )
                manifest = str(args.output_dir / "manifest.csv")
                code = 2 if missing else 0
            else:
                code, project, manifest = _installed(args)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
        failure = type(exc).__name__
        code = 2
    finally:
        traffic.write(args.output_dir / "attempts.csv")
        with (args.output_dir / "identity.csv").open("x") as stream:
            csv.writer(stream).writerow(
                (
                    args.revision,
                    identity["digest"],
                    identity["functional_digest"],
                    project,
                    manifest,
                    code,
                    failure,
                )
            )
    print(
        "PASS" if code == 0 else "INCOMPLETE", args.variant, len(traffic.rows), failure
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
