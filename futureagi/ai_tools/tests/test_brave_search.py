from unittest.mock import patch

import pytest
import requests

from ai_tools.base import ToolContext
from ai_tools.tools.web import brave_search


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
            ToolContext(user=None, organization=None, workspace=None),
        )

    warning.assert_called_once_with(
        "brave_llm_context_unavailable", status=403, query="example"
    )
    assert result.error_code == "API_ERROR"
    assert f"HTTP {web_status}" in result.content
