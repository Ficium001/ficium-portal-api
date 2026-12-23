# =============================================================================
# ficium-portal-api — Observability core (plat:observability)
#
# Platform infrastructure, not a feature of any one module. Three concerns:
#
#   configure_logging()        structlog → single-line JSON to stdout in
#                              production (Railway log drains parse it),
#                              pretty console in dev. Every log line carries
#                              request_id / method / path via contextvars,
#                              so one grep reconstructs a request's story.
#
#   RequestObservabilityMiddleware
#                              per-request: generates/propagates
#                              X-Request-Id, binds structlog context, times
#                              the request, records metrics, emits one
#                              canonical http_request log line.
#
#   metrics registry           dependency-free counters + histograms exposed
#                              in Prometheus text format at GET /metrics.
#                              Vendor-neutral: Grafana Cloud / Prometheus /
#                              Railway metrics all scrape this. OTLP traces
#                              are a deliberate follow-up — logs + RED
#                              metrics first, spans second.
#
# Alerting contract (wire in Grafana): alert on
#   rate(fic_http_requests_total{status=~"5.."}[5m]) and
#   fic_worker_heartbeat_age_seconds — the worker-side gauges are
#   registered here so the autobid worker inherits the same registry.
# =============================================================================

from __future__ import annotations

import hmac
import logging
import math
import re
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import MutableMapping
from threading import Lock
from typing import Any

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

from . import call_log
from .client_ip import client_ip
from .config import settings
from .ratelimit import flooded, too_many_requests

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

_LOUD = frozenset({"warning", "error", "critical", "exception"})

# Secrets by their shape: API keys, webhook and decision-engine signing secrets. Whatever error
# text or field one ends up in, the log keeps only enough to tell which one it was.
_SECRET = re.compile(r"(whsec_|abs_|fic_[a-z]+_)([0-9A-Za-z+/]{8})[0-9A-Za-z+/=]{8,}")
# Postgres quotes the row an error is about: names, emails, amounts.
_ROW = re.compile(r"DETAIL:[^\n]*")


def scrub(value: Any) -> Any:
    if isinstance(value, str):
        value = _ROW.sub("DETAIL: (left out)", value)
        return _SECRET.sub(
            lambda m: m[1] + (m[2] if m[1].startswith("fic_") else "") + "***", value)
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    return value


def _scrub_line(_l: Any, _m: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    return {k: scrub(v) for k, v in event_dict.items()}


def describe_error(exc: BaseException) -> str:
    """An exception in one line, for a log or an alert. A database error keeps its message and
    where it happened, never its DETAIL: that quotes the row, secrets and names included."""
    diag = getattr(getattr(exc, "orig", None), "diag", None)
    if diag is None:
        return str(exc)
    where = ", ".join(f"{k} {v}" for k, v in (
        ("table", diag.table_name), ("column", diag.column_name),
        ("constraint", diag.constraint_name)) if v)
    return f"{diag.message_primary}" + (f" ({where})" if where else "")


_MAX_MESSAGE = 500
_REASON_FIELDS = ("error", "reason", "detail")


def railway_message(
    _logger: Any, method: str, event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Name each JSON line under "message": the only field Railway's log list shows.

    structlog writes the line's name under "event", so every portal-api line showed as
    blank on Railway. For warnings and errors the reason is appended, so it reads at a
    glance: the "error", "reason" or "detail" field (first one set), else the last line
    of a logged exception ("OperationalError: ..."). Every field stays a separate
    attribute. Same contract as
    ficium-auth (src/core/logging.py). Never put secrets in log fields.
    """
    event = str(event_dict.get("event", ""))
    level = str(event_dict.get("level") or method).lower()
    reason: Any = next((event_dict[k] for k in _REASON_FIELDS
                        if event_dict.get(k) not in (None, "")), None)
    if reason is None and level in _LOUD:
        exc = str(event_dict.get("exception") or "").strip()
        reason = exc.splitlines()[-1] if exc else None
    message = f"{event}: {reason}" if level in _LOUD and reason not in (None, "") else event
    event_dict["message"] = message[:_MAX_MESSAGE]
    return event_dict


def _uvicorn_to_stdout() -> None:
    """uvicorn logs to stderr, which Railway labels "error": "Application startup
    complete" showed as an error and buried real ones. Its handlers are set up before
    the app is imported, so their stream is switched here."""
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            if isinstance(handler, logging.StreamHandler) and handler.stream is sys.stderr:
                handler.setStream(sys.stdout)


def configure_logging(*, env: str, level: str = "INFO") -> None:
    """
    Configure structlog once at startup. JSON in production, console in dev.
    Idempotent — safe to call from tests.
    """
    logging.basicConfig(stream=sys.stdout, level=level.upper(), format="%(message)s")

    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _scrub_line,
    ]
    production = env == "production"
    renderer: Any = (
        structlog.processors.JSONRenderer()
        if production
        else structlog.dev.ConsoleRenderer()
    )
    if production:
        shared.append(railway_message)
    _uvicorn_to_stdout()
    structlog.configure(
        processors=[*shared, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        cache_logger_on_first_use=True,
    )


# ---------------------------------------------------------------------------
# Metrics registry (dependency-free, Prometheus text exposition format)
# ---------------------------------------------------------------------------

# Latency buckets in seconds — tuned for an API with a 30s DB timeout.
DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)

_LabelKey = tuple[tuple[str, str], ...]


def _label_key(labels: dict[str, str]) -> _LabelKey:
    return tuple(sorted(labels.items()))


def _fmt_labels(key: _LabelKey, extra: str = "") -> str:
    parts = [f'{k}="{v}"' for k, v in key]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


class MetricsRegistry:
    """
    Minimal thread-safe counters / gauges / histograms.

    Deliberately in-process and unlabeled-cardinality-bounded: callers must
    keep label values low-cardinality (route templates, not raw paths;
    module codes, not institution IDs). Institution-level analytics belong
    in the database, not in metrics.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._counters: dict[str, dict[_LabelKey, float]] = defaultdict(dict)
        self._gauges: dict[str, dict[_LabelKey, float]] = defaultdict(dict)
        self._hist_counts: dict[str, dict[_LabelKey, list[int]]] = defaultdict(dict)
        self._hist_sums: dict[str, dict[_LabelKey, float]] = defaultdict(dict)
        self._help: dict[str, tuple[str, str]] = {}  # name → (type, help)

    def describe(self, name: str, mtype: str, help_text: str) -> None:
        self._help[name] = (mtype, help_text)

    def inc(self, name: str, labels: dict[str, str] | None = None, value: float = 1) -> None:
        key = _label_key(labels or {})
        with self._lock:
            self._counters[name][key] = self._counters[name].get(key, 0.0) + value

    def set_gauge(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        key = _label_key(labels or {})
        with self._lock:
            self._gauges[name][key] = value

    def add_gauge(self, name: str, delta: float, labels: dict[str, str] | None = None) -> None:
        key = _label_key(labels or {})
        with self._lock:
            self._gauges[name][key] = self._gauges[name].get(key, 0.0) + delta

    def observe(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        key = _label_key(labels or {})
        with self._lock:
            if key not in self._hist_counts[name]:
                self._hist_counts[name][key] = [0] * (len(DEFAULT_BUCKETS) + 1)
                self._hist_sums[name][key] = 0.0
            counts = self._hist_counts[name][key]
            for i, bound in enumerate(DEFAULT_BUCKETS):
                if value <= bound:
                    counts[i] += 1
                    break
            else:
                counts[-1] += 1
            self._hist_sums[name][key] += value

    def render(self) -> str:
        """Prometheus text exposition format 0.0.4."""
        out: list[str] = []
        with self._lock:
            for name, (mtype, help_text) in sorted(self._help.items()):
                out.append(f"# HELP {name} {help_text}")
                out.append(f"# TYPE {name} {mtype}")
                if mtype == "counter":
                    for key, v in sorted(self._counters.get(name, {}).items()):
                        out.append(f"{name}{_fmt_labels(key)} {_num(v)}")
                elif mtype == "gauge":
                    for key, v in sorted(self._gauges.get(name, {}).items()):
                        out.append(f"{name}{_fmt_labels(key)} {_num(v)}")
                elif mtype == "histogram":
                    for key, counts in sorted(self._hist_counts.get(name, {}).items()):
                        cumulative = 0
                        for i, bound in enumerate(DEFAULT_BUCKETS):
                            cumulative += counts[i]
                            le = f'le="{_num(bound)}"'
                            out.append(f"{name}_bucket{_fmt_labels(key, le)} {cumulative}")
                        cumulative += counts[-1]
                        out.append(f"{name}_bucket{_fmt_labels(key, 'le=\"+Inf\"')} {cumulative}")
                        out.append(f"{name}_count{_fmt_labels(key)} {cumulative}")
                        total = _num(self._hist_sums[name][key])
                        out.append(f"{name}_sum{_fmt_labels(key)} {total}")
        return "\n".join(out) + "\n"

    def reset(self) -> None:
        """Testing hook."""
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._hist_counts.clear()
            self._hist_sums.clear()


def _num(v: float) -> str:
    if math.isinf(v):
        return "+Inf"
    if float(v).is_integer():
        return str(int(v))
    return repr(float(v))


# Global registry: one per process, shared by API and (later) workers.
metrics = MetricsRegistry()
metrics.describe("fic_http_requests_total", "counter", "HTTP requests by route/method/status.")
metrics.describe(
    "fic_http_request_duration_seconds", "histogram", "HTTP request latency by route/method."
)
metrics.describe("fic_http_requests_in_flight", "gauge", "In-flight HTTP requests.")
metrics.describe(
    "fic_autobid_executions_total", "counter", "Auto-bid evaluations by outcome (worker)."
)
metrics.describe(
    "fic_worker_heartbeat_timestamp_seconds", "gauge", "Unix time of last worker loop (worker)."
)


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

_REQUEST_ID = re.compile(r"[0-9A-Za-z._-]{1,64}")
NO_ROUTE = "(no route)"


class RequestObservabilityMiddleware(BaseHTTPMiddleware):
    """
    Request-ID propagation + canonical log line + RED metrics.

    Accepts an inbound X-Request-Id (so IDs flow portal → api → worker),
    otherwise mints one. Every answer carries it, a 500 included, and every log
    line of the request does too. The http_request line also names the verified
    caller (request.state.log, set in app/deps.py).

    The metrics label is the ROUTE TEMPLATE, never the raw path: anyone can ask
    for a million paths that do not exist, and each label is kept in memory.
    """

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        given = request.headers.get("x-request-id", "")
        request_id = given if _REQUEST_ID.fullmatch(given) else uuid.uuid4().hex
        request.state.request_id = request_id
        # Cleared here and not at the end: the 500 handler runs after this returns, outside every
        # middleware, and its log line needs the request id most.
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
        )
        metrics.add_gauge("fic_http_requests_in_flight", 1)
        start = time.perf_counter()
        status = 500
        try:
            refused = flooded(request)
            response = await (
                too_many_requests(request, refused) if refused else call_next(request))
            status = response.status_code
            response.headers["x-request-id"] = request_id
            return response
        finally:
            elapsed = time.perf_counter() - start
            metrics.add_gauge("fic_http_requests_in_flight", -1)
            route = request.scope.get("route")
            route_label = getattr(route, "path", NO_ROUTE)
            labels = {"route": route_label, "method": request.method, "status": str(status)}
            metrics.inc("fic_http_requests_total", labels)
            metrics.observe(
                "fic_http_request_duration_seconds",
                elapsed,
                {"route": route_label, "method": request.method},
            )
            structlog.get_logger("http").info(
                "http_request", status=status, duration_ms=round(elapsed * 1000, 2),
                client_ip=client_ip(request), **getattr(request.state, "log", {}),
            )
            call_log.record(request, status, elapsed)


def metrics_endpoint(request: Request) -> PlainTextResponse:
    """GET /metrics, for a scraper that holds METRICS_TOKEN. No token set: closed. It names every
    route of the API, the internal ones too, with how often each fails."""
    given = request.headers.get("authorization", "").removeprefix("Bearer ").encode()
    token = settings.metrics_token.encode()
    if not token or not hmac.compare_digest(given, token):
        return PlainTextResponse("Not found", status_code=404)
    return PlainTextResponse(metrics.render(), media_type="text/plain; version=0.0.4")
