# kube-surge-gate

**Stop the surge before it becomes a 504.**

A shift-left concurrency and predictive-HPA benchmark suite. It provisions a standardised Kubernetes landing zone, load-tests a sample microservice with a steep 0 → 100,000-user ramp, and proves — with a blocking release gate — that scaling on **queue depth and request rate (KEDA)** prevents the cascading HTTP 504 timeouts and database lockups that reactive CPU-based autoscaling lets through.

## Table of Contents

* [The Problem](#the-problem)
* [The Solution](#the-solution)
* [Repository Layout](#repository-layout)
* [Benchmarks](#benchmarks)
* [Quickstart (Local, No Cluster Needed)](#quickstart-local-no-cluster-needed)
* [Run the Real Thing (Docker / kind)](#run-the-real-thing-docker--kind--mac-steps)
* [Replacing Simulated Data with Measured Runs](#replacing-simulated-data-with-measured-runs)
* [Design Decisions](#design-decisions)
* [Roadmap](#roadmap)
* [Contributing & Community](#contributing--community)
* [License](#license)[cite: 1]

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

## Repository Layout

| Path | What it is |
| --- | --- |
| `app/` | Sample FastAPI microservice (`/checkout`, `/metrics`, `/queue/depth`) backed by Redis + RabbitMQ, with in-memory fallback so it runs without infra |
| `cdk-python/` | AWS CDK (Python) nested stacks: VPC + EKS + observability landing zone |
| `cdk-typescript/` | Same landing zone in CDK (TypeScript) — kept in parity |
| `jmeter/` | Distributed JMeter harness (Docker): `surge-test.jmx`, entrypoint, properties |
| `k6/` | Grafana k6 surge test harness (`surge-test.js`) mirroring JMeter's ramp/hold/decay profile and summary JSON export |
| `k8s/` | Deployments, Service, CPU HPA baseline, KEDA ScaledObject, Prometheus Adapter rules, ServiceMonitor, Redis/RabbitMQ, Prometheus rules, Grafana dashboard |
| `scripts/` | `quality-gate.py` (JMeter/k6 results → pass/fail) and `benchmark_report.py` (report generator) |
| `tests/` | pytest suite for the gate, the report generator and the sample app |
| `docs/` | Generated benchmark report (`benchmark.md` / `benchmark.html`) |
| `.github/workflows/ci.yml` | GitHub Actions CI |
| `.gitlab-ci.yml` | GitLab CI with the JMeter gate as a blocking stage[cite: 1, 3] |

## Run the Real Thing (Docker / kind — Mac steps)

Docker is **not** available in every environment (it is installed on the author's Mac — run these there)[cite: 1]:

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
```[cite: 1]

### k6 Surge Test (Docker)

Run the k6 surge test harness alongside JMeter against `surge-service` `/checkout` (300 s ramp, 180 s hold, 120 s decay; blocking thresholds: `http_req_failed <= 1%`, `p(95) <= 500ms`)[cite: 1, 3]:

```bash
mkdir -p k6/results
docker run --rm --network host \
  -v "$(pwd)/k6:/scripts" \
  -e TARGET_URL=http://localhost:8000 \
  grafana/k6 run /scripts/surge-test.js