"""Tests for running composite evaluation templates via SDK evaluation endpoints."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from model_hub.types import CompositeChildResult
from model_hub.utils.composite_execution import CompositeRunOutcome
from sdk.serializers.evaluations import (
    ConfigureEvaluationsSerializer,
    _composite_accepted_keys,
)
from sdk.utils.evaluations import StandaloneEvalRequestError, _run_eval
from tfc.utils.evaluation_denials import EvaluationDenied


def _mock_child_qs(links):
    qs = MagicMock()
    qs.select_related.return_value = qs
    qs.order_by.return_value = links
    return qs


def _make_composite_template(
    *,
    name="composite_eval_a",
    aggregation_enabled=True,
    aggregation_function="mean",
    config=None,
):
    return SimpleNamespace(
        id=uuid4(),
        name=name,
        owner="user",
        eval_type="deterministic",
        template_type="composite",
        config={} if config is None else config,
        aggregation_enabled=aggregation_enabled,
        aggregation_function=aggregation_function,
        pass_threshold=0.5,
    )


def _make_child_link(
    name,
    required_keys,
    *,
    optional_keys=None,
    eval_type_id="ContainsValidLink",
    owner="system",
    order=0,
):
    cfg = {"eval_type_id": eval_type_id, "required_keys": required_keys}
    if optional_keys is not None:
        cfg["optional_keys"] = optional_keys
    child = SimpleNamespace(
        id=uuid4(),
        name=name,
        owner=owner,
        template_type="standard",
        config=cfg,
    )
    return SimpleNamespace(
        child_id=child.id,
        child=child,
        order=order,
        weight=1.0,
        pinned_version=None,
        config={},
    )


def _make_request():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4(), organization=org)
    return SimpleNamespace(organization=org, workspace=ws)


def test_composite_accepted_keys_unions_child_required_and_optional_keys():
    parent = _make_composite_template()
    links = [
        _make_child_link("child_a", ["text"], order=0),
        _make_child_link(
            "child_b", ["text", "context"], optional_keys=["reference"], order=1
        ),
    ]

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_mock_child_qs(links),
    ):
        has_children, accepted, named, accepts_any = _composite_accepted_keys(parent)

    assert has_children is True
    assert accepted == ["text", "context", "reference"]
    assert named == ["text", "context", "reference"]
    assert accepts_any is False


def test_composite_serializer_accepts_child_keys_and_rejects_unknown_keys():
    parent = _make_composite_template()
    links = [
        _make_child_link("child_a", ["text"], order=0),
        _make_child_link("child_b", ["context"], order=1),
    ]
    request = _make_request()

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_mock_child_qs(links),
    ):
        valid_ser = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {"text": "hello", "context": "world"},
            },
            context={"request": request, "eval_template": parent},
        )
        assert valid_ser.is_valid(), valid_ser.errors

        bad_ser = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {"text": "hello", "bogus_key": "nope"},
            },
            context={"request": request, "eval_template": parent},
        )
        assert not bad_ser.is_valid()
        assert "bogus_key" in str(bad_ser.errors["inputs"])
        assert "text" in str(bad_ser.errors["inputs"])


def test_composite_serializer_rejects_childless_composite():
    parent = _make_composite_template()
    request = _make_request()

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_mock_child_qs([]),
    ):
        ser = ConfigureEvaluationsSerializer(
            data={"eval_templates": parent.name, "inputs": {"text": "hello"}},
            context={"request": request, "eval_template": parent},
        )
        assert not ser.is_valid()
        assert "no children" in str(ser.errors["inputs"]).lower()


def test_run_eval_dispatches_composite_and_returns_aggregated_result():
    parent = _make_composite_template(aggregation_enabled=True)
    links = [_make_child_link("child_a", ["text"], order=0)]
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    workspace = SimpleNamespace(id=uuid4(), organization=org)

    outcome = CompositeRunOutcome(
        child_results=[
            CompositeChildResult(
                child_id=str(links[0].child_id),
                child_name="child_a",
                order=0,
                score=0.9,
                output=0.9,
                reason="Looks good",
                output_type="score",
                status="completed",
                weight=1.0,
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
            return_value=_mock_child_qs(links),
        ),
        patch(
            "model_hub.utils.composite_execution.prepare_composite_child",
            side_effect=lambda link, org=None: (link.child, None),
        ),
        patch(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            return_value=outcome,
        ) as mock_exec,
    ):
        res = _run_eval(
            parent,
            {"text": "hello"},
            "gpt-4o-mini",
            user,
            workspace,
            eval_config={"params": {"threshold": 0.7}},
            organization=org,
        )

    assert res["value"] == 0.9
    assert res["output"] == "score"
    assert res["failure"] is False
    assert res["reason"] == "1/1 passed"
    assert res["data"]["aggregate_score"] == 0.9
    assert len(res["data"]["children"]) == 1
    assert mock_exec.call_args.kwargs["source"] == "standalone_v2"
    assert mock_exec.call_args.kwargs["config"]["threshold"] == 0.7


def test_run_eval_composite_without_aggregation_uses_summary():
    parent = _make_composite_template(
        aggregation_enabled=False, config={"output": "text"}
    )
    links = [_make_child_link("child_a", ["text"], order=0)]
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    workspace = SimpleNamespace(id=uuid4(), organization=org)

    outcome = CompositeRunOutcome(
        child_results=[
            CompositeChildResult(
                child_id=str(links[0].child_id),
                child_name="child_a",
                order=0,
                score=None,
                output="ok",
                reason="All good",
                output_type="text",
                status="completed",
                weight=1.0,
            )
        ],
        aggregate_score=None,
        aggregate_pass=None,
        summary="All good",
        error_localizer_results=None,
    )

    with (
        patch(
            "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
            return_value=_mock_child_qs(links),
        ),
        patch(
            "model_hub.utils.composite_execution.prepare_composite_child",
            side_effect=lambda link, org=None: (link.child, None),
        ),
        patch(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            return_value=outcome,
        ),
    ):
        res = _run_eval(
            parent, {"text": "hello"}, None, user, workspace, organization=org
        )

    assert res["value"] == "All good"
    assert res["output"] == "text"
    assert res["failure"] is False
    assert res["execution_error"] is False


def test_run_eval_composite_raises_on_no_children_and_propagates_denial():
    parent = _make_composite_template()
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    workspace = SimpleNamespace(id=uuid4(), organization=org)

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_mock_child_qs([]),
    ):
        with pytest.raises(StandaloneEvalRequestError, match="no children") as exc_info:
            _run_eval(
                parent, {"text": "hello"}, None, user, workspace, organization=org
            )
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "composite_eval_empty"
    assert exc_info.value.message == "Composite eval has no children."

    links = [_make_child_link("child_a", ["text"], order=0)]
    denial = EvaluationDenied(code="RATE_LIMITED", message="Too many requests")
    with (
        patch(
            "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
            return_value=_mock_child_qs(links),
        ),
        patch(
            "model_hub.utils.composite_execution.prepare_composite_child",
            side_effect=lambda link, org=None: (link.child, None),
        ),
        patch(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            side_effect=denial,
        ),
    ):
        with pytest.raises(EvaluationDenied):
            _run_eval(
                parent, {"text": "hello"}, None, user, workspace, organization=org
            )


def _child_result(name, order, status, score=None):
    return CompositeChildResult(
        child_id=str(uuid4()),
        child_name=name,
        order=order,
        score=score,
        output=score,
        reason=None if status == "failed" else "ran",
        output_type="score",
        status=status,
        error="boom" if status == "failed" else None,
        weight=1.0,
    )


def _run_composite(parent, outcome):
    links = [_make_child_link("child_a", ["text"], order=0)]
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    workspace = SimpleNamespace(id=uuid4(), organization=org)
    with (
        patch(
            "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
            return_value=_mock_child_qs(links),
        ),
        patch(
            "model_hub.utils.composite_execution.prepare_composite_child",
            side_effect=lambda link, org=None: (link.child, None),
        ),
        patch(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            return_value=outcome,
        ),
    ):
        return _run_eval(
            parent, {"text": "hello"}, None, user, workspace, organization=org
        )


@pytest.mark.parametrize("aggregation_enabled", [False, True])
def test_composite_with_every_child_failed_is_an_execution_error(
    aggregation_enabled,
):
    parent = _make_composite_template(aggregation_enabled=aggregation_enabled)
    outcome = CompositeRunOutcome(
        child_results=[
            _child_result("child_a", 0, "failed"),
            _child_result("child_b", 1, "failed"),
        ],
        aggregate_score=None,
        aggregate_pass=None,
        summary="0/2 ran",
        error_localizer_results=None,
    )

    res = _run_composite(parent, outcome)

    assert res["execution_error"] is True
    assert res["failure"] is True


@pytest.mark.parametrize(
    "aggregation_enabled, children, aggregate_score, aggregate_pass, failure",
    [
        pytest.param(
            True,
            [("child_a", "completed", 0.2)],
            0.2,
            False,
            True,
            id="aggregated-fail-verdict",
        ),
        pytest.param(
            False,
            [("child_a", "failed", None), ("child_b", "completed", 0.8)],
            None,
            None,
            False,
            id="one-child-failed",
        ),
    ],
)
def test_composite_verdict_or_partial_failure_is_not_an_execution_error(
    aggregation_enabled, children, aggregate_score, aggregate_pass, failure
):
    parent = _make_composite_template(aggregation_enabled=aggregation_enabled)
    outcome = CompositeRunOutcome(
        child_results=[
            _child_result(name, order, status, score)
            for order, (name, status, score) in enumerate(children)
        ],
        aggregate_score=aggregate_score,
        aggregate_pass=aggregate_pass,
        summary="summary",
        error_localizer_results=None,
    )

    res = _run_composite(parent, outcome)

    assert res["execution_error"] is False
    assert res["failure"] is failure
