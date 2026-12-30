import http from 'k6/http';
import { check } from 'k6';
import { Counter } from 'k6/metrics';

const BASE_URL = __ENV.TARGET_URL || 'http://surge-service:8000';
const TARGET_RPS = Number(__ENV.TARGET_RPS || '1000');
const SUMMARY_DIR = (__ENV.SUMMARY_DIR || '/scripts/results').replace(/\/+$/, '');

const http5xxTotal = new Counter('http_5xx_total');
const http502Total = new Counter('http_502_total');
const http503Total = new Counter('http_503_total');
const http504Total = new Counter('http_504_total');

export const options = {
  scenarios: {
    checkout_surge: {
      executor: 'ramping-arrival-rate',
      startRate: 0,
      timeUnit: '1s',
      preAllocatedVUs: Number(__ENV.PRE_ALLOCATED_VUS || '200'),
      maxVUs: Number(__ENV.MAX_VUS || '5000'),
      stages: [
        { duration: '300s', target: TARGET_RPS }, // 0 -> ramp (300s)
        { duration: '180s', target: TARGET_RPS }, // hold (180s)
        { duration: '120s', target: 0 },          // decay (120s)
      ],
    },
  },
  thresholds: {
    http_req_failed: ['rate<=0.01'],
    'http_req_duration{expected_response:true}': ['p(95)<=500'],
    http_req_duration: ['p(95)<=500'],
  },
};

export default function () {
  const payload = JSON.stringify({ source: 'k6-surge-gate' });
  const res = http.post(`${BASE_URL}/checkout`, payload, {
    headers: { 'Content-Type': 'application/json' },
    tags: { endpoint: 'checkout' },
  });

  if (res.status >= 500 && res.status <= 599) {
    http5xxTotal.add(1);
    if (res.status === 502) http502Total.add(1);
    if (res.status === 503) http503Total.add(1);
    if (res.status === 504) http504Total.add(1);
  }

  check(res, {
    'status is 2xx': (r) => r.status >= 200 && r.status < 300,
  });
}

export function handleSummary(data) {
  const metrics = data.metrics || {};
  const duration = (metrics.http_req_duration && metrics.http_req_duration.values) || {};
  const failed = (metrics.http_req_failed && metrics.http_req_failed.values) || {};
  const reqs = (metrics.http_reqs && metrics.http_reqs.values) || {};

  const counterCount = (name) =>
    (metrics[name] && metrics[name].values && metrics[name].values.count) || 0;

  const totalRequests = reqs.count || 0;
  const errorCount = failed.passes || Math.round((failed.rate || 0) * totalRequests);
  const errorRatePct = Number(((failed.rate || 0) * 100).toFixed(4));
  const count5xx = counterCount('http_5xx_total');
  const count502 = counterCount('http_502_total');
  const count503 = counterCount('http_503_total');
  const count504 = counterCount('http_504_total');
  const rate5xxPct = totalRequests
    ? Number(((100 * count5xx) / totalRequests).toFixed(4))
    : 0.0;
  const durationS = Number(
    (((data.state && data.state.testRunDurationMs) || 0) / 1000).toFixed(1)
  );

  // Schema aligned with scripts/quality-gate.py --summary
  const gateSummary = {
    harness: 'k6',
    scenario: 'checkout_surge',
    profile_seconds: { ramp: 300, hold: 180, decay: 120 },
    total_requests: totalRequests,
    errors: errorCount,
    timeouts_504: count504,
    error_rate_pct: errorRatePct,
    p50_ms: Number((duration.med || 0).toFixed(1)),
    p95_ms: Number((duration['p(95)'] || 0).toFixed(1)),
    p99_ms: Number((duration['p(99)'] || 0).toFixed(1)),
    mean_ms: Number((duration.avg || 0).toFixed(1)),
    throughput_rps: Number((reqs.rate || 0).toFixed(2)),
    duration_s: durationS,
    http_5xx: {
      total: count5xx,
      rate_pct: rate5xxPct,
      breakdown: {
        '502': count502,
        '503': count503,
        '504': count504,
      },
    },
    thresholds_passed: Object.values(metrics).every(
      (m) => !m.thresholds || Object.values(m.thresholds).every((t) => t.ok)
    ),
  };

  return {
    [`${SUMMARY_DIR}/summary.json`]: JSON.stringify(data, null, 2),
    [`${SUMMARY_DIR}/gate-summary.json`]: JSON.stringify(gateSummary, null, 2),
  };
}
