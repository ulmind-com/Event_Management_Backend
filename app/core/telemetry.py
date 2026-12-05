"""
OpenTelemetry Metrics & Logs Exporter for Grafana Cloud (OTLP/HTTP)
=================================================================
Collects real-time Render backend APM & security signals and pushes them every 5s
to Grafana Cloud's OTLP gateway without exposing a public scrape endpoint:
  - HTTP request counts by route template, method, status_code, status_class
  - HTTP request duration histogram in seconds (for P50 / P95 / P99 latency)
  - Live process resident memory in bytes (for Memory vs 512 MB Render cap)
  - Bounded 5-minute sliding-window client IP counters (for IP surveillance)
  - Structured error / warning logs streamed to Grafana Cloud Loki
"""

from collections import Counter, deque
from contextlib import suppress
import logging
import os
import resource
import sys
import threading
import time
from typing import Deque, Dict, Iterable, Optional, Tuple

from fastapi import FastAPI, Request
from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.logs import SeverityNumber
from opentelemetry.metrics import Observation
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource

logger = logging.getLogger("eventora.telemetry")

# Keep sliding window to 5 minutes and emit at most top N IPs per export cycle
# so Prometheus active series remain strictly bounded even during traffic spikes.
_IP_WINDOW_SECONDS = 300.0
_MAX_TRACKED_IPS = 30
_MAX_DEQUE_EVENTS = 25000

_ip_lock = threading.Lock()
_ip_events: Deque[Tuple[float, str, str]] = deque(maxlen=_MAX_DEQUE_EVENTS)

_telemetry_initialized = False


class _OTelLoggingHandler(logging.Handler):
    """Bridges Python stdlib logging records into OpenTelemetry OTLP logs."""

    _SEVERITY_MAP = {
        logging.DEBUG: SeverityNumber.DEBUG,
        logging.INFO: SeverityNumber.INFO,
        logging.WARNING: SeverityNumber.WARN,
        logging.ERROR: SeverityNumber.ERROR,
        logging.CRITICAL: SeverityNumber.FATAL,
    }

    def __init__(self, otel_logger, level: int = logging.INFO) -> None:
        super().__init__(level=level)
        self._otel_logger = otel_logger

    def emit(self, record: logging.LogRecord) -> None:
        with suppress(Exception):
            sev = self._SEVERITY_MAP.get(record.levelno, SeverityNumber.INFO)
            self._otel_logger.emit(
                timestamp=int(record.created * 1_000_000_000),
                severity_number=sev,
                severity_text=record.levelname,
                body=self.format(record),
                attributes={
                    "logger.name": record.name,
                    "level": record.levelname.lower(),
                },
            )


def _read_process_memory_bytes() -> int:
    """Return current process RSS memory in bytes (exact /proc/self/statm on Linux)."""
    try:
        with open("/proc/self/statm", "r", encoding="utf-8") as fh:
            parts = fh.read().split()
            if len(parts) >= 2:
                rss_pages = int(parts[1])
                page_size = os.sysconf("SC_PAGE_SIZE")
                return rss_pages * page_size
    except OSError:
        pass
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports ru_maxrss in bytes; Linux reports KiB.
    return int(usage if sys.platform == "darwin" else usage * 1024)


def _extract_client_ip(request: Request) -> str:
    """Resolve the real client IP behind Cloudflare / Render proxies."""
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip and cf_ip.strip():
        return cf_ip.strip()[:64]
    xff = request.headers.get("x-forwarded-for")
    if xff and xff.strip():
        return xff.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return str(request.client.host)[:64]
    return "unknown"


def _resolve_route_template(request: Request) -> str:
    """Return parameterized FastAPI route path (avoid high cardinality IDs)."""
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str) and route_path:
        return route_path
    return request.url.path[:120]


def _record_ip_event(client_ip: str, status_class: str) -> None:
    now = time.monotonic()
    with _ip_lock:
        _ip_events.append((now, client_ip, status_class))
        cutoff = now - _IP_WINDOW_SECONDS
        while _ip_events and _ip_events[0][0] < cutoff:
            _ip_events.popleft()


def _observe_memory(_options) -> Iterable[Observation]:
    yield Observation(_read_process_memory_bytes())


def _observe_ip_requests_5m(_options) -> Iterable[Observation]:
    now = time.monotonic()
    cutoff = now - _IP_WINDOW_SECONDS
    with _ip_lock:
        while _ip_events and _ip_events[0][0] < cutoff:
            _ip_events.popleft()
        snapshot = list(_ip_events)

    if not snapshot:
        return

    totals: Counter[str] = Counter()
    by_ip_class: Counter[Tuple[str, str]] = Counter()
    for _, ip, st_cls in snapshot:
        totals[ip] += 1
        by_ip_class[(ip, st_cls)] += 1

    top_ips = {ip for ip, _ in totals.most_common(_MAX_TRACKED_IPS)}
    for (ip, st_cls), cnt in by_ip_class.items():
        if ip in top_ips:
            yield Observation(cnt, {"client_ip": ip, "status_class": st_cls})


def setup_grafana_telemetry(
    app: FastAPI,
    otlp_endpoint: Optional[str],
    otlp_auth_header: Optional[str],
    service_name: str = "uti-backend",
    environment: str = "production",
) -> bool:
    """
    Initialize OpenTelemetry OTLP metrics & log pushing to Grafana Cloud and
    install lightweight ASGI timing/status/IP middleware on `app`.
    Returns True if exporters were configured, False when disabled (e.g. local/CI tests).
    """
    global _telemetry_initialized
    if _telemetry_initialized:
        return True
    if not otlp_endpoint or not otlp_auth_header:
        return False

    base_ep = otlp_endpoint.rstrip("/")
    headers: Dict[str, str] = {"Authorization": otlp_auth_header.strip()}
    resource_attrs = Resource.create(
        {
            "service.name": service_name,
            "deployment.environment": environment,
        }
    )

    try:
        metric_exporter = OTLPMetricExporter(
            endpoint=f"{base_ep}/v1/metrics",
            headers=headers,
            timeout=5,
        )
        reader = PeriodicExportingMetricReader(
            metric_exporter,
            export_interval_millis=5000,
        )
        meter_provider = MeterProvider(resource=resource_attrs, metric_readers=[reader])
        metrics.set_meter_provider(meter_provider)

        meter = metrics.get_meter("uti.backend.apm", "1.0.0")
        req_counter = meter.create_counter(
            name="uti.http.requests",
            description="Total HTTP requests served by the FastAPI backend",
            unit="1",
        )
        req_duration = meter.create_histogram(
            name="uti.http.request.duration",
            description="HTTP request latency in seconds",
            unit="s",
        )
        meter.create_observable_gauge(
            name="uti.process.memory.bytes",
            callbacks=[_observe_memory],
            description="Process resident memory (RSS) in bytes",
            unit="By",
        )
        meter.create_observable_gauge(
            name="uti.client.ip.requests.5m",
            callbacks=[_observe_ip_requests_5m],
            description="Rolling 5-minute request count for top active client IPs",
            unit="1",
        )

        # OTLP structured log exporter -> Grafana Cloud Loki
        log_exporter = OTLPLogExporter(
            endpoint=f"{base_ep}/v1/logs",
            headers=headers,
            timeout=5,
        )
        log_provider = LoggerProvider(resource=resource_attrs)
        log_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
        root_logger = logging.getLogger()
        otel_log_handler = _OTelLoggingHandler(
            log_provider.get_logger("uti.backend.logs", "1.0.0"),
            level=logging.INFO,
        )
        root_logger.addHandler(otel_log_handler)
    except Exception as exc:
        logger.warning(f"Grafana OTLP setup skipped: {exc}")
        return False

    @app.middleware("http")
    async def _grafana_apm_middleware(request: Request, call_next):
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = int(getattr(response, "status_code", 200))
            return response
        finally:
            with suppress(Exception):
                elapsed = max(0.0, time.perf_counter() - start)
                endpoint = _resolve_route_template(request)
                method = (request.method or "GET").upper()
                status_class = f"{status_code // 100}xx"
                client_ip = _extract_client_ip(request)

                # Exclude /health polling pings from polluting RPS/availability SLOs
                if endpoint not in ("/health", "/api/health"):
                    req_counter.add(
                        1,
                        {
                            "endpoint": endpoint,
                            "method": method,
                            "status_code": str(status_code),
                            "status_class": status_class,
                        },
                    )
                    req_duration.record(
                        elapsed,
                        {
                            "endpoint": endpoint,
                            "method": method,
                            "status_class": status_class,
                        },
                    )
                    _record_ip_event(client_ip, status_class)
                    if status_code >= 500:
                        logger.error(
                            "HTTP %s on %s %s from %s (%.1fms)",
                            status_code,
                            method,
                            endpoint,
                            client_ip,
                            elapsed * 1000.0,
                        )
                    elif elapsed >= 2.0:
                        logger.warning(
                            "Slow request HTTP %s on %s %s (%.1fms)",
                            status_code,
                            method,
                            endpoint,
                            elapsed * 1000.0,
                        )

    _telemetry_initialized = True
    return True
