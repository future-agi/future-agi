"""Tests for OME-1536 Item 2: HTTP 499 client_cancelled is excluded from errors."""

from __future__ import annotations

from agentcc.services import analytics, log_ingestion


def test_log_ingestion_treats_499_as_non_error():
    assert (
        log_ingestion._entry_is_error({"status_code": 499, "is_error": False}) is False
    )
    assert (
        log_ingestion._entry_is_error({"status_code": 499, "is_error": True}) is False
    )
    assert (
        log_ingestion._entry_is_error({"status_code": 500, "is_error": False}) is True
    )
    assert log_ingestion._entry_is_error({"status_code": 502}) is True
    assert (
        log_ingestion._entry_is_error({"status_code": 200, "is_error": False}) is False
    )
    assert log_ingestion._entry_is_error({"status_code": 200, "is_error": True}) is True


def test_analytics_error_filter_excludes_499():
    """_ERROR_FILTER explicitly combines is_error=True with ~Q(status_code=499)."""
    rendered = repr(analytics._ERROR_FILTER)
    assert "is_error" in rendered
    assert "499" in rendered
    assert "NOT" in rendered
