"""Each request-driven eval surface runs the eval as the signed-in user."""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views import separate_evals as playground
from model_hub.views.utils import evals as runner

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

RESULT = {
    "output": "Passed",
    "reason": "model-free capture",
    "model": "",
    "metadata": {},
    "output_type": "Pass/Fail",
    "log_id": None,
}


def _template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="actor-fixture",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "output": "choices",
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["input"],
            "custom_eval": False,
        },
        criteria="Grade {{input}}",
        choices=["Yes", "No"],
        model="turing_large",
        visible_ui=True,
    )


@pytest.fixture
def gates_open(monkeypatch):
    monkeypatch.setattr(
        "tfc.ee_gates.ee_model_gate_for_template", lambda *a, **kw: None
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)


def test_playground_runs_as_the_signed_in_user(
    auth_client, user, organization, workspace, gates_open, monkeypatch
):
    run_eval = Mock(return_value=RESULT)
    monkeypatch.setattr(playground, "run_eval_func", run_eval)
    template = _template(organization, workspace)

    response = auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "turing_large",
            "mapping": {"input": "Synthetic content"},
            "config": {"user_id": str(uuid.uuid4())},
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    run_eval.assert_called_once()
    assert run_eval.call_args.kwargs["user"].id == user.id


def test_test_endpoint_runs_as_the_signed_in_user(
    auth_client, user, gates_open, monkeypatch
):
    run_eval = Mock(return_value=RESULT)
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    response = auth_client.post(
        "/model-hub/test-evaluation/",
        {
            "name": "actor-fixture",
            "template_type": "Futureagi",
            "output_type": "choices",
            "choices": {"Yes": "yes", "No": "no"},
            "required_keys": ["input"],
            "criteria": "Grade {{input}}",
            "model": "turing_large",
            "config": {"mapping": {"input": "Synthetic content"}},
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    run_eval.assert_called_once()
    assert run_eval.call_args.kwargs["user"].id == user.id


def test_trace_eval_runs_as_the_signed_in_user(
    user, organization, workspace, monkeypatch
):
    from tfc.utils.evaluation_denials import EvaluationRateLimited
    from tracer.models.trace import Trace

    template = _template(organization, workspace)
    trace_id = uuid.uuid4()
    monkeypatch.setattr(
        Trace.objects,
        "get",
        lambda **kw: SimpleNamespace(
            id=trace_id, input={"input": "Synthetic content"}, output={}
        ),
    )
    run_eval = Mock(side_effect=EvaluationRateLimited())
    monkeypatch.setattr(runner, "run_eval_func", run_eval)
    request = SimpleNamespace(
        data={"trace_id": str(trace_id), "model": "turing_large"},
        organization=organization,
        user=user,
    )

    playground.TraceEvalView().post(request, template.id)

    run_eval.assert_called_once()
    assert run_eval.call_args.kwargs["user"] == user
