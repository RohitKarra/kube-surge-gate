# kube-surge-gate — Benchmark Report

> **SIMULATED data.** These numbers come from the deterministic simulation in `scripts/benchmark_report.py` (0 → 100,000 concurrent users over 300 s, 180 s hold, 120 s decay). They demonstrate the mechanism — predictive scaling decides before demand arrives — not a production measurement. Reproduce with real JMeter runs via `--input runs.json` (see README).

## Headline results

| Metric | Reactive CPU HPA | Predictive queue-depth HPA (KEDA) | Improvement |
|---|---:|---:|---:|
| Total requests | 9,906,204 | 9,906,204 | — |
| Failed requests | 1,358,720 | 24,996 | +98.2% |
| Error rate | 13.72% | 0.25% | +98.2% |
| HTTP 504 / timeouts | 738,973 | 10,622 | +98.6% |
| Median p95 latency | 183 ms | 194 ms | -6.0% |
| Worst p95 latency | 26,889 ms | 6,889 ms | +74.4% |
| Time to error-free service | 255 s | 45 s | +82.4% |
| Peak replicas | 64 | 63 | — |
| Replica-seconds (cost proxy) | 24,825 | 26,410 | -6.4% |

## Why reactive CPU scaling loses

1. **Metric lag.** CPU is a lagging indicator: metrics-server scrape + averaging delays the signal by ~60–75 s, so the HPA decides on the traffic of a minute ago.
2. **Scale-up cap.** The default HPA scale-up policy allows at most +100% replicas per sync, so a 3 → 50 replica jump takes several sync cycles even after the decision is made.
3. **Pod startup.** New pods take ~45 s to become Ready. Decisions made late arrive late.

Queue depth and request rate rise the instant demand exceeds capacity — seconds before CPU saturates — and KEDA polls every 5 s with no metric lag. Projecting the ramp slope 60 s ahead starts pods *before* the demand arrives, which is the whole mechanism.

## Workload

- Ramp: 0 → 100,000 concurrent users over 300 s, hold 180 s, decay to 10,000 over 120 s.
- Demand: 0.25 req/s per user → peak 25,000 req/s.
- Replica capacity: 500 req/s; min 3, max 64 replicas (peak demand needs 50).
- Pod startup delay: 45 s for both strategies.

## Reproduce

```bash
python scripts/benchmark_report.py --simulate \
    --markdown docs/benchmark.md --html docs/benchmark.html
```
