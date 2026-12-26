"""Tests for code_sandbox_cause classification and typed exceptions."""

import pytest

from agentic_eval.core_evals.fi_utils import code_sandbox_cause, exceptions, sandbox
from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalInternalServiceError,
    CustomCodeEvalPausedError,
)


@pytest.mark.parametrize(
    ("message", "expected_code"),
    [
        (sandbox.EXECUTOR_UNAVAILABLE_MESSAGE, code_sandbox_cause.EXECUTOR_UNREACHABLE),
        (sandbox.EXECUTOR_NO_NODE_MESSAGE, code_sandbox_cause.NODE_UNAVAILABLE),
        (sandbox.LOCAL_NO_NODE_MESSAGE, code_sandbox_cause.NODE_UNAVAILABLE),
        (sandbox.EXECUTOR_TOKEN_INVALID_MESSAGE, code_sandbox_cause.API_TOKEN_REFUSED),
        (
            sandbox.EXECUTOR_TOKEN_UNCONFIGURED_MESSAGE,
            code_sandbox_cause.API_TOKEN_UNSET,
        ),
        (sandbox.EXECUTOR_TOKEN_SHORT_MESSAGE, code_sandbox_cause.API_TOKEN_SHORT),
        (
            sandbox.EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE,
            code_sandbox_cause.SANDBOX_UNAVAILABLE,
        ),
        (
            sandbox.EXECUTOR_SANDBOX_REMAP_MESSAGE,
            code_sandbox_cause.SANDBOX_UNAVAILABLE,
        ),
        (
            sandbox.EXECUTOR_SANDBOX_RESTRICT_MESSAGE,
            code_sandbox_cause.SANDBOX_UNAVAILABLE,
        ),
    ],
)
def test_code_sandbox_cause_identifies_all_sandbox_messages(message, expected_code):
    err = exceptions.CodeEvalSetupError(message)
    assert code_sandbox_cause.code_sandbox_cause(err) == {
        "code": expected_code,
        "reason": message,
    }
    assert code_sandbox_cause.code_sandbox_error_code(message) == expected_code


def test_paused_and_internal_service_errors_return_none():
    assert (
        code_sandbox_cause.code_sandbox_cause(CustomCodeEvalPausedError("paused"))
        is None
    )
    assert (
        code_sandbox_cause.code_sandbox_cause(CodeEvalInternalServiceError("internal"))
        is None
    )


def test_user_code_runtime_error_prefix_is_not_classified():
    raw = f"Runtime error: {sandbox.EXECUTOR_UNAVAILABLE_MESSAGE}"
    assert code_sandbox_cause.code_sandbox_error_code(raw) is None
