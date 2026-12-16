"""Unit tests for ``tracer.utils.eval._report_eval_failure`` log levels.

Expected evaluation input, configuration, and confirmed user-script failures
must log at WARNING with structured class metadata only (no raw exception text
or ``exc_info``), while unexpected failures continue logging
``evaluation_run_failed`` at ERROR.
"""

import pytest
from structlog.testing import capture_logs

from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalUserScriptError,
    EvalConfigError,
)
from agentic_eval.core_evals.run_prompt.litellm_models import (
    MissingProviderKeyError,
    UnavailableModelError,
)
from model_hub.services.provider_key_auth import ProviderKeyRejectedError
from tracer.utils.eval import EvalInputError, _report_eval_failure

MARKER = "SYNTHETIC_PRIVATE_DETAIL_7192"


def test_unavailable_model_logs_warning_with_model_name():
    with capture_logs() as logs:
        _report_eval_failure(UnavailableModelError("retired-judge-v1"))

    assert [e for e in logs if e.get("log_level") == "error"] == []
    [entry] = [e for e in logs if e.get("event") == "evaluation_configuration_invalid"]
    assert entry["log_level"] == "warning"
    assert entry["error_type"] == "UnavailableModelError"
    assert entry["model"] == "retired-judge-v1"
    assert not entry.get("exc_info")


@pytest.mark.parametrize(
    "error, expected_type",
    [
        (EvalConfigError(f"bad config {MARKER}"), "EvalConfigError"),
        (MissingProviderKeyError("openai"), "MissingProviderKeyError"),
        (ProviderKeyRejectedError("openai"), "ProviderKeyRejectedError"),
    ],
    ids=["eval-config", "missing-provider-key", "provider-key-rejected"],
)
def test_configuration_errors_log_warning_without_raw_text(error, expected_type):
    with capture_logs() as logs:
        _report_eval_failure(error)

    assert [e for e in logs if e.get("log_level") == "error"] == []
    [entry] = [e for e in logs if e.get("event") == "evaluation_configuration_invalid"]
    assert entry["log_level"] == "warning"
    assert entry["error_type"] == expected_type
    assert MARKER not in repr(logs)
    assert not entry.get("exc_info")


def test_user_code_script_error_logs_warning_with_supervisor_fields():
    err = CodeEvalUserScriptError(
        f"traceback {MARKER}",
        fault_category="script",
        language="python",
    )
    with capture_logs() as logs:
        _report_eval_failure(err)

    assert [e for e in logs if e.get("log_level") == "error"] == []
    [entry] = [e for e in logs if e.get("event") == "evaluation_user_code_failed"]
    assert entry["log_level"] == "warning"
    assert entry["error_type"] == "CodeEvalUserScriptError"
    assert entry["fault_category"] == "script"
    assert entry["language"] == "python"
    assert MARKER not in repr(logs)
    assert not entry.get("exc_info")


def test_eval_input_error_logs_warning_without_raw_text():
    with capture_logs() as logs:
        _report_eval_failure(EvalInputError(f"missing field {MARKER}"))

    assert [e for e in logs if e.get("log_level") == "error"] == []
    [entry] = [e for e in logs if e.get("event") == "evaluation_input_invalid"]
    assert entry["log_level"] == "warning"
    assert entry["error_type"] == "EvalInputError"
    assert MARKER not in repr(logs)
    assert not entry.get("exc_info")


@pytest.mark.parametrize(
    "error, expected_type",
    [
        (RuntimeError(f"unexpected {MARKER}"), "RuntimeError"),
        (ValueError(f"unexpected value {MARKER}"), "ValueError"),
    ],
    ids=["runtime-error", "plain-value-error"],
)
def test_unexpected_errors_still_log_evaluation_run_failed_at_error(
    error, expected_type
):
    with capture_logs() as logs:
        _report_eval_failure(error)

    [entry] = [e for e in logs if e.get("event") == "evaluation_run_failed"]
    assert entry["log_level"] == "error"
    assert entry["error_type"] == expected_type
    assert MARKER not in repr(logs)
    assert not entry.get("exc_info")
