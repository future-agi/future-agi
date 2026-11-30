"""Collection rules for the enterprise agentic-eval tests."""

import pytest


def pytest_itemcollected(item):
    # The fallback constructs an OpenAI client even with completion mocked.
    if (
        item.nodeid.startswith("ee/tests/agentic_eval/")
        and "final_fallback_vertex_then_openai_by_modality" in item.nodeid
    ):
        item.add_marker(pytest.mark.live_llm)
