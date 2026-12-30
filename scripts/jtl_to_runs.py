#!/usr/bin/env python3
"""Convert two JMeter CSV result files to measured benchmark_report.py runs."""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from benchmark_report import RunResult, Step


@dataclass
class Bucket:
    users: int = 0
    errors: int = 0
    timeouts: int = 0
    # Keep counts per millisecond rather than a copy of every sample.
    latencies: Counter[int] = field(default_factory=Counter)

    def percentile_95(self) -> int:
        rank = math.ceil(0.95 * self.latencies.total())
        for ms in sorted(self.latencies):
            rank -= self.latencies[ms]
            if rank <= 0:
                return ms
        raise ValueError("empty latency distribution")


def samples(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        required = {"timeStamp", "elapsed", "success", "allThreads", "responseCode"}
        missing = required.difference(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path}: missing columns {', '.join(sorted(missing))}")
        for row in reader:
            try:
                timestamp = int(row["timeStamp"])
                elapsed = int(row["elapsed"])
                users = int(row["allThreads"])
                success = (row["success"] or "").strip().lower()
                if min(timestamp, elapsed, users) < 0 or success not in ("true", "false"):
                    raise ValueError
                if None in row or None in row.values():
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path}: invalid sample at line {reader.line_num}") from exc
            yield timestamp, elapsed, users, success == "true", row["responseCode"].strip()


def convert(path: Path, strategy: str, seconds: int) -> RunResult:
    # JMeter can emit samples in completion order. Find the true start before
    # assigning any buckets, without keeping the entire file in memory.
    start = min((sample[0] for sample in samples(path)), default=None)
    if start is None:
        raise ValueError(f"{path}: no samples")
    buckets = defaultdict(Bucket)
    for timestamp, elapsed, users, success, code in samples(path):
        t = (timestamp - start) // (seconds * 1000) * seconds
        bucket = buckets[t]
        bucket.users = max(bucket.users, users)
        bucket.latencies[elapsed] += 1
        bucket.errors += not success
        bucket.timeouts += code in ("504", "408", "Non HTTP response code")

    run = RunResult(strategy=strategy, simulated=False)
    for t, bucket in sorted(buckets.items()):
        count = bucket.latencies.total()
        run.total_requests += count
        run.total_errors += bucket.errors
        run.timeouts_504 += bucket.timeouts
        if bucket.errors:
            run.time_to_error_free_s = t + seconds
        run.steps.append(Step(
            t=t, users=bucket.users, demand_rps=count / seconds,
            replicas=0, utilisation=0.0,  # not recorded by JMeter
            p95_ms=bucket.percentile_95(), error_rate_pct=100 * bucket.errors / count,
            timeouts=bucket.timeouts,
        ))
    latencies = [s.p95_ms for s in run.steps]
    run.error_rate_pct = 100 * run.total_errors / run.total_requests
    run.p95_ms = statistics.median(latencies)
    run.mean_p95_ms = statistics.mean(latencies)
    run.max_p95_ms = max(latencies)
    return run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reactive-cpu", required=True, type=Path, metavar="CPU.jtl")
    parser.add_argument("--predictive-queue", required=True, type=Path, metavar="KEDA.jtl")
    parser.add_argument("--step-seconds", type=int, default=15, help="bucket width in seconds (default 15)")
    parser.add_argument("--output", type=Path, default=Path("runs.json"))
    args = parser.parse_args()
    if args.step_seconds <= 0:
        parser.error("--step-seconds must be positive")
    try:
        if args.output.exists() and any(
            args.output.samefile(path) for path in (args.reactive_cpu, args.predictive_queue)
        ):
            parser.error("--output must differ from both input files")
        runs = [
            convert(args.reactive_cpu, "reactive-cpu", args.step_seconds),
            convert(args.predictive_queue, "predictive-queue", args.step_seconds),
        ]
        args.output.write_text(json.dumps([asdict(r) for r in runs], indent=2) + "\n", encoding="utf-8")
    except (OSError, csv.Error, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
