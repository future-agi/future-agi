"""Synchronous bounds and timing logs on POST /sdk/api/v1/new-eval/.

Covers:
  1. The sync batch cap and time budget are off by default, so a large sync
     batch runs in full as before. When the cap is set in settings, it and the
     equal-length check refuse before any run or charge; async batches are not
     capped.
  2. A configured sync batch time budget is checked only between items. An
     item that has started always finishes, so a charged item is always in
     ``completed_results`` and is never reported as the timed-out item.
  3. A single (non-batched) sync call has no deadline: a slow, charged run
     returns its result.
  4. Timing logs carry ids, sizes and timings only, never inputs.
  5. A batch needs at least one item, sync or async.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from structlog.testing import capture_logs

from model_hub.models.evaluation import Evaluation
from sdk.tests import test_eval_after_charge_and_batch_stop as charge_fixtures
from sdk.tests import test_evaluations as evaluation_fixtures
from sdk.utils.evaluations import (
    SYNC_EVAL_TIMEOUT_CODE,
    StandaloneEvalTimeoutError,
    _run_batched_standalone_eval,
)

api_key = evaluation_fixtures.api_key
eval_template = evaluation_fixtures.eval_template
sdk_client = evaluation_fixtures.sdk_client
billing = charge_fixtures.billing
engine = charge_fixtures.engine

SENSITIVE_INPUT = "sensitive-user-input-payload-4471"


def _post(client, template, inputs, *, key=None):
    batch = isinstance(inputs, list)
    payload = {
        "eval_name": template.name,
        "inputs": {
            "input": inputs,
            "output": ["out"] * len(inputs) if batch else "out",
        },
        "is_async": False,
    }
    headers = {"HTTP_IDEMPOTENCY_KEY": key} if key is not None else {}
    return client.post("/sdk/api/v1/new-eval/", payload, format="json", **headers)


class _Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self, now: float = 100.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _batch_kwargs(**overrides):
    kwargs = {
        "eval_template": SimpleNamespace(id=uuid4(), name="groundedness", config={}),
        "inputs": {"text": ["first", "second", "third"]},
        "model": "gpt-4o-mini",
        "user": SimpleNamespace(id=uuid4()),
        "workspace": SimpleNamespace(id=uuid4()),
        "eval_config": {},
        "error_localizer_enabled": False,
        "trace_eval": False,
        "custom_eval_name": None,
        "span_id": None,
    }
    kwargs.update(overrides)
    return kwargs


@pytest.mark.unit
def test_batch_stops_before_the_next_item_and_keeps_the_item_that_ran_past_the_deadline():
    clock = _Clock(100.0)
    first_result = {"name": "groundedness", "output": 0.9, "eval_id": str(uuid4())}

    def run_item(*_args, **_kwargs):
        # Item 0 is charged and finishes 12 s into a 10 s budget.
        clock.now = 112.0
        return first_result

    with (
        patch("sdk.utils.evaluations.time.monotonic", side_effect=clock),
        patch(
            "sdk.utils.evaluations._run_standalone_eval", side_effect=run_item
        ) as run_single,
    ):
        with pytest.raises(StandaloneEvalTimeoutError) as exc_info:
            _run_batched_standalone_eval(**_batch_kwargs(timeout_seconds=10.0))

    assert run_single.call_count == 1
    err = exc_info.value
    assert err.status_code == 504
    assert err.code == SYNC_EVAL_TIMEOUT_CODE
    # The item that ran past the deadline is a completed (charged) item, never
    # the failed one.
    assert err.completed_results == [first_result]
    assert err.failed_index == 1


@pytest.mark.unit
def test_batch_within_budget_runs_every_item():
    clock = _Clock(100.0)

    def run_item(_tmpl, input_item, *_args, **_kwargs):
        clock.now += 1.0
        return {"output": input_item["text"]}

    with (
        patch("sdk.utils.evaluations.time.monotonic", side_effect=clock),
        patch("sdk.utils.evaluations._run_standalone_eval", side_effect=run_item),
    ):
        results = _run_batched_standalone_eval(**_batch_kwargs(timeout_seconds=10.0))

    assert [r["output"] for r in results] == ["first", "second", "third"]


@pytest.mark.unit
def test_batch_does_not_pass_a_deadline_into_the_item_run():
    with patch(
        "sdk.utils.evaluations._run_standalone_eval",
        return_value={"output": 1.0},
    ) as run_single:
        _run_batched_standalone_eval(**_batch_kwargs(timeout_seconds=10.0))

    assert run_single.call_count == 3
    for call in run_single.call_args_list:
        assert "timeout_seconds" not in call.kwargs


@pytest.mark.django_db
def test_new_eval_rejects_sync_batch_exceeding_limit_before_execution(
    sdk_client, eval_template, settings
):
    settings.SDK_NEW_EVAL_MAX_SYNC_BATCH_SIZE = 2

    with patch("sdk.views.evaluations._run_batched_standalone_eval") as run_batched:
        response = _post(sdk_client, eval_template, ["a", "b", "c"])

    assert response.status_code == 400, response.data
    assert response.data["code"] == "sync_batch_size_exceeded"
    assert "is_async=true" in response.data["message"]
    run_batched.assert_not_called()


@pytest.mark.django_db
def test_new_eval_default_sync_batch_has_no_cap_and_no_deadline(
    sdk_client, eval_template
):
    # Released SDKs send a whole single-key batch in one synchronous request
    # and do not split it, so by default a large sync batch runs in full with
    # no time budget. (The request serializer separately caps batches of two
    # or more string lists at 3 items.)
    eval_template.config = {**eval_template.config, "required_keys": ["input"]}
    eval_template.save(update_fields=["config"])

    def post(size):
        return sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": [f"i{n}" for n in range(size)]},
                "is_async": False,
            },
            format="json",
        )

    with patch(
        "sdk.views.evaluations._run_batched_standalone_eval", return_value=[]
    ) as run_batched:
        small = post(20)
        large = post(50)

    assert small.status_code == 200, small.data
    assert large.status_code == 200, large.data
    assert run_batched.call_count == 2
    for call in run_batched.call_args_list:
        assert "timeout_seconds" not in call.kwargs
    assert len(run_batched.call_args_list[1].kwargs["inputs"]["input"]) == 50


@pytest.mark.django_db
@pytest.mark.parametrize("key", [None, "inline-media-key"])
def test_new_eval_accepts_inline_media_over_the_default_upload_limit(
    sdk_client, eval_template, settings, key
):
    # Released SDKs send audio, images and PDFs inline as base64.
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
    media = "data:audio/wav;base64," + "A" * (11 * 1024 * 1024)

    with patch(
        "sdk.views.evaluations._run_standalone_eval", return_value={"output": 1.0}
    ) as run_single:
        response = _post(sdk_client, eval_template, media, key=key)

    assert response.status_code == 200, response.data
    run_single.assert_called_once()
    assert len(run_single.call_args.kwargs["inputs"]["input"]) == len(media)


@pytest.mark.django_db
def test_new_eval_refuses_a_body_over_the_evaluation_limit(
    sdk_client, eval_template, settings, monkeypatch
):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 1024
    monkeypatch.setattr("tracer.utils.parsers.EVAL_MAX_JSON_BODY_BYTES", 2048)

    with patch("sdk.views.evaluations._run_standalone_eval") as run_single:
        response = _post(sdk_client, eval_template, "x" * 4096)

    assert response.status_code == 400, response.data
    run_single.assert_not_called()


@pytest.mark.django_db
def test_new_eval_sync_batch_cap_applies_when_configured(
    sdk_client, eval_template, settings
):
    settings.SDK_NEW_EVAL_MAX_SYNC_BATCH_SIZE = 20
    eval_template.config = {**eval_template.config, "required_keys": ["input"]}
    eval_template.save(update_fields=["config"])

    def post(size):
        return sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": [f"i{n}" for n in range(size)]},
                "is_async": False,
            },
            format="json",
        )

    with patch(
        "sdk.views.evaluations._run_batched_standalone_eval", return_value=[]
    ) as run_batched:
        at_cap = post(20)
        over_cap = post(21)

    assert at_cap.status_code == 200, at_cap.data
    assert over_cap.status_code == 400, over_cap.data
    assert over_cap.data["code"] == "sync_batch_size_exceeded"
    assert run_batched.call_count == 1


@pytest.mark.django_db
def test_new_eval_allows_async_batch_exceeding_sync_limit(
    sdk_client, eval_template, settings
):
    settings.SDK_NEW_EVAL_MAX_SYNC_BATCH_SIZE = 2

    with patch(
        "sdk.views.evaluations._handle_async_eval",
        return_value={"eval_ids": ["1", "2", "3"]},
    ) as run_async:
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": ["a", "b", "c"], "output": ["x", "y", "z"]},
                "is_async": True,
            },
            format="json",
        )

    assert response.status_code == 200, response.data
    run_async.assert_called_once()


@pytest.mark.django_db
def test_new_eval_rejects_mismatched_batched_input_list_lengths(
    sdk_client, eval_template
):
    # The request serializer compares only string lists; a nested list beside
    # a string list of another length reaches the view.
    with patch("sdk.views.evaluations._run_batched_standalone_eval") as run_batched:
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {
                    "input": [["a"], ["b"]],
                    "output": ["x", "y", "z"],
                },
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_batch_inputs"
    run_batched.assert_not_called()


def _post_inputs(client, template, inputs, required_keys, *, is_async):
    """Submit with the real handlers; workflow starts and events are stubbed."""
    template.config = {**template.config, "required_keys": required_keys}
    template.save(update_fields=["config"])
    with (
        patch("tfc.temporal.evaluations.start_evaluation_workflow"),
        patch("tfc.temporal.evaluations.start_evaluation_batch_workflow"),
        patch(
            "sdk.views.evaluations.track_mixpanel_event_in_background"
        ) as track_event,
    ):
        response = client.post(
            "/sdk/api/v1/new-eval/",
            {"eval_name": template.name, "inputs": inputs, "is_async": is_async},
            format="json",
        )
    return response, track_event


@pytest.mark.django_db
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("required_keys", "inputs"),
    [
        pytest.param(["input"], {"input": []}, id="one-list"),
        pytest.param(["input", "output"], {"input": [], "output": []}, id="every-list"),
        pytest.param(
            ["input", "output"], {"input": [], "output": "out"}, id="list-and-string"
        ),
    ],
)
def test_new_eval_batch_requires_at_least_one_item(
    sdk_client, eval_template, required_keys, inputs, is_async
):
    response, track_event = _post_inputs(
        sdk_client, eval_template, inputs, required_keys, is_async=is_async
    )

    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_batch_inputs"
    assert (
        response.data["message"]
        == "Batched input lists must contain at least one item."
    )
    assert not Evaluation.no_workspace_objects.filter(
        eval_template=eval_template
    ).exists()
    track_event.assert_not_called()


@pytest.mark.django_db
def test_new_eval_async_batch_of_one_item_creates_one_evaluation(
    sdk_client, eval_template
):
    response, _ = _post_inputs(
        sdk_client, eval_template, {"input": ["a"]}, ["input"], is_async=True
    )

    assert response.status_code == 200, response.data
    [entry] = response.data["result"][0]["evaluations"]
    created = Evaluation.no_workspace_objects.get(eval_template=eval_template)
    assert entry["eval_id"] == str(created.id)


@pytest.mark.django_db
def test_new_eval_sync_batch_of_one_item_returns_one_graded_entry(
    sdk_client, eval_template, billing, engine
):
    response = _post(sdk_client, eval_template, ["one"])

    assert response.status_code == 200, response.data
    [entry] = response.data["result"][0]["evaluations"]
    assert entry["reason"] == "graded one"
    assert engine.graded == ["one"]
    assert billing.charged == ["one"]


@pytest.mark.django_db
@pytest.mark.parametrize("keyed", [False, True], ids=["unkeyed", "keyed-replay"])
def test_sync_batch_deadline_returns_the_charged_item_and_stops_before_the_next(
    sdk_client,
    eval_template,
    organization,
    workspace,
    billing,
    engine,
    settings,
    keyed,
):
    from sdk.utils.eval_idempotency import (
        NEW_EVAL_ROUTE,
        idempotency_cache_key,
        idempotency_key_digest,
    )

    # Item one takes longer than the whole budget. It still finishes, is
    # charged and is returned; item two never starts.
    settings.SDK_NEW_EVAL_SYNC_TIMEOUT_SECONDS = 0.05
    graded_run = engine.mock.side_effect

    def slow_run(request):
        time.sleep(0.1)
        return graded_run(request)

    engine.mock.side_effect = slow_run
    key = str(uuid4()) if keyed else None

    response = _post(sdk_client, eval_template, ["one", "two"], key=key)

    assert response.status_code == 504, response.data
    body = response.json()
    assert body["code"] == SYNC_EVAL_TIMEOUT_CODE
    assert body["failed_index"] == 1
    assert len(body["completed_results"]) == 1
    entry = body["completed_results"][0]
    assert entry["reason"] == "graded one"
    assert entry["eval_id"] is not None
    assert engine.graded == ["one"]
    assert billing.charged == ["one"]

    if key is not None:
        stored = cache.get(
            idempotency_cache_key(
                str(organization.id),
                str(workspace.id),
                NEW_EVAL_ROUTE,
                idempotency_key_digest(key),
            )
        )
        assert stored["error"]["kind"] == "batch_error"
        assert stored["error"]["failed_index"] == 1

        replay = _post(sdk_client, eval_template, ["one", "two"], key=key)
        assert replay.status_code == 504, replay.data
        replay_body = replay.json()
        assert replay_body["code"] == SYNC_EVAL_TIMEOUT_CODE
        assert replay_body["failed_index"] == 1
        assert replay_body["completed_results"] == body["completed_results"]
        # The replay neither grades nor charges again.
        assert engine.graded == ["one"]
        assert billing.charged == ["one"]


@pytest.mark.django_db
def test_single_sync_call_has_no_deadline_and_returns_its_charged_result(
    sdk_client, eval_template, billing, engine, settings
):
    settings.SDK_NEW_EVAL_SYNC_TIMEOUT_SECONDS = 0.01
    graded_run = engine.mock.side_effect

    def slow_run(request):
        time.sleep(0.05)
        return graded_run(request)

    engine.mock.side_effect = slow_run

    response = _post(sdk_client, eval_template, "one")

    assert response.status_code == 200, response.data
    entries = response.data["result"][0]["evaluations"]
    assert len(entries) == 1
    assert entries[0]["reason"] == "graded one"
    assert entries[0]["eval_id"] is not None
    assert engine.graded == ["one"]
    assert billing.charged == ["one"]


@pytest.mark.django_db
def test_new_eval_emits_structured_timing_log_without_payloads(
    sdk_client, eval_template, settings
):
    settings.SDK_NEW_EVAL_SLOW_LOG_MS = 100.0
    stub_result = {
        "name": eval_template.name,
        "reason": "ok",
        "runtime": 0.2,
        "output": 1.0,
        "output_type": "score",
        "eval_id": str(uuid4()),
    }
    clock = _Clock(10.0)
    mock_logger = MagicMock()

    def run_single(**_kwargs):
        clock.now = 10.25  # 250 ms -> slow_tail=True
        return stub_result

    with (
        patch("sdk.views.evaluations.time.monotonic", side_effect=clock),
        patch("sdk.views.evaluations.logger", mock_logger),
        patch("sdk.views.evaluations._run_standalone_eval", side_effect=run_single),
    ):
        response = _post(sdk_client, eval_template, SENSITIVE_INPUT)

    assert response.status_code == 200, response.data
    timing_calls = [
        call
        for call in mock_logger.warning.call_args_list
        if call.args and call.args[0] == "sdk_new_eval_timing"
    ]
    assert len(timing_calls) == 1
    kwargs = timing_calls[0].kwargs
    assert kwargs["eval_template_id"] == str(eval_template.id)
    assert kwargs["eval_name"] == eval_template.name
    assert kwargs["is_batched"] is False
    assert kwargs["is_async"] is False
    assert kwargs["batch_size"] == 1
    assert kwargs["duration_ms"] == 250.0
    assert kwargs["outcome"] == "ok"
    assert kwargs["slow_tail"] is True
    assert SENSITIVE_INPUT not in str(kwargs)


@pytest.mark.django_db
def test_batch_item_timing_logs_carry_no_input(
    sdk_client, eval_template, billing, engine
):
    with capture_logs() as logs:
        response = _post(sdk_client, eval_template, [SENSITIVE_INPUT, "two"])

    assert response.status_code == 200, response.data
    item_logs = [e for e in logs if e.get("event") == "sdk_standalone_eval_item_timed"]
    assert [e["item_index"] for e in item_logs] == [0, 1]
    assert {e["outcome"] for e in item_logs} == {"ok"}
    assert all(e["batch_size"] == 2 for e in item_logs)
    timing = [e for e in logs if e.get("event") == "sdk_new_eval_timing"]
    assert len(timing) == 1
    assert timing[0]["is_batched"] is True
    assert timing[0]["batch_size"] == 2
    for entry in item_logs + timing:
        assert SENSITIVE_INPUT not in json.dumps(entry, default=str)
