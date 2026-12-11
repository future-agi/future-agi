"""Tests for composite SDK eval validation/execution and async idempotency hooks."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.types import CompositeChildResult
from model_hub.utils.composite_execution import CompositeRunOutcome
from sdk.serializers.evaluations import ConfigureEvaluationsSerializer
from sdk.utils.async_evaluations import _handle_async_eval
from sdk.utils.evaluations import StandaloneEvalRequestError, _run_eval


class _LinkQuerySet(list):
    def select_related(self, *args):
        return self

    def order_by(self, *args):
        return self


def _request_ctx(org, ws, template):
    req = SimpleNamespace(organization=org, workspace=ws)
    return {"request": req, "eval_template": template}


def test_composite_serializer_accepts_union_of_child_keys_and_rejects_extras():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    child_a = SimpleNamespace(
        id=uuid4(),
        name="child-a-sdk",
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["input", "output"],
            "code": "def evaluate(input, output):\n    return {'score': 1.0}\n",
        },
    )
    child_b = SimpleNamespace(
        id=uuid4(),
        name="child-b-sdk",
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["expected"],
            "optional_keys": ["context"],
            "code": "def evaluate(expected, context=''):\n    return {'score': 1.0}\n",
        },
    )
    parent = SimpleNamespace(
        id=uuid4(),
        name="composite-parent-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={"output": "score"},
    )
    links = _LinkQuerySet(
        [
            SimpleNamespace(child=child_a, child_id=child_a.id, order=0),
            SimpleNamespace(child=child_b, child_id=child_b.id, order=1),
        ]
    )

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=links,
    ):
        ok = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {
                    "input": "hello",
                    "output": "world",
                    "expected": "world",
                    "context": "ctx",
                },
            },
            context=_request_ctx(org, ws, parent),
        )
        assert ok.is_valid(), ok.errors

        bad = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {"bogus_key": "x"},
            },
            context=_request_ctx(org, ws, parent),
        )
        assert not bad.is_valid()
        msg = str(bad.errors["inputs"])
        assert "bogus_key" in msg
        assert "input" in msg
        assert "expected" in msg


def test_composite_serializer_accepts_any_keys_for_kwargs_code_child():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    kwargs_child = SimpleNamespace(
        id=uuid4(),
        name="kwargs-child-sdk",
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "code": "def evaluate(**kwargs):\n    return {'score': 1.0}\n",
        },
    )
    parent = SimpleNamespace(
        id=uuid4(),
        name="composite-kwargs-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={"output": "score"},
    )
    links = _LinkQuerySet(
        [SimpleNamespace(child=kwargs_child, child_id=kwargs_child.id, order=0)]
    )

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=links,
    ):
        ser = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {"dynamic_field": "abc", "another_key": "xyz"},
            },
            context=_request_ctx(org, ws, parent),
        )
        assert ser.is_valid(), ser.errors


def test_composite_serializer_rejects_empty_composite():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    empty_parent = SimpleNamespace(
        id=uuid4(),
        name="composite-empty-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={},
    )
    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_LinkQuerySet([]),
    ):
        ser = ConfigureEvaluationsSerializer(
            data={"eval_templates": empty_parent.name, "inputs": {}},
            context=_request_ctx(org, ws, empty_parent),
        )
        assert not ser.is_valid()
        assert "no children" in str(ser.errors["inputs"]).lower()


def test_run_eval_executes_composite_template_without_eval_type_id():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    child = SimpleNamespace(
        id=uuid4(),
        name="child-exec-sdk",
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output"],
            "code": "def evaluate(output):\n    return {'score': 0.9}\n",
        },
    )
    parent = SimpleNamespace(
        id=uuid4(),
        name="composite-exec-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=True,
        config={},
    )
    links = _LinkQuerySet(
        [SimpleNamespace(child=child, child_id=child.id, pinned_version=None, order=0)]
    )

    fake_outcome = CompositeRunOutcome(
        child_results=[
            CompositeChildResult(
                child_id=str(child.id),
                child_name=child.name,
                order=0,
                status="completed",
                score=0.9,
                output=0.9,
                reason="looks good",
            )
        ],
        aggregate_score=0.9,
        aggregate_pass=True,
        summary="1/1 passed",
        error_localizer_results=None,
    )
    with (
        patch(
            "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
            return_value=links,
        ),
        patch(
            "model_hub.utils.composite_execution.prepare_composite_child",
            return_value=(child, None),
        ),
        patch(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            return_value=fake_outcome,
        ) as mock_exec,
    ):
        result = _run_eval(
            parent,
            {"output": "hello"},
            None,
            user,
            ws,
            organization=org,
        )

    mock_exec.assert_called_once()
    assert result["value"] == pytest.approx(0.9)
    assert result["failure"] is False
    assert result["data"]["aggregate_score"] == pytest.approx(0.9)
    assert len(result["data"]["children"]) == 1


def test_run_eval_empty_composite_raises_400_request_error():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    empty_parent = SimpleNamespace(
        id=uuid4(),
        name="composite-empty-run-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={},
    )
    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_LinkQuerySet([]),
    ):
        with pytest.raises(StandaloneEvalRequestError) as exc_info:
            _run_eval(
                empty_parent,
                {},
                None,
                user,
                ws,
                organization=org,
            )
    assert exc_info.value.status_code == 400


def test_async_eval_threads_on_evaluation_created_callback():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    template = SimpleNamespace(
        id=uuid4(),
        name="async-callback-template",
        owner=OwnerChoices.USER.value,
        config={"eval_type_id": "CustomCodeEval", "required_keys": ["output"]},
    )
    eval_row = SimpleNamespace(id=uuid4())
    created_records = []
    start_workflow = MagicMock()

    with (
        patch(
            "sdk.utils.async_evaluations.Evaluation.objects.create",
            return_value=eval_row,
        ),
        patch(
            "tfc.temporal.evaluations.start_evaluation_workflow",
            side_effect=start_workflow,
        ),
    ):
        results = _handle_async_eval(
            eval_template=template,
            inputs={"output": "hello"},
            model=None,
            user=user,
            workspace=ws,
            is_batched=False,
            span_id=None,
            custom_eval_name=None,
            trace_eval=False,
            on_evaluation_created=lambda ev: created_records.append(ev.id),
        )

    items = results[0]["evaluations"]
    assert len(items) == 1
    assert created_records == [eval_row.id]
    assert str(items[0]["eval_id"]) == str(eval_row.id)
    start_workflow.assert_called_once_with(evaluation_id=str(eval_row.id))
