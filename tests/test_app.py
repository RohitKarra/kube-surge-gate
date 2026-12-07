"""Tests for the sample microservice (app/main.py).

The service degrades gracefully when Redis/RabbitMQ are unreachable, so
these tests run with no infrastructure at all — the in-memory fallback
is exercised directly.
"""

from fastapi.testclient import TestClient

import main as app_module

client = TestClient(app_module.app)


def test_index_reports_backends():
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.json()
    assert body["service"] == "surge-service"
    assert body["queue_depth"] >= 0
    assert set(body["backends"]) == {"redis", "rabbitmq"}


def test_health_and_ready():
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz").json()
    assert ready["status"] == "ready"
    assert ready["queue_within_limit"] is True


def test_checkout_round_trip_and_receipt():
    resp = client.post("/checkout", json={
        "user_id": "user-42",
        "items": [{"price": 19.99, "quantity": 2}, {"price": 5.0, "quantity": 1}],
    })
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "accepted"
    assert body["total"] == 44.98
    assert body["queue_depth"] >= 1

    receipt = client.get(f"/receipt/{body['order_id']}")
    assert receipt.status_code == 200
    assert receipt.json()["order_id"] == body["order_id"]
    assert receipt.json()["total"] == 44.98


def test_receipt_not_found():
    assert client.get("/receipt/does-not-exist").status_code == 404


def test_checkout_empty_basket():
    resp = client.post("/checkout", json={"user_id": "u1"})
    assert resp.status_code == 202
    assert resp.json()["total"] == 0.0


def test_queue_depth_endpoint_matches_index():
    depth = client.get("/queue/depth").json()
    assert depth["queue"] == "checkout-jobs"
    assert depth["depth"] == client.get("/").json()["queue_depth"]


def test_metrics_exposition_format():
    client.post("/checkout", json={"user_id": "metrics-probe", "items": []})
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    body = resp.text
    assert "surge_http_requests_total" in body
    assert "surge_queue_depth" in body
    assert "surge_in_flight_requests" in body
    assert "surge_checkout_duration_seconds_bucket" in body
    # Prometheus exposition: every metric line is `name{labels} value`.
    for line in body.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        assert " " in line, f"malformed metric line: {line!r}"


def test_queue_depth_grows_with_checkouts():
    before = client.get("/queue/depth").json()["depth"]
    for _ in range(3):
        client.post("/checkout", json={"user_id": "u", "items": []})
    after = client.get("/queue/depth").json()["depth"]
    assert after >= before + 3
