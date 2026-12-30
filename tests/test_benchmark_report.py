"""Tests for scripts/benchmark_report.py — simulation and report rendering."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "benchmark_report.py"
CONVERTER = SCRIPT.with_name("jtl_to_runs.py")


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
    with pytest.raises(ValueError):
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


HEADER = "timeStamp,elapsed,label,responseCode,success,grpThreads,allThreads\n"


def convert(tmp_path, reactive, predictive, *args):
    for name, data in (("cpu", reactive), ("queue", predictive)):
        (tmp_path / f"{name}.jtl").write_text(data, encoding="utf-8-sig")
    return subprocess.run(
        [sys.executable, "-S", str(CONVERTER), "--reactive-cpu", "cpu.jtl",
         "--predictive-queue", "queue.jtl", "--output", "runs.json", *args],
        cwd=tmp_path, capture_output=True, text=True,
    )


def test_jtl_to_measured_reports(tmp_path):
    # Samples can finish out of order. The second bucket starts at 16,250 ms.
    cpu = HEADER + (
        '16250,70,"checkout, retry",200,true,1,2\n'
        "1250,50,checkout,200,true,2,3\n"
        "16249,600,checkout,504,false,3,5\n"
    )
    queue = HEADER + "80000,35,checkout,200,true,1,1\n"
    proc = convert(tmp_path, cpu, queue)
    assert proc.returncode == 0, proc.stderr
    reactive, predictive = load_module().load_runs(tmp_path / "runs.json")
    assert not reactive.simulated and not predictive.simulated
    assert [s.t for s in reactive.steps] == [0, 15]
    first = reactive.steps[0]
    assert first.users == 5
    assert first.demand_rps == pytest.approx(2 / 15)
    assert (first.p95_ms, first.error_rate_pct, first.timeouts) == (600, 50, 1)
    assert (reactive.total_requests, reactive.total_errors, reactive.timeouts_504) == (3, 1, 1)
    assert (reactive.p95_ms, reactive.mean_p95_ms, reactive.max_p95_ms) == (335, 335, 600)
    assert reactive.time_to_error_free_s == 15
    assert predictive.steps[0].t == 0
    proc = subprocess.run(
        [sys.executable, "-S", str(SCRIPT), "--input", "runs.json",
         "--markdown", "report.md", "--html", "report.html"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    for name in ("report.md", "report.html"):
        report = (tmp_path / name).read_text(encoding="utf-8")
        assert "MEASURED" in report and "33.33%" in report and "600 ms" in report
        assert "Peak replicas" not in report
        assert "Why reactive CPU scaling loses" not in report
    assert "<svg" in (tmp_path / "report.html").read_text(encoding="utf-8")


def test_jtl_custom_window_and_nearest_rank(tmp_path):
    rows = HEADER + "".join(f"1000,{i},sample,200,true,1,1\n" for i in range(1, 21))
    proc = convert(tmp_path, rows, rows, "--step-seconds", "5")
    assert proc.returncode == 0, proc.stderr
    mod = load_module()
    runs = mod.load_runs(tmp_path / "runs.json")
    step, = runs[0].steps
    assert (step.t, step.p95_ms, step.demand_rps) == (0, 19, 4)
    assert mod.svg_chart(runs).count("<circle") == 4


def test_jtl_preserves_time_gaps_and_zero_thread_counts(tmp_path):
    rows = HEADER + "1000,80,read,408,false,0,0\n31000,40,read,200,true,0,0\n"
    proc = convert(tmp_path, rows, rows)
    assert proc.returncode == 0, proc.stderr
    mod = load_module()
    runs = mod.load_runs(tmp_path / "runs.json")
    assert [s.t for s in runs[0].steps] == [0, 30]
    assert runs[0].timeouts_504 == 1
    assert "Concurrent users" in mod.svg_chart(runs)


def test_jtl_never_overwrites_an_input(tmp_path):
    rows = HEADER + "1000,80,read,200,true,1,1\n"
    proc = convert(tmp_path, rows, rows, "--output", "cpu.jtl")
    assert proc.returncode == 2
    assert (tmp_path / "cpu.jtl").read_text(encoding="utf-8-sig") == rows


@pytest.mark.parametrize(("data", "args", "message"), [
    (HEADER, [], "no samples"),
    ("timeStamp,elapsed,success\n", [], "allThreads"),
    (HEADER + "0,bad,checkout,200,true,1,2\n", [], "line 2"),
    (HEADER + "0,90,checkout,200,true,1,2\n", ["--step-seconds", "0"], "positive"),
])
def test_jtl_invalid_input_keeps_existing_output(tmp_path, data, args, message):
    output = tmp_path / "runs.json"
    output.write_text("previous", encoding="utf-8")
    proc = convert(tmp_path, data, data, *args)
    assert proc.returncode == 2 and message in proc.stderr
    assert output.read_text(encoding="utf-8") == "previous"
