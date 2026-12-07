"""Tests for scripts/benchmark_report.py — simulation and report rendering."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "benchmark_report.py"


def load_module():
    import sys

    spec = importlib.util.spec_from_file_location("benchmark_report", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["benchmark_report"] = module  # dataclasses needs a registered module
    spec.loader.exec_module(module)
    return module


def test_simulation_is_deterministic():
    mod = load_module()
    a = mod.simulate("reactive-cpu")
    b = mod.simulate("reactive-cpu")
    assert a.to_dict() == b.to_dict()
    assert a.steps[0].t == 0
    assert a.steps[-1].t == 600


def test_ramp_shape():
    mod = load_module()
    run = mod.simulate("predictive-queue")
    users = [s.users for s in run.steps]
    assert users[0] == 0
    assert max(users) == 100_000
    assert users[-1] == 10_000
    # Monotonic ramp up, then flat hold, then decay.
    assert all(users[i] <= users[i + 1] for i in range(60))  # ramp phase
    assert users[60] == users[96] == 100_000  # hold phase (t=300..480)


def test_predictive_beats_reactive_on_errors_and_latency():
    mod = load_module()
    reactive = mod.simulate("reactive-cpu")
    predictive = mod.simulate("predictive-queue")
    # Same workload, same pod startup delay: the only difference is when
    # the scaling decision is made, so the predictive run must lose fewer
    # requests and breach latency less.
    assert reactive.total_requests == predictive.total_requests
    assert predictive.total_errors < reactive.total_errors
    assert predictive.error_rate_pct < reactive.error_rate_pct
    assert predictive.timeouts_504 < reactive.timeouts_504
    assert predictive.max_p95_ms < reactive.max_p95_ms
    assert predictive.time_to_error_free_s < reactive.time_to_error_free_s
    # The baseline must actually fail under the surge (otherwise the
    # benchmark proves nothing); the predictive run must stay usable.
    assert reactive.error_rate_pct > 1.0
    assert predictive.error_rate_pct < 1.0
    assert reactive.max_p95_ms > 5000
    # Predictive stops failing once its pre-ordered pods land (~45 s pod
    # startup + one decision tick); reactive keeps failing into the hold.
    assert predictive.time_to_error_free_s <= 120
    assert reactive.time_to_error_free_s >= 200
    assert predictive.timeouts_504 < reactive.timeouts_504 * 0.1


def test_replica_bounds_respected():
    mod = load_module()
    for strategy in ("reactive-cpu", "predictive-queue"):
        run = mod.simulate(strategy)
        assert all(mod.MIN_REPLICAS <= s.replicas <= mod.MAX_REPLICAS for s in run.steps)
        assert run.peak_replicas <= mod.MAX_REPLICAS


def test_unknown_strategy_rejected():
    mod = load_module()
    with __import__("pytest").raises(ValueError):
        mod.simulate("magic-autoscaler")


def test_markdown_and_html_reports(tmp_path):
    md_path = tmp_path / "benchmark.md"
    html_path = tmp_path / "benchmark.html"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--simulate",
         "--markdown", str(md_path), "--html", str(html_path)],
        capture_output=True, text=True, cwd=REPO_ROOT,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    md = md_path.read_text(encoding="utf-8")
    html = html_path.read_text(encoding="utf-8")
    assert "SIMULATED" in md
    assert "Reactive CPU HPA" in md and "Predictive queue-depth HPA" in md
    assert "Error rate" in md and "HTTP 504" in md
    assert "<svg" in html and "</html>" in html
    assert "SIMULATED" in html


def test_measured_input_round_trip(tmp_path):
    mod = load_module()
    runs = [mod.simulate("reactive-cpu"), mod.simulate("predictive-queue")]
    payload = []
    for run in runs:
        item = run.to_dict()
        item["steps"] = [s.__dict__ for s in run.steps]
        payload.append(item)
    input_path = tmp_path / "runs.json"
    input_path.write_text(json.dumps(payload), encoding="utf-8")
    loaded = mod.load_runs(input_path)
    assert [r.strategy for r in loaded] == ["reactive-cpu", "predictive-queue"]
    assert loaded[0].total_errors == runs[0].total_errors
    md = mod.render_markdown(loaded)
    assert "SIMULATED" in md  # simulated flag survives the round trip
