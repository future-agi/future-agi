"""Unit tests for bounded bulk_update batching and offloaded large-batch eval dispatch."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _ensure_futureagi_on_path() -> None:
    repo_futureagi = str(Path(__file__).resolve().parents[2])
    if repo_futureagi not in sys.path:
        sys.path.insert(0, repo_futureagi)


_ensure_futureagi_on_path()


def _import_module():
    """Import harness_run_evals, stubbing heavy runtime deps only when Django is absent."""
    try:
        from simulate.services import harness_run_evals

        return harness_run_evals
    except Exception:
        pass

    def _mod(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    if "structlog" not in sys.modules:
        _mod("structlog", get_logger=lambda *a, **kw: MagicMock())
    if "django" not in sys.modules:
        _mod("django")
        _mod(
            "django.db",
            transaction=SimpleNamespace(
                atomic=lambda: nullcontext(),
                on_commit=lambda fn, **kw: fn(),
            ),
        )
        _mod("django.db.models", Exists=MagicMock(), OuterRef=MagicMock())
        _mod(
            "django.utils", timezone=SimpleNamespace(now=lambda: "2026-12-18T00:00:00Z")
        )
        _mod("django.utils.dateparse", parse_datetime=lambda x: None)
    if "tfc" not in sys.modules:
        _mod("tfc")
        _mod("tfc.temporal")

        def _fake_activity(**dkw):
            def _dec(fn):
                fn.apply_async = MagicMock()
                return fn

            return _dec

        _mod("tfc.temporal.drop_in", temporal_activity=_fake_activity)
    if "simulate.models" not in sys.modules:
        _mod("simulate")
        _mod("simulate.services")
        _mod("simulate.utils")
        _mod(
            "simulate.models",
            CallExecution=SimpleNamespace(
                objects=MagicMock(),
                CallStatus=SimpleNamespace(COMPLETED="completed"),
            ),
            SimulateEvalConfig=MagicMock(),
            TestExecution=SimpleNamespace(
                objects=MagicMock(),
                ExecutionStatus=SimpleNamespace(
                    COMPLETED="completed",
                    EVALUATING="evaluating",
                    CANCELLED="cancelled",
                    CANCELLING="cancelling",
                ),
            ),
        )
        _mod("simulate.services.harness_evals", regrade_mapping=lambda cfg: {"k": "v"})
        _mod(
            "simulate.services.regrade_snapshot",
            GRADING_SNAPSHOT_KEY="grading_snapshot",
            merge_grading_snapshot=lambda prev, cfgs: prev,
        )
        _mod(
            "simulate.utils.verdicts",
            has_stored_verdict=lambda *a, **kw: False,
            pending_placeholder=lambda *a, **kw: {"status": "pending"},
        )
    hre_file = Path(__file__).resolve().parents[1] / "services" / "harness_run_evals.py"
    spec = importlib.util.spec_from_file_location(
        "simulate.services.harness_run_evals", hre_file
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["simulate.services.harness_run_evals"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_constants_and_bounded_batch_size_in_clear_queued_stamps():
    hre = _import_module()
    assert hasattr(hre, "EVAL_STAMP_BATCH_SIZE")
    assert 0 < hre.EVAL_STAMP_BATCH_SIZE <= 500
    assert hasattr(hre, "INLINE_DISPATCH_LIMIT")
    assert hre.INLINE_DISPATCH_LIMIT >= 1

    call_id = uuid.uuid4()
    config_id = str(uuid.uuid4())
    fake_call = SimpleNamespace(
        id=call_id,
        call_metadata={hre.EVAL_QUEUED_KEY: {config_id: "2026-12-18T00:00:00+00:00"}},
        eval_outputs={config_id: {"status": "pending"}},
        updated_at=None,
    )

    qs = MagicMock()
    qs.filter.return_value = qs
    qs.only.return_value = qs
    qs.order_by.return_value = [fake_call]

    bulk_mock = MagicMock()
    with (
        patch.object(hre.transaction, "atomic", return_value=nullcontext()),
        patch.object(
            hre.CallExecution,
            "objects",
            SimpleNamespace(select_for_update=lambda: qs, bulk_update=bulk_mock),
        ),
        patch.object(hre.TestExecution, "objects", MagicMock()),
    ):
        hre._clear_queued_stamps(
            [str(call_id)],
            config_id,
            previous={
                str(call_id): {
                    "stamp": hre._ABSENT,
                    "entry": hre._ABSENT,
                    hre.EVAL_COMPLETED_KEY: True,
                    "eval_started": True,
                }
            },
        )

    assert bulk_mock.call_count == 1
    assert bulk_mock.call_args.kwargs.get("batch_size") == hre.EVAL_STAMP_BATCH_SIZE


def test_small_batch_dispatches_inline_without_handoff_task():
    hre = _import_module()
    batch = [(str(uuid.uuid4()), ["cfg-1"]) for _ in range(3)]
    with (
        patch.object(hre, "_dispatch_one") as dispatch_one,
        patch.object(
            hre._dispatch_harness_run_eval_batch_task, "apply_async"
        ) as handoff,
    ):
        hre._handoff_batch_after_commit(
            batch, "exec-1", previous={}, run_reopened=False
        )

    assert dispatch_one.call_count == 3
    assert handoff.call_count == 0


def test_large_batch_hands_off_single_task_and_executes_all_calls():
    hre = _import_module()
    count = hre.INLINE_DISPATCH_LIMIT + 10
    batch = [(str(uuid.uuid4()), ["cfg-1"]) for _ in range(count)]
    previous = {
        "cfg-1": {
            batch[0][0]: {
                "stamp": hre._ABSENT,
                "entry": hre._ABSENT,
                hre.EVAL_COMPLETED_KEY: True,
                "eval_started": True,
            }
        }
    }

    with (
        patch.object(hre, "_dispatch_one") as dispatch_one,
        patch.object(
            hre._dispatch_harness_run_eval_batch_task, "apply_async"
        ) as handoff,
    ):
        hre._handoff_batch_after_commit(
            batch,
            "exec-large",
            previous=previous,
            run_reopened=True,
            previous_grading_snapshot=hre._ABSENT,
        )

    assert dispatch_one.call_count == 0
    assert handoff.call_count == 1
    kwargs = handoff.call_args.kwargs["kwargs"]
    round_tripped = json.loads(json.dumps(kwargs))
    assert len(round_tripped["batch"]) == count
    assert round_tripped["has_previous_grading_snapshot"] is False

    with patch.object(hre, "_dispatch_one") as worker_dispatch_one:
        hre._dispatch_harness_run_eval_batch_task(**round_tripped)
    assert worker_dispatch_one.call_count == count


def test_large_batch_handoff_failure_undoes_all_stamps_and_reopen():
    hre = _import_module()
    count = hre.INLINE_DISPATCH_LIMIT + 5
    batch = [(str(uuid.uuid4()), ["cfg-1"]) for _ in range(count)]

    with (
        patch.object(
            hre._dispatch_harness_run_eval_batch_task,
            "apply_async",
            side_effect=RuntimeError("broker down"),
        ),
        patch.object(hre, "_clear_queued_stamps") as clear_mock,
    ):
        hre._handoff_batch_after_commit(
            batch,
            "exec-fail",
            previous={"cfg-1": {}},
            run_reopened=True,
            previous_grading_snapshot=hre._ABSENT,
        )

    assert clear_mock.call_count == 1
    args = clear_mock.call_args.args
    kwargs = clear_mock.call_args.kwargs
    assert len(args[0]) == count
    assert args[1] == "cfg-1"
    assert kwargs["reopened_run_id"] == "exec-fail"
    assert kwargs["test_execution_id"] == "exec-fail"


def test_previous_absent_sentinel_round_trips_over_json():
    hre = _import_module()
    previous = {
        "cfg-1": {
            "call-1": {
                "stamp": hre._ABSENT,
                "entry": None,
                hre.EVAL_COMPLETED_KEY: False,
                "eval_started": hre._ABSENT,
            }
        }
    }
    encoded = json.loads(json.dumps(hre._serialize_previous(previous)))
    decoded = hre._deserialize_previous(encoded)
    rec = decoded["cfg-1"]["call-1"]
    assert rec["stamp"] is hre._ABSENT
    assert rec["entry"] is None
    assert rec[hre.EVAL_COMPLETED_KEY] is False
    assert rec["eval_started"] is hre._ABSENT


def test_temporal_registry_registers_harness_run_evals():
    reg_path = (
        Path(__file__).resolve().parents[2]
        / "tfc"
        / "temporal"
        / "common"
        / "registry.py"
    )
    assert '"simulate.services.harness_run_evals"' in reg_path.read_text()


def test_large_batch_chunks_temporal_handoff_and_scopes_previous():
    hre = _import_module()
    assert 0 < hre.DISPATCH_HANDOFF_CHUNK_SIZE <= 250
    assert 0 < hre.DISPATCH_HANDOFF_MAX_BYTES <= 512 * 1024

    total = hre.DISPATCH_HANDOFF_CHUNK_SIZE * 2 + 15
    config_id = str(uuid.uuid4())
    batch = [(f"call-{i}", [config_id]) for i in range(total)]
    previous = {
        config_id: {
            f"call-{i}": {
                "stamp": hre._ABSENT,
                "entry": {"status": "failed", "reason": f"r-{i}"},
                hre.EVAL_COMPLETED_KEY: True,
                "eval_started": True,
            }
            for i in range(total)
        }
    }
    exec_id = str(uuid.uuid4())
    snap = {"configs": {config_id: "hash-1"}}

    enqueued = []

    def _capture(**kwargs):
        enqueued.append(kwargs["kwargs"])

    with patch.object(
        hre._dispatch_harness_run_eval_batch_task, "apply_async", side_effect=_capture
    ):
        hre._handoff_batch_after_commit(
            batch,
            exec_id,
            previous=previous,
            run_reopened=True,
            previous_grading_snapshot=snap,
        )

    assert [len(item["batch"]) for item in enqueued] == [
        hre.DISPATCH_HANDOFF_CHUNK_SIZE,
        hre.DISPATCH_HANDOFF_CHUNK_SIZE,
        15,
    ]
    for idx, item in enumerate(enqueued):
        encoded = json.dumps(item).encode("utf-8")
        assert len(encoded) <= hre.DISPATCH_HANDOFF_MAX_BYTES + 4096
        chunk_cids = {cid for cid, _ in item["batch"]}
        assert set(item["previous"][config_id].keys()) == chunk_cids
        assert item["run_reopened"] is (idx == 0)
        assert item["has_previous_grading_snapshot"] is (idx == 0)
        assert item["previous_grading_snapshot"] == (snap if idx == 0 else None)


def test_large_previous_entries_split_on_byte_budget():
    hre = _import_module()
    total = hre.INLINE_DISPATCH_LIMIT + 10
    config_id = str(uuid.uuid4())
    batch = [(f"call-{i}", [config_id]) for i in range(total)]
    # 20 KiB per entry -> 60 entries (~1.2 MiB) must split into multiple <=512 KiB chunks.
    big_reason = "x" * (20 * 1024)
    previous = {
        config_id: {
            f"call-{i}": {
                "stamp": hre._ABSENT,
                "entry": {"status": "failed", "reason": big_reason},
            }
            for i in range(total)
        }
    }
    enqueued = []
    with patch.object(
        hre._dispatch_harness_run_eval_batch_task,
        "apply_async",
        side_effect=lambda **kw: enqueued.append(kw["kwargs"]),
    ):
        hre._handoff_batch_after_commit(batch, str(uuid.uuid4()), previous=previous)

    assert len(enqueued) >= 3
    assert sum(len(item["batch"]) for item in enqueued) == total
    for item in enqueued:
        assert (
            len(json.dumps(item).encode("utf-8"))
            <= hre.DISPATCH_HANDOFF_MAX_BYTES + 4096
        )


def test_mid_loop_chunk_handoff_failure_undoes_only_remaining_with_nothing_dispatched_false():
    hre = _import_module()
    total = hre.DISPATCH_HANDOFF_CHUNK_SIZE * 2 + 5
    config_id = str(uuid.uuid4())
    batch = [(f"call-{i}", [config_id]) for i in range(total)]
    previous = {config_id: {f"call-{i}": {"stamp": hre._ABSENT} for i in range(total)}}
    exec_id = str(uuid.uuid4())
    snap = {"configs": {config_id: "hash-1"}}

    calls = {"count": 0}

    def _fail_on_second(**kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("broker temporarily unavailable")

    with (
        patch.object(
            hre._dispatch_harness_run_eval_batch_task,
            "apply_async",
            side_effect=_fail_on_second,
        ),
        patch.object(hre, "_undo_remaining_batch") as undo_mock,
    ):
        hre._handoff_batch_after_commit(
            batch,
            exec_id,
            previous=previous,
            run_reopened=True,
            previous_grading_snapshot=snap,
        )

    assert calls["count"] == 2
    undo_mock.assert_called_once()
    undo_args, undo_kwargs = undo_mock.call_args
    assert undo_args[0] == batch[hre.DISPATCH_HANDOFF_CHUNK_SIZE :]
    assert undo_args[1] == exec_id
    assert undo_kwargs["nothing_dispatched"] is False


def test_queue_evals_for_finished_calls_uses_bounded_bulk_update_batch_size():
    hre = _import_module()
    run_test_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    cfg_id = uuid.uuid4()
    call_id = uuid.uuid4()

    test_execution = SimpleNamespace(
        id=exec_id,
        run_test_id=run_test_id,
        status=hre.TestExecution.ExecutionStatus.COMPLETED,
    )
    eval_config = SimpleNamespace(
        id=cfg_id,
        run_test_id=run_test_id,
        mapping={"input": "transcript"},
        eval_template=SimpleNamespace(owner="user", name="custom_eval"),
    )
    fake_call = SimpleNamespace(
        id=call_id,
        call_metadata={hre.EVAL_COMPLETED_KEY: True, "eval_started": True},
        eval_outputs={},
        updated_at=None,
    )
    locked_exec = SimpleNamespace(id=exec_id, execution_metadata={})

    call_qs = MagicMock()
    call_qs.filter.return_value = call_qs
    call_qs.only.return_value = call_qs
    call_qs.order_by.return_value = [fake_call]

    exec_qs = MagicMock()
    exec_qs.only.return_value = exec_qs
    exec_qs.get.return_value = locked_exec
    exec_qs.filter.return_value = exec_qs
    exec_qs.update.return_value = 1

    bulk_mock = MagicMock()
    with (
        patch.object(hre.transaction, "atomic", return_value=nullcontext()),
        patch.object(
            hre.timezone,
            "now",
            return_value=__import__("datetime").datetime(
                2026, 12, 18, tzinfo=__import__("datetime").timezone.utc
            ),
        ),
        patch.object(hre.transaction, "on_commit", side_effect=lambda fn, **kw: None),
        patch.object(
            hre.CallExecution,
            "objects",
            SimpleNamespace(
                select_for_update=lambda *a, **kw: call_qs, bulk_update=bulk_mock
            ),
        ),
        patch.object(
            hre.TestExecution,
            "objects",
            SimpleNamespace(select_for_update=lambda: exec_qs, filter=exec_qs.filter),
        ),
        patch.dict(
            sys.modules,
            {
                "simulate.services.harness_evals": SimpleNamespace(
                    regrade_mapping=lambda cfg: {"k": "v"},
                    live_eval_config_ids=lambda rt_id: {str(cfg_id)},
                    runnable_eval_config_ids=lambda rt_id: {str(cfg_id)},
                ),
                "simulate.services.eval_result_store": SimpleNamespace(
                    keep_replaced_verdicts=lambda rows: None,
                    replaced_verdict_rows=lambda *a, **kw: [],
                ),
                "simulate.services.scoring_status": SimpleNamespace(
                    scoring_due=lambda *a, **kw: False,
                    scoring_input_from_call=lambda call: call,
                ),
            },
        ),
    ):
        counts = hre.queue_evals_for_finished_calls(
            test_execution, [eval_config], keep_replaced=False
        )

    assert counts[str(cfg_id)]["queued"] == 1
    bulk_mock.assert_called_once()
    assert bulk_mock.call_args.kwargs.get("batch_size") == hre.EVAL_STAMP_BATCH_SIZE
