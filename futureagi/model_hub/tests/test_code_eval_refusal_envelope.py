"""Code eval sandbox refusals carry the refusal envelope beside the legacy body.

The eval playground and "Test Evaluation" answer a code eval this install
cannot run (no code executor, no executor token, a sandbox that cannot start)
with SANDBOX_NOT_READY (kind setup, HTTP 503 with Retry-After), and code the sandbox refused (a file write
or a network call) with SANDBOX_POLICY_BLOCKED (kind policy). The policy
refusal's status code and every legacy top-level field stay as they were; only ``error`` becomes the
refusal object. The cause names no host, port or path.
"""

import pytest
from rest_framework import status

from agentic_eval.core_evals.fi_utils import exceptions, sandbox
from model_hub.tests.test_eval_views_model_key_missing import (  # noqa: F401
    view_case,
)
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.refusals import is_refusal_body

LEGACY_KEYS = ("status", "type", "code", "detail", "message", "result")

TOKEN_STEP = "CODE_EXECUTOR_API_TOKEN"

# Each setup error with a fragment its next step names, and whether that next
# step is the executor token step.
SETUP_MESSAGES = [
    pytest.param(
        sandbox.EXECUTOR_TOKEN_UNSET_MESSAGE, "deploy/setup.sh", True, id="token-unset"
    ),
    pytest.param(
        sandbox.EXECUTOR_TOKEN_SHORT_MESSAGE, "deploy/setup.sh", True, id="token-short"
    ),
    pytest.param(
        sandbox.EXECUTOR_UNAVAILABLE_MESSAGE,
        "Start the code-executor service",
        False,
        id="executor-unreachable",
    ),
    pytest.param(
        sandbox.EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE,
        "Code evals and the sandbox",
        False,
        id="nsjail",
    ),
    pytest.param(
        sandbox.EXECUTOR_SANDBOX_REMAP_MESSAGE,
        "userns-remap",
        False,
        id="userns-remap",
    ),
    pytest.param(
        sandbox.EXECUTOR_SANDBOX_RESTRICT_MESSAGE,
        "fa-code-executor AppArmor profile",
        False,
        id="apparmor-restrict",
    ),
    pytest.param(
        sandbox.EXECUTOR_NO_NODE_MESSAGE,
        "runs JavaScript",
        False,
        id="executor-no-node",
    ),
    pytest.param(
        sandbox.LOCAL_NO_NODE_MESSAGE, "runs JavaScript", False, id="local-no-node"
    ),
]


def _http_case(view_case):  # noqa: F811
    if view_case.name == "trace":
        pytest.skip("Trace evals answer 200 with a failed result row.")


def _assert_no_internal_location(text):
    for fragment in ("code-executor:", "8060", "http://", "https://", "/app/"):
        assert fragment not in text


@pytest.mark.parametrize(("message", "next_names", "token_step"), SETUP_MESSAGES)
def test_sandbox_not_ready_carries_the_setup_envelope(
    view_case,  # noqa: F811
    message,
    next_names,
    token_step,
):
    _http_case(view_case)
    view_case.execute.side_effect = exceptions.CodeEvalSetupError(message)

    response = view_case.post()

    # A sandbox that is not ready is a temporary server state: 503 with a wait.
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response["Retry-After"] == "30"
    legacy = build_error_envelope(
        message, status_code=status.HTTP_503_SERVICE_UNAVAILABLE
    )
    for key in LEGACY_KEYS:
        assert response.data[key] == legacy[key], key
    assert is_refusal_body(response.data)
    error = response.data["error"]
    assert error["type"] == "refusal"
    assert error["kind"] == "setup"
    assert error["code"] == "SANDBOX_NOT_READY"
    assert error["cause"] and error["next"]
    assert next_names in error["next"]
    assert (TOKEN_STEP in error["next"]) is token_step
    assert "docs" not in error
    _assert_no_internal_location(error["cause"])


def test_paused_custom_code_keeps_the_legacy_body(view_case):  # noqa: F811
    _http_case(view_case)
    message = sandbox.PAUSED_MESSAGE
    view_case.execute.side_effect = exceptions.CodeEvalSetupError(message)

    response = view_case.post()

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    legacy = build_error_envelope(message, status_code=status.HTTP_400_BAD_REQUEST)
    for key in LEGACY_KEYS:
        assert response.data[key] == legacy[key], key
    assert not is_refusal_body(response.data)


@pytest.mark.parametrize(
    "kind",
    [sandbox.SANDBOX_POLICY_FILE_WRITE, sandbox.SANDBOX_POLICY_NETWORK],
    ids=["file-write", "network"],
)
def test_sandbox_policy_refusal_carries_the_policy_envelope(view_case, kind):  # noqa: F811
    _http_case(view_case)
    refusal = exceptions.CodeEvalSandboxPolicyError(kind)
    view_case.execute.side_effect = refusal

    response = view_case.post()

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    legacy = build_error_envelope(
        refusal.message,
        status_code=status.HTTP_400_BAD_REQUEST,
        code="sandbox_policy_blocked",
        extra={
            "error_code": "sandbox_policy_blocked",
            "kind": kind,
            "retryable": False,
        },
    )
    for key in (*LEGACY_KEYS, "error_code", "kind", "retryable"):
        assert response.data[key] == legacy[key], key
    assert is_refusal_body(response.data)
    error = response.data["error"]
    assert error["type"] == "refusal"
    assert error["kind"] == "policy"
    assert error["code"] == "SANDBOX_POLICY_BLOCKED"
    # The two fixed policy sentences are the cause.
    assert error["cause"] == exceptions.SANDBOX_POLICY_MESSAGES[kind]
    assert error["next"]
    assert error["retryable"] is False
    assert "docs" not in error
    _assert_no_internal_location(error["cause"])


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ValueError("Code eval input validation failed: x"), id="value"),
        pytest.param(
            RuntimeError("The provider refused the request."), id="provider-refused"
        ),
    ],
)
def test_other_code_eval_failures_are_not_refusals(view_case, error):  # noqa: F811
    _http_case(view_case)
    view_case.execute.side_effect = error

    response = view_case.post()

    assert response.status_code >= 400
    assert not is_refusal_body(response.data)
