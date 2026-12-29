"""Offline tests for code_sandbox_cause classification and tracer eval error wiring."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

FUTUREAGI_DIR = Path(__file__).resolve().parents[2]
SANDBOX_PATH = FUTUREAGI_DIR / "agentic_eval" / "core_evals" / "fi_utils" / "sandbox.py"
RUN_ENTRY_PATH = FUTUREAGI_DIR / "tracer" / "services" / "eval_tasks" / "run_entry.py"
EVAL_UTILS_PATH = FUTUREAGI_DIR / "tracer" / "utils" / "eval.py"
TRACE_DETAIL_PATH = (
    FUTUREAGI_DIR
    / "tracer"
    / "services"
    / "clickhouse"
    / "v2"
    / "query_builders"
    / "trace_detail.py"
)

from agentic_eval.core_evals.fi_utils import code_sandbox_cause as csc  # noqa: E402
from agentic_eval.core_evals.fi_utils import sandbox  # noqa: E402
from agentic_eval.core_evals.fi_utils.exceptions import (  # noqa: E402
    CodeEvalInternalServiceError,
    CodeEvalSetupError,
    CustomCodeEvalPausedError,
)


def _load_eval_error_fields():
    """Extract and bind _eval_error_fields from trace_detail.py without full Django/CH boot."""
    source = TRACE_DETAIL_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    fn_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_eval_error_fields"
    )
    fn_source = ast.get_source_segment(source, fn_node)
    ns = {"code_sandbox_error_code": csc.code_sandbox_error_code}
    exec(compile(fn_source, str(TRACE_DETAIL_PATH), "exec"), ns)
    return ns["_eval_error_fields"]


@pytest.mark.parametrize(
    ("message", "expected_code"),
    [
        (sandbox.EXECUTOR_UNAVAILABLE_MESSAGE, csc.EXECUTOR_UNREACHABLE),
        (sandbox.EXECUTOR_TOKEN_UNSET_MESSAGE, csc.API_TOKEN_UNSET),
        (sandbox.EXECUTOR_TOKEN_SHORT_MESSAGE, csc.API_TOKEN_SHORT),
        (sandbox.EXECUTOR_TOKEN_REFUSED, csc.API_TOKEN_REFUSED),
        (sandbox.EXECUTOR_SANDBOX_REMAP_MESSAGE, csc.SANDBOX_UNAVAILABLE),
        (sandbox.EXECUTOR_SANDBOX_RESTRICT_MESSAGE, csc.SANDBOX_UNAVAILABLE),
        (sandbox.EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE, csc.SANDBOX_UNAVAILABLE),
        (sandbox.EXECUTOR_NO_NODE_MESSAGE, csc.NODE_UNAVAILABLE),
        (sandbox.LOCAL_NO_NODE_MESSAGE, csc.NODE_UNAVAILABLE),
    ],
)
def test_code_sandbox_cause_classifies_all_sandbox_sentences(message, expected_code):
    err = CodeEvalSetupError(message)
    assert csc.code_sandbox_cause(err) == {"code": expected_code, "reason": message}
    assert csc.code_sandbox_error_code(message) == expected_code


def test_code_sandbox_cause_unwraps_chained_exception_and_ignores_non_sandbox_errors():
    inner = CodeEvalSetupError(sandbox.EXECUTOR_UNAVAILABLE_MESSAGE)
    try:
        raise RuntimeError("outer wrapper") from inner
    except RuntimeError as outer:
        assert csc.code_sandbox_cause(outer) == {
            "code": csc.EXECUTOR_UNREACHABLE,
            "reason": sandbox.EXECUTOR_UNAVAILABLE_MESSAGE,
        }

    assert csc.code_sandbox_cause(CustomCodeEvalPausedError("paused")) is None
    assert csc.code_sandbox_cause(CodeEvalInternalServiceError("internal")) is None
    assert (
        csc.code_sandbox_error_code(
            f"Runtime error: {sandbox.EXECUTOR_UNAVAILABLE_MESSAGE}"
        )
        is None
    )


def test_trace_detail_eval_error_fields_extracts_sandbox_error_code():
    eval_error_fields = _load_eval_error_fields()

    assert eval_error_fields(
        {"error_message": sandbox.EXECUTOR_UNAVAILABLE_MESSAGE},
        "",
        is_errored=False,
    ) == {"error_code": None, "error_message": None}

    assert eval_error_fields(
        {"error_message": sandbox.EXECUTOR_TOKEN_UNSET_MESSAGE},
        "fallback explanation",
        is_errored=True,
    ) == {
        "error_code": csc.API_TOKEN_UNSET,
        "error_message": sandbox.EXECUTOR_TOKEN_UNSET_MESSAGE,
    }

    assert eval_error_fields(
        {"error_message": ""},
        f"Error during evaluation: {sandbox.EXECUTOR_UNAVAILABLE_MESSAGE}",
        is_errored=True,
    ) == {
        "error_code": csc.EXECUTOR_UNREACHABLE,
        "error_message": None,
    }

    assert eval_error_fields(
        {"error_message": "ordinary eval failure"},
        "ordinary eval failure",
        is_errored=True,
    ) == {"error_code": None, "error_message": "ordinary eval failure"}


def test_code_sandbox_cause_is_wired_in_run_entry_eval_utils_and_trace_detail():
    run_entry_src = RUN_ENTRY_PATH.read_text(encoding="utf-8")
    assert (
        "from agentic_eval.core_evals.fi_utils.code_sandbox_cause import code_sandbox_cause"
        in run_entry_src
    )
    assert "sandbox_cause = code_sandbox_cause(e)" in run_entry_src
    assert 'sandbox_cause["reason"]' in run_entry_src

    eval_utils_src = EVAL_UTILS_PATH.read_text(encoding="utf-8")
    assert (
        "from agentic_eval.core_evals.fi_utils.code_sandbox_cause import code_sandbox_cause"
        in eval_utils_src
    )
    assert eval_utils_src.count("sandbox_cause = code_sandbox_cause(e)") == 3
    assert eval_utils_src.count('"error_code": sandbox_cause["code"]') == 3

    trace_detail_src = TRACE_DETAIL_PATH.read_text(encoding="utf-8")
    assert "code_sandbox_error_code" in trace_detail_src
    assert (
        "**_eval_error_fields(\n"
        "                        display_row, explanation, is_errored=is_errored\n"
        "                    ),"
    ) in trace_detail_src
