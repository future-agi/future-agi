"""Collection rules for the enterprise agentic-eval tests."""

from pathlib import Path

import pytest


SUITE_DIR = Path(__file__).parent


def pytest_collection_modifyitems(items):
    for item in items:
        if not item.path.is_relative_to(SUITE_DIR):
            continue
        item.add_marker(pytest.mark.agentic_eval)
        # The fallback constructs an OpenAI client even with completion mocked.
        if "final_fallback_vertex_then_openai_by_modality" in item.nodeid:
            item.add_marker(pytest.mark.live_llm)
