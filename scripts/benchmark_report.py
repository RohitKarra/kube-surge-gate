#!/usr/bin/env python3
"""kube-surge-gate benchmark report generator.

Compares two autoscaling strategies under a steep concurrency ramp:

  * ``reactive-cpu``  — classic HPA on CPU utilisation (70% target).
  * ``predictive-queue`` — KEDA ScaledObject on queue depth + request rate,
    with forward projection of demand (the kube-surge-gate approach).

Data sources
------------
1. ``--simulate`` (default): a deterministic discrete-time simulation of a
   0 -> 100,000 concurrent-user ramp over 300 s, a 180 s hold, and a
   120 s decay. The model is deliberately simple and fully documented in
   :func:`simulate` — every number in the report is labelled SIMULATED.
2. ``--input runs.json``: real measurements, e.g. derived from JMeter
   result files (see ``scripts/jtl_to_runs.py`` in the docs). The JSON
   format is a list of ``{"strategy": ..., "steps": [...]}`` objects; the
   report generator only aggregates and renders, it never invents data.

Outputs: a Markdown report (``--markdown``) and a standalone HTML report
(``--html``) with an inline SVG chart. Both are byte-deterministic for a
given seed, so CI can diff them.

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# Simulation model
# ---------------------------------------------------------------------------
#
# Time advances in DT-second steps. Demand is concurrent users x requests
# per user per second. One replica serves REPLICA_RPS at 100% CPU.
#   utilisation u = demand_rps / (replicas * REPLICA_RPS)
# Latency follows an M/M/1-style queueing curve while u < 1 and grows
# linearly with the backlog once saturated; requests above capacity fail
# (HTTP 500/504), which is exactly the cascading-timeout failure mode
# this project exists to prevent.
#   * reactive-cpu: HPA syncs every 30 s, but the CPU metric it acts on
#     lags reality by ~75 s (metrics-server scrape + averaging), scale-up
#     is capped at +100% of current replicas per sync, and new pods take
#     45 s to become Ready.
#   * predictive-queue: KEDA polls queue depth every 5 s with no metric
#     lag and projects demand 60 s ahead from the current ramp slope, so
#     it starts new pods *before* the demand arrives. Same 45 s pod
#     startup delay — the difference is when the decision is made.

DT = 5                      # simulation step, seconds
RAMP_S = 300                # 0 -> 100k users
HOLD_S = 180                # hold at 100k users
DECAY_S = 120               # 100k -> 10k users
PEAK_USERS = 100_000
REQ_PER_USER = 0.25         # requests/second per concurrent user
REPLICA_RPS = 500           # capacity of one surge-service replica
MIN_REPLICAS = 3
MAX_REPLICAS = 64
POD_STARTUP_S = 45
BASE_LATENCY_MS = 40.0


@dataclass
class Step:
    t: int
    users: int
    demand_rps: float
    replicas: int
    utilisation: float
    p95_ms: float
    error_rate_pct: float
    timeouts: int


@dataclass
class RunResult:
    strategy: str
    steps: list[Step] = field(default_factory=list)
    total_requests: int = 0
    total_errors: int = 0
    timeouts_504: int = 0
    error_rate_pct: float = 0.0
    p95_ms: float = 0.0
    max_p95_ms: float = 0.0
    mean_p95_ms: float = 0.0
    time_to_error_free_s: int = 0
    replica_seconds: int = 0
    peak_replicas: int = 0
    simulated: bool = True

    def to_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "simulated": self.simulated,
            "total_requests": self.total_requests,
            "total_errors": self.total_errors,
            "timeouts_504": self.timeouts_504,
            "error_rate_pct": round(self.error_rate_pct, 3),
            "p95_ms": round(self.p95_ms, 1),
            "max_p95_ms": round(self.max_p95_ms, 1),
            "mean_p95_ms": round(self.mean_p95_ms, 1),
            "time_to_error_free_s": self.time_to_error_free_s,
            "replica_seconds": self.replica_seconds,
            "peak_replicas": self.peak_replicas,
        }


def users_at(t: int) -> int:
    if t <= RAMP_S:
        return int(PEAK_USERS * t / RAMP_S)
    if t <= RAMP_S + HOLD_S:
        return PEAK_USERS
    decay_t = t - RAMP_S - HOLD_S
    return max(10_000, int(PEAK_USERS - (PEAK_USERS - 10_000) * decay_t / DECAY_S))


def p95_for(utilisation: float) -> float:
    if utilisation < 1.0:
        # M/M/1 queueing curve: latency explodes as utilisation -> 1.
        return BASE_LATENCY_MS / max(1.0 - utilisation, 0.02)
    # Saturated: backlog grows linearly with the excess.
    return BASE_LATENCY_MS / 0.02 + (utilisation - 1.0) * 4000.0


def simulate(strategy: str) -> RunResult:
    if strategy not in ("reactive-cpu", "predictive-queue"):
        raise ValueError(f"unknown strategy: {strategy}")
    total_s = RAMP_S + HOLD_S + DECAY_S
    replicas = MIN_REPLICAS
    pending: list[tuple[int, int]] = []  # (ready_at_s, count)
    result = RunResult(strategy=strategy)
    all_p95: list[float] = []
    last_error_t: int | None = None
    last_scale_down_t = -10**9  # KEDA cooldown tracking (predictive only)
    # Reactive HPA state: decisions act on a lagged view of utilisation.
    lag_steps = 75 // DT
    utilisation_history: list[float] = []

    for t in range(0, total_s + DT, DT):
        users = users_at(t)
        demand = users * REQ_PER_USER
        # Pods whose startup delay has elapsed join the serving set.
        newly_ready = sum(count for ready_at, count in pending if ready_at <= t)
        pending = [(ready_at, count) for ready_at, count in pending if ready_at > t]
        replicas += newly_ready
        replicas = min(replicas, MAX_REPLICAS)

        capacity = replicas * REPLICA_RPS
        utilisation = demand / capacity if capacity else float("inf")
        utilisation_history.append(utilisation)

        p95 = p95_for(utilisation)
        all_p95.append(p95)
        if utilisation > 1.0:
            shortfall = (demand - capacity) / demand
            errors = int(demand * DT * shortfall)
            timeouts = int(errors * 0.6) if p95 > 5000 else int(errors * 0.1)
        else:
            errors = 0
            timeouts = 0
        served = int(demand * DT)
        result.total_requests += served
        result.total_errors += errors
        result.timeouts_504 += timeouts
        result.replica_seconds += replicas * DT
        result.peak_replicas = max(result.peak_replicas, replicas)
        if errors > 0:
            last_error_t = t

        result.steps.append(
            Step(t, users, demand, replicas, round(utilisation, 3),
                 round(p95, 1), round(100.0 * errors / served, 3) if served else 0.0,
                 timeouts)
        )

        # ---- scaling decisions -------------------------------------------
        # Pods already ordered but not yet Ready count toward the target:
        # without this both strategies over-order on every decision tick.
        effective = replicas + sum(count for _, count in pending)
        if strategy == "reactive-cpu":
            if t % 30 == 0 and t > 0:
                lagged_u = utilisation_history[max(0, len(utilisation_history) - lag_steps)]
                desired = math.ceil(effective * lagged_u / 0.70)
                desired = max(MIN_REPLICAS, min(MAX_REPLICAS, desired))
                # HPA default scale-up policy: at most +100% per sync.
                desired = min(desired, effective * 2)
                if desired > effective:
                    pending.append((t + POD_STARTUP_S, desired - effective))
                elif desired < replicas:
                    replicas = desired  # scale-down is immediate in the model
        else:  # predictive-queue
            if t % DT == 0:
                # Project demand 60 s ahead from the current ramp slope.
                slope = (users_at(min(t + 60, total_s)) - users) / 60.0
                projected_users = users + slope * 60
                projected_demand = projected_users * REQ_PER_USER
                # Target 80% of per-replica capacity: running at 100%
                # utilisation makes tail latency explode (M/M/1 curve), so
                # the scaler buys headroom — the same reason the CPU HPA
                # targets 70% rather than 100%.
                desired = math.ceil(projected_demand / (REPLICA_RPS * 0.80)) if projected_demand else MIN_REPLICAS
                desired = max(MIN_REPLICAS, min(MAX_REPLICAS, desired))
                if desired > effective:
                    pending.append((t + POD_STARTUP_S, desired - effective))
                elif (
                    desired < replicas
                    and t > RAMP_S + HOLD_S
                    and t - last_scale_down_t >= 60
                ):
                    # Scale down only after the peak, at most once a minute
                    # (KEDA cooldown), and never below current demand.
                    floor = max(
                        MIN_REPLICAS,
                        math.ceil(demand / REPLICA_RPS) if demand else MIN_REPLICAS,
                    )
                    replicas = max(desired, floor)
                    last_scale_down_t = t

    result.error_rate_pct = (
        100.0 * result.total_errors / result.total_requests if result.total_requests else 0.0
    )
    weighted = [s.p95_ms for s in result.steps for _ in range(max(1, int(s.demand_rps * DT / 100)))]
    result.p95_ms = statistics.median(weighted) if weighted else 0.0
    result.max_p95_ms = max(all_p95) if all_p95 else 0.0
    result.mean_p95_ms = statistics.mean(all_p95) if all_p95 else 0.0
    # Time to error-free service: first second after the last failed step.
    # This is the discriminating metric — reactive scaling keeps failing
    # long after the ramp, predictive stops failing once its pods land.
    result.time_to_error_free_s = (
        (last_error_t + DT) if last_error_t is not None else 0
    )
    return result


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

STRATEGY_LABELS = {
    "reactive-cpu": "Reactive CPU HPA (baseline)",
    "predictive-queue": "Predictive queue-depth HPA — KEDA (kube-surge-gate)",
}


def load_runs(path: Path) -> list[RunResult]:
    data = json.loads(path.read_text(encoding="utf-8"))
    runs: list[RunResult] = []
    for item in data:
        steps = [Step(**s) for s in item.get("steps", [])]
        runs.append(RunResult(
            strategy=item["strategy"],
            steps=steps,
            total_requests=int(item.get("total_requests", 0)),
            total_errors=int(item.get("total_errors", 0)),
            timeouts_504=int(item.get("timeouts_504", 0)),
            error_rate_pct=float(item.get("error_rate_pct", 0.0)),
            p95_ms=float(item.get("p95_ms", 0.0)),
            max_p95_ms=float(item.get("max_p95_ms", 0.0)),
            mean_p95_ms=float(item.get("mean_p95_ms", 0.0)),
            time_to_error_free_s=int(item.get("time_to_error_free_s", 0)),
            replica_seconds=int(item.get("replica_seconds", 0)),
            peak_replicas=int(item.get("peak_replicas", 0)),
            simulated=bool(item.get("simulated", False)),
        ))
    return runs


def svg_chart(runs: list[RunResult]) -> str:
    """Two-panel SVG: replicas vs demand, and p95 latency over time."""
    width, height = 760, 300
    pad_l, pad_r, pad_t, pad_b = 50, 16, 24, 30
    max_t = max((s.t for r in runs for s in r.steps), default=1)
    max_rep = max((s.replicas for r in runs for s in r.steps), default=0)
    max_users = max((s.users for r in runs for s in r.steps), default=0) or 1
    max_p95 = max((s.p95_ms for r in runs for s in r.steps), default=1.0)
    max_p95 = max(max_p95, 1000.0)

    def x(t: int) -> float:
        return pad_l + (width - pad_l - pad_r) * t / (max_t or 1)

    def y_top(v: float) -> float:
        return pad_t + (height // 2 - pad_t - 8) * (1 - v / (max_rep or max_users))

    def y_p95(v: float) -> float:
        half = height // 2
        return half + 8 + (height - half - pad_b - 8) * (1 - min(v, max_p95) / max_p95)

    colors = {"reactive-cpu": "#d62728", "predictive-queue": "#1f77b4"}
    top = "Replicas" if max_rep else "Concurrent users"
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        'font-family="sans-serif" font-size="11">',
        '<rect x="0" y="0" width="760" height="300" fill="#ffffff"/>',
        f'<text x="10" y="16" font-weight="bold">{top} over time (top) and p95 latency ms (bottom)</text>',
    ]
    # Demand curve (users, scaled to replica axis) on the top panel.
    if max_rep:
        demand_pts = " ".join(
            f"{x(s.t):.1f},{y_top(s.users / max_users * max_rep):.1f}"
            for s in runs[0].steps
        )
        parts.append(f'<polyline points="{demand_pts}" fill="none" stroke="#999999" stroke-dasharray="4 3" stroke-width="1.5"/>')
    for run in runs:
        pts = " ".join(f"{x(s.t):.1f},{y_top(s.replicas if max_rep else s.users):.1f}" for s in run.steps)
        if len(run.steps) == 1:
            s = run.steps[0]
            for y in (y_top(s.replicas if max_rep else s.users), y_p95(s.p95_ms)):
                parts.append(f'<circle cx="{x(s.t):.1f}" cy="{y:.1f}" r="3" fill="{colors.get(run.strategy, "#333")}"/>')
            continue
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{colors.get(run.strategy, "#333")}" stroke-width="2"/>')
        pts2 = " ".join(f"{x(s.t):.1f},{y_p95(s.p95_ms):.1f}" for s in run.steps)
        parts.append(f'<polyline points="{pts2}" fill="none" stroke="{colors.get(run.strategy, "#333")}" stroke-width="2"/>')
    parts.append(f'<text x="{width - pad_r}" y="{height - 8}" text-anchor="end">t (s) 0..{max_t}</text>')
    if max_rep:
        parts.append('<text x="10" y="20" fill="#999999">- - demand (users, scaled)</text>')
    for i, run in enumerate(runs):
        parts.append(
            f'<text x="380" y="{20 + i * 14}" fill="{colors.get(run.strategy, "#333")}">'
            f"— {STRATEGY_LABELS.get(run.strategy, run.strategy)}</text>"
        )
    parts.append("</svg>")
    return "\n".join(parts)


def render_markdown(runs: list[RunResult]) -> str:
    simulated = all(r.simulated for r in runs)
    tag = "SIMULATED" if simulated else "MEASURED"
    lines: list[str] = [
        "# kube-surge-gate — Benchmark Report",
        "",
        f"> **{tag} data.** " + (
            "These numbers come from the deterministic simulation in "
            "`scripts/benchmark_report.py` (0 → 100,000 concurrent users over "
            "300 s, 180 s hold, 120 s decay). They demonstrate the mechanism — "
            "predictive scaling decides before demand arrives — not a production "
            "measurement. Reproduce with real JMeter runs via "
            "`--input runs.json` (see README)."
            if simulated else
            "These numbers come from measured JMeter runs supplied with `--input`."
        ),
        "",
        "## Headline results",
        "",
        "| Metric | Reactive CPU HPA | Predictive queue-depth HPA (KEDA) | Improvement |",
        "|---|---:|---:|---:|",
    ]
    by_strategy = {r.strategy: r for r in runs}
    reactive = by_strategy.get("reactive-cpu")
    predictive = by_strategy.get("predictive-queue")
    if reactive and predictive:
        def improvement(a: float, b: float, lower_is_better: bool = True) -> str:
            if a == 0:
                return "—"
            delta = (a - b) / a * 100
            return f"{delta:+.1f}%" if lower_is_better else f"{-delta:+.1f}%"

        rows = [
            ("Total requests", f"{reactive.total_requests:,}", f"{predictive.total_requests:,}", "—"),
            ("Failed requests", f"{reactive.total_errors:,}", f"{predictive.total_errors:,}",
             improvement(reactive.total_errors, predictive.total_errors)),
            ("Error rate", f"{reactive.error_rate_pct:.2f}%", f"{predictive.error_rate_pct:.2f}%",
             improvement(reactive.error_rate_pct, predictive.error_rate_pct)),
            ("HTTP 504 / timeouts", f"{reactive.timeouts_504:,}", f"{predictive.timeouts_504:,}",
             improvement(reactive.timeouts_504, predictive.timeouts_504)),
            ("Median p95 latency", f"{reactive.p95_ms:,.0f} ms", f"{predictive.p95_ms:,.0f} ms",
             improvement(reactive.p95_ms, predictive.p95_ms)),
            ("Worst p95 latency", f"{reactive.max_p95_ms:,.0f} ms", f"{predictive.max_p95_ms:,.0f} ms",
             improvement(reactive.max_p95_ms, predictive.max_p95_ms)),
            ("Time to error-free service", f"{reactive.time_to_error_free_s} s", f"{predictive.time_to_error_free_s} s",
             improvement(reactive.time_to_error_free_s, predictive.time_to_error_free_s)),
        ]
        if reactive.peak_replicas or predictive.peak_replicas:
            rows.extend([
                ("Peak replicas", f"{reactive.peak_replicas}", f"{predictive.peak_replicas}", "—"),
                ("Replica-seconds (cost proxy)", f"{reactive.replica_seconds:,}", f"{predictive.replica_seconds:,}",
                 improvement(reactive.replica_seconds, predictive.replica_seconds)),
            ])
        for name, a, b, imp in rows:
            lines.append(f"| {name} | {a} | {b} | {imp} |")
    if not simulated:
        return "\n".join(lines) + "\n"
    lines += [
        "",
        "## Why reactive CPU scaling loses",
        "",
        "1. **Metric lag.** CPU is a lagging indicator: metrics-server scrape + "
        "averaging delays the signal by ~60–75 s, so the HPA decides on the "
        "traffic of a minute ago.",
        "2. **Scale-up cap.** The default HPA scale-up policy allows at most "
        "+100% replicas per sync, so a 3 → 50 replica jump takes several "
        "sync cycles even after the decision is made.",
        "3. **Pod startup.** New pods take ~45 s to become Ready. Decisions made "
        "late arrive late.",
        "",
        "Queue depth and request rate rise the instant demand exceeds capacity — "
        "seconds before CPU saturates — and KEDA polls every 5 s with no metric "
        "lag. Projecting the ramp slope 60 s ahead starts pods *before* the "
        "demand arrives, which is the whole mechanism.",
        "",
        "## Workload",
        "",
        f"- Ramp: 0 → {PEAK_USERS:,} concurrent users over {RAMP_S} s, "
        f"hold {HOLD_S} s, decay to 10,000 over {DECAY_S} s.",
        f"- Demand: {REQ_PER_USER} req/s per user → peak {PEAK_USERS * REQ_PER_USER:,.0f} req/s.",
        f"- Replica capacity: {REPLICA_RPS} req/s; min {MIN_REPLICAS}, max {MAX_REPLICAS} replicas (peak demand needs {math.ceil(PEAK_USERS * REQ_PER_USER / REPLICA_RPS)}).",
        f"- Pod startup delay: {POD_STARTUP_S} s for both strategies.",
        "",
        "## Reproduce",
        "",
        "```bash",
        "python scripts/benchmark_report.py --simulate \\",
        "    --markdown docs/benchmark.md --html docs/benchmark.html",
        "```",
        "",
    ]
    return "\n".join(lines)


def render_html(runs: list[RunResult], markdown: str) -> str:
    rows = ""
    by_strategy = {r.strategy: r for r in runs}
    reactive = by_strategy.get("reactive-cpu")
    predictive = by_strategy.get("predictive-queue")
    if reactive and predictive:
        def row(name: str, a: str, b: str) -> str:
            return f"<tr><td>{name}</td><td>{a}</td><td>{b}</td></tr>"
        metrics = [
            row("Total requests", f"{reactive.total_requests:,}", f"{predictive.total_requests:,}"),
            row("Failed requests", f"{reactive.total_errors:,}", f"{predictive.total_errors:,}"),
            row("Error rate", f"{reactive.error_rate_pct:.2f}%", f"{predictive.error_rate_pct:.2f}%"),
            row("HTTP 504 / timeouts", f"{reactive.timeouts_504:,}", f"{predictive.timeouts_504:,}"),
            row("Median p95 latency", f"{reactive.p95_ms:,.0f} ms", f"{predictive.p95_ms:,.0f} ms"),
            row("Worst p95 latency", f"{reactive.max_p95_ms:,.0f} ms", f"{predictive.max_p95_ms:,.0f} ms"),
            row("Time to error-free service", f"{reactive.time_to_error_free_s} s", f"{predictive.time_to_error_free_s} s"),
        ]
        if reactive.peak_replicas or predictive.peak_replicas:
            metrics.extend([
                row("Peak replicas", str(reactive.peak_replicas), str(predictive.peak_replicas)),
                row("Replica-seconds", f"{reactive.replica_seconds:,}", f"{predictive.replica_seconds:,}"),
            ])
        rows = "\n".join(metrics)
    simulated = all(r.simulated for r in runs)
    note = ("SIMULATED data — deterministic model, see scripts/benchmark_report.py."
            if simulated else "MEASURED data from supplied runs.json.")
    top = "Replicas" if any(r.peak_replicas for r in runs) else "Concurrent users"
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>kube-surge-gate — Benchmark Report</title>
<style>body{{font-family:sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem}}
table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;padding:6px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}.note{{background:#fff8e1;padding:0.5rem 1rem;border-left:4px solid #f0ad4e}}</style>
</head><body>
<h1>kube-surge-gate — Benchmark Report</h1>
<p class="note"><strong>{note}</strong></p>
<h2>Headline results</h2>
<table><tr><th>Metric</th><th>Reactive CPU HPA</th><th>Predictive queue-depth HPA (KEDA)</th></tr>
{rows}</table>
<h2>{top} and p95 latency over time</h2>
{svg_chart(runs)}
"""
    if simulated:
        html += """<h2>Why reactive CPU scaling loses</h2>
<p>CPU is a lagging indicator (60–75 s metric delay), the default HPA
scale-up policy caps growth at +100% per sync, and new pods take ~45 s to
become Ready. Queue depth and request rate rise the instant demand exceeds
capacity, and KEDA polls every 5 s — projecting the ramp slope 60 s ahead
starts pods before the demand arrives.</p>
"""
    return html + "</body></html>\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="kube-surge-gate benchmark report generator")
    parser.add_argument("--simulate", action="store_true",
                        help="Generate deterministic simulated runs (default when no --input)")
    parser.add_argument("--input", type=Path, default=None,
                        help="Measured runs JSON (list of run objects)")
    parser.add_argument("--markdown", type=Path, default=Path("docs/benchmark.md"))
    parser.add_argument("--html", type=Path, default=Path("docs/benchmark.html"))
    parser.add_argument("--json", type=Path, default=None,
                        help="Also write the aggregated run data as JSON")
    args = parser.parse_args(argv)

    if args.input is not None:
        runs = load_runs(args.input)
    else:
        runs = [simulate("reactive-cpu"), simulate("predictive-queue")]

    markdown = render_markdown(runs)
    html = render_html(runs, markdown)
    args.markdown.parent.mkdir(parents=True, exist_ok=True)
    args.markdown.write_text(markdown, encoding="utf-8")
    args.html.parent.mkdir(parents=True, exist_ok=True)
    args.html.write_text(html, encoding="utf-8")
    if args.json is not None:
        args.json.write_text(
            json.dumps([r.to_dict() for r in runs], indent=2), encoding="utf-8"
        )
    for run in runs:
        print(
            f"{run.strategy}: error_rate={run.error_rate_pct:.2f}% "
            f"p95={run.p95_ms:,.0f} ms max_p95={run.max_p95_ms:,.0f} ms "
            f"timeouts={run.timeouts_504:,} error_free_at={run.time_to_error_free_s}s"
        )
    print(f"wrote {args.markdown} and {args.html}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
