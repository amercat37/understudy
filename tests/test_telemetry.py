"""Tests for the optional OpenTelemetry instrumentation. The whole feature must be
INERT by default: no env vars leak into the agent, no tracer is built, and nothing
raises — telemetry can never affect a run."""
from __future__ import annotations

import dataclasses

import pytest

from understudy import telemetry
from understudy.agent import agent_env


@pytest.fixture(autouse=True)
def _reset_telemetry():
    # module-level caches must not leak between tests (and leaving _PROVIDER None means
    # the atexit flush is a no-op at pytest exit, so the suite doesn't hang).
    telemetry._INITED = False
    telemetry._TRACER = None
    telemetry._PROVIDER = None
    yield
    telemetry._INITED = False
    telemetry._TRACER = None
    telemetry._PROVIDER = None


# --------------------------------------------------------------- agent_env (Claude Code)
def test_agent_env_adds_no_otel_by_default(settings):
    """Default settings (no endpoint) -> the agent gets ZERO telemetry env vars."""
    env = agent_env(settings, {"PATH": "/x"})
    assert "CLAUDE_CODE_ENABLE_TELEMETRY" not in env
    assert not any(k.startswith("OTEL_") for k in env)


def test_agent_env_enables_claude_telemetry_when_configured(settings):
    s = dataclasses.replace(settings, otel_endpoint="http://otel-collector:4318")
    env = agent_env(s, {"PATH": "/x"})
    assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://otel-collector:4318"
    assert env["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"   # NOT grpc — Claude Code needs HTTP
    assert env["OTEL_LOG_USER_PROMPTS"] == "0"                     # never export prompt content
    assert env["OTEL_LOGS_EXPORTER"] == "otlp"


# --------------------------------------------------------------- telemetry.emit_run
def test_emit_run_is_noop_without_endpoint(settings):
    # must not raise, must not build a tracer
    telemetry.emit_run(settings, name="understudy.run", start_monotonic=0.0,
                       attributes={"task.name": "x", "run.status": "ok"})
    assert telemetry._TRACER is None


def test_emit_run_is_best_effort_on_unreachable_endpoint(settings):
    # a bad endpoint must NOT raise (export is async + swallowed); the run must survive
    s = dataclasses.replace(settings, otel_endpoint="http://nonexistent-collector:4318")
    telemetry.emit_run(s, name="understudy.run", start_monotonic=0.0,
                       attributes={"task.name": "x", "run.status": "error", "run.error": "boom"})
    # tracer got built (endpoint set) but the failed export is invisible to the caller
    telemetry.force_flush(timeout_millis=100)  # also must not raise


def test_config_reads_otel_env(monkeypatch):
    from understudy.config import Settings
    monkeypatch.setenv("UNDERSTUDY_OTEL_ENDPOINT", "http://collector:4318")
    monkeypatch.setenv("UNDERSTUDY_OTEL_SERVICE", "understudy-x")
    s = Settings.load()
    assert s.otel_endpoint == "http://collector:4318"
    assert s.otel_service_name == "understudy-x"


# --------------------------------------------------------------- resource identity
def test_resource_carries_service_name_and_version(settings):
    """The tracer's Resource must stamp both service.name and service.version (= the
    package __version__), so telemetry is attributable to a release."""
    from understudy import __version__
    s = dataclasses.replace(settings, otel_endpoint="http://nonexistent-collector:4318",
                            otel_service_name="understudy")
    telemetry._init(s)
    attrs = telemetry._PROVIDER.resource.attributes
    assert attrs["service.name"] == "understudy"
    assert attrs["service.version"] == __version__
    assert __version__ != "0.0.0"   # real version, not the import-failure fallback
