"""Unit tests for synchronous bounds, timeouts, and timing logs on new-eval."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from sdk.tests import test_evaluations as evaluation_fixtures
from sdk.utils.evaluations import (
    SYNC_EVAL_TIMEOUT_CODE,
    StandaloneEvalTimeoutError,
    _run_batched_standalone_eval,
)

api_key = evaluation_fixtures.api_key
eval_template = evaluation_fixtures.eval_template
sdk_client = evaluation_fixtures.sdk_client


@pytest.mark.unit
def test_batched_standalone_eval_stops_at_deadline_and_preserves_completed_results():
    eval_tmpl = SimpleNamespace(id=uuid4(), name="groundedness", config={})
    user = SimpleNamespace(id=uuid4())
    workspace = SimpleNamespace(id=uuid4())

    first_result = {"name": "groundedness", "output": 0.9, "eval_id": str(uuid4())}
    # Monotonic clock progression:
    # deadline = 100.0 + 10.0 = 110.0
    # item 0 pre-check: 101.0 (< 110.0), item_started_at: 101.0, item 0 log: 112.0
    # item 1 pre-check: 112.0 (>= 110.0) -> timeout before starting item 1
    ticks = iter([100.0, 101.0, 101.0, 112.0, 112.0])

    with (
        patch("sdk.utils.evaluations.time.monotonic", side_effect=lambda: next(ticks)),
        patch(
            "sdk.utils.evaluations._run_standalone_eval",
            return_value=first_result,
        ) as run_single,
    ):
        with pytest.raises(StandaloneEvalTimeoutError) as exc_info:
            _run_batched_standalone_eval(
                eval_template=eval_tmpl,
                inputs={"text": ["first", "second", "third"]},
                model="gpt-4o-mini",
                user=user,
                workspace=workspace,
                eval_config={},
                error_localizer_enabled=False,
                trace_eval=False,
                custom_eval_name=None,
                span_id=None,
                timeout_seconds=10.0,
            )

    assert run_single.call_count == 1
    err = exc_info.value
    assert err.status_code == 504
    assert err.code == SYNC_EVAL_TIMEOUT_CODE
    assert err.completed_results == [first_result]
    assert err.failed_index == 1


@pytest.mark.unit
def test_batched_standalone_eval_converts_item_timeout_error_to_structured_timeout():
    eval_tmpl = SimpleNamespace(id=uuid4(), name="groundedness", config={})
    user = SimpleNamespace(id=uuid4())
    workspace = SimpleNamespace(id=uuid4())

    first_result = {"name": "groundedness", "output": 0.9, "eval_id": str(uuid4())}

    with patch(
        "sdk.utils.evaluations._run_standalone_eval",
        side_effect=[first_result, TimeoutError("upstream timed out")],
    ) as run_single:
        with pytest.raises(StandaloneEvalTimeoutError) as exc_info:
            _run_batched_standalone_eval(
                eval_template=eval_tmpl,
                inputs={"text": ["first", "second", "third"]},
                model="gpt-4o-mini",
                user=user,
                workspace=workspace,
                eval_config={},
                error_localizer_enabled=False,
                trace_eval=False,
                custom_eval_name=None,
                span_id=None,
                timeout_seconds=30.0,
            )

    assert run_single.call_count == 2
    err = exc_info.value
    assert err.status_code == 504
    assert err.code == SYNC_EVAL_TIMEOUT_CODE
    assert err.completed_results == [first_result]
    assert err.failed_index == 1


@pytest.mark.django_db
def test_new_eval_rejects_sync_batch_exceeding_limit_before_execution(
    sdk_client, eval_template, settings
):
    settings.SDK_NEW_EVAL_MAX_SYNC_BATCH_SIZE = 2
    eval_template.config = {**eval_template.config, "required_keys": ["input"]}
    eval_template.save(update_fields=["config"])

    with patch("sdk.views.evaluations._run_batched_standalone_eval") as run_batched:
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": ["a", "b", "c"]},
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == 400, response.data
    assert response.data["code"] == "sync_batch_size_exceeded"
    assert "is_async=true" in response.data["message"]
    run_batched.assert_not_called()


@pytest.mark.django_db
def test_new_eval_allows_async_batch_exceeding_sync_limit(
    sdk_client, eval_template, settings
):
    settings.SDK_NEW_EVAL_MAX_SYNC_BATCH_SIZE = 2
    eval_template.config = {**eval_template.config, "required_keys": ["input"]}
    eval_template.save(update_fields=["config"])

    with patch(
        "sdk.views.evaluations._handle_async_eval",
        return_value={"eval_ids": ["1", "2", "3"]},
    ) as run_async:
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": ["a", "b", "c"]},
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


@pytest.mark.django_db
def test_new_eval_returns_504_with_partial_results_on_batch_timeout(
    sdk_client, eval_template
):
    completed = [{"name": eval_template.name, "output": 1.0, "eval_id": str(uuid4())}]
    timeout_err = StandaloneEvalTimeoutError(
        completed_results=completed,
        failed_index=1,
    )

    with patch(
        "sdk.views.evaluations._run_batched_standalone_eval",
        side_effect=timeout_err,
    ):
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": ["one", "two"], "output": ["a", "b"]},
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == 504, response.data
    assert response.data["code"] == SYNC_EVAL_TIMEOUT_CODE
    assert response.data["completed_results"] == completed
    assert response.data["failed_index"] == 1


@pytest.mark.django_db
def test_new_eval_returns_504_on_single_eval_timeout_error(sdk_client, eval_template):
    with patch(
        "sdk.views.evaluations._run_standalone_eval",
        side_effect=TimeoutError("provider timed out"),
    ):
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": "secret-prompt-text", "output": "secret-output"},
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == 504, response.data
    assert response.data["code"] == SYNC_EVAL_TIMEOUT_CODE
    assert "secret-prompt-text" not in str(response.data)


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
    ticks = iter([10.0, 10.25])  # 250 ms -> slow_tail=True
    mock_logger = MagicMock()

    with (
        patch("sdk.views.evaluations.time.monotonic", side_effect=lambda: next(ticks)),
        patch("sdk.views.evaluations.logger", mock_logger),
        patch(
            "sdk.views.evaluations._run_standalone_eval",
            return_value=stub_result,
        ),
    ):
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {
                    "input": "sensitive-user-input-payload",
                    "output": "sensitive-user-output-payload",
                },
                "is_async": False,
            },
            format="json",
        )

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
    assert "sensitive-user-input-payload" not in str(kwargs)
    assert "sensitive-user-output-payload" not in str(kwargs)


@pytest.mark.django_db
def test_new_eval_enforces_sync_deadline_on_slow_single_engine_call(
    sdk_client, eval_template, settings
):
    import time

    settings.SDK_NEW_EVAL_SYNC_TIMEOUT_SECONDS = 0.01

    def slow_run_eval(_req):
        time.sleep(0.15)
        raise AssertionError("slow engine should be bounded by sync deadline")

    started = time.monotonic()
    with (
        patch("evaluations.engine.run_eval", side_effect=slow_run_eval),
        patch(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            return_value=None,
        ),
    ):
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": "hi", "output": "there"},
                "is_async": False,
            },
            format="json",
        )
    elapsed = time.monotonic() - started
    assert response.status_code == 504, response.data
    assert response.data["code"] == SYNC_EVAL_TIMEOUT_CODE
    assert elapsed < 0.12


@pytest.mark.django_db
def test_new_eval_enforces_sync_deadline_on_slow_first_batch_item(
    sdk_client, eval_template, settings
):
    import time

    settings.SDK_NEW_EVAL_SYNC_TIMEOUT_SECONDS = 0.01

    def slow_run_eval(_req):
        time.sleep(0.15)
        raise AssertionError("slow first batch item should time out")

    with (
        patch("evaluations.engine.run_eval", side_effect=slow_run_eval),
        patch(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            return_value=None,
        ),
    ):
        response = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": ["one", "two"], "output": ["a", "b"]},
                "is_async": False,
            },
            format="json",
        )

    assert response.status_code == 504, response.data
    assert response.data["code"] == SYNC_EVAL_TIMEOUT_CODE
    assert response.data["completed_results"] == []
    assert response.data["failed_index"] == 0


@pytest.mark.django_db
def test_new_eval_maps_real_engine_timeout_exception_to_504_single_and_batch(
    sdk_client, eval_template
):
    from types import SimpleNamespace

    # Single-item path: real provider TimeoutError inside run_eval must not be
    # swallowed into StandaloneEvaluationError (must return 504 eval_sync_timeout).
    with (
        patch(
            "evaluations.engine.run_eval",
            side_effect=TimeoutError("upstream timed out"),
        ),
        patch(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            return_value=None,
        ),
    ):
        single_resp = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": "hello", "output": "world"},
                "is_async": False,
            },
            format="json",
        )

    assert single_resp.status_code == 504, single_resp.data
    assert single_resp.data["code"] == SYNC_EVAL_TIMEOUT_CODE

    # Batch path: item 0 succeeds, item 1 raises provider TimeoutError -> 504 with partial results.
    ok_result = SimpleNamespace(
        data={"score": 1.0},
        failure=False,
        reason="ok",
        runtime=10,
        model_used="gpt-4o-mini",
        metrics={},
        metadata={},
        output_type="numeric",
        value=1.0,
        cost={},
        token_usage=None,
    )
    calls = {"n": 0}

    def second_item_times_out(_req):
        calls["n"] += 1
        if calls["n"] == 1:
            return ok_result
        raise TimeoutError("upstream read timeout")

    with (
        patch("evaluations.engine.run_eval", side_effect=second_item_times_out),
        patch(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            return_value=None,
        ),
        patch(
            "sdk.utils.evaluations._create_evaluation",
            return_value=SimpleNamespace(id=uuid4(), error_localizer=None),
        ),
        patch("sdk.utils.evaluations.trigger_inline_eval"),
    ):
        batch_resp = sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": eval_template.name,
                "inputs": {"input": ["one", "two"], "output": ["a", "b"]},
                "is_async": False,
            },
            format="json",
        )

    assert batch_resp.status_code == 504, batch_resp.data
    assert batch_resp.data["code"] == SYNC_EVAL_TIMEOUT_CODE
    assert len(batch_resp.data["completed_results"]) == 1
    assert batch_resp.data["failed_index"] == 1


@pytest.mark.unit
def test_run_eval_with_timeout_cancels_and_joins_worker_before_returning():
    import threading
    import time

    from sdk.utils.evaluations import _run_eval_with_timeout

    reached_provider = threading.Event()

    def slow_engine(_req):
        time.sleep(0.3)
        reached_provider.set()
        return "should-not-complete"

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        _run_eval_with_timeout(slow_engine, object(), timeout_seconds=0.02)
    assert time.monotonic() - started < 0.12

    time.sleep(0.32)
    assert not reached_provider.is_set()


@pytest.mark.unit
def test_run_standalone_eval_enforces_deadline_across_pre_and_post_engine_steps():
    import time

    from sdk.utils.evaluations import _run_standalone_eval

    eval_tmpl = SimpleNamespace(
        id=uuid4(), name="groundedness", template_type="standard", config={}
    )
    user = SimpleNamespace(id=uuid4())
    workspace = SimpleNamespace(id=uuid4())

    def slow_create_evaluation(*_args, **_kwargs):
        time.sleep(0.05)
        return SimpleNamespace(id=uuid4(), error_localizer=None)

    with (
        patch(
            "sdk.utils.evaluations._run_eval",
            return_value={"output": "numeric", "value": 1.0, "runtime": 1},
        ),
        patch(
            "sdk.utils.evaluations._create_evaluation",
            side_effect=slow_create_evaluation,
        ),
        patch("sdk.utils.evaluations.trigger_inline_eval"),
    ):
        with pytest.raises(TimeoutError):
            _run_standalone_eval(
                eval_template=eval_tmpl,
                inputs={"input": "a"},
                model="gpt-4o-mini",
                user=user,
                workspace=workspace,
                eval_config={},
                error_localizer_enabled=False,
                trace_eval=False,
                custom_eval_name=None,
                span_id=None,
                timeout_seconds=0.01,
            )


@pytest.mark.unit
def test_run_eval_enforces_deadline_for_composite_templates():
    import threading
    import time

    from sdk.utils.evaluations import _run_composite_eval

    child_provider_called = threading.Event()
    eval_tmpl = SimpleNamespace(
        id=uuid4(),
        name="composite_guard",
        template_type="composite",
        config={},
        aggregation_enabled=True,
    )
    user = SimpleNamespace(id=uuid4())
    workspace = SimpleNamespace(id=uuid4())
    org = SimpleNamespace(id=uuid4())
    fake_link = SimpleNamespace(child_id=uuid4())

    def slow_composite_children(**_kwargs):
        time.sleep(0.3)
        child_provider_called.set()
        return SimpleNamespace(
            aggregate_score=1.0,
            aggregate_pass=True,
            summary="ok",
            child_results=[],
        )

    fake_qs = MagicMock()
    fake_qs.select_related.return_value.order_by.return_value = [fake_link]

    with (
        patch(
            "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
            return_value=fake_qs,
        ),
        patch(
            "model_hub.utils.composite_execution.prepare_composite_child",
            return_value=(eval_tmpl, None),
        ),
        patch(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            side_effect=slow_composite_children,
        ),
    ):
        with pytest.raises(TimeoutError):
            _run_composite_eval(
                eval_tmpl,
                {"input": "a"},
                "gpt-4o-mini",
                user,
                workspace,
                eval_config={},
                organization=org,
                timeout_seconds=0.02,
            )

    time.sleep(0.32)
    assert not child_provider_called.is_set()
