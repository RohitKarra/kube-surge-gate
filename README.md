# kube-surge-gate

[![CI](https://github.com/RohitKarra/kube-surge-gate/actions/workflows/ci.yml/badge.svg)](https://github.com/RohitKarra/kube-surge-gate/actions/workflows/ci.yml)
[![CodeQL](https://github.com/RohitKarra/kube-surge-gate/actions/workflows/codeql.yml/badge.svg)](https://github.com/RohitKarra/kube-surge-gate/actions/workflows/codeql.yml)
[![Security Scan](https://github.com/RohitKarra/kube-surge-gate/actions/workflows/security-scan.yml/badge.svg)](https://github.com/RohitKarra/kube-surge-gate/actions/workflows/security-scan.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

**Stop the surge before it becomes a 504.**

A shift-left concurrency and predictive-HPA benchmark suite. It provisions a
standardised Kubernetes landing zone, load-tests a sample microservice with a
steep 0 → 100,000-user ramp, and proves — with a blocking release gate —
that scaling on **queue depth and request rate (KEDA)** prevents the
cascading HTTP 504 timeouts and database lockups that reactive CPU-based
autoscaling lets through.

## Table of Contents

- [The Problem](#the-problem)
- [The Solution](#the-solution)
- [Repository Layout](#repository-layout)
- [Benchmarks](#benchmarks)
- [Quickstart (Local, No Cluster Needed)](#quickstart-local-no-cluster-needed)
- [Run the Real Thing (Docker / kind)](#run-the-real-thing-docker--kind--mac-steps)
- [Replacing Simulated Data with Measured Runs](#replacing-simulated-data-with-measured-runs)
- [Design Decisions](#design-decisions)
- [Roadmap](#roadmap)
- [Contributing & Community](#contributing--community)
- [License](#license)

## The problem

During an extreme traffic spike, reactive CPU-based HPA fails in three
compounding ways:

1. **Metric lag.** CPU is a lagging indicator: metrics-server scrape and
   averaging delay the signal by ~60–75 s, so the HPA decides on the
   traffic of a minute ago.
2. **Scale-up cap.** The default HPA policy allows at most +100% replicas
   per sync, so a 3 → 50 replica jump takes several sync cycles even after
   the decision is made.
3. **Pod startup.** New pods take ~45 s to become Ready. Decisions made
   late arrive late.

While the scaler catches up, requests queue behind a saturated service,
time out, and clients retry — which adds load, saturates the database
connection pool, and turns a spike into a cascading outage.

## The solution

Scale on a **leading** signal. Queue depth and request rate rise the instant
demand exceeds capacity — seconds before CPU saturates. KEDA polls every
5 s and projects the ramp slope 60 s ahead, so pods are ordered *before*
the demand arrives. The same 45 s pod-startup delay applies to both
strategies; the difference is entirely *when the decision is made*.

```mermaid
flowchart LR
    U[100k concurrent users] --> LB[Load balancer]
    LB --> SVC[surge-service\nFastAPI /checkout]
    SVC --> R[(Redis cache)]
    SVC --> Q[(RabbitMQ\ncheckout-jobs)]
    SVC -->|/metrics| P[Prometheus]
    Q -->|queue depth| P
    P --> PA[Prometheus Adapter]
    PA --> KEDA[KEDA ScaledObject\npoll 5s, threshold 250 jobs\nor 400 req/s per replica]
    KEDA -->|scale 3-64| SVC
    P --> AL[Alerts: queue &gt; 500,\n5xx &gt; 1%, p95 &gt; 500ms]
    AL --> SNS[SNS topic]
    JM[JMeter distributed\nharness] -->|surge test| LB
    JM --> G[Quality gate\nerror &le; 1%, p95 &le; 500ms,\n504s = 0]
    G -->|fail blocks release| CI[GitHub Actions /\nGitLab CI]
```

## Repository layout

| Path | What it is |
|---|---|
| `app/` | Sample FastAPI microservice (`/checkout`, `/metrics`, `/queue/depth`) backed by Redis + RabbitMQ, with in-memory fallback so it runs without infra |
| `cdk-python/` | AWS CDK (Python) nested stacks: VPC + EKS + observability landing zone |
| `cdk-typescript/` | Same landing zone in CDK (TypeScript) — kept in parity |
| `jmeter/` | Distributed JMeter harness (Docker): `surge-test.jmx`, entrypoint, properties |
| `k6/` | Grafana k6 surge test harness (`surge-test.js`) mirroring JMeter's ramp/hold/decay profile and `quality-gate.py --summary` JSON export |
| `k8s/` | Deployments, Service, CPU HPA baseline, KEDA ScaledObject, Prometheus Adapter rules, ServiceMonitor, Redis/RabbitMQ, Prometheus rules, Grafana dashboard |
| `scripts/` | `quality-gate.py` (pass/fail), `jtl_to_runs.py` (JMeter CSV conversion) and `benchmark_report.py` (reports) |
| `tests/` | pytest suite for the gate, the report generator and the sample app |
| `docs/` | Generated benchmark report (`benchmark.md` / `benchmark.html`) |
| `.github/workflows/ci.yml` | GitHub Actions CI |
| `.gitlab-ci.yml` | GitLab CI with the JMeter gate as a blocking stage |

## Benchmarks

Workload: 0 → 100,000 concurrent users over 300 s, 180 s hold, 120 s decay
(peak 25,000 req/s); one replica serves 500 req/s; min 3, max 64 replicas;
45 s pod startup for both strategies.

> **These numbers are SIMULATED** — produced by the deterministic model in
> `scripts/benchmark_report.py`, which exists to demonstrate the mechanism
> and to be replaced by measured JMeter runs (`--input runs.json`). See
> [`docs/benchmark.md`](docs/benchmark.md) for the full report.

| Metric | Reactive CPU HPA | Predictive queue-depth HPA (KEDA) |
|---|---:|---:|
| Failed requests | 1,358,720 | **24,996 (−98.2%)** |
| Error rate | 13.72% | **0.25%** |
| HTTP 504 / timeouts | 738,973 | **10,622 (−98.6%)** |
| Worst p95 latency | 26,889 ms | **6,889 ms (−74.4%)** |
| Time to error-free service | 255 s | **45 s (−82.4%)** |
| Median p95 latency | 183 ms | 194 ms |
| Replica-seconds (cost proxy) | 24,825 | 26,410 (+6.4%) |

Two honest caveats, both visible in the table:

- **Median p95 is a wash (183 vs 194 ms).** Once both strategies reach
  scale, latency is similar — reactive looks fine *after* its failure
  window because it over-provisions to the 64-replica cap. The difference
  is what happens *during* the ramp: 1.36M failed requests vs 25k.
- **Predictive costs ~6% more replica-seconds.** It provisions earlier and
  holds 20% headroom. That is the price of not failing: ~6% more compute
  to eliminate 98% of failures.

## Quickstart (local, no cluster needed)

```bash
# 1. Tests (no Docker required)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -v

# 2. Benchmark report (simulated data)
python scripts/benchmark_report.py --simulate \
  --markdown docs/benchmark.md --html docs/benchmark.html

# 3. Quality gate against a JMeter results file
python scripts/quality-gate.py --results jmeter/results/results.jtl \
  --max-error-rate 1.0 --max-p95-ms 500 --max-timeouts 0

# 4. CDK synth (Python)
cd cdk-python && pip install -r requirements.txt && python app.py

# 5. CDK synth (TypeScript)
cd cdk-typescript && npm install && npx tsc --noEmit && npx cdk synth
```

## Run the real thing (Docker / kind — Mac steps)

Docker is **not** available in every environment (it is installed on the
author's Mac — run these there):

```bash
# App + Redis + RabbitMQ + optional observability
docker compose up --build
# App: http://localhost:8000  |  RabbitMQ UI: http://localhost:15672 (guest/guest)
docker compose --profile observability up --build   # + Prometheus :9090, Grafana :3000

# Surge test + blocking quality gate (fails the run on breach)
docker compose --profile loadtest run --rm jmeter
# Results: jmeter/results/results.jtl, jmeter/results/gate-summary.json

# Kubernetes (kind)
kind create cluster --name surge-gate
kubectl apply -k k8s/                       # KEDA predictive scaler
# To benchmark the reactive CPU baseline instead:
#   comment out keda-scaledobject.yaml in k8s/kustomization.yaml,
#   uncomment hpa-cpu.yaml, then re-apply.
kubectl -n surge-gate get hpa,scaledobject  # watch scaling live

# Distributed JMeter (multiple workers)
#   1. Start worker containers on separate hosts (see jmeter/surge-test.properties: remote_hosts)
#   2. docker run --rm kube-surge-gate/jmeter -R worker-1,worker-2 -JUSERS=100000
```

### k6 surge test (Docker)

Run the Grafana k6 harness alongside JMeter against `surge-service` `/checkout`
(300 s ramp, 180 s hold, 120 s decay; blocking thresholds `http_req_failed <= 1%`,
`p(95) <= 500ms`) and feed its summary directly into `scripts/quality-gate.py`:

```bash
mkdir -p k6/results
docker run --rm --network host \
  -v "$(pwd)/k6:/scripts" \
  -e TARGET_URL=http://localhost:8000 \
  grafana/k6 run /scripts/surge-test.js

# Evaluate the exported summary against the blocking release gate
python scripts/quality-gate.py --summary k6/results/gate-summary.json \
  --max-error-rate 1.0 --max-p95-ms 500 --max-timeouts 0
```

## Replacing simulated data with measured runs

Save one CSV result file per strategy, with the JMeter columns `timeStamp`
(epoch milliseconds), `elapsed` (milliseconds), `allThreads`, `success` and
`responseCode`. Run the following from the repository root with Python 3.10+.
Both scripts use only the standard library.

```bash
python scripts/jtl_to_runs.py \
  --reactive-cpu cpu.jtl --predictive-queue keda.jtl \
  --step-seconds 15 --output runs.json
python scripts/benchmark_report.py --input runs.json \
  --markdown measured.md --html measured.html
```

Each run starts at its earliest timestamp. The converter reports nonempty
windows of 15 seconds by default. Each window records peak active threads,
sample count divided by the window width in seconds, nearest-rank p95 elapsed
time and the percentage of failed samples. The final window uses the same
width. The overall error rate counts individual samples.

The reports label these runs **MEASURED**. JMeter does not record replica
counts or utilisation, so the JSON uses zero placeholders for those fields.
The chart shows concurrent users and latency, and the reports omit replica
costs.

## Design decisions

- **CDK in both Python and TypeScript.** The blueprint calls for both; the
  two implementations are kept in parity (same VPC, EKS cluster, alarms,
  dashboard). L1 `CfnCluster`/`CfnNodegroup` constructs are used so
  `cdk synth` works offline without a kubectl layer. Availability zones
  are pinned from the stack region so synth needs no AWS credentials.
- **No real account IDs.** Synth defaults to the example placeholder
  account `123456789012`; override with `CDK_DEFAULT_ACCOUNT` /
  `CDK_DEFAULT_REGION`.
- **Sample app degrades gracefully.** Without Redis/RabbitMQ it falls back
  to in-memory cache/queue, so `pytest` and local runs need no infra.
- **Gate is stdlib-only.** `scripts/quality-gate.py` uses no third-party
  packages so it runs in any CI runner.

## Roadmap

- [x] Add automated `.jtl` → `runs.json` converter CLI for measured JMeter benchmark runs
- [x] Add k6 load-testing harness parity alongside JMeter
- [ ] Add Karpenter node-provisioning latency modeling to the predictive scaling simulator
- [ ] Publish Helm chart + OCI artifacts for `surge-service` and observability dashboards

## Contributing & Community

Contributions are welcome! Please read:

- [CONTRIBUTING.md](CONTRIBUTING.md) for local setup, testing, and PR guidelines
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for community expectations
- [SECURITY.md](SECURITY.md) for responsible vulnerability reporting
- [Good First Issues](https://github.com/RohitKarra/kube-surge-gate/issues?q=is%3Aopen+is%3Aissue+label%3A%22good+first+issue%22) to get started

## License

MIT — see [LICENSE](LICENSE).
