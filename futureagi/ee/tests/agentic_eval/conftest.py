"""Collection rules for the enterprise agentic-eval tests."""

import pytest


def pytest_collection_modifyitems(_config, items):
    for item in items:
        item.add_marker(pytest.mark.agentic_eval)
        # The fallback constructs an OpenAI client even with completion mocked.
        if "final_fallback_vertex_then_openai_by_modality" in item.nodeid:
            item.add_marker(pytest.mark.live_llm)
