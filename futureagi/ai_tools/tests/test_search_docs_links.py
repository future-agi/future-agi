"""Documentation search links point at each page's canonical /docs/ URL."""

import json

import pytest

from ai_tools.base import ToolContext
from ai_tools.tools.docs import search_docs
from ai_tools.tools.docs.search_docs import SearchDocsInput, SearchDocsTool

CONTEXT = ToolContext(user=None, organization=None, workspace=None)
BASE = "https://docs.futureagi.com"


def _search_with_hit(monkeypatch, path):
    reply = json.dumps(
        {"results": [{"title": "Compare AI SDR Opener Prompts", "path": path}]}
    )
    # search_docs imports the proxy function by name, so patch it there.
    monkeypatch.setattr(search_docs, "call_docs_agent", lambda *args: reply)
    result = SearchDocsTool().execute(
        SearchDocsInput(query="Compare AI SDR Opener Prompts"), CONTEXT
    )
    assert result.is_error is False
    return result.content.splitlines()


@pytest.mark.parametrize(
    ("path", "url"),
    [
        ("docs/cookbook/ai-sdr.mdx", f"{BASE}/docs/cookbook/ai-sdr"),
        ("cookbook/ai-sdr", f"{BASE}/docs/cookbook/ai-sdr"),
        ("/docs/cookbook/ai-sdr.mdx", f"{BASE}/docs/cookbook/ai-sdr"),
        ("cookbook/ai-sdr.mdx", f"{BASE}/docs/cookbook/ai-sdr"),
        ("sdk/docs/reference.mdx", f"{BASE}/docs/sdk/docs/reference"),
        ("guides/using.mdx-files", f"{BASE}/docs/guides/using.mdx-files"),
        ("docs/index.mdx", f"{BASE}/docs/index"),
        ("docs.mdx", f"{BASE}/docs"),
    ],
)
def test_search_link_uses_canonical_docs_url(monkeypatch, path, url):
    lines = _search_with_hit(monkeypatch, path)

    assert f"**Link:** {url}" in lines


def test_search_hit_without_path_has_no_link(monkeypatch):
    lines = _search_with_hit(monkeypatch, "")

    assert not any(line.startswith("**Link:**") for line in lines)
