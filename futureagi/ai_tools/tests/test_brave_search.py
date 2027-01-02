import json
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
import requests
import structlog
from opentelemetry import trace

from ai_tools.base import ToolContext
from ai_tools.tools.web import brave_search

MARKER = "ORCHID-47"

QUERY = f"{MARKER} release date"


def _context():
    # Brave calls are metered per organization; a context without one is
    # refused, so each test searches as its own organization.
    return ToolContext(
        user=None, organization=SimpleNamespace(id=uuid.uuid4()), workspace=None
    )


@pytest.fixture(autouse=True)
def _clear_structlog_contextvars():
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


def _web_success_response(url: str) -> requests.Response:
    item = {
        "title": "Release Notes",
        "url": "https://example.com/releases",
        "description": "Published release details.",
    }
    payload = {"web": {"results": [item]}}
    response = requests.Response()
    response.url = url
    response.status_code = 200
    response.encoding = "utf-8"
    response._content = json.dumps(payload).encode()
    return response


def _context_warning_records(caplog) -> list[logging.LogRecord]:
    name = brave_search.__name__
    return [record for record in caplog.records if record.name == name]


def _assert_safe_context_warning(
    record: logging.LogRecord,
    *,
    expected_event: str,
    expected_correlation_id: str,
    marker: str,
) -> dict:
    assert record.levelname == "WARNING"
    assert isinstance(record.msg, dict)
    assert record.msg["event"] == expected_event
    assert record.msg["endpoint"] == brave_search.BRAVE_LLM_CONTEXT_ENDPOINT
    assert record.msg["correlation_id"] == expected_correlation_id
    assert "query" not in record.msg
    assert "error" not in record.msg
    assert not record.args
    assert not record.exc_info
    assert record.exc_text is None
    assert record.stack_info is None
    assert marker not in repr(record.msg)

    json_formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
    )
    rendered_json = json_formatter.format(record)
    assert marker not in rendered_json
    payload = json.loads(rendered_json)
    assert payload["event"] == expected_event
    assert payload["endpoint"] == brave_search.BRAVE_LLM_CONTEXT_ENDPOINT
    assert payload["correlation_id"] == expected_correlation_id
    assert "query" not in payload
    assert "error" not in payload

    console_formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.dev.ConsoleRenderer(colors=False),
    )
    rendered_console = console_formatter.format(record)
    assert marker not in rendered_console
    assert expected_correlation_id in rendered_console
    assert brave_search.BRAVE_LLM_CONTEXT_ENDPOINT in rendered_console
    return payload


@pytest.mark.parametrize("web_status", [429, 503])
def test_brave_http_errors_keep_the_response_status(web_status, monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-key")
    monkeypatch.setenv("BRAVE_SEARCH_USE_LLM_CONTEXT", "true")

    def respond(url, **kwargs):
        response = requests.Response()
        response.url = url
        response.status_code = (
            403 if url == brave_search.BRAVE_LLM_CONTEXT_URL else web_status
        )
        return response

    monkeypatch.setattr(brave_search.requests, "get", respond)
    with patch.object(brave_search.logger, "warning") as warning:
        result = brave_search.BraveSearchTool().run(
            {"query": "example"},
            _context(),
        )

    assert warning.call_args_list == [
        call(
            "brave_llm_context_unavailable",
            endpoint=brave_search.BRAVE_LLM_CONTEXT_ENDPOINT,
            status=403,
            correlation_id=None,
        ),
        call(
            "brave_search_request_failed",
            endpoint=brave_search.BRAVE_WEB_SEARCH_URL,
            status=web_status,
            error_class="HTTPError",
        ),
    ]
    assert result.error_code == "API_ERROR"
    assert f"HTTP {web_status}" in result.content


def test_context_503_falls_back_to_web_without_logging_query(monkeypatch, caplog):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-key")
    monkeypatch.setenv("BRAVE_SEARCH_USE_LLM_CONTEXT", "true")
    caplog.set_level(logging.WARNING, logger=brave_search.__name__)

    def respond(url, **kwargs):
        if url == brave_search.BRAVE_LLM_CONTEXT_URL:
            response = requests.Response()
            response.url = f"{url}?q={MARKER}+release+date"
            response.status_code = 503
            response.reason = "Service Unavailable"
            return response
        return _web_success_response(url)

    monkeypatch.setattr(brave_search.requests, "get", respond)
    fresh_logger = structlog.get_logger(brave_search.__name__)
    with (
        structlog.contextvars.bound_contextvars(request_id="req-brave-503"),
        patch.object(brave_search, "logger", fresh_logger),
    ):
        result = brave_search.BraveSearchTool().run(
            {"query": QUERY},
            _context(),
        )

    assert not result.is_error
    assert result.data is not None
    assert result.data["source"] == "brave_web_search"
    assert result.data["query"] == QUERY
    assert len(result.data["results"]) == 1
    assert "Release Notes" in result.content

    [record] = _context_warning_records(caplog)
    payload = _assert_safe_context_warning(
        record,
        expected_event="brave_llm_context_unavailable",
        expected_correlation_id="req-brave-503",
        marker=MARKER,
    )
    assert record.msg["status"] == 503
    assert payload["status"] == 503
    assert "error_type" not in record.msg
    assert "error_type" not in payload


def test_context_connection_error_falls_back_to_web_without_logging_query(
    monkeypatch, caplog
):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-key")
    monkeypatch.setenv("BRAVE_SEARCH_USE_LLM_CONTEXT", "true")
    caplog.set_level(logging.WARNING, logger=brave_search.__name__)

    def respond(url, **kwargs):
        if url == brave_search.BRAVE_LLM_CONTEXT_URL:
            raise requests.exceptions.ConnectionError(
                f"Connection failed for {url}?q={MARKER}+release+date"
            )
        return _web_success_response(url)

    expected_trace_id = "0123456789abcdef0123456789abcdef"
    span = trace.NonRecordingSpan(
        trace.SpanContext(
            trace_id=int(expected_trace_id, 16),
            span_id=int("0123456789abcdef", 16),
            is_remote=False,
            trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED),
        )
    )

    monkeypatch.setattr(brave_search.requests, "get", respond)
    fresh_logger = structlog.get_logger(brave_search.__name__)
    with (
        patch("opentelemetry.trace.get_current_span", return_value=span),
        patch.object(brave_search, "logger", fresh_logger),
    ):
        result = brave_search.BraveSearchTool().run(
            {"query": QUERY},
            _context(),
        )

    assert not result.is_error
    assert result.data is not None
    assert result.data["source"] == "brave_web_search"
    assert result.data["query"] == QUERY
    assert len(result.data["results"]) == 1

    [record] = _context_warning_records(caplog)
    payload = _assert_safe_context_warning(
        record,
        expected_event="brave_llm_context_error",
        expected_correlation_id=expected_trace_id,
        marker=MARKER,
    )
    assert record.msg["error_type"] == "ConnectionError"
    assert payload["error_type"] == "ConnectionError"
    assert "status" not in record.msg
    assert "status" not in payload


def test_context_http_error_without_response_logs_error_type(monkeypatch, caplog):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-key")
    monkeypatch.setenv("BRAVE_SEARCH_USE_LLM_CONTEXT", "true")
    caplog.set_level(logging.WARNING, logger=brave_search.__name__)

    def respond(url, **kwargs):
        if url == brave_search.BRAVE_LLM_CONTEXT_URL:
            raise requests.exceptions.HTTPError(
                f"HTTP error for {url}?q={MARKER}+release+date",
                response=None,
            )
        return _web_success_response(url)

    monkeypatch.setattr(brave_search.requests, "get", respond)
    fresh_logger = structlog.get_logger(brave_search.__name__)
    with (
        structlog.contextvars.bound_contextvars(request_id="req-brave-no-resp"),
        patch.object(brave_search, "logger", fresh_logger),
    ):
        result = brave_search.BraveSearchTool().run(
            {"query": QUERY},
            _context(),
        )

    assert not result.is_error
    assert result.data is not None
    assert result.data["source"] == "brave_web_search"
    assert len(result.data["results"]) == 1

    [record] = _context_warning_records(caplog)
    payload = _assert_safe_context_warning(
        record,
        expected_event="brave_llm_context_unavailable",
        expected_correlation_id="req-brave-no-resp",
        marker=MARKER,
    )
    assert record.msg["error_type"] == "HTTPError"
    assert payload["error_type"] == "HTTPError"
    assert "status" not in record.msg
    assert "status" not in payload


def test_context_timeout_returns_timeout_without_web_fallback(monkeypatch, caplog):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-key")
    monkeypatch.setenv("BRAVE_SEARCH_USE_LLM_CONTEXT", "true")
    caplog.set_level(logging.WARNING, logger=brave_search.__name__)
    called_urls: list[str] = []

    def respond(url, **kwargs):
        called_urls.append(url)
        raise requests.exceptions.Timeout(f"Timed out for {url}?q={MARKER}")

    monkeypatch.setattr(brave_search.requests, "get", respond)
    fresh_logger = structlog.get_logger(brave_search.__name__)
    with patch.object(brave_search, "logger", fresh_logger):
        result = brave_search.BraveSearchTool().run(
            {"query": QUERY},
            _context(),
        )

    assert result.is_error
    assert result.error_code == "TIMEOUT"
    assert called_urls == [brave_search.BRAVE_LLM_CONTEXT_URL]
    assert _context_warning_records(caplog) == []
