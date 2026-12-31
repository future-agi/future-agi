"""The voice detail's evaluation list carries the evaluator's reason."""

import uuid
from dataclasses import replace

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.tests.test_voice_call_detail_org_scope import (
    VOICE_CALL_DETAIL_URL,
    _detail,
    _make_org_project,
)

POLITE = "The agent greeted the caller."
RUDE = "The agent hung up."
FAILED = "Error during evaluation: the judge did not answer."


def _row(minute=1, **values):
    """One row as the trace detail reader selects it."""
    return {
        "span_id": "root",
        "output_float": None,
        "output_bool": 1,
        "output_str": "",
        "output_str_list": "[]",
        "eval_explanation": POLITE,
        "error": 0,
        "error_message": None,
        "status": "completed",
        "skipped_reason": None,
        "created_at": f"2026-07-30T00:{minute:02d}:00",
        "target_type": "span",
        "log_id": str(uuid.uuid4()),
        **values,
    }


def _failed(**values):
    return _row(
        **{
            "output_bool": None,
            "output_str": "ERROR",
            "eval_explanation": FAILED,
            "error": 1,
            "status": "errored",
            **values,
        }
    )


def _skipped(**values):
    return _row(
        **{
            "output_bool": None,
            "eval_explanation": "Left over from an earlier write.",
            "status": "skipped",
            "skipped_reason": "The call has no transcript.",
            **values,
        }
    )


@pytest.fixture
def served(auth_client, user, monkeypatch):
    """Serve these stored rows as one evaluation; return its entry in the list."""

    def read(*rows):
        org, workspace, project = _make_org_project(user, "Reasons")
        auth_client.set_workspace(workspace)
        template = EvalTemplate.no_workspace_objects.create(
            name=f"manners-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail", "eval_type_id": "CustomPromptEvaluator"},
        )
        config = CustomEvalConfig.objects.create(
            project=project, eval_template=template, name="Manners"
        )
        trace_id = str(uuid.uuid4())

        def fake_read(**kwargs):
            assert kwargs["eval_config_ids_resolver"](str(project.id)) == [
                str(config.id)
            ]
            return replace(
                _detail(project.id, trace_id),
                evals=tuple({**row, "eval_config_id": str(config.id)} for row in rows),
            )

        monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)
        monkeypatch.setattr("tracer.views.trace.read_trace_detail", fake_read)
        monkeypatch.setattr(
            "tracer.views.trace.ObservabilityService.process_raw_logs",
            lambda *_args, **_kwargs: {},
        )
        response = auth_client.get(VOICE_CALL_DETAIL_URL, {"trace_id": trace_id})
        assert response.status_code == 200, response.data
        return response.data["result"]["eval_outputs"][str(config.id)]

    return read


@pytest.mark.django_db
@pytest.mark.parametrize(
    "rows",
    [
        [_row()],
        # Rows written before evaluations had a status.
        [_row(status=None)],
        # An earlier try failed; the shown result is the later pass.
        [_failed(minute=1), _row(minute=2)],
        # A rerun replaces the earlier result of the span.
        [_row(minute=1, eval_explanation=RUDE), _row(minute=2)],
        [_row(), _row(span_id="turn-1")],
        [_row(), _failed(span_id="turn-1")],
        [_row(), _skipped(span_id="turn-1")],
    ],
    ids=["one", "old", "retried", "rerun", "same", "part-failed", "part-skipped"],
)
def test_a_result_carries_its_reason(served, rows):
    entry = served(*rows)
    assert (entry["output"], entry["reason"]) == ("Pass", POLITE)


@pytest.mark.django_db
def test_a_failed_evaluation_says_why(served):
    entry = served(_failed())
    assert (entry["error"], entry["reason"]) == (True, FAILED)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "rows",
    [
        # Which one is meant is told by the breakdown per span.
        [_row(), _row(span_id="turn-1", eval_explanation=RUDE)],
        [_row(eval_explanation="")],
        [_row(eval_explanation=None)],
    ],
    ids=["two reasons", "empty", "none"],
)
def test_no_single_reason_is_claimed(served, rows):
    assert not served(*rows).get("reason")


@pytest.mark.django_db
def test_a_skipped_evaluation_keeps_its_own_reason(served):
    entry = served(_skipped())
    assert entry["status"] == "skipped"
    assert entry["skipped_reason"] == "The call has no transcript."
    assert not entry.get("reason")


@pytest.mark.django_db
def test_an_evaluation_that_never_ran_has_no_reason(served):
    entry = served()
    assert entry["output"] is None and entry["reason"] is None
