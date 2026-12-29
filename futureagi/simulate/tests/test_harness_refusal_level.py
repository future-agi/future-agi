"""A hosted harness refusal answered with a 4xx is logged below ERROR, so it raises
no error event; a 5xx one, and any other exception, stays at ERROR."""

from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from simulate.services.hosted_harness import (
    HostedHarnessError,
    NothingToLaunch,
    is_harness_refusal,
)

CONVERSATION = "simulate.services.hosted_harness_conversation"


class _Refusal(HostedHarnessError):
    pass


@pytest.mark.parametrize("status_code", [400, 403, 404, 409, 422, 429, 499])
def test_a_4xx_harness_error_is_a_refusal(status_code):
    assert is_harness_refusal(
        HostedHarnessError("refused", "synthetic", status_code=status_code)
    )
    assert is_harness_refusal(_Refusal("refused", "synthetic", status_code=status_code))


def test_the_default_status_and_a_4xx_subclass_are_refusals():
    assert is_harness_refusal(HostedHarnessError("refused", "synthetic"))
    # NothingToLaunch is always a 409.
    assert is_harness_refusal(NothingToLaunch(None, "nothing", "synthetic"))


@pytest.mark.parametrize("status_code", [399, 500, 502, 503])
def test_other_harness_errors_are_not_refusals(status_code):
    assert not is_harness_refusal(
        HostedHarnessError("failed", "synthetic", status_code=status_code)
    )
    assert not is_harness_refusal(
        _Refusal("failed", "synthetic", status_code=status_code)
    )


@pytest.mark.parametrize(
    "error",
    [ValueError("synthetic"), RuntimeError("synthetic"), Exception("synthetic")],
)
def test_other_exceptions_are_not_refusals(error):
    error.status_code = 409
    assert not is_harness_refusal(error)


@pytest.mark.parametrize(
    ("status_code", "level"),
    [(409, "warning"), (422, "warning"), (500, "error"), (502, "error")],
)
def test_a_rejected_checkpoint_is_logged_at_its_level(status_code, level):
    from simulate.tasks import hosted_harness_conversation as tasks

    promote = tasks.promote_hosted_harness_conversation_checkpoint._original_func
    error = HostedHarnessError(
        "draft_changed", "Synthetic rejection", status_code=status_code
    )
    with (
        patch(f"{CONVERSATION}.promote_turn_checkpoint", side_effect=error),
        patch(f"{CONVERSATION}.report_checkpoint_rejection") as reported,
        capture_logs() as logs,
    ):
        assert promote("synthetic-conversation", 3) == ""

    [entry] = [
        one for one in logs if one["event"] == "hosted_conversation_checkpoint_rejected"
    ]
    assert entry["log_level"] == level
    assert entry["code"] == "draft_changed"
    reported.assert_called_once_with("synthetic-conversation", "Synthetic rejection")


def test_a_retryable_checkpoint_failure_is_raised_for_a_retry():
    from simulate.tasks import hosted_harness_conversation as tasks

    promote = tasks.promote_hosted_harness_conversation_checkpoint._original_func
    error = HostedHarnessError(
        "storage_unavailable", "Synthetic", status_code=503, retryable=True
    )
    with (
        patch(f"{CONVERSATION}.promote_turn_checkpoint", side_effect=error),
        capture_logs() as logs,
        pytest.raises(HostedHarnessError) as raised,
    ):
        promote("synthetic-conversation", 3)

    assert raised.value is error
    assert logs == []
