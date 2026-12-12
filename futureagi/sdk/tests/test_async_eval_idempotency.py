"""Tests for async evaluation Idempotency-Key hooks and failed batch 400 envelopes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from sdk.utils.async_evaluations import _handle_async_eval
from sdk.utils.evaluations import (
    StandaloneEvaluationError,
    _run_batched_standalone_eval,
)
from sdk.views.evaluations import _standalone_error_response
from tfc.utils.general_methods import GeneralMethods


def _run_on_commit_now():
    """These tests use no database: run the workflow start the async helper
    defers to commit right away, as Django does outside a transaction."""
    return patch(
        "sdk.utils.async_evaluations.transaction.on_commit",
        side_effect=lambda callback: callback(),
    )


def test_async_single_eval_invokes_on_evaluation_created():
    created_ids = []
    fake_eval = SimpleNamespace(id=uuid4())
    eval_template = SimpleNamespace(id=uuid4(), name="groundedness", config={})
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    workspace = SimpleNamespace(id=uuid4())

    with (
        patch(
            "sdk.utils.async_evaluations.Evaluation.objects.create",
            return_value=fake_eval,
        ),
        patch("sdk.utils.async_evaluations.get_current_organization", return_value=org),
        patch("tfc.temporal.evaluations.start_evaluation_workflow", return_value=None),
        _run_on_commit_now(),
    ):
        result = _handle_async_eval(
            eval_template=eval_template,
            inputs={"text": "hello"},
            model="gpt-4o-mini",
            user=user,
            workspace=workspace,
            is_batched=False,
            trace_eval=False,
            custom_eval_name=None,
            span_id=None,
            on_evaluation_created=lambda ev: created_ids.append(ev.id),
        )

    assert result[0]["evaluations"][0]["eval_id"] == str(fake_eval.id)
    assert created_ids == [fake_eval.id]


def test_async_batched_eval_invokes_on_evaluation_created_per_item():
    created_ids = []
    evals = [SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())]
    eval_template = SimpleNamespace(id=uuid4(), name="groundedness", config={})
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    workspace = SimpleNamespace(id=uuid4())

    with (
        patch(
            "sdk.utils.async_evaluations.Evaluation.objects.create",
            side_effect=evals,
        ),
        patch("sdk.utils.async_evaluations.get_current_organization", return_value=org),
        patch("tfc.temporal.evaluations.start_evaluation_workflow", return_value=None),
        _run_on_commit_now(),
    ):
        results = _handle_async_eval(
            eval_template=eval_template,
            inputs={"text": ["one", "two"]},
            model="gpt-4o-mini",
            user=user,
            workspace=workspace,
            is_batched=True,
            trace_eval=False,
            custom_eval_name=None,
            span_id=None,
            on_evaluation_created=lambda ev: created_ids.append(ev.id),
        )

    assert len(results[0]["evaluations"]) == 2
    assert created_ids == [evals[0].id, evals[1].id]


def test_failed_batch_error_envelope_preserves_completed_results_and_failed_index():
    eval_template = SimpleNamespace(id=uuid4(), name="groundedness", config={})
    user = SimpleNamespace(id=uuid4())
    workspace = SimpleNamespace(id=uuid4())

    first_result = {"name": "groundedness", "output": 0.95, "eval_id": str(uuid4())}
    second_error = StandaloneEvaluationError("second item failed")

    with patch(
        "sdk.utils.evaluations._run_standalone_eval",
        side_effect=[first_result, second_error],
    ):
        try:
            _run_batched_standalone_eval(
                eval_template=eval_template,
                inputs={"text": ["ok", "bad"]},
                model="gpt-4o-mini",
                user=user,
                workspace=workspace,
                eval_config={},
                error_localizer_enabled=False,
                trace_eval=False,
                custom_eval_name=None,
                span_id=None,
            )
            raise AssertionError("Expected StandaloneEvaluationError")
        except StandaloneEvaluationError as exc:
            response = _standalone_error_response(GeneralMethods(), exc)

    assert response.status_code == 400
    assert response.data["completed_results"] == [first_result]
    assert response.data["failed_index"] == 1
