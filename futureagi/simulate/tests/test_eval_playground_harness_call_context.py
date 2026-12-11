"""The eval playground gives a hosted harness call the same `call_context` its evals get at run time."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from common.utils.data_injection import HostedCallContext
from ee.evals.llm.agent_evaluator.prompts import HARNESS_CALL_PATH
from ee.evals.llm.agent_evaluator.tests.prompt_capture import CASES, prompt_sent
from model_hub.views import separate_evals as playground
from simulate.models import CallExecution
from simulate.services.harness_call_context import call_context_for
from simulate.tests.test_harness_call_context import AGENT, ON, _hosted
from simulate.tests.test_harness_versioning_picks import _create, _environment

pytestmark = pytest.mark.django_db


@pytest.fixture
def preview(auth_client, monkeypatch):
    monkeypatch.setattr(
        playground,
        "_get_accessible_eval_template_for_request",
        lambda *a, **k: SimpleNamespace(config={}, model=None, eval_type="agent"),
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "model-free capture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    def post(call):
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(uuid4()),
                "call_id": str(call.id),
                "run_test_id": str(call.test_execution.run_test_id),
                "model": "",
                "config": ON,
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        return run_eval.call_args.kwargs["call_context"]

    return post


def test_a_hosted_call_in_the_playground_gets_its_run_time_context(
    preview, user, workspace, storage, settings
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "playground-ctx", storage), key="p")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    call.call_metadata = {**(call.call_metadata or {}), **_hosted()}
    call.overall_score = 6
    call.eval_outputs = {"cfg": {"output": "Passed"}}
    call.save(update_fields=["call_metadata", "overall_score", "eval_outputs"])

    sent = preview(call)

    assert sent == call_context_for(call, ON, AGENT)
    assert isinstance(sent, HostedCallContext)
    # No grade of the call: not its score, its eval results or the harness receipt.
    assert not {
        "overall_score",
        "eval_outputs",
        "evaluation_data",
        "call_metadata",
    } & set(sent)
    assert "harness" in sent
    evaluator_kwargs, inputs = CASES["explicit_call_native"]
    prompt = prompt_sent(dict(evaluator_kwargs), {**inputs, "call_context": sent})
    assert HARNESS_CALL_PATH in prompt["system_prompt"]
