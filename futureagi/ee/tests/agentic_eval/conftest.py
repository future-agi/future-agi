"""Collection rules for the enterprise agentic-eval tests."""

from pathlib import Path

import pytest

SUITE_DIR = Path(__file__).parent


def pytest_collection_modifyitems(items):
    for item in items:
        if not item.path.is_relative_to(SUITE_DIR):
            continue
        item.add_marker(pytest.mark.agentic_eval)
        # test_live_* tests call real providers when keys are set and skip at
        # runtime otherwise. The fallback test constructs an OpenAI client even
        # with completion mocked. Keep both out of default runs.
        if item.name.startswith("test_live_") or (
            "final_fallback_vertex_then_openai_by_modality" in item.nodeid
        ):
            item.add_marker(pytest.mark.live_llm)
