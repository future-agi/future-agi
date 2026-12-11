"""Regression tests for OME-1824: composite evals via SDK / POST /sdk/api/v1/new-eval/.

Previously:
1. ``unexpected_input_keys_message`` checked only the parent composite's empty
   ``config["required_keys"]`` and rejected child inputs with 400
   "declares no input keys. Send an empty inputs object."
2. ``_run_eval`` raised ``ValueError: eval_type_id not found in EvalTemplate
   config`` (500 in sync, FAILED in async) because composite templates do not
   store an ``eval_type_id``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from model_hub.types import CompositeChildResult
from model_hub.utils.composite_execution import CompositeRunOutcome
from sdk.serializers.evaluations import (
    StandaloneEvaluationsSerializer,
    unexpected_input_keys_message,
)
from sdk.utils.evaluations import StandaloneEvaluationError, _run_eval
from sdk.views.evaluations import StandaloneEvalView_v2


def _mock_child_qs(links):
    qs = MagicMock()
    qs.select_related.return_value = qs
    qs.order_by.return_value = links
    return qs


def _make_composite_template(
    *,
    name="c19_composite_a",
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


def _make_child_link(name, required_keys, *, eval_type_id="ContainsValidLink", owner="system", code=None, order=0):
    cfg = {"eval_type_id": eval_type_id, "required_keys": required_keys}
    if code is not None:
        cfg["code"] = code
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


def test_composite_accepts_union_of_child_input_keys():
    parent = _make_composite_template()
    links = [
        _make_child_link("contains_valid_link", ["text"], order=0),
        _make_child_link("no_invalid_links", ["text", "context"], order=1),
    ]

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_mock_child_qs(links),
    ):
        assert unexpected_input_keys_message(parent, {"text": "https://example.com"}) is None
        assert (
            unexpected_input_keys_message(
                parent, {"text": "https://example.com", "context": "ctx"}
            )
            is None
        )
        err = unexpected_input_keys_message(parent, {"unknown_key": "abc"})
        assert err is not None
        assert "Unexpected keys provided: unknown_key." in err
        assert "Accepted keys are: text, context" in err


def test_composite_with_kwargs_code_child_accepts_any_input_key():
    parent = _make_composite_template()
    links = [
        _make_child_link(
            "custom_kwargs",
            [],
            eval_type_id="CustomCodeEval",
            owner="user",
            code="def evaluate(**kwargs):\n    return 1.0\n",
        )
    ]
    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_mock_child_qs(links),
    ):
        assert unexpected_input_keys_message(parent, {"anything": "value"}) is None


def test_composite_with_no_children_reports_clear_error():
    parent = _make_composite_template()
    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_mock_child_qs([]),
    ):
        err = unexpected_input_keys_message(parent, {"text": "hi"})
        assert err == "Composite eval has no children."


def test_run_eval_executes_composite_without_eval_type_id():
    parent = _make_composite_template()
    links = [
        _make_child_link("contains_valid_link", ["text"], order=0),
        _make_child_link("no_invalid_links", ["text"], order=1),
    ]
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    eval_id = uuid4()

    outcome = CompositeRunOutcome(
        child_results=[
            CompositeChildResult(
                child_id=str(links[0].child_id),
                child_name="contains_valid_link",
                order=0,
                score=1.0,
                output=True,
                reason="valid link found",
                output_type="boolean",
                status="completed",
                weight=1.0,
            ),
            CompositeChildResult(
                child_id=str(links[1].child_id),
                child_name="no_invalid_links",
                order=1,
                score=1.0,
                output=True,
                reason="no invalid links",
                output_type="boolean",
                status="completed",
                weight=1.0,
            ),
        ],
        aggregate_score=1.0,
        aggregate_pass=True,
        summary="2/2 children passed",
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
        ) as exec_mock,
    ):
        result = _run_eval(
            parent,
            {"text": "https://example.com/page"},
            model=None,
            user=user,
            workspace=ws,
            eval_config={},
            evaluation_id=eval_id,
        )

    exec_mock.assert_called_once()
    call_kwargs = exec_mock.call_args.kwargs
    assert call_kwargs["parent"] is parent
    assert call_kwargs["mapping"] == {"text": "https://example.com/page"}
    assert call_kwargs["source"] == "standalone_v2"
    assert call_kwargs["usage_step"] == {
        "evaluated": eval_id,
        "run": eval_id,
        "evaluator": parent.id,
    }
    assert result["value"] == 1.0
    assert result["output"] == "score"
    assert result["failure"] is False
    assert result["reason"] == "2/2 children passed"
    assert isinstance(result["runtime"], int)
    assert result["data"]["aggregate_score"] == 1.0
    assert len(result["data"]["children"]) == 2


def test_run_eval_composite_without_children_raises_standalone_error():
    parent = _make_composite_template()
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_mock_child_qs([]),
    ):
        with pytest.raises(StandaloneEvaluationError, match="Composite eval has no children."):
            _run_eval(parent, {}, model=None, user=user, workspace=None)


def test_v2_new_eval_runs_composite_end_to_end_through_serializer():
    parent = _make_composite_template()
    links = [_make_child_link("contains_valid_link", ["text"], order=0)]
    org = SimpleNamespace(id=uuid4(), pk=uuid4())
    ws = SimpleNamespace(id=uuid4(), pk=uuid4(), organization_id=org.pk)
    user = SimpleNamespace(id=uuid4(), organization=org)
    request = SimpleNamespace(
        user=user,
        organization=org,
        workspace=ws,
        validated_data={
            "eval_name": parent.name,
            "inputs": {"text": "https://example.com/page"},
            "is_async": False,
            "config": {},
        },
    )
    outcome = CompositeRunOutcome(
        child_results=[
            CompositeChildResult(
                child_id=str(links[0].child_id),
                child_name="contains_valid_link",
                order=0,
                score=1.0,
                output=True,
                reason="ok",
                output_type="boolean",
                status="completed",
                weight=1.0,
            )
        ],
        aggregate_score=1.0,
        aggregate_pass=True,
        summary="1/1 passed",
        error_localizer_results=None,
    )
    saved_eval = SimpleNamespace(id=uuid4(), error_localizer=None)

    view = StandaloneEvalView_v2()
    with (
        patch("sdk.serializers.evaluations.find_sdk_template", return_value=parent),
        patch("sdk.views.evaluations.find_sdk_template", return_value=parent),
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
        patch("sdk.utils.evaluations._create_evaluation", return_value=saved_eval),
        patch("sdk.utils.evaluations.trigger_inline_eval"),
        patch("sdk.views.evaluations.get_mixpanel_properties", return_value={}),
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
    ):
        # Verify serializer accepts child input keys directly too.
        ser = StandaloneEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {"text": "https://example.com/page"},
                "model_name": None,
                "config": {},
            },
            context={"request": request},
        )
        assert ser.is_valid(), ser.errors

        response = view._run_new_eval(request)

    assert response.status_code == 200
    entries = response.data["result"][0]["evaluations"]
    assert len(entries) == 1
    assert entries[0]["name"] == parent.name
    assert entries[0]["output"] == 1.0
    assert entries[0]["output_type"] == "score"
    assert entries[0]["eval_id"] == saved_eval.id
