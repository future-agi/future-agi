"""Regression tests for OME-1825:
1. Async POST /sdk/api/v1/new-eval/ with Idempotency-Key must not 500 on
   unexpected keyword argument `on_evaluation_created`.
2. Failed sync batch 400 responses from StandaloneEvalView_v2 must include
   `completed_results` and `failed_index` (and be marked as a batch error).
3. Batched sync evaluations must forward `on_evaluation_created` and
   `on_charged` hooks to `_run_standalone_eval`.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from sdk.utils.async_evaluations import _handle_async_eval
from sdk.utils.evaluations import (
    StandaloneEvaluationError,
    _run_batched_standalone_eval,
)
from sdk.views.evaluations import StandaloneEvalView_v2, _standalone_error_response
from tfc.utils.general_methods import GeneralMethods


def _make_template(name="is_json"):
    return SimpleNamespace(
        id=uuid4(),
        name=name,
        config={"output": "score", "eval_type_id": "IsJson", "required_keys": ["text"]},
        owner="system",
        template_type="standard",
    )


def _make_request(*, inputs, is_async=False, eval_name="is_json"):
    org = SimpleNamespace(id=uuid4(), pk=uuid4())
    ws = SimpleNamespace(id=uuid4(), pk=uuid4(), organization_id=org.pk)
    user = SimpleNamespace(id=uuid4(), organization=org)
    return SimpleNamespace(
        user=user,
        organization=org,
        workspace=ws,
        validated_data={
            "eval_name": eval_name,
            "inputs": inputs,
            "is_async": is_async,
            "config": {},
        },
    )


def test_handle_async_eval_single_forwards_on_evaluation_created():
    template = _make_template()
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    created_eval = SimpleNamespace(id=uuid4())
    events: list[tuple[str, str]] = []

    def on_created(ev):
        events.append(("created", str(ev.id)))

    def start_wf(eval_id):
        events.append(("started", str(eval_id)))

    with (
        patch("sdk.utils.async_evaluations.get_current_organization", return_value=org),
        patch(
            "sdk.utils.async_evaluations.Evaluation.objects.create",
            return_value=created_eval,
        ),
    ):
        result = _handle_async_eval(
            eval_template=template,
            inputs={"text": "{}"},
            model=None,
            user=user,
            workspace=None,
            span_id=None,
            custom_eval_name=None,
            trace_eval=False,
            is_batched=False,
            eval_config={},
            error_localizer_enabled=False,
            start_workflow=start_wf,
            on_evaluation_created=on_created,
        )

    assert events == [
        ("created", str(created_eval.id)),
        ("started", str(created_eval.id)),
    ]
    assert result == [
        {
            "evaluations": [
                {
                    "name": "is_json",
                    "output_type": "score",
                    "eval_id": str(created_eval.id),
                }
            ]
        }
    ]


def test_handle_async_eval_batched_forwards_on_evaluation_created():
    template = _make_template()
    org = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    evals = [SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())]
    recorded: list[str] = []

    with (
        patch("sdk.utils.async_evaluations.get_current_organization", return_value=org),
        patch(
            "sdk.utils.async_evaluations.Evaluation.objects.create",
            side_effect=evals,
        ),
        patch("sdk.utils.async_evaluations.start_evaluation"),
    ):
        result = _handle_async_eval(
            eval_template=template,
            inputs={"text": ["{}", '{"a": 1}']},
            model=None,
            user=user,
            workspace=None,
            span_id=None,
            custom_eval_name=None,
            trace_eval=False,
            is_batched=True,
            eval_config={},
            error_localizer_enabled=False,
            on_evaluation_created=lambda ev: recorded.append(str(ev.id)),
        )

    assert recorded == [str(evals[0].id), str(evals[1].id)]
    assert [e["eval_id"] for e in result[0]["evaluations"]] == recorded


def test_v2_run_new_eval_async_with_idempotency_claim_returns_200():
    template = _make_template()
    req = _make_request(inputs={"text": "{}"}, is_async=True)
    claim = SimpleNamespace(
        record_created=MagicMock(),
        record_charged=MagicMock(),
        eval_template_id=None,
    )
    created_eval = SimpleNamespace(id=uuid4())

    fake_serializer = MagicMock()
    fake_serializer.is_valid.return_value = True
    fake_serializer.validated_data = {
        "model_name": None,
        "is_batched": False,
        "config": {},
    }

    view = StandaloneEvalView_v2()
    with (
        patch("sdk.views.evaluations.StandaloneEvaluationsSerializer", return_value=fake_serializer),
        patch("sdk.views.evaluations.find_sdk_template", return_value=template),
        patch("sdk.utils.async_evaluations.get_current_organization", return_value=req.organization),
        patch(
            "sdk.utils.async_evaluations.Evaluation.objects.create",
            return_value=created_eval,
        ),
        patch("sdk.utils.async_evaluations.start_evaluation"),
    ):
        response = view._run_new_eval(req, claim=claim)

    assert response.status_code == 200
    claim.record_created.assert_called_once_with(created_eval)
    assert claim.eval_template_id == str(template.id)


def test_v2_failed_batch_400_includes_completed_results_and_failed_index():
    template = _make_template("one_line")
    req = _make_request(inputs={"text": ["first", "second"]}, is_async=False, eval_name="one_line")

    fake_serializer = MagicMock()
    fake_serializer.is_valid.return_value = True
    fake_serializer.validated_data = {
        "model_name": None,
        "is_batched": True,
        "config": {},
    }

    first_result = {
        "name": "one_line",
        "reason": "ok",
        "runtime": 5,
        "output": 1.0,
        "output_type": "score",
        "eval_id": str(uuid4()),
    }

    def side_effect(*args, **kwargs):
        if side_effect.calls == 0:
            side_effect.calls += 1
            return first_result
        raise StandaloneEvaluationError("grading failed on item 1")

    side_effect.calls = 0

    view = StandaloneEvalView_v2()
    with (
        patch("sdk.views.evaluations.StandaloneEvaluationsSerializer", return_value=fake_serializer),
        patch("sdk.views.evaluations.find_sdk_template", return_value=template),
        patch("sdk.views.evaluations.get_mixpanel_properties", return_value={}),
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        patch("sdk.utils.evaluations._run_standalone_eval", side_effect=side_effect),
    ):
        response = view._run_new_eval(req)

    assert response.status_code == 400
    assert response.data["completed_results"] == [first_result]
    assert response.data["failed_index"] == 1


def test_v2_failed_batch_at_index_0_includes_empty_completed_results():
    err = StandaloneEvaluationError("item 0 failed")
    err.completed_results = []
    err.failed_index = 0
    response = _standalone_error_response(GeneralMethods(), err)
    assert response.status_code == 400
    assert response.data["completed_results"] == []
    assert response.data["failed_index"] == 0


def test_run_batched_standalone_eval_forwards_idempotency_hooks():
    template = _make_template()
    on_created = MagicMock()
    on_charged = MagicMock()
    captured_kwargs: list[dict] = []

    def fake_single(*args, **kwargs):
        captured_kwargs.append(kwargs)
        return {"name": "is_json", "output": 1.0, "eval_id": str(uuid4())}

    with patch("sdk.utils.evaluations._run_standalone_eval", side_effect=fake_single):
        results = _run_batched_standalone_eval(
            eval_template=template,
            inputs={"text": ["a", "b"]},
            model=None,
            user=SimpleNamespace(id=uuid4()),
            workspace=None,
            eval_config={},
            error_localizer_enabled=False,
            trace_eval=False,
            custom_eval_name=None,
            span_id=None,
            organization=SimpleNamespace(id=uuid4()),
            on_evaluation_created=on_created,
            on_charged=on_charged,
        )

    assert len(results) == 2
    assert len(captured_kwargs) == 2
    for kw in captured_kwargs:
        assert kw["on_evaluation_created"] is on_created
        assert kw["on_charged"] is on_charged
