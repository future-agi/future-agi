"""Unit tests for batched stamping and bounded async fan-out in harness_run_evals."""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.services.harness_run_evals import (
    _ABSENT,
    EVAL_DISPATCH_CHUNK_SIZE,
    EVAL_INLINE_DISPATCH_LIMIT,
    EVAL_STAMP_BATCH_SIZE,
    _clear_queued_stamps,
    _dispatch_batch_after_commit,
)
from simulate.services.test_executor import dispatch_harness_run_eval_batch_task


def test_clear_queued_stamps_uses_bounded_batch_size():
    """Unstamping a batch passes ``batch_size=EVAL_STAMP_BATCH_SIZE`` to bulk_update."""
    call = SimpleNamespace(
        id="call-1",
        call_metadata={"eval_queued": {"cfg-1": "2026-12-18T00:00:00+00:00"}},
        eval_outputs={"cfg-1": {"status": "pending"}},
        updated_at=None,
    )
    bulk_update_mock = MagicMock()
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.only.return_value = qs
    qs.order_by.return_value = [call]

    with (
        patch("simulate.services.harness_run_evals.transaction.atomic"),
        patch(
            "simulate.services.harness_run_evals.CallExecution.objects.select_for_update",
            return_value=qs,
        ),
        patch(
            "simulate.services.harness_run_evals.CallExecution.objects.bulk_update",
            bulk_update_mock,
        ),
    ):
        _clear_queued_stamps(["call-1"], "cfg-1")

    bulk_update_mock.assert_called_once()
    _, kwargs = bulk_update_mock.call_args
    assert kwargs["batch_size"] == EVAL_STAMP_BATCH_SIZE == 500


def test_small_batch_dispatches_inline():
    """Batches at or below ``EVAL_INLINE_DISPATCH_LIMIT`` dispatch inline."""
    batch = [(f"call-{i}", ["cfg-1"]) for i in range(EVAL_INLINE_DISPATCH_LIMIT)]

    with (
        patch("simulate.services.harness_run_evals._dispatch_one") as dispatch_one,
        patch(
            "simulate.services.harness_run_evals._dispatch_chunk_async"
        ) as dispatch_chunk,
    ):
        _dispatch_batch_after_commit(batch, "exec-1")

    assert dispatch_one.call_count == EVAL_INLINE_DISPATCH_LIMIT
    dispatch_chunk.assert_not_called()


def test_large_batch_hands_off_in_bounded_chunks():
    """A 5,000-call batch hands off bounded chunks asynchronously instead of
    blocking the request thread with 5,000 inline dispatches."""
    total_calls = 5000
    batch = [(f"call-{i}", ["cfg-1"]) for i in range(total_calls)]
    dispatched_chunks: list[list[tuple[str, list[str]]]] = []

    def _capture(chunk, exec_id):
        assert exec_id == "exec-5000"
        assert len(chunk) <= EVAL_DISPATCH_CHUNK_SIZE
        dispatched_chunks.append(chunk)

    with (
        patch("simulate.services.harness_run_evals._dispatch_one") as dispatch_one,
        patch(
            "simulate.services.harness_run_evals._dispatch_chunk_async",
            side_effect=_capture,
        ),
    ):
        _dispatch_batch_after_commit(batch, "exec-5000")

    dispatch_one.assert_not_called()
    assert len(dispatched_chunks) == math.ceil(total_calls / EVAL_DISPATCH_CHUNK_SIZE)
    flattened = [item for chunk in dispatched_chunks for item in chunk]
    assert flattened == batch


def test_first_chunk_handoff_failure_unstamps_all_and_recloses_run():
    """If the first chunk hand-off fails, every call is unstamped and a
    reopened run is restored to completed."""
    batch = [(f"call-{i}", ["cfg-1"]) for i in range(EVAL_INLINE_DISPATCH_LIMIT + 10)]

    with (
        patch(
            "simulate.services.harness_run_evals._dispatch_chunk_async",
            side_effect=RuntimeError("broker unavailable"),
        ),
        patch(
            "simulate.services.harness_run_evals._clear_queued_stamps"
        ) as clear_stamps,
    ):
        _dispatch_batch_after_commit(
            batch,
            "exec-fail-0",
            previous={"cfg-1": {}},
            run_reopened=True,
            previous_grading_snapshot=_ABSENT,
        )

    clear_stamps.assert_called_once()
    args, kwargs = clear_stamps.call_args
    assert len(args[0]) == len(batch)
    assert args[1] == "cfg-1"
    assert kwargs["reopened_run_id"] == "exec-fail-0"


def test_mid_batch_chunk_failure_unstamps_only_remaining_and_keeps_run_open():
    """If chunk 1 fails after chunk 0 succeeded, only unreached calls are
    unstamped and the run stays evaluating."""
    total = EVAL_DISPATCH_CHUNK_SIZE + 25
    batch = [(f"call-{i}", ["cfg-1"]) for i in range(total)]
    calls = 0

    def _fail_second(chunk, exec_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("transient broker error")

    with (
        patch(
            "simulate.services.harness_run_evals._dispatch_chunk_async",
            side_effect=_fail_second,
        ),
        patch(
            "simulate.services.harness_run_evals._clear_queued_stamps"
        ) as clear_stamps,
    ):
        _dispatch_batch_after_commit(
            batch,
            "exec-fail-mid",
            previous={"cfg-1": {}},
            run_reopened=True,
        )

    clear_stamps.assert_called_once()
    args, kwargs = clear_stamps.call_args
    assert args[0] == [f"call-{i}" for i in range(EVAL_DISPATCH_CHUNK_SIZE, total)]
    assert kwargs["reopened_run_id"] is None


def test_dispatch_harness_run_eval_batch_task_dispatches_and_unstamps_on_failure():
    """The background dispatcher activity dispatches each call via _dispatch_one
    and unstamps remaining calls if a dispatch fails mid-chunk."""
    chunk = [
        ["call-0", ["cfg-1"]],
        ["call-1", ["cfg-1"]],
        ["call-2", ["cfg-1"]],
    ]

    def _fail_second(call_id, cfg_ids):
        if call_id == "call-1":
            raise RuntimeError("broker down")

    with (
        patch("simulate.services.test_executor.close_old_connections"),
        # The temporal_activity wrapper closes stale connections too; without a DB
        # fixture that reaches the database whenever an earlier test on the same
        # worker left a connection open.
        patch("tfc.temporal.drop_in.decorator.close_old_connections"),
        patch(
            "simulate.services.harness_run_evals._dispatch_one",
            side_effect=_fail_second,
        ) as dispatch_one,
        patch(
            "simulate.services.harness_run_evals._clear_queued_stamps"
        ) as clear_stamps,
    ):
        result = dispatch_harness_run_eval_batch_task(chunk, "exec-worker")

    assert result == {"dispatched": 1, "total": 3}
    assert dispatch_one.call_count == 2
    clear_stamps.assert_called_once_with(
        ["call-1", "call-2"], "cfg-1", test_execution_id="exec-worker"
    )
