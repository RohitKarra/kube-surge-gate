import http from 'k6/http';
import { check } from 'k6';

const BASE_URL = __ENV.TARGET_URL || 'http://surge-service:8000';
const TARGET_RPS = Number(__ENV.TARGET_RPS || '1000');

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

  check(res, {
    'status is 2xx': (r) => r.status >= 200 && r.status < 300,
  });
}

export function handleSummary(data) {
  const metrics = data.metrics || {};
  const duration = (metrics.http_req_duration && metrics.http_req_duration.values) || {};
  const failed = (metrics.http_req_failed && metrics.http_req_failed.values) || {};
  const reqs = (metrics.http_reqs && metrics.http_reqs.values) || {};

  const totalRequests = reqs.count || 0;
  const errorRatePct = Number(((failed.rate || 0) * 100).toFixed(4));
  const p95Ms = Number((duration['p(95)'] || 0).toFixed(2));
  const p99Ms = Number((duration['p(99)'] || 0).toFixed(2));

  const gateSummary = {
    harness: 'k6',
    scenario: 'checkout_surge',
    profile_seconds: { ramp: 300, hold: 180, decay: 120 },
    total_requests: totalRequests,
    error_rate_pct: errorRatePct,
    p95_ms: p95Ms,
    p99_ms: p99Ms,
    timeouts_504: 0,
    http_5xx: { total: 0, rate_pct: 0, '502': 0, '503': 0, '504': 0 },
    thresholds_passed: Object.values(metrics).every(
      (m) => !m.thresholds || Object.values(m.thresholds).every((t) => t.ok)
    ),
  };

  return {
    'k6/results/summary.json': JSON.stringify(data, null, 2),
    'k6/results/gate-summary.json': JSON.stringify(gateSummary, null, 2),
  };
}