"""Run a bounded GitLab range baseline or alternate installed A/B measurements."""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from event_trace_ab import BenchmarkRun
from event_trace_evidence import summary
from job_inventory import observations, reconcile, totals
from job_worker import arguments, workload
from source_identity import tree_digest

WORKER = Path(__file__).with_name("job_worker.py")
MAX_ATTEMPTS = 6_000
MAX_TRANSFER = 12 * 1024**3
MAX_SECONDS = 5_400


@dataclass(frozen=True)
class Sample:
    """Capture one invocation and its independent eligibility for comparison."""

    variant: str
    elapsed: float
    attempts: int
    manifest: Optional[Path]
    valid: bool


def describe_traffic(path: Path) -> tuple[int, int, int, bool]:
    """Compute attempt and phase metrics from observed request intervals.

    :param path: Run directory containing private attempt records.
    :returns: Total observations, received bytes, GitLab attempts and visibility.
    """
    with (path / "attempts.csv").open() as stream:
        entries = list(csv.DictReader(stream))
    counts: Counter[str] = Counter()
    durations: dict[str, list[float]] = defaultdict(list)
    events: list[tuple[float, int]] = []
    windows: dict[str, list[tuple[float, float]]] = defaultdict(list)
    opaque = not entries
    for row in entries:
        peer = row["peer"]
        label = row["phase"]
        counts["bytes"] += int(row["size"])
        counts["retries"] += row["retry"] == "True"
        counts["redirects"] += 300 <= int(row["status"]) < 400
        counts["failures"] += row["failure"] == "True"
        counts["logical"] += row["retry"] == row["redirected"] == "False"
        if peer == "native-opaque" or row["sent"] != "True" or not row["end"]:
            opaque = True
            counts["unverified"] += 1
            continue
        counts[peer] += 1
        counts[f"{peer}.{label}"] += 1
        counts[f"{peer}.{label}.bytes"] += int(row["size"])
        start, end = float(row["start"]), float(row["end"])
        events.extend(((start, 1), (end, -1)))
        windows[label].append((start, end))
        durations[f"{peer}.response_ms"].append(1000 * (end - start))
        if row["first"]:
            durations[f"{peer}.ttfb_ms"].append(1000 * (float(row["first"]) - start))
        if row["rtt_ms"]:
            durations[f"{peer}.rtt_ms"].append(float(row["rtt_ms"]))
    in_flight = 0
    for _, change in sorted(events):
        in_flight += change
        counts["peak"] = max(counts["peak"], in_flight)
    # This is the longest timeline of non-overlapping intervals. Only a serial
    # run proves that all these waits were also causal dependencies.
    intervals = [pair for group in windows.values() for pair in group]
    finish = 0.0
    for start, end in sorted(intervals, key=lambda p: p[1]):
        if start >= finish:
            counts["nonoverlapping_waits"] += 1
            finish = end
    with (path / "phase.csv").open("x") as stream:
        writer = csv.writer(stream)
        writer.writerow(("metric", "count", "p50", "p95", "active_seconds"))
        for label, group in windows.items():
            end = duration = 0.0
            for start, stop in sorted(group):
                duration += max(0.0, stop - max(start, end))
                end = max(end, stop)
            writer.writerow((label, len(group), "", "", duration))
        for label, values in durations.items():
            measured = summary(values)
            writer.writerow((label, len(values), measured["p50"], measured["p95"], ""))
        for name, value in sorted(counts.items()):
            writer.writerow((name, value, "", "", ""))
    return len(entries), counts["bytes"], counts["gitlab"], not opaque


class Trial:
    """Own cumulative measurement ceilings and the immutable comparison inputs."""

    def __init__(self, args: argparse.Namespace):
        """Pin target and benchmark bytes before starting any worker.

        :param args: Comparison inputs.
        """
        self.args = args
        self.end = time.monotonic() + args.timeout
        self.requests = args.attempts
        self.bytes = args.bytes
        self.target = hashlib.sha256(args.target.read_bytes()).digest()
        self.harness = tree_digest(WORKER.parent)["digest"]
        self.project: Optional[str] = None
        self.digests: dict[str, str] = {}
        self.output = args.output_dir.resolve()
        self.output.mkdir(mode=0o700)
        with (self.output / "samples.csv").open("x") as stream:
            csv.writer(stream).writerow(
                (
                    "sample",
                    "variant",
                    "exit",
                    "wall_seconds",
                    "total_attempts",
                    "transfer_bytes",
                    "gitlab_attempts",
                    "verified",
                    "reason",
                    "harness",
                )
            )

    def run(self, label: str, variant: str, reference: Optional[Path] = None) -> Sample:
        """Time one invocation from worker startup through final output close.

        :param label: Unique trial label, including phase and ordinal.
        :param variant: Baseline, reference or installed operation.
        :param reference: Prior independent inventory for untimed comparison.
        :returns: Observed sample, even when incomplete.
        :raises RuntimeError: Measurement budgets, identities or worker evidence fail.
        """
        remaining = self.end - time.monotonic()
        if self.requests <= 0 or self.bytes <= 0 or remaining <= 0:
            raise RuntimeError("measurement_budget_exhausted")
        if (
            self.target != hashlib.sha256(self.args.target.read_bytes()).digest()
            or self.harness != tree_digest(WORKER.parent)["digest"]
        ):
            raise RuntimeError("comparison_inputs_changed")
        candidate = variant in ("candidate", "exact")
        root = self.args.candidate_root if candidate else self.args.baseline_root
        revision = self.args.candidate_sha if candidate else self.args.baseline_sha
        folder = self.output / f"{label}-{variant}"
        cmd = [
            sys.executable,
            "-B",
            str(WORKER),
            "--install",
            str(root.resolve()),
            "--revision",
            revision,
            "--variant",
            variant,
            "--attempts",
            str(self.requests),
            "--bytes",
            str(self.bytes),
            "--timeout",
            str(remaining),
            "--output-dir",
            str(folder),
            *arguments(self.args),
        ]
        env = {**os.environ, "CI_SKILLS_TARGET": str(self.args.target.resolve())}
        started = time.monotonic()
        try:
            result = subprocess.run(
                cmd,
                timeout=remaining,
                env=env,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            code = result.returncode
        except subprocess.TimeoutExpired:
            code = 124
        wall = time.monotonic() - started
        attempts = received = api = 0
        manifest = None
        reason = ""
        valid = False
        try:
            attempts, received, api, visible = describe_traffic(folder)
            self.requests -= attempts
            self.bytes -= received
            with (folder / "identity.csv").open() as stream:
                sha, digest, _, project, file, reported, failure = next(
                    csv.reader(stream)
                )
            if (
                sha != revision
                or self.digests.setdefault(sha, digest) != digest
                or not project
                or project != (self.project or project)
            ):
                raise RuntimeError("source_or_target_changed")
            self.project = project
            if file:
                manifest = Path(file).resolve()
                if not manifest.is_relative_to(folder) or not manifest.is_file():
                    raise RuntimeError("manifest_outside_run")
                items = {row.key: row for row in observations(manifest)}
                with (folder / "counts.csv").open("x") as stream:
                    csv.writer(stream).writerows(sorted(totals(items).items()))
            if code or int(reported):
                reason = failure or "operation_incomplete"
            elif not visible:
                reason = "http_visibility_incomplete"
            elif not manifest:
                reason = "manifest_missing"
            if reference and manifest:
                differences = reconcile(reference, manifest)
                with (folder / "differences.csv").open("x") as stream:
                    csv.writer(stream).writerows(
                        (item.problem, *item.key, item.detail) for item in differences
                    )
                if differences:
                    reason = "inventory_difference"
            valid = not reason
        except (
            OSError,
            ValueError,
            StopIteration,
            RuntimeError,
            csv.Error,
            KeyError,
        ) as exc:
            reason = type(exc).__name__
            raise RuntimeError("sample_unverifiable") from None
        finally:
            with (self.output / "samples.csv").open("a") as stream:
                csv.writer(stream).writerow(
                    (
                        label,
                        variant,
                        code,
                        wall,
                        attempts,
                        received,
                        api,
                        valid,
                        reason,
                        self.harness,
                    )
                )
            print(label, variant, code, f"{wall:.3f}s", attempts, reason, flush=True)
        return Sample(variant, wall, api, manifest, valid)

    def execute(self) -> bool:
        """Keep initial live baseline, untimed reference and paired samples distinct.

        :returns: Whether all measurements are complete, stable and comparable.
        """
        if self.args.before:
            self.run("installed", "legacy-exact")
            self.run("installed", "legacy-scan")
            return self.run("equivalent", "baseline").valid
        reference = self.run("before", "reference")
        if not reference.manifest:
            return False
        pairs: list[Mapping[str, Sample]] = []
        accepted = reference.valid
        for stage, count in (("warmup", 1), ("pair", self.args.pairs)):
            for index in range(count):
                pair = {
                    variant: self.run(
                        f"{stage}-{index + 1}", variant, reference.manifest
                    )
                    for variant in BenchmarkRun.order(index)
                }
                if stage == "pair":
                    pairs.append(pair)
                accepted &= all(item.valid for item in pair.values())
        after = self.run("after", "reference", reference.manifest)
        if not accepted or not after.valid:
            return False
        if not any(row.key.kind == "job" for row in observations(reference.manifest)):
            return False
        return _comparison(self.output, pairs)


def _comparison(root: Path, pairs: Sequence[Mapping[str, Sample]]) -> bool:
    """Summarize paired directions without treating warmups as samples.

    :param root: Private comparison directory.
    :param pairs: Eligible, drift-free matched runs.
    :returns: True only for lower median GitLab attempts and lower median wall time.
    """
    improved = True
    with (root / "comparison.csv").open("x") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
                "metric",
                "pairs",
                "wins",
                "before_p50",
                "after_p50",
                "before_p95",
                "after_p95",
                "reduction",
                "reduction_pct",
                "speedup",
            )
        )
        for metric in ("elapsed", "attempts"):
            first = [getattr(pair["baseline"], metric) for pair in pairs]
            second = [getattr(pair["candidate"], metric) for pair in pairs]
            a, b = summary(first), summary(second)
            delta = a["p50"] - b["p50"]
            improved &= delta > 0 and b["p50"] > 0
            writer.writerow(
                (
                    metric,
                    len(pairs),
                    sum(x > y for x, y in zip(first, second, strict=True)),
                    a["p50"],
                    b["p50"],
                    a["p95"],
                    b["p95"],
                    delta,
                    100 * delta / a["p50"] if a["p50"] else "",
                    a["p50"] / b["p50"] if b["p50"] else "",
                )
            )
    return improved


def main() -> int:
    """Validate limits and run one authorized comparison or a no-write dry run.

    :returns: Two for a missing proof, incomplete operation or budget failure.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    workload(parser)
    parser.add_argument(
        "--target", type=Path, required=True, help="explicit project-bound target"
    )
    parser.add_argument(
        "--output-dir", type=Path, required=True, help="new private results directory"
    )
    parser.add_argument(
        "--baseline-root", type=Path, required=True, help="installed baseline skill"
    )
    parser.add_argument(
        "--baseline-sha", required=True, help="verified baseline revision"
    )
    parser.add_argument(
        "--candidate-root", type=Path, help="isolated installed candidate"
    )
    parser.add_argument("--candidate-sha", help="verified candidate revision")
    parser.add_argument(
        "--pairs", type=int, default=5, help="number of alternating pairs (1–20)"
    )
    parser.add_argument(
        "--attempts", type=int, required=True, help="total HTTP attempt ceiling"
    )
    parser.add_argument(
        "--bytes", type=int, required=True, help="total response byte ceiling"
    )
    parser.add_argument("--timeout", type=int, required=True, help="total seconds")
    parser.add_argument(
        "--before",
        action="store_true",
        help="capture legacy reads and equivalent baseline only",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report the plan without access or writes",
    )
    args = parser.parse_args()
    if not (args.pipeline_range or args.job_range) or (
        args.before and not args.pipeline_range
    ):
        parser.error("select a range, including a pipeline range for --before")
    if not args.before and not (args.candidate_root and args.candidate_sha):
        parser.error("paired trials require candidate root and SHA")
    if not (
        1 <= args.pairs <= 20
        and 0 < args.attempts <= MAX_ATTEMPTS
        and 0 < args.bytes <= MAX_TRANSFER
        and 0 < args.timeout <= MAX_SECONDS
    ):
        parser.error("invalid sample count or measurement budget")
    if args.dry_run:
        print("DRY_RUN", 3 if args.before else 4 + 2 * args.pairs, "worker invocations")
        return 0
    os.umask(0o077)
    try:
        complete = Trial(args).execute()
    except (RuntimeError, OSError, ValueError) as exc:
        print("BLOCKED", type(exc).__name__, file=sys.stderr)
        return 2
    return 0 if complete else 2


if __name__ == "__main__":
    raise SystemExit(main())
