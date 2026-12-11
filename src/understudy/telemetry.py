"""Optional OpenTelemetry export for run observability.

Fully inert unless ``settings.otel_endpoint`` is set. Import- and runtime-safe: if
the OTel libraries aren't installed or the endpoint is empty, every hook is a no-op,
so telemetry can never affect a run. Spans carry ONLY structural metadata (task name,
status, timings, cost, outcome, and — when the CLI reports them — token counts and the
main model name) — never prompt/JD/résumé content — and
the collector redacts long/sensitive values as a second line of defense.
"""
from __future__ import annotations

import atexit
import logging
import time
from typing import Any

log = logging.getLogger(__name__)

_TRACER = None
_PROVIDER = None
_INITED = False


def force_flush(timeout_millis: int = 5000) -> None:
    """Export any buffered spans now. Called via atexit so a short-lived process
    (e.g. `understudy run <task>`) doesn't drop its run span. Never raises."""
    try:
        if _PROVIDER is not None:
            _PROVIDER.force_flush(timeout_millis)
    except Exception:  # pragma: no cover - best-effort
        pass


def _init(settings: Any) -> None:
    """Lazily build a tracer the first time telemetry is used. Stays a no-op on any
    failure (missing libs, bad endpoint) so instrumentation is zero-risk."""
    global _TRACER, _INITED
    if _INITED:
        return
    _INITED = True
    endpoint = (getattr(settings, "otel_endpoint", "") or "").strip()
    if not endpoint:
        return  # telemetry off — the common/default case
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    except Exception as exc:  # libs not installed -> remain a no-op
        log.warning("otel libraries unavailable; telemetry disabled: %s", exc)
        return
    try:
        try:
            from understudy import __version__ as _uv
        except Exception:
            _uv = "0.0.0"
        resource = Resource.create({
            "service.name": getattr(settings, "otel_service_name", "understudy") or "understudy",
            "service.version": _uv,
        })
        provider = TracerProvider(resource=resource)
        # OTLP over HTTP (:4318). Same transport Claude Code uses, so one endpoint
        # drives both. The HTTP exporter wants the full per-signal path.
        traces_url = endpoint.rstrip("/")
        if not traces_url.endswith("/v1/traces"):
            traces_url = traces_url + "/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_url)))
        global _PROVIDER
        _PROVIDER = provider
        _TRACER = provider.get_tracer("understudy")
        atexit.register(force_flush)  # flush buffered spans when a short-lived process exits
        log.info("otel telemetry enabled -> %s", endpoint)
    except Exception as exc:
        log.warning("otel init failed; telemetry disabled: %s", exc)


def emit_run(settings: Any, *, name: str, start_monotonic: float, attributes: dict) -> None:
    """Record ONE completed-run span (start = when the run began, end = now). Called at
    the single finalize point, so it captures normal, errored, and timed-out runs alike.
    Never raises — telemetry must not affect the run's outcome."""
    try:
        _init(settings)
        if _TRACER is None:
            return
        now = time.time()
        elapsed = max(0.0, time.monotonic() - start_monotonic)
        start_ns = int((now - elapsed) * 1e9)
        end_ns = int(now * 1e9)
        span = _TRACER.start_span(name, start_time=start_ns)
        for k, v in (attributes or {}).items():
            if v is None:
                continue
            try:
                span.set_attribute(k, v if isinstance(v, (str, bool, int, float)) else str(v))
            except Exception:
                pass
        # mark errored runs so they stand out / are filterable in Grafana
        if str(attributes.get("run.status", "")).lower() in ("error", "needs_login"):
            try:
                from opentelemetry.trace import Status, StatusCode
                span.set_status(Status(StatusCode.ERROR, str(attributes.get("run.error", ""))[:200]))
            except Exception:
                pass
        span.end(end_time=end_ns)
    except Exception as exc:  # pragma: no cover - telemetry is best-effort
        log.debug("otel emit_run failed (ignored): %s", exc)
