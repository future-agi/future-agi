"""A trace evaluation whose result carries no usable value is a failed run.

The run-on-trace view must not turn a missing or unrecognised result into a
completed run with a score of 0 (which also reads as a failed check): it
reports a failed status with no score and no pass verdict.
"""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views import separate_evals


def _run(result, output_type="pass_fail"):
    organization = Organization(id=uuid4(), name="Trace evaluation tests")
    template = EvalTemplate(
        id=uuid4(),
        name="trace-unscorable",
        organization=organization,
        owner="user",
        eval_type="code",
        config={"output": "Pass/Fail", "required_keys": ["output"]},
        visible_ui=True,
        output_type_normalized=output_type,
        pass_threshold=0.5,
    )
    trace = SimpleNamespace(id=uuid4(), input={}, output={"output": "same"})
    http_request = APIRequestFactory().post(
        "/", {"trace_id": str(trace.id), "model": "gpt-4o-mini"}, format="json"
    )
    http_request.organization = organization
    http_request.workspace = None
    force_authenticate(
        http_request,
        user=SimpleNamespace(
            id=uuid4(), is_authenticated=True, organization=organization
        ),
    )
    with (
        patch("tfc.ee_gates.jev_gate_for_template", return_value=None),
        patch("tfc.ee_gates.turing_oss_gate_for_template", return_value=None),
        patch.object(EvalTemplate.no_workspace_objects, "get", return_value=template),
        patch("tracer.models.trace.Trace.objects.get", return_value=trace),
        patch("model_hub.views.utils.evals.run_eval_func", return_value=result),
    ):
        return separate_evals.TraceEvalView.as_view()(
            http_request, template_id=template.id
        )


@pytest.mark.parametrize(
    "result",
    [
        {"output": {"output": None, "reason": "judge returned nothing"}},
        {"output": {"output": "garbled", "reason": "unrecognised"}},
        {},
    ],
    ids=["none", "unrecognised", "empty"],
)
def test_unscorable_trace_result_is_failed_not_zero(result):
    response = _run(result)

    assert response.status_code == 200, response.data
    body = response.data["result"]
    assert body["status"] == "failed"
    assert body["score"] is None
    assert body["passed"] is None


def test_scorable_trace_result_still_completes():
    response = _run({"output": {"output": "Failed", "reason": "no"}})

    body = response.data["result"]
    assert body["status"] == "completed"
    assert body["score"] == 0.0
    assert body["passed"] is False
