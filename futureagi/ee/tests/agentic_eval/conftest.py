"""Collection rules for the enterprise agentic-eval tests."""

import importlib.util
import sys
from pathlib import Path

import pytest

SUITE_DIR = Path(__file__).resolve().parent


def _load_suite_paths():
    if "suite_paths" in sys.modules:
        return sys.modules["suite_paths"]
    if len(SUITE_DIR.parents) >= 3:
        path = SUITE_DIR.parents[2] / ".ci" / "suite_paths.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("suite_paths", path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules["suite_paths"] = module
            spec.loader.exec_module(module)
            return module
    return None


_SUITE_PATHS = _load_suite_paths()
_BACKEND_ROOT = (
    SUITE_DIR.parents[2]
    if _SUITE_PATHS is not None
    and len(SUITE_DIR.parents) >= 3
    and (SUITE_DIR.parents[2] / _SUITE_PATHS.AGENTIC_EVAL_DIR) == SUITE_DIR
    else None
)


def is_agentic_eval_suite_module(path: Path) -> bool:
    if _SUITE_PATHS is not None and _BACKEND_ROOT is not None:
        return _SUITE_PATHS.is_agentic_eval_module(path, _BACKEND_ROOT)
    return path.resolve().is_relative_to(SUITE_DIR)


def pytest_collection_modifyitems(items):
    for item in items:
        if not is_agentic_eval_suite_module(Path(item.path)):
            continue
        item.add_marker(pytest.mark.agentic_eval)
        # test_live_* tests call real providers when keys are set and skip at
        # runtime otherwise. The fallback test constructs an OpenAI client even
        # with completion mocked. Keep both out of default runs.
        if item.name.startswith("test_live_") or (
            "final_fallback_vertex_then_openai_by_modality" in item.nodeid
        ):
            item.add_marker(pytest.mark.live_llm)
