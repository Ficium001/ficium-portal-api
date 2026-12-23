# =============================================================================
# Unit tests — app/core/observability.py
#
# DB-free. Covers the metrics registry (counters, gauges, histogram bucket
# math, Prometheus text rendering), request-ID propagation, route-template
# label cardinality, and 5xx counting when a handler raises.
# =============================================================================

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.observability import (
    DEFAULT_BUCKETS,
    MetricsRegistry,
    RequestObservabilityMiddleware,
    metrics,
    metrics_endpoint,
)

# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def test_counter_accumulates_per_label_set() -> None:
    r = MetricsRegistry()
    r.describe("t_total", "counter", "test")
    r.inc("t_total", {"route": "/a"})
    r.inc("t_total", {"route": "/a"})
    r.inc("t_total", {"route": "/b"})
    out = r.render()
    assert 't_total{route="/a"} 2' in out
    assert 't_total{route="/b"} 1' in out


def test_gauge_sets_latest_value() -> None:
    r = MetricsRegistry()
    r.describe("t_gauge", "gauge", "test")
    r.set_gauge("t_gauge", 5)
    r.set_gauge("t_gauge", 3)
    assert "t_gauge 3" in r.render()


def test_histogram_buckets_are_cumulative_and_sum_correct() -> None:
    r = MetricsRegistry()
    r.describe("t_seconds", "histogram", "test")
    r.observe("t_seconds", 0.004)   # le 0.005
    r.observe("t_seconds", 0.09)    # le 0.1
    r.observe("t_seconds", 99.0)    # +Inf overflow
    out = r.render()
    assert 't_seconds_bucket{le="0.005"} 1' in out
    assert 't_seconds_bucket{le="0.1"} 2' in out
    assert 't_seconds_bucket{le="30"} 2' in out          # 99s beyond last bound
    assert 't_seconds_bucket{le="+Inf"} 3' in out
    assert "t_seconds_count 3" in out
    assert "t_seconds_sum 99.094" in out


def test_bucket_bounds_are_sorted() -> None:
    assert list(DEFAULT_BUCKETS) == sorted(DEFAULT_BUCKETS)


def test_render_includes_help_and_type() -> None:
    r = MetricsRegistry()
    r.describe("x_total", "counter", "The x.")
    r.inc("x_total")
    out = r.render()
    assert "# HELP x_total The x." in out
    assert "# TYPE x_total counter" in out


# ---------------------------------------------------------------------------
# Middleware behaviour
# ---------------------------------------------------------------------------

SCRAPER = {"Authorization": "Bearer scrape-me"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "metrics_token", "scrape-me")
    app = FastAPI()
    app.add_middleware(RequestObservabilityMiddleware)
    app.add_route("/metrics", metrics_endpoint, methods=["GET"], include_in_schema=False)

    @app.get("/items/{item_id}")
    def get_item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("kaput")

    metrics.reset()
    return TestClient(app, raise_server_exceptions=False)


def test_request_id_minted_and_echoed(client: TestClient) -> None:
    r = client.get("/items/1")
    assert r.status_code == 200
    assert len(r.headers["x-request-id"]) == 32


def test_inbound_request_id_propagated(client: TestClient) -> None:
    r = client.get("/items/1", headers={"x-request-id": "portal-abc-123"})
    assert r.headers["x-request-id"] == "portal-abc-123"


def test_metrics_use_route_template_not_raw_path(client: TestClient) -> None:
    client.get("/items/1")
    client.get("/items/2")
    client.get("/items/3")
    body = client.get("/metrics", headers=SCRAPER).text
    # One bounded label series, not one per item id
    assert 'route="/items/{item_id}"' in body
    assert 'route="/items/1"' not in body
    assert (
        'fic_http_requests_total{method="GET",route="/items/{item_id}",status="200"} 3' in body
    )


def test_paths_that_do_not_exist_share_one_label(client: TestClient) -> None:
    # One label per made-up path would be kept in memory for ever.
    for i in range(50):
        assert client.get(f"/nothing/{i}").status_code == 404
    body = client.get("/metrics", headers=SCRAPER).text
    assert 'fic_http_requests_total{method="GET",route="(no route)",status="404"} 50' in body
    assert "/nothing/" not in body


def test_metrics_are_closed_without_the_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert client.get("/metrics").status_code == 404
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 404
    monkeypatch.setattr(settings, "metrics_token", "")
    assert client.get("/metrics", headers={"Authorization": "Bearer "}).status_code == 404


def test_only_a_plain_request_id_is_taken_over(client: TestClient) -> None:
    for bad in ("x" * 65, "a b", 'a"} evil{', "a/b"):
        assert client.get("/items/1", headers={"x-request-id": bad}).headers["x-request-id"] != bad


def test_unhandled_exception_counted_as_500(client: TestClient) -> None:
    r = client.get("/boom")
    assert r.status_code == 500
    body = client.get("/metrics", headers=SCRAPER).text
    assert 'route="/boom",status="500"} 1' in body


def test_in_flight_gauge_returns_to_zero(client: TestClient) -> None:
    client.get("/items/1")
    body = client.get("/metrics", headers=SCRAPER).text
    # The /metrics request itself is in flight while rendering → gauge shows 1
    assert "fic_http_requests_in_flight 1" in body


# ── Railway message (the only field Railway's log list shows) ─────────────────

from app.core.observability import railway_message  # noqa: E402


def _msg(method: str, **fields: object) -> dict:
    return dict(railway_message(None, method, {"level": method, **fields}))


def test_info_line_is_named_by_its_event() -> None:
    out = _msg("info", event="approval_outbox_drain", processed=3)
    assert out["message"] == "approval_outbox_drain"
    assert out["event"] == "approval_outbox_drain" and out["processed"] == 3


def test_error_line_carries_its_reason() -> None:
    assert _msg("error", event="mail_failed", error="API key is invalid")["message"] == \
        "mail_failed: API key is invalid"


def test_logged_exception_gives_its_last_line() -> None:
    exc = ('Traceback (most recent call last):\n  File "x.py", line 1\n'
           'OperationalError: server closed')
    assert _msg("error", event="approval_outbox_error", exception=exc)["message"] == \
        "approval_outbox_error: OperationalError: server closed"


def test_info_never_shows_error_details_and_message_is_capped() -> None:
    assert _msg("info", event="x", error="detail")["message"] == "x"
    assert len(_msg("error", event="x", error="e" * 2000)["message"]) == 500


def test_production_json_line_has_message(capsys) -> None:
    import json

    import structlog

    from app.core.observability import configure_logging
    configure_logging(env="production")
    structlog.get_logger().warning("rate_limited", error="too many")
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(line)["message"] == "rate_limited: too many"
    configure_logging(env="test")


def test_uvicorn_logs_go_to_stdout() -> None:
    import logging
    import sys

    from app.core.observability import configure_logging
    h = logging.StreamHandler(sys.stderr)
    logging.getLogger("uvicorn.error").addHandler(h)
    try:
        configure_logging(env="production")
        assert h.stream is sys.stdout
    finally:
        logging.getLogger("uvicorn.error").removeHandler(h)
        configure_logging(env="test")


def test_warning_reason_and_detail_fields_are_shown() -> None:
    # origination_blocked / db_tls_unverified log their why under "reason" / "detail".
    assert _msg("warning", event="origination_blocked", reason="flag is off")["message"] == \
        "origination_blocked: flag is off"
    assert _msg("warning", event="db_tls_unverified", detail="no root cert")["message"] == \
        "db_tls_unverified: no root cert"
    assert _msg("error", event="x", error="e", reason="r")["message"] == "x: e"   # error wins
    assert _msg("info", event="x", reason="r")["message"] == "x"


# ── Secrets and rows never reach the log ─────────────────────────────────────

def test_secrets_are_cut_out_wherever_they_appear(capsys) -> None:
    import structlog

    from app.core.observability import configure_logging
    webhook, engine = "whsec_" + "A1b2" * 10 + "abc=", "abs_" + "0f" * 32
    key = "fic_live_" + "9c" * 32
    configure_logging(env="production")
    structlog.get_logger().error("boom", error=f"Failing row contains ({webhook}, {engine})",
                                 detail={"keys": [key]},
                                 exception="IntegrityError: duplicate key\nDETAIL:  Key (email)="
                                           "(asha@bank.mu) already exists.\n[SQL: INSERT ...]")
    line = capsys.readouterr().out
    configure_logging(env="test")
    assert webhook not in line and engine not in line and key not in line
    assert "whsec_***" in line and "abs_***" in line
    assert "asha@bank.mu" not in line and "duplicate key" in line and "[SQL: INSERT" in line
    assert "fic_live_9c9c9c9c***" in line       # enough to say which key


def test_a_database_error_is_named_without_its_row() -> None:
    from types import SimpleNamespace

    from sqlalchemy.exc import IntegrityError

    from app.core.observability import describe_error

    class Pg(Exception):
        diag = SimpleNamespace(
            message_primary='null value in column "x" violates not-null constraint',
            message_detail="Failing row contains (Asha, 57001234).",
            table_name="member", column_name="x", constraint_name=None)

    said = describe_error(IntegrityError("INSERT ...", {"name": "Asha"}, Pg("... Asha ...")))
    assert said == 'null value in column "x" violates not-null constraint (table member, column x)'
