"""Third-party log lines reach the structured console, not plain stderr.

A logger with no handler that does not propagate falls through to Python's
last-resort handler, which writes bare text with no event or logger name.
"""

import io
import logging
import logging.config

from tfc.logging.config import get_logging_config


class _Recorder(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_opentelemetry_logs_go_to_the_console_and_do_not_propagate(tmp_path):
    otel = get_logging_config(str(tmp_path))["loggers"]["opentelemetry"]
    assert otel["handlers"] == ["console"]
    assert otel["level"] == "WARNING"
    # A root log exporter must never receive the exporter's own errors.
    assert otel["propagate"] is False


def test_an_opentelemetry_error_is_not_left_to_the_last_resort(monkeypatch, tmp_path):
    full = get_logging_config(str(tmp_path))
    # Only what the opentelemetry logger needs: root and its file handler
    # stay as the test session set them up.
    config = {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": full.get("filters", {}),
        "formatters": {"structured": full["formatters"]["structured"]},
        "handlers": {"console": full["handlers"]["console"]},
        "loggers": {"opentelemetry": full["loggers"]["opentelemetry"]},
    }
    otel = logging.getLogger("opentelemetry")
    saved_handlers, saved_level, saved_propagate = (
        otel.handlers[:],
        otel.level,
        otel.propagate,
    )
    # dictConfig closes every registered handler first; keep the session's.
    monkeypatch.setattr(logging.config, "_clearExistingHandlers", lambda: None)
    last_resort = _Recorder()
    monkeypatch.setattr(logging, "lastResort", last_resort)
    output = io.StringIO()
    try:
        logging.config.dictConfig(config)
        [console] = otel.handlers
        console.setStream(output)
        logging.getLogger("opentelemetry.context").error("Failed to detach context")
    finally:
        for handler in otel.handlers:
            handler.close()
        otel.handlers[:] = saved_handlers
        otel.setLevel(saved_level)
        otel.propagate = saved_propagate

    assert "Failed to detach context" in output.getvalue()
    assert last_resort.records == []
