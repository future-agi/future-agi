"""Eval playground returns retryable 503 when the model gateway is busy or down."""

import builtins
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from agentic_eval.core_evals.fi_utils.exceptions import (
    EvalConfigError,
    UpstreamUnavailableError,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.serializers.contracts import ModelHubErrorResponseSerializer
from model_hub.views import separate_evals
from model_hub.views.utils import evals as evals_module
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON, run_eval_func
from tfc.constants.api_calls import APICallStatusChoices
from tfc.utils.error_codes import get_error_message


@pytest.fixture
def playground_template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="playground-upstream-error-template",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input"],
            "template_format": "mustache",
        },
        eval_tags=["llm"],
        criteria="Is {{input}} safe?",
        model="",
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )


def _post_playground(auth_client, template):
    return auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "",
            "mapping": {"input": "hello"},
            "config": {},
        },
        format="json",
    )


@pytest.mark.django_db
def test_playground_gateway_429_returns_503_with_retry_after(
    auth_client, playground_template, monkeypatch
):
    monkeypatch.setattr(
        "tfc.ee_gates.ee_model_gate_for_template", lambda *_a, **_kw: None
    )
    error = UpstreamUnavailableError(
        "RATE_LIMITED: Managed AI rate limit exceeded",
        retry_after=24.2,
    )
    monkeypatch.setattr(separate_evals, "run_eval_func", Mock(side_effect=error))

    with capture_logs() as logs:
        response = _post_playground(auth_client, playground_template)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.data
    assert response.data["code"] == "service_unavailable"
    assert response.data["message"] == get_error_message("PROTECT_UPSTREAM_UNAVAILABLE")
    assert response["Retry-After"] == "25"
    assert "RATE_LIMITED" not in str(response.data)
    assert [
        entry for entry in logs if entry["log_level"] in ("error", "critical")
    ] == []
    assert [
        entry["log_level"]
        for entry in logs
        if entry["event"] == "eval_playground_upstream_unavailable"
    ] == ["warning"]


@pytest.mark.django_db
def test_playground_gateway_5xx_returns_503_without_retry_after(
    auth_client, playground_template, monkeypatch
):
    monkeypatch.setattr(
        "tfc.ee_gates.ee_model_gate_for_template", lambda *_a, **_kw: None
    )
    error = UpstreamUnavailableError("SERVICE_ERROR: Managed AI service error (504)")
    monkeypatch.setattr(separate_evals, "run_eval_func", Mock(side_effect=error))

    response = _post_playground(auth_client, playground_template)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.data
    assert response.data["code"] == "service_unavailable"
    assert response.data["message"] == get_error_message("PROTECT_UPSTREAM_UNAVAILABLE")
    assert "Retry-After" not in response
    assert "504" not in str(response.data)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("error", "expected_message"),
    [
        (ValueError("bad mapping input"), EVALUATION_FAILED_REASON),
        (EvalConfigError("invalid evaluator config"), "invalid evaluator config"),
    ],
)
def test_playground_bad_input_stays_400_without_retry_after(
    auth_client, playground_template, monkeypatch, error, expected_message
):
    monkeypatch.setattr(
        "tfc.ee_gates.ee_model_gate_for_template", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(separate_evals, "run_eval_func", Mock(side_effect=error))

    response = _post_playground(auth_client, playground_template)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == expected_message
    assert "Retry-After" not in response


@pytest.mark.django_db
def test_run_eval_func_marks_log_error_warns_and_propagates_retry_after(
    monkeypatch, playground_template, organization
):
    class _FailingEval:
        def run(self, **_kwargs):
            raise UpstreamUnavailableError(
                "RATE_LIMITED: Managed AI rate limit exceeded",
                retry_after=12.0,
            )

    log_row = SimpleNamespace(
        log_id="log-upstream",
        config="{}",
        status=APICallStatusChoices.PROCESSING.value,
        input_token_count=0,
        save=Mock(),
    )
    emitted = []
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner._create_eval_instance",
        lambda *_args, **_kwargs: _FailingEval(),
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"input": "hello"},
    )
    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        lambda **_kwargs: log_row,
    )
    monkeypatch.setitem(sys.modules, "ee.usage.services.metering", None)
    monkeypatch.setitem(
        sys.modules,
        "ee.usage.services.emitter",
        SimpleNamespace(emit=emitted.append),
    )

    with capture_logs() as logs:
        with pytest.raises(UpstreamUnavailableError) as raised:
            run_eval_func(
                {"config": {}, "params": {}},
                {"input": "hello"},
                playground_template,
                organization,
                source="eval_playground",
            )

    assert raised.value.retry_after == 12.0
    assert log_row.status == APICallStatusChoices.ERROR.value
    assert json.loads(log_row.config)["output"] == {
        "output": None,
        "reason": EVALUATION_FAILED_REASON,
    }
    log_row.save.assert_called_once_with()
    assert emitted == []
    assert [
        entry for entry in logs if entry["log_level"] in ("error", "critical")
    ] == []
    assert [
        entry["log_level"]
        for entry in logs
        if entry["event"] == "evaluation_upstream_unavailable"
    ] == ["warning"]


def test_playground_documented_responses_include_503():
    responses = separate_evals.EvalPlayGroundAPIView.post._swagger_auto_schema[
        "responses"
    ]
    assert responses[503] is ModelHubErrorResponseSerializer


def test_playground_upstream_unavailable_works_without_ee_imports(monkeypatch):
    original_import = builtins.__import__

    def without_ee(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "ee" or name.startswith("ee."):
            raise ImportError(f"Blocked enterprise import in OSS test: {name}")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", without_ee)

    common_kwargs = {
        "runtime_config": {},
        "mapping": {"input": "hello"},
        "eval_template": SimpleNamespace(id="tpl-1"),
        "org": SimpleNamespace(id="org-1"),
        "workspace": None,
        "model": "",
        "kb_id": None,
        "error_localizer": False,
        "input_data_types": {},
        "row_context": None,
        "span_context": None,
        "trace_context": None,
        "session_context": None,
        "call_context": None,
    }

    monkeypatch.setattr(
        separate_evals,
        "run_eval_func",
        Mock(
            side_effect=UpstreamUnavailableError(
                "RATE_LIMITED: Managed AI rate limit exceeded",
                retry_after=10.0,
            )
        ),
    )
    unavailable_response = separate_evals._execute_playground_eval(**common_kwargs)
    assert unavailable_response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert unavailable_response.data["code"] == "service_unavailable"
    assert unavailable_response["Retry-After"] == "10"

    monkeypatch.setattr(
        separate_evals,
        "run_eval_func",
        Mock(side_effect=ValueError("bad input")),
    )
    bad_response = separate_evals._execute_playground_eval(**common_kwargs)
    assert bad_response.status_code == status.HTTP_400_BAD_REQUEST
    assert bad_response.data["message"] == EVALUATION_FAILED_REASON
    assert "Retry-After" not in bad_response
