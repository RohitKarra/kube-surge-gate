#!/usr/bin/env python3
"""kube-surge-gate release quality gate.

Parses Apache JMeter result files (JTL CSV or JTL XML) and fails the build
when the release violates its SLO thresholds:

- error rate        <= --max-error-rate   (default 1.0 %)
- p95 latency       <= --max-p95-ms      (default 500 ms)
- p99 latency       <= --max-p99-ms      (default 1500 ms)
- HTTP 5xx rate     <= --max-5xx-rate    (optional, unchecked when omitted)
- min throughput    >= --min-throughput  (default 0 req/s, i.e. unchecked)
- 504/timeout count <= --max-timeouts    (default 0)

Usage (CI):
    python scripts/quality-gate.py --results jmeter/results/results.jtl \\
        --max-error-rate 1.0 --max-p95-ms 500

Usage (local, with a JMeter summary JSON produced by `jmeter -o`):
    python scripts/quality-gate.py --summary results/summary.json

Exit codes: 0 = gate passed, 1 = gate failed (threshold breach),
2 = usage / input error (unreadable or empty results file).

Only the Python standard library is used so the gate runs in any CI
runner without extra dependencies.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Sample:
    elapsed_ms: float
    success: bool
    response_code: str
    label: str = ""


def _empty_5xx_summary() -> dict:
    return {
        "total": 0,
        "rate_pct": 0.0,
        "breakdown": {"502": 0, "503": 0, "504": 0},
    }


@dataclass
class GateResult:
    total: int = 0
    errors: int = 0
    timeouts: int = 0
    error_rate_pct: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    mean_ms: float = 0.0
    min_ms: float = 0.0
    max_ms: float = 0.0
    throughput_rps: float = 0.0
    duration_s: float = 0.0
    http_5xx: dict = field(default_factory=_empty_5xx_summary)
    breaches: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.breaches

    def to_dict(self) -> dict:
        return {
            "total_requests": self.total,
            "errors": self.errors,
            "timeouts_504": self.timeouts,
            "error_rate_pct": round(self.error_rate_pct, 3),
            "p50_ms": round(self.p50_ms, 1),
            "p95_ms": round(self.p95_ms, 1),
            "p99_ms": round(self.p99_ms, 1),
            "mean_ms": round(self.mean_ms, 1),
            "min_ms": round(self.min_ms, 1),
            "max_ms": round(self.max_ms, 1),
            "throughput_rps": round(self.throughput_rps, 2),
            "duration_s": round(self.duration_s, 1),
            "http_5xx": self.http_5xx,
            "breaches": self.breaches,
            "passed": self.passed,
        }


def percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile (the same definition JMeter's Aggregate Report uses)."""
    if not sorted_values:
        return 0.0
    rank = math.ceil(pct / 100.0 * len(sorted_values))
    return sorted_values[max(0, min(rank - 1, len(sorted_values) - 1))]


def summarize_5xx(samples: list[Sample], total_requests: int) -> dict:
    breakdown = {"502": 0, "503": 0, "504": 0}
    total_5xx = 0
    for sample in samples:
        code = sample.response_code.strip()
        if code in breakdown:
            breakdown[code] += 1
        if code.isdigit() and 500 <= int(code) <= 599:
            total_5xx += 1
    rate_pct = (100.0 * total_5xx / total_requests) if total_requests else 0.0
    return {
        "total": total_5xx,
        "rate_pct": round(rate_pct, 4),
        "breakdown": breakdown,
    }


def _normalize_5xx_summary(raw_5xx: object) -> dict:
    if not isinstance(raw_5xx, dict):
        return _empty_5xx_summary()
    raw_breakdown = raw_5xx.get("breakdown")
    if not isinstance(raw_breakdown, dict):
        raw_breakdown = {}
    return {
        "total": int(raw_5xx.get("total", 0) or 0),
        "rate_pct": float(raw_5xx.get("rate_pct", 0.0) or 0.0),
        "breakdown": {
            "502": int(raw_breakdown.get("502", 0) or 0),
            "503": int(raw_breakdown.get("503", 0) or 0),
            "504": int(raw_breakdown.get("504", 0) or 0),
        },
    }


def parse_jtl_csv(path: Path) -> list[Sample]:
    samples: list[Sample] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"{path}: empty CSV file")
        lower = {name.lower(): name for name in reader.fieldnames}
        elapsed_key = lower.get("elapsed")
        success_key = lower.get("success")
        code_key = lower.get("responsecode") or lower.get("response_code")
        label_key = lower.get("label")
        if elapsed_key is None or success_key is None:
            raise ValueError(
                f"{path}: CSV must contain 'elapsed' and 'success' columns; "
                f"found {reader.fieldnames}"
            )
        for row in reader:
            try:
                elapsed = float(row[elapsed_key])
            except (TypeError, ValueError):
                continue
            success_raw = str(row[success_key]).strip().lower()
            success = success_raw in ("true", "1", "yes")
            code = str(row[code_key]).strip() if code_key else ""
            label = str(row[label_key]).strip() if label_key else ""
            samples.append(Sample(elapsed, success, code, label))
    return samples


def parse_jtl_xml(path: Path) -> list[Sample]:
    tree = ET.parse(path)
    root = tree.getroot()
    samples: list[Sample] = []
    for element in root.iter():
        if element.tag not in ("httpSample", "sample"):
            continue
        try:
            elapsed = float(element.get("t", "0"))
        except ValueError:
            continue
        success = str(element.get("s", "false")).lower() == "true"
        code = str(element.get("rc", "") or "")
        label = str(element.get("lb", "") or "")
        samples.append(Sample(elapsed, success, code, label))
    return samples


def parse_results(path: Path) -> list[Sample]:
    if not path.exists():
        raise FileNotFoundError(f"results file not found: {path}")
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if not text.strip():
        raise ValueError(f"{path}: results file is empty")
    if text.lstrip().startswith("<"):
        samples = parse_jtl_xml(path)
    else:
        samples = parse_jtl_csv(path)
    if not samples:
        raise ValueError(f"{path}: no samples parsed from results file")
    return samples


def evaluate(
    samples: list[Sample],
    *,
    max_error_rate: float,
    max_p95_ms: float,
    max_p99_ms: float,
    min_throughput: float,
    max_timeouts: int,
    max_5xx_rate: float | None = None,
    duration_s: float | None = None,
) -> GateResult:
    result = GateResult(total=len(samples))
    latencies = sorted(sample.elapsed_ms for sample in samples)
    result.errors = sum(1 for s in samples if not s.success)
    result.timeouts = sum(
        1 for s in samples if s.response_code in ("504", "408", "Non HTTP response code")
    )
    result.error_rate_pct = 100.0 * result.errors / result.total if result.total else 0.0
    result.p50_ms = percentile(latencies, 50)
    result.p95_ms = percentile(latencies, 95)
    result.p99_ms = percentile(latencies, 99)
    result.mean_ms = sum(latencies) / len(latencies) if latencies else 0.0
    result.min_ms = latencies[0] if latencies else 0.0
    result.max_ms = latencies[-1] if latencies else 0.0
    result.http_5xx = summarize_5xx(samples, result.total)
    if duration_s is None:
        # Throughput from the latency distribution is meaningless; estimate
        # the wall-clock span from the sample count only when the caller
        # cannot supply it. Callers should pass the real duration.
        duration_s = max(result.mean_ms / 1000.0, 1.0)
    result.duration_s = duration_s
    result.throughput_rps = result.total / duration_s if duration_s > 0 else 0.0

    if result.error_rate_pct > max_error_rate:
        result.breaches.append(
            f"error rate {result.error_rate_pct:.2f}% exceeds max {max_error_rate:.2f}%"
        )
    if result.p95_ms > max_p95_ms:
        result.breaches.append(
            f"p95 latency {result.p95_ms:.0f} ms exceeds max {max_p95_ms:.0f} ms"
        )
    if result.p99_ms > max_p99_ms:
        result.breaches.append(
            f"p99 latency {result.p99_ms:.0f} ms exceeds max {max_p99_ms:.0f} ms"
        )
    if max_5xx_rate is not None and result.http_5xx["rate_pct"] > max_5xx_rate:
        result.breaches.append(
            f"HTTP 5xx rate {result.http_5xx['rate_pct']:.2f}% exceeds max {max_5xx_rate:.2f}%"
        )
    if min_throughput > 0 and result.throughput_rps < min_throughput:
        result.breaches.append(
            f"throughput {result.throughput_rps:.1f} req/s below min {min_throughput:.1f} req/s"
        )
    if result.timeouts > max_timeouts:
        result.breaches.append(
            f"{result.timeouts} timeout/504 responses exceed max {max_timeouts}"
        )
    return result


def load_summary_json(path: Path) -> GateResult:
    data = json.loads(path.read_text(encoding="utf-8"))
    result = GateResult(
        total=int(data.get("total_requests", 0)),
        errors=int(data.get("errors", 0)),
        timeouts=int(data.get("timeouts_504", 0)),
        error_rate_pct=float(data.get("error_rate_pct", 0.0)),
        p50_ms=float(data.get("p50_ms", 0.0)),
        p95_ms=float(data.get("p95_ms", 0.0)),
        p99_ms=float(data.get("p99_ms", 0.0)),
        mean_ms=float(data.get("mean_ms", 0.0)),
        throughput_rps=float(data.get("throughput_rps", 0.0)),
        duration_s=float(data.get("duration_s", 0.0)),
        http_5xx=_normalize_5xx_summary(data.get("http_5xx")),
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="kube-surge-gate release quality gate (JMeter results -> pass/fail)"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--results", type=Path, help="JMeter .jtl file (CSV or XML)")
    group.add_argument("--summary", type=Path, help="Pre-computed summary JSON")
    parser.add_argument("--max-error-rate", type=float, default=1.0)
    parser.add_argument("--max-p95-ms", type=float, default=500.0)
    parser.add_argument("--max-p99-ms", type=float, default=1500.0)
    parser.add_argument(
        "--max-5xx-rate",
        type=float,
        default=None,
        help="Optional maximum allowed HTTP 5xx error rate (percentage)",
    )
    parser.add_argument("--min-throughput", type=float, default=0.0)
    parser.add_argument("--max-timeouts", type=int, default=0)
    parser.add_argument("--duration-s", type=float, default=None,
                        help="Wall-clock test duration in seconds (for throughput)")
    parser.add_argument("--output", type=Path, default=None,
                        help="Write JSON summary to this path")
    args = parser.parse_args(argv)

    try:
        if args.summary is not None:
            result = load_summary_json(args.summary)
            # Threshold check on the summary values directly:
            breaches: list[str] = []
            if result.error_rate_pct > args.max_error_rate:
                breaches.append(
                    f"error rate {result.error_rate_pct:.2f}% exceeds max "
                    f"{args.max_error_rate:.2f}%"
                )
            if result.p95_ms > args.max_p95_ms:
                breaches.append(
                    f"p95 latency {result.p95_ms:.0f} ms exceeds max {args.max_p95_ms:.0f} ms"
                )
            if result.p99_ms > args.max_p99_ms:
                breaches.append(
                    f"p99 latency {result.p99_ms:.0f} ms exceeds max {args.max_p99_ms:.0f} ms"
                )
            if (
                args.max_5xx_rate is not None
                and result.http_5xx["rate_pct"] > args.max_5xx_rate
            ):
                breaches.append(
                    f"HTTP 5xx rate {result.http_5xx['rate_pct']:.2f}% exceeds max "
                    f"{args.max_5xx_rate:.2f}%"
                )
            if args.min_throughput > 0 and result.throughput_rps < args.min_throughput:
                breaches.append(
                    f"throughput {result.throughput_rps:.1f} req/s below min "
                    f"{args.min_throughput:.1f} req/s"
                )
            if result.timeouts > args.max_timeouts:
                breaches.append(
                    f"{result.timeouts} timeout/504 responses exceed max {args.max_timeouts}"
                )
            result.breaches = breaches
        else:
            samples = parse_results(args.results)
            result = evaluate(
                samples,
                max_error_rate=args.max_error_rate,
                max_p95_ms=args.max_p95_ms,
                max_p99_ms=args.max_p99_ms,
                min_throughput=args.min_throughput,
                max_timeouts=args.max_timeouts,
                max_5xx_rate=args.max_5xx_rate,
                duration_s=args.duration_s,
            )
    except (FileNotFoundError, ValueError, ET.ParseError, json.JSONDecodeError) as exc:
        print(f"quality-gate: input error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result.to_dict(), indent=2))
    if args.output is not None:
        args.output.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
    if result.passed:
        print("QUALITY GATE: PASS")
        return 0
    print("QUALITY GATE: FAIL")
    for breach in result.breaches:
        print(f"  - {breach}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())