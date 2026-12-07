"""Surge-service: sample checkout microservice for kube-surge-gate.

A small FastAPI service that models the workload the surge gate protects:
an HTTP checkout endpoint that enqueues downstream work on RabbitMQ and
caches the result in Redis. Both backends are optional at runtime — when
Redis or RabbitMQ are unreachable the service degrades to an in-memory
fallback so it still runs (and is still testable) without infrastructure.
In production (docker-compose / Kubernetes) both backends are wired in.

Metrics are exposed in Prometheus text format on /metrics:
  * surge_http_requests_total{endpoint, status} — request counter
  * surge_in_flight_requests — current in-flight requests (gauge)
  * surge_queue_depth — pending downstream jobs (gauge)
  * surge_checkout_duration_seconds — histogram buckets (simplified)
KEDA / Prometheus Adapter scrape these to drive the predictive HPA.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import Counter, deque
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
QUEUE_NAME = os.environ.get("QUEUE_NAME", "checkout-jobs")
MAX_QUEUE_DEPTH = int(os.environ.get("MAX_QUEUE_DEPTH", "10000"))

app = FastAPI(title="surge-service", version="0.1.0")

# ---------------------------------------------------------------------------
# Optional backends with in-memory fallback
# ---------------------------------------------------------------------------

_redis_client: Any = None
_rabbit_connection: Any = None
_rabbit_channel: Any = None
_fallback_cache: dict[str, str] = {}
_fallback_queue: deque[str] = deque(maxlen=MAX_QUEUE_DEPTH)
_lock = threading.Lock()


def get_redis() -> Any:
    """Return a Redis client, or None when Redis is unreachable."""
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    try:
        import redis

        client = redis.Redis.from_url(REDIS_URL, socket_connect_timeout=1.0)
        client.ping()
        _redis_client = client
        return client
    except Exception:
        return None


def get_rabbit_channel() -> Any:
    """Return a RabbitMQ channel, or None when RabbitMQ is unreachable."""
    global _rabbit_connection, _rabbit_channel
    if _rabbit_channel is not None:
        return _rabbit_channel
    try:
        import pika

        _rabbit_connection = pika.BlockingConnection(
            pika.URLParameters(RABBITMQ_URL)
        )
        _rabbit_channel = _rabbit_connection.channel()
        _rabbit_channel.queue_declare(queue=QUEUE_NAME, durable=True)
        return _rabbit_channel
    except Exception:
        return None


def cache_set(key: str, value: str) -> None:
    client = get_redis()
    if client is not None:
        try:
            client.set(key, value, ex=3600)
            return
        except Exception:
            pass
    with _lock:
        _fallback_cache[key] = value


def cache_get(key: str) -> str | None:
    client = get_redis()
    if client is not None:
        try:
            value = client.get(key)
            return value.decode() if value is not None else None
        except Exception:
            pass
    with _lock:
        return _fallback_cache.get(key)


def enqueue_job(payload: dict[str, Any]) -> str:
    """Enqueue a downstream job. Returns the queue the job landed in."""
    body = json.dumps(payload)
    channel = get_rabbit_channel()
    if channel is not None:
        try:
            channel.basic_publish(
                exchange="",
                routing_key=QUEUE_NAME,
                body=body,
                properties=__import__("pika").BasicProperties(delivery_mode=2),
            )
            return "rabbitmq"
        except Exception:
            pass
    with _lock:
        _fallback_queue.append(body)
    return "memory"


def queue_depth() -> int:
    """Current pending-job depth across RabbitMQ and the in-memory fallback."""
    depth = 0
    channel = get_rabbit_channel()
    if channel is not None:
        try:
            queue = channel.queue_declare(queue=QUEUE_NAME, passive=True)
            depth += queue.method.message_count
        except Exception:
            pass
    with _lock:
        depth += len(_fallback_queue)
    return depth


# ---------------------------------------------------------------------------
# Metrics (Prometheus text exposition, no client library required)
# ---------------------------------------------------------------------------

_request_counts: Counter[tuple[str, str]] = Counter()
_in_flight = 0
_checkout_latencies: deque[float] = deque(maxlen=1000)
_metrics_lock = threading.Lock()
_LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)


def render_metrics() -> str:
    lines: list[str] = []
    lines.append("# HELP surge_http_requests_total Total HTTP requests by endpoint and status")
    lines.append("# TYPE surge_http_requests_total counter")
    with _metrics_lock:
        for (endpoint, status), count in sorted(_request_counts.items()):
            lines.append(
                f'surge_http_requests_total{{endpoint="{endpoint}",status="{status}"}} {count}'
            )
        lines.append("# HELP surge_in_flight_requests Currently in-flight HTTP requests")
        lines.append("# TYPE surge_in_flight_requests gauge")
        lines.append(f"surge_in_flight_requests {_in_flight}")
        lines.append("# HELP surge_queue_depth Pending downstream checkout jobs")
        lines.append("# TYPE surge_queue_depth gauge")
        lines.append(f"surge_queue_depth {queue_depth()}")
        lines.append("# HELP surge_checkout_duration_seconds Checkout handler latency")
        lines.append("# TYPE surge_checkout_duration_seconds histogram")
        latencies = list(_checkout_latencies)
    for bound in _LATENCY_BUCKETS:
        count = sum(1 for sample in latencies if sample <= bound)
        lines.append(f'surge_checkout_duration_seconds_bucket{{le="{bound}"}} {count}')
    lines.append(f'surge_checkout_duration_seconds_bucket{{le="+Inf"}} {len(latencies)}')
    total = sum(latencies)
    lines.append(f"surge_checkout_duration_seconds_sum {total:.6f}")
    lines.append(f"surge_checkout_duration_seconds_count {len(latencies)}")
    return "\n".join(lines) + "\n"


@app.middleware("http")
async def _metrics_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
    global _in_flight
    with _metrics_lock:
        _in_flight += 1
    started = time.monotonic()
    response = None
    try:
        response = await call_next(request)
        return response
    finally:
        elapsed = time.monotonic() - started
        with _metrics_lock:
            _in_flight -= 1
            if response is not None:
                _request_counts[(request.url.path, str(response.status_code))] += 1


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/", response_class=JSONResponse)
def index() -> dict[str, Any]:
    return {
        "service": "surge-service",
        "version": "0.1.0",
        "queue_depth": queue_depth(),
        "backends": {
            "redis": get_redis() is not None,
            "rabbitmq": get_rabbit_channel() is not None,
        },
    }


@app.get("/healthz", response_class=JSONResponse)
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz", response_class=JSONResponse)
def readyz() -> dict[str, Any]:
    return {
        "status": "ready",
        "queue_depth": queue_depth(),
        "queue_within_limit": queue_depth() < MAX_QUEUE_DEPTH,
    }


@app.post("/checkout", response_class=JSONResponse)
def checkout(payload: dict[str, Any]) -> JSONResponse:
    """Accept a checkout, enqueue downstream fulfilment, cache the receipt.

    Under a traffic surge this is the endpoint that saturates first: every
    request does a small amount of CPU work, a cache write, and a queue
    publish. The queue depth it produces is the predictive signal KEDA
    scales on — it rises seconds before CPU saturates.
    """
    started = time.monotonic()
    order_id = str(uuid.uuid4())
    # Simulated CPU-bound work: price calculation over the basket.
    items = payload.get("items", [])
    total = 0.0
    for item in items if isinstance(items, list) else []:
        price = float(item.get("price", 0.0)) if isinstance(item, dict) else 0.0
        quantity = int(item.get("quantity", 1)) if isinstance(item, dict) else 1
        total += price * quantity
    # Busy-work proportional to basket size, capped so a single request
    # cannot wedge the process (mirrors a real pricing service).
    _spin = 0
    for _ in range(min(len(items) * 200, 20000)):
        _spin += 1
    receipt = {
        "order_id": order_id,
        "user_id": payload.get("user_id", "anonymous"),
        "total": round(total, 2),
        "status": "accepted",
    }
    cache_set(f"receipt:{order_id}", json.dumps(receipt))
    backend = enqueue_job({"order_id": order_id, "total": receipt["total"]})
    elapsed = time.monotonic() - started
    with _metrics_lock:
        _checkout_latencies.append(elapsed)
    status = 202 if queue_depth() < MAX_QUEUE_DEPTH else 503
    if status == 503:
        receipt["status"] = "rejected_queue_full"
    return JSONResponse(
        status_code=status,
        content={**receipt, "queue_backend": backend, "queue_depth": queue_depth()},
    )


@app.get("/receipt/{order_id}", response_class=JSONResponse)
def receipt(order_id: str) -> JSONResponse:
    cached = cache_get(f"receipt:{order_id}")
    if cached is None:
        return JSONResponse(status_code=404, content={"error": "receipt not found"})
    return JSONResponse(status_code=200, content=json.loads(cached))


@app.get("/queue/depth", response_class=JSONResponse)
def queue_depth_endpoint() -> dict[str, Any]:
    return {"queue": QUEUE_NAME, "depth": queue_depth()}


@app.get("/metrics", response_class=PlainTextResponse)
def metrics() -> PlainTextResponse:
    return PlainTextResponse(render_metrics(), media_type="text/plain; version=0.0.4")
