from unittest.mock import patch

import pytest
import requests

from ai_tools.tools.web.brave_search import (
    BRAVE_LLM_CONTEXT_ENDPOINT,
    BRAVE_WEB_SEARCH_URL,
    BraveSearchInput,
    BraveSearchTool,
)


def _http_error(status: int) -> requests.exceptions.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.exceptions.HTTPError(response=response)


@pytest.mark.parametrize(
    ("error", "expected_status", "error_code"),
    [
        (requests.exceptions.Timeout("secret timeout detail"), None, "TIMEOUT"),
        (_http_error(429), 429, "API_ERROR"),
        (
            requests.exceptions.ConnectionError("secret connection detail"),
            None,
            "INTERNAL_ERROR",
        ),
    ],
)
def test_web_search_failure_reports_safe_metadata(error, expected_status, error_code):
    tool = BraveSearchTool()
    params = BraveSearchInput(query="private query")

    with (
        patch.object(tool, "_request_json", side_effect=error),
        patch("ai_tools.tools.web.brave_search.logger.warning") as warning,
    ):
        result = tool._execute_web_search(params, {}, None, organization_id="org-test")

    assert result.is_error
    assert result.error_code == error_code
    assert type(error).__name__ in result.content
    assert "private query" not in result.content
    assert "secret" not in result.content
    if expected_status is not None:
        assert f"HTTP {expected_status}" in result.content

    warning.assert_called_once_with(
        "brave_search_request_failed",
        endpoint=BRAVE_WEB_SEARCH_URL,
        status=expected_status,
        error_class=type(error).__name__,
    )


def test_llm_context_failure_logs_only_safe_metadata_before_fallback():
    tool = BraveSearchTool()
    params = BraveSearchInput(query="private query")
    error = _http_error(503)

    with (
        patch.object(tool, "_request_json", side_effect=error),
        patch("ai_tools.tools.web.brave_search.logger.warning") as warning,
        patch(
            "ai_tools.tools.web.brave_search._correlation_id",
            return_value="test-request",
        ),
    ):
        result = tool._execute_llm_context(params, {}, None, organization_id="org-test")

    assert result is None
    warning.assert_called_once_with(
        "brave_llm_context_unavailable",
        endpoint=BRAVE_LLM_CONTEXT_ENDPOINT,
        status=503,
        correlation_id="test-request",
    )
