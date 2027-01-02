"""A failed eval run records and logs the error class and a fixed reason.

The judge runner's exception text can quote a provider's reply, so neither the
call's stored result nor the log carries it. A setup error keeps its own text,
the backend's, which says what to change; a failed Jev run keeps its fixed
text. The judge is a fake that raises; synthetic data only.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

import model_hub.views.utils.evals as evals_module
from agentic_eval.core.embeddings.serving_client import ServingUnavailableError
from agentic_eval.core_evals.fi_utils import exceptions as eval_errors
from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalSetupError,
    EvalConfigError,
    MediaNotAccessibleError,
)
from agentic_eval.core_evals.run_prompt.litellm_models import (
    MissingProviderKeyError,
    UnavailableModelError,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.services.provider_key_auth import ProviderKeyRejectedError
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = [pytest.mark.unit, pytest.mark.django_db, pytest.mark.requires_ee]

MARKER = "synthetic-provider-body-7f3a"


def judge_error():
    return RuntimeError(f"provider replied 500: {{'detail': '{MARKER}'}}")


def assert_logs_name_only_the_class(logs):
    """No event quotes the judge's text, and no error event carries a live
    exception, which a renderer prints with its text and its chain's."""
    assert MARKER not in repr(logs)
    assert not [
        e
        for e in logs
        if e.get("log_level") in {"error", "exception", "critical"}
        and e.get("exc_info")
    ]


@pytest.fixture
def template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="failure-reason-judge",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "v1",
            "output": "Pass/Fail",
            "config": {},
        },
    )


@pytest.fixture
def judge(monkeypatch):
    """A judge that raises ``judge.error``; the call rows it was logged under
    are kept in ``judge.rows``, and their save raises ``judge.save_error``."""
    state = SimpleNamespace(error=None, save_error=None, rows=[])

    class FailingJudge:
        def __init__(self, **_kwargs):
            pass

        def run(self, **_kwargs):
            raise state.error

    def _record_row(organization, api_call_type, config=None, **_kwargs):
        row = SimpleNamespace(
            log_id="log-failure",
            config=json.dumps(config or {}),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(side_effect=state.save_error),
        )
        state.rows.append(row)
        return row

    # run_eval_func looks the class up in its own module globals first.
    monkeypatch.setattr(evals_module, "CustomPromptEvaluator", FailingJudge)
    monkeypatch.setattr(
        evals_module, "log_and_deduct_cost_for_api_request", _record_row
    )
    # Imported inside run_eval_func on every call, so patch the source module.
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"input": "hello"},
    )
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        lambda template, run_kwargs, **_kw: (None, run_kwargs),
    )
    monkeypatch.setattr(
        evals_module.GroundTruthService, "inject_context", lambda *a, **kw: None
    )
    return state


def run(template, organization, workspace):
    return evals_module.run_eval_func(
        {"config": {}, "run_config": {}},
        {"input": "Synthetic content"},
        template,
        organization,
        workspace=workspace,
    )


def test_a_judge_failure_records_a_fixed_reason_and_logs_only_its_class(
    template, organization, workspace, judge
):
    judge.error = judge_error()

    with capture_logs() as logs, pytest.raises(RuntimeError) as raised:
        run(template, organization, workspace)

    # The caller still gets the run's own exception to handle.
    assert raised.value is judge.error
    [row] = judge.rows
    assert row.status == APICallStatusChoices.ERROR.value
    row.save.assert_called_once()
    assert json.loads(row.config)["output"] == {
        "output": None,
        "reason": evals_module.EVALUATION_FAILED_REASON,
    }
    assert MARKER not in row.config
    [failed] = [e for e in logs if e.get("event") == "evaluation_run_failed"]
    assert failed["log_level"] == "error"
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    assert_logs_name_only_the_class(logs)


def test_a_failed_record_of_the_failure_logs_no_exception_text_either(
    template, organization, workspace, judge
):
    judge.error = judge_error()
    judge.save_error = OSError("synthetic store outage")

    with capture_logs() as logs, pytest.raises(RuntimeError):
        run(template, organization, workspace)

    [unrecorded] = [
        e for e in logs if e.get("event") == "evaluation_failure_not_recorded"
    ]
    assert unrecorded["error_type"] == "OSError"
    # The store error was raised while the run's failure was being handled.
    chain = [entry["error_type"] for entry in unrecorded["exception_traceback"]]
    assert chain[0] == "OSError"
    assert "RuntimeError" in chain
    assert "synthetic store outage" not in repr(logs)
    assert "evaluation_run_failed" in {e.get("event") for e in logs}
    assert_logs_name_only_the_class(logs)


@pytest.mark.parametrize(
    "make_error",
    [
        lambda: EvalConfigError("A rule_prompt is required for this evaluator."),
        lambda: MissingProviderKeyError("openai"),
    ],
    ids=["configuration", "missing-key"],
)
def test_a_setup_error_records_its_own_text(
    template, organization, workspace, judge, make_error
):
    judge.error = make_error()

    with capture_logs() as logs, pytest.raises(type(judge.error)):
        run(template, organization, workspace)

    [row] = judge.rows
    assert json.loads(row.config)["output"]["reason"] == str(judge.error)
    events = [e.get("event") for e in logs]
    assert "evaluation_configuration_invalid" in events
    assert "evaluation_run_failed" not in events


def test_a_failed_jev_run_records_its_fixed_text(
    template, organization, workspace, judge
):
    from ee.jev.client import JevGatewayError
    from tfc.ee_gates import jev_error_message

    judge.error = JevGatewayError("JEV_KEY_INVALID")
    expected = jev_error_message(judge.error)
    assert expected

    with pytest.raises(JevGatewayError):
        run(template, organization, workspace)

    [row] = judge.rows
    assert json.loads(row.config)["output"]["reason"] == expected


@pytest.mark.parametrize(
    "make_error",
    [
        lambda: EvalConfigError("A rule_prompt is required for this evaluator."),
        lambda: CodeEvalSetupError("No code executor is configured."),
        lambda: UnavailableModelError("synthetic/retired-model"),
        lambda: MissingProviderKeyError("openai"),
        lambda: ProviderKeyRejectedError("openai"),
        lambda: ServingUnavailableError(),
        lambda: MediaNotAccessibleError(key="audio"),
    ],
    ids=[
        "configuration",
        "code-setup",
        "retired-model",
        "missing-key",
        "rejected",
        "serving-unavailable",
        "media-not-accessible",
    ],
)
def test_the_reason_for_a_setup_error_is_its_own_text(make_error):
    error = make_error()

    assert evals_module.failed_evaluation_reason(error) == str(error)


@pytest.mark.requires_ee
def test_managed_gateway_required_error_keeps_its_own_text():
    from ee.evals.llm.agent_evaluator.evaluator import ManagedGatewayRequiredError

    error = ManagedGatewayRequiredError(
        "This model requires a managed gateway license."
    )

    assert evals_module.failed_evaluation_reason(error) == str(error)


@pytest.mark.parametrize(
    "message",
    [
        "Input type mismatch: expected 'audio' for 'recording', got 'text'.",
        "Comparator 'exact_match' not found.",
        "API access denied: usage limit exceeded for this organization.",
    ],
    ids=["type-mismatch", "comparator", "api-access"],
)
def test_config_error_actionable_messages_are_kept_as_raised(message):
    error = EvalConfigError(message)

    assert evals_module.failed_evaluation_reason(error) == message


@pytest.mark.parametrize("error_class", [RuntimeError, ValueError, KeyError])
def test_the_reason_for_any_other_error_is_fixed(error_class):
    reason = evals_module.failed_evaluation_reason(error_class(MARKER))

    assert reason == evals_module.EVALUATION_FAILED_REASON


MISSING_INPUT = (
    "Missing required input(s) for eval: conversation. "
    "Required keys: ['conversation']. Optional keys: []. "
    "Mapped inputs: ['transcript']. Map each missing key to a field "
    "in this evaluator's variable mapping."
)


MISSING_INPUTS = (
    "Missing required input(s) for eval: input, output. "
    "Required keys: ['input', 'output']. Optional keys: ['context']. "
    "Mapped inputs: []. Map each missing key to a field "
    "in this evaluator's variable mapping."
)


@pytest.mark.parametrize(
    "message", [MISSING_INPUT, MISSING_INPUTS], ids=["one-key", "two-keys"]
)
def test_the_reason_for_a_missing_input_is_its_own_text(message):
    reason = evals_module.failed_evaluation_reason(ValueError(message))

    assert reason == message


def test_another_value_error_gets_the_fixed_reason():
    reason = evals_module.failed_evaluation_reason(ValueError(f"judge: {MARKER}"))

    assert reason == evals_module.EVALUATION_FAILED_REASON


@pytest.mark.parametrize(
    "error",
    [
        ValueError(f"{MARKER}: Missing required input(s) for eval: conversation."),
        RuntimeError(MISSING_INPUT),
        ValueError("Missing required input(s) for eval: "),
        ValueError(
            "Missing required input(s) for eval: output. Required keys: ['output']."
        ),
        ValueError(f"Missing required input(s) for eval: conversation. {MARKER}"),
        ValueError(f"{MISSING_INPUT} {MARKER}"),
        ValueError(f"{MISSING_INPUT}\n"),
        ValueError(MISSING_INPUT.replace("'transcript'", f"'{MARKER}'")),
    ],
    ids=[
        "prefix-mid-string",
        "not-a-value-error",
        "prefix-only",
        "prefix-and-first-sentence",
        "provider-text-after-the-prefix",
        "provider-text-after-the-message",
        "trailing-newline",
        "provider-text-as-a-key",
    ],
)
def test_only_a_whole_missing_input_message_of_a_value_error_counts(error):
    reason = evals_module.failed_evaluation_reason(error)

    assert reason == evals_module.EVALUATION_FAILED_REASON


def test_a_failed_feedback_recalculate_logs_only_the_error_class(
    organization, monkeypatch
):
    template = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(
        evals_module.EvalTemplate,
        "no_workspace_objects",
        SimpleNamespace(get=lambda **_: template),
    )
    monkeypatch.setattr(
        evals_module, "run_eval_func", MagicMock(side_effect=judge_error())
    )

    with capture_logs() as logs:
        outcome = evals_module.run_eval_func_task._original_func(
            {"input": "Synthetic content"},
            str(template.id),
            str(organization.id),
            "",
            None,
            None,
            None,
            input_data_types={},
        )

    assert outcome is None
    evals_module.run_eval_func.assert_called_once()
    [failed] = [e for e in logs if e.get("event") == "feedback_evaluation_failed"]
    assert failed["log_level"] == "error"
    assert failed["error_type"] == "RuntimeError"
    assert_logs_name_only_the_class(logs)


def test_provider_request_refusal_surfaces_concise_sanitized_reason():
    from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError

    err = ProviderRequestRefusalError(
        "Provider rejected request (HTTP 400): Missing required 'additionalProperties': false",
        status_code=400,
    )
    reason = evals_module.failed_evaluation_reason(err)
    assert reason == str(err)
    assert reason != evals_module.EVALUATION_FAILED_REASON


def test_missing_kwarg_key_error_surfaces_actionable_mapping_message():
    err = ValueError("Missing required key in kwargs: context")
    reason = evals_module.failed_evaluation_reason(err)
    assert reason == "Mapping is missing 'context'"


@pytest.mark.parametrize(
    ("make_error", "level"),
    [
        (lambda: MediaNotAccessibleError(key="audio"), "warning"),
        (lambda: ServingUnavailableError(), "warning"),
        (
            lambda: eval_errors.UpstreamUnavailableError("The model did not answer."),
            "warning",
        ),
        (
            lambda: eval_errors.UpstreamWithoutModelError("There is no such model."),
            "error",
        ),
    ],
    ids=["media", "serving", "unreachable", "not-set-up"],
)
def test_a_source_that_did_not_answer_is_recorded_and_is_no_server_error(
    template, organization, workspace, judge, make_error, level
):
    """Only a model that somebody has to set up is logged as an error."""
    judge.error = make_error()

    with capture_logs() as logs, pytest.raises(type(judge.error)):
        run(template, organization, workspace)

    [row] = judge.rows
    expected = getattr(judge.error, "told", str(judge.error))
    assert json.loads(row.config)["output"]["reason"] == expected
    [failed] = [e for e in logs if e.get("error_type") == type(judge.error).__name__]
    assert failed["log_level"] == level
