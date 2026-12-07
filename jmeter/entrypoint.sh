#!/bin/sh
# kube-surge-gate JMeter entrypoint.
# Runs the surge test plan, then enforces the release quality gate on the
# results. Any extra arguments are passed through to JMeter as -J properties.
# Exit code: 0 = gate passed, 1 = gate failed, 2 = JMeter/results error.
set -eu

RESULTS_DIR="${RESULTS_DIR:-/results}"
RESULTS_FILE="${RESULTS_DIR}/results.jtl"
mkdir -p "${RESULTS_DIR}"

echo "==> Running surge test plan (args: $*)"
jmeter -n -t /tests/surge-test.jmx \
  -l "${RESULTS_FILE}" \
  -j "${RESULTS_DIR}/jmeter.log" \
  -JTARGET_HOST="${TARGET_HOST:-surge-service}" \
  -JTARGET_PORT="${TARGET_PORT:-8000}" \
  -JUSERS="${USERS:-1000}" \
  -JRAMP_SECONDS="${RAMP_SECONDS:-300}" \
  -JHOLD_SECONDS="${HOLD_SECONDS:-180}" \
  -JDURATION_SECONDS="${DURATION_SECONDS:-600}" \
  "$@"

echo "==> Enforcing release quality gate"
python3 /scripts/quality-gate.py \
  --results "${RESULTS_FILE}" \
  --max-error-rate "${MAX_ERROR_RATE:-1.0}" \
  --max-p95-ms "${MAX_P95_MS:-500}" \
  --max-p99-ms "${MAX_P99_MS:-1500}" \
  --max-timeouts "${MAX_TIMEOUTS:-0}" \
  --output "${RESULTS_DIR}/gate-summary.json"
