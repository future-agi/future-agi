from pathlib import Path
from unittest.mock import MagicMock

import pytest

MAIN_PATH = Path(__file__).resolve().parents[1] / "app" / "main.py"
INIT_MARKER = "# Initialize OpenTelemetry early"

OTEL_MODULES = [
    "opentelemetry",
    "opentelemetry.baggage",
    "opentelemetry.baggage.propagation",
    "opentelemetry.exporter",
    "opentelemetry.exporter.otlp",
    "opentelemetry.exporter.otlp.proto",
    "opentelemetry.exporter.otlp.proto.grpc",
    "opentelemetry.exporter.otlp.proto.grpc.trace_exporter",
    "opentelemetry.exporter.otlp.proto.http",
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.propagate",
    "opentelemetry.propagators",
    "opentelemetry.propagators.b3",
    "opentelemetry.propagators.composite",
    "opentelemetry.sdk",
    "opentelemetry.sdk.resources",
    "opentelemetry.sdk.trace",
    "opentelemetry.sdk.trace.export",
    "opentelemetry.sdk.trace.sampling",
    "opentelemetry.trace",
    "opentelemetry.trace.propagation",
    "opentelemetry.trace.propagation.tracecontext",
]


@pytest.fixture
def otel_namespace(monkeypatch):
    """Load only the telemetry bootstrap part of app/main.py.

    The rest of the module imports the web stack and loads models, so the code
    before the module-level init call is executed on its own.
    """
    source = MAIN_PATH.read_text().split(INIT_MARKER)[0]
    namespace = {"__name__": "app_main_otel_under_test"}
    exec(compile(source, str(MAIN_PATH), "exec"), namespace)
    namespace["logger"] = MagicMock()
    namespace["atexit"] = MagicMock()

    monkeypatch.delenv("OTEL_ENABLED", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_PROTOCOL", raising=False)

    modules = {name: MagicMock() for name in OTEL_MODULES}
    for name, module in modules.items():
        monkeypatch.setitem(__import__("sys").modules, name, module)
    namespace["modules"] = modules
    return namespace


def test_no_endpoint_skips_exporter_and_warns_once(otel_namespace):
    otel_namespace["_init_opentelemetry"]()

    grpc_module = otel_namespace["modules"][
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"
    ]
    processor_module = otel_namespace["modules"]["opentelemetry.sdk.trace.export"]
    grpc_module.OTLPSpanExporter.assert_not_called()
    processor_module.BatchSpanProcessor.assert_not_called()
    assert otel_namespace["_otel_initialized"] is False
    otel_namespace["logger"].warning.assert_called_once_with(
        "otel_disabled_no_endpoint"
    )


def test_blank_endpoint_is_treated_as_unset(otel_namespace, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "   ")

    otel_namespace["_init_opentelemetry"]()

    processor_module = otel_namespace["modules"]["opentelemetry.sdk.trace.export"]
    processor_module.BatchSpanProcessor.assert_not_called()
    otel_namespace["logger"].warning.assert_called_once_with(
        "otel_disabled_no_endpoint"
    )


def test_endpoint_set_builds_exporter_with_it(otel_namespace, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4317")

    otel_namespace["_init_opentelemetry"]()

    grpc_module = otel_namespace["modules"][
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"
    ]
    processor_module = otel_namespace["modules"]["opentelemetry.sdk.trace.export"]
    grpc_module.OTLPSpanExporter.assert_called_once_with(
        endpoint="http://collector:4317", insecure=True
    )
    processor_module.BatchSpanProcessor.assert_called_once()
    assert otel_namespace["_otel_initialized"] is True
    otel_namespace["logger"].warning.assert_not_called()


def test_disabled_flag_skips_without_warning(otel_namespace, monkeypatch):
    monkeypatch.setenv("OTEL_ENABLED", "false")

    otel_namespace["_init_opentelemetry"]()

    otel_namespace["logger"].warning.assert_not_called()
    assert otel_namespace["_otel_initialized"] is False
