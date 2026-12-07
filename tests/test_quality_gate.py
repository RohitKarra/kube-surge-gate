"""Tests for scripts/quality-gate.py — JMeter result parsing and thresholds."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE = REPO_ROOT / "scripts" / "quality-gate.py"

CSV_HEADER = "timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success,failureMessage,bytes,sentBytes,grpThreads,allThreads,URL,Latency,IdleTime,Connect\n"
CSV_GOOD = CSV_HEADER + "".join(
    f"170000000000{i},{lat},checkout,200,OK,Thread 1-1,text,true,,512,128,10,10,http://x/checkout,40,0,5\n"
    for i, lat in enumerate([120, 180, 210, 95, 300, 150, 220, 130, 175, 260])
)
CSV_BAD = CSV_HEADER + "".join(
    f"170000000000{i},{lat},checkout,{code},msg,Thread 1-1,text,{ok},,512,128,10,10,http://x/checkout,40,0,5\n"
    for i, (lat, code, ok) in enumerate(
        [(120, "200", "true"), (8000, "504", "false"), (9500, "504", "false"),
         (7000, "500", "false"), (150, "200", "true"), (200, "200", "true")]
    )
)
XML_GOOD = """<?xml version="1.0" encoding="UTF-8"?>
<testResults version="1.2">
  <httpSample t="120" it="0" lt="0" ct="5" ts="1700000000000" s="true" lb="checkout" rc="200" rm="OK" tn="Thread 1-1" dt="text" by="512" sby="128" ng="1" na="1"/>
  <httpSample t="180" it="0" lt="0" ct="5" ts="1700000000001" s="true" lb="checkout" rc="200" rm="OK" tn="Thread 1-1" dt="text" by="512" sby="128" ng="1" na="1"/>
  <httpSample t="240" it="0" lt="0" ct="5" ts="1700000000002" s="true" lb="checkout" rc="200" rm="OK" tn="Thread 1-1" dt="text" by="512" sby="128" ng="1" na="1"/>
</testResults>
"""


def run_gate(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(GATE), *args],
        capture_output=True, text=True, cwd=REPO_ROOT,
    )


def write(tmp_path: Path, name: str, content: str) -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def test_csv_pass(tmp_path):
    path = write(tmp_path, "good.jtl", CSV_GOOD)
    proc = run_gate("--results", str(path), "--max-error-rate", "1.0",
                    "--max-p95-ms", "500", "--duration-s", "60")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "QUALITY GATE: PASS" in proc.stdout
    summary = json.loads(proc.stdout.split("QUALITY GATE")[0])
    assert summary["total_requests"] == 10
    assert summary["error_rate_pct"] == 0.0
    assert summary["p95_ms"] == 300.0
    assert summary["passed"] is True


def test_csv_fail_on_error_rate_and_p95(tmp_path):
    path = write(tmp_path, "bad.jtl", CSV_BAD)
    proc = run_gate("--results", str(path), "--max-error-rate", "1.0",
                    "--max-p95-ms", "500", "--max-timeouts", "0",
                    "--duration-s", "60")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "QUALITY GATE: FAIL" in proc.stdout
    summary = json.loads(proc.stdout.split("QUALITY GATE")[0])
    assert summary["error_rate_pct"] == 50.0
    assert summary["timeouts_504"] == 2
    assert summary["passed"] is False
    assert any("error rate" in b for b in summary["breaches"])
    assert any("p95" in b for b in summary["breaches"])
    assert any("504" in b for b in summary["breaches"])


def test_xml_parsing(tmp_path):
    path = write(tmp_path, "good.xml", XML_GOOD)
    proc = run_gate("--results", str(path), "--max-p95-ms", "500", "--duration-s", "60")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    summary = json.loads(proc.stdout.split("QUALITY GATE")[0])
    assert summary["total_requests"] == 3
    assert summary["p95_ms"] == 240.0


def test_summary_json_mode(tmp_path):
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps({
        "total_requests": 1000, "errors": 2, "timeouts_504": 0,
        "error_rate_pct": 0.2, "p50_ms": 120, "p95_ms": 410, "p99_ms": 900,
        "mean_ms": 150, "throughput_rps": 2500.0, "duration_s": 60,
    }), encoding="utf-8")
    proc = run_gate("--summary", str(summary_path), "--max-error-rate", "1.0",
                    "--max-p95-ms", "500")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "QUALITY GATE: PASS" in proc.stdout


def test_summary_json_mode_fails_on_breach(tmp_path):
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps({
        "total_requests": 1000, "errors": 50, "timeouts_504": 12,
        "error_rate_pct": 5.0, "p50_ms": 120, "p95_ms": 4100, "p99_ms": 9000,
        "mean_ms": 150, "throughput_rps": 2500.0, "duration_s": 60,
    }), encoding="utf-8")
    proc = run_gate("--summary", str(summary_path), "--max-error-rate", "1.0",
                    "--max-p95-ms", "500")
    assert proc.returncode == 1
    assert "QUALITY GATE: FAIL" in proc.stdout


def test_missing_file_is_input_error(tmp_path):
    proc = run_gate("--results", str(tmp_path / "nope.jtl"))
    assert proc.returncode == 2
    assert "input error" in proc.stderr


def test_empty_file_is_input_error(tmp_path):
    path = write(tmp_path, "empty.jtl", "")
    proc = run_gate("--results", str(path))
    assert proc.returncode == 2


def test_percentile_nearest_rank():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("quality_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["quality_gate"] = module  # dataclasses needs a registered module
    spec.loader.exec_module(module)
    assert module.percentile([10, 20, 30, 40, 50], 50) == 30
    assert module.percentile([10, 20, 30, 40, 50], 95) == 50
    assert module.percentile([], 95) == 0.0
    assert module.percentile([100], 99) == 100
