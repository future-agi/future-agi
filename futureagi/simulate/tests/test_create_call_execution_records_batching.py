"""Batched DB prefetch, chunked bulk_create, and idempotent retry tests."""

from __future__ import annotations

import asyncio
import sys
import types
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from simulate.temporal.activities import test_execution as te_mod


class _AsyncIter:
    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        self._idx = 0
        return self

    async def __anext__(self):
        if self._idx >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._idx]
        self._idx += 1
        return item


class _FakeHeartbeater:
    def __init__(self):
        self.details = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _build_harness(row_ids, cells_by_row=None, *, fail_on_chunk=None):
    """Build an in-memory ORM harness capturing batched reads and bulk_create chunks."""
    scenario_id = uuid.uuid4()
    test_exec_id = uuid.uuid4()
    run_test_id = uuid.uuid4()
    org_id = uuid.uuid4()

    cells_by_row = cells_by_row or {}
    existing_rows = set(row_ids)

    row_filter_chunks: list[list[str]] = []
    cell_filter_chunks: list[list[str]] = []
    call_bulk_chunks: list[tuple[int, int | None]] = []
    create_bulk_chunks: list[tuple[int, int | None]] = []
    stored_calls: list[Any] = []
    stored_creates: list[Any] = []
    heartbeats: list[tuple] = []
    warnings: list[str] = []

    ordered_dataset_rows = list(row_ids)
    dataset_stream_calls: list[dict[str, Any]] = []

    class _RowStreamIter(_AsyncIter):
        def aiterator(self):
            return self

    class _RowQS:
        def __init__(self, ids, *, is_stream=False):
            self._ids = ids
            self._is_stream = is_stream

        def order_by(self, *_fields):
            return self

        def values_list(self, field, flat=False):
            if self._is_stream:
                return _RowStreamIter(self._ids)
            return _AsyncIter([r for r in self._ids if r in existing_rows])

    class _RowManager:
        async def aget(self, **kwargs):
            raise AssertionError("Row.objects.aget must not be called per row")

        def filter(self, **kwargs):
            if "id__in" in kwargs:
                ids = list(kwargs["id__in"])
                row_filter_chunks.append(ids)
                return _RowQS(ids)
            if "dataset_id" in kwargs:
                dataset_stream_calls.append(dict(kwargs))
                return _RowQS(ordered_dataset_rows, is_stream=True)
            ids = list(kwargs.get("id__in", ()))
            row_filter_chunks.append(ids)
            return _RowQS(ids)

    class _FakeRow:
        objects = _RowManager()

        class DoesNotExist(Exception):
            pass

    class _CellQS:
        def __init__(self, ids):
            self._ids = ids

        def values_list(self, *fields):
            rows = []
            for r in self._ids:
                for col_name, val in cells_by_row.get(r, []):
                    rows.append((r, col_name, val))
            return _AsyncIter(rows)

    class _CellManager:
        def filter(self, **kwargs):
            if "row_id" in kwargs:
                raise AssertionError("Cell.objects.filter(row_id=...) is N+1")
            ids = list(kwargs.get("row_id__in", ()))
            cell_filter_chunks.append(ids)
            return _CellQS(ids)

    class _FakeCell:
        objects = _CellManager()

    class _FakeCallExecution:
        class CallStatus:
            PENDING = "pending"

        def __init__(self, **kwargs):
            self.id = kwargs.get("id") or uuid.uuid4()
            self.test_execution = kwargs.get("test_execution")
            self.scenario = kwargs.get("scenario")
            self.scenario_id = self.scenario.id if self.scenario else None
            self.row_id = kwargs.get("row_id")
            self.phone_number = kwargs.get("phone_number")
            self.status = kwargs.get("status")
            self.call_metadata = kwargs.get("call_metadata")
            self.agent_version = kwargs.get("agent_version")

    class _CallManager:
        def filter(self, **kwargs):
            te_id = str(kwargs.get("test_execution_id"))
            matched = [c for c in stored_calls if str(c.test_execution.id) == te_id]
            return SimpleNamespace(
                values_list=lambda *fields: _AsyncIter(
                    [(c.id, c.scenario_id, c.row_id) for c in matched]
                )
            )

        async def acreate(self, **kwargs):
            raise AssertionError("CallExecution.objects.acreate must not be called")

        def bulk_create(self, objs, batch_size=None):
            call_bulk_chunks.append((len(objs), batch_size))
            if fail_on_chunk is not None and len(call_bulk_chunks) == fail_on_chunk:
                raise RuntimeError("simulated transient chunk failure")
            stored_calls.extend(objs)
            return objs

    _FakeCallExecution.objects = _CallManager()

    class _FakeCreateCallExecution:
        class CallStatus:
            ONGOING = "ongoing"

        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    class _CreateCallManager:
        def filter(self, **kwargs):
            matched_ids = [
                getattr(c, "call_execution_id", None)
                or (c.call_execution.id if getattr(c, "call_execution", None) else None)
                for c in stored_creates
            ]
            return SimpleNamespace(
                values_list=lambda *fields, **kw: _AsyncIter(
                    [cid for cid in matched_ids if cid is not None]
                )
            )

        async def acreate(self, **kwargs):
            raise AssertionError(
                "CreateCallExecution.objects.acreate must not be called"
            )

        def bulk_create(self, objs, batch_size=None):
            create_bulk_chunks.append((len(objs), batch_size))
            stored_creates.extend(objs)
            return objs

    _FakeCreateCallExecution.objects = _CreateCallManager()

    scenario_obj = SimpleNamespace(
        id=scenario_id,
        name="Voice Scenario",
        simulator_agent=None,
        dataset_id=uuid.uuid4(),
    )

    class _ScenarioManager:
        def filter(self, *args, **kwargs):
            return SimpleNamespace(select_related=lambda *a: _AsyncIter([scenario_obj]))

    class _FakeScenarios:
        objects = _ScenarioManager()

    saved_totals: list[int] = []

    class _FakeTestExecutionObj:
        def __init__(self):
            self.id = test_exec_id
            self.run_test_id = run_test_id
            self.run_test = SimpleNamespace(
                id=run_test_id,
                organization_id=org_id,
                workspace_id=uuid.uuid4(),
            )
            self.agent_definition_id = uuid.uuid4()
            self.agent_version = SimpleNamespace(
                configuration_snapshot={"contact_number": "+15550100", "inbound": True}
            )
            self.total_calls = 0

        async def asave(self, update_fields=None):
            saved_totals.append(self.total_calls)

    te_obj = _FakeTestExecutionObj()

    class _FakeTestExecution:
        class _Mgr:
            def select_related(self, *a):
                async def aget(id):
                    return te_obj

                return SimpleNamespace(aget=aget)

        objects = _Mgr()

    modules = {
        "model_hub.models.develop_dataset": SimpleNamespace(
            Cell=_FakeCell, Row=_FakeRow
        ),
        "simulate.models": SimpleNamespace(Scenarios=_FakeScenarios),
        "simulate.models.run_test": SimpleNamespace(
            CreateCallExecution=_FakeCreateCallExecution
        ),
        "simulate.models.scenarios": SimpleNamespace(
            run_test_scenario_scope=lambda rt: {}
        ),
        "simulate.models.test_execution": SimpleNamespace(
            CallExecution=_FakeCallExecution,
            TestExecution=_FakeTestExecution,
        ),
        "tfc.settings.settings": SimpleNamespace(VAPI_INDIAN_PHONE_NUMBER_ID=""),
        "tfc.temporal.common.heartbeat": SimpleNamespace(Heartbeater=_FakeHeartbeater),
    }

    state = SimpleNamespace(
        scenario_id=scenario_id,
        test_exec_id=test_exec_id,
        te_obj=te_obj,
        dataset_stream_calls=dataset_stream_calls,
        row_filter_chunks=row_filter_chunks,
        cell_filter_chunks=cell_filter_chunks,
        call_bulk_chunks=call_bulk_chunks,
        create_bulk_chunks=create_bulk_chunks,
        stored_calls=stored_calls,
        stored_creates=stored_creates,
        saved_totals=saved_totals,
        heartbeats=heartbeats,
        warnings=warnings,
        modules=modules,
    )
    return state


def _run_activity(
    state,
    scenario_rows,
    *,
    bounded: bool = False,
    row_count: int | None = None,
    return_call_ids: bool = True,
):
    fake_logger = SimpleNamespace(
        info=lambda *a, **kw: None,
        debug=lambda *a, **kw: None,
        warning=lambda msg, *a, **kw: state.warnings.append(str(msg)),
        error=lambda *a, **kw: None,
        exception=lambda *a, **kw: None,
    )
    scenario_entry: dict[str, Any] = {
        "id": str(state.scenario_id),
        "row_ids": scenario_rows,
    }
    if row_count is not None:
        scenario_entry["row_count"] = row_count
    inp = SimpleNamespace(
        test_execution_id=str(state.test_exec_id),
        scenarios=[scenario_entry],
        return_call_ids=return_call_ids,
    )
    patched_mods = {}
    for name, obj in state.modules.items():
        mod = types.ModuleType(name)
        for attr, val in vars(obj).items():
            setattr(mod, attr, val)
        patched_mods[name] = mod

    with (
        patch.dict(sys.modules, patched_mods),
        patch.object(te_mod, "close_old_connections"),
        patch.object(te_mod.transaction, "atomic", side_effect=lambda: nullcontext()),
        patch.object(te_mod.activity, "logger", fake_logger),
        patch.object(te_mod.activity, "in_activity", return_value=True, create=True),
        patch.object(
            te_mod.activity,
            "heartbeat",
            side_effect=lambda *a: state.heartbeats.append(a),
            create=True,
        ),
    ):
        fn = (
            te_mod.create_call_execution_records_bounded
            if bounded
            else te_mod.create_call_execution_records
        )
        return asyncio.run(fn(inp))


def test_prefetches_rows_and_cells_in_batched_queries_not_per_row():
    row_ids = [str(uuid.uuid4()) for _ in range(1200)]
    cells = {row_ids[0]: [("persona", '{"language": "en"}'), ("topic", "billing")]}
    state = _build_harness(row_ids, cells_by_row=cells)

    result = _run_activity(state, row_ids)

    assert result.error is None
    assert [len(c) for c in state.row_filter_chunks] == [500, 500, 200]
    assert [len(c) for c in state.cell_filter_chunks] == [500, 500, 200]
    first_call = state.stored_calls[0]
    assert first_call.call_metadata["row_data"] == {
        "persona": {"language": "en"},
        "topic": "billing",
    }


def test_bulk_creates_call_and_create_call_records_in_500_row_chunks_with_heartbeats():
    row_ids = [str(uuid.uuid4()) for _ in range(1200)]
    state = _build_harness(row_ids)

    result = _run_activity(state, row_ids)

    assert result.error is None
    assert result.total_created == 1200
    assert len(result.call_ids) == 1200
    assert state.call_bulk_chunks == [(500, 500), (500, 500), (200, 500)]
    assert state.create_bulk_chunks == [(500, 500), (500, 500), (200, 500)]
    assert state.heartbeats == [
        ("creating_records", 500, 1200),
        ("creating_records", 1000, 1200),
        ("creating_records", 1200, 1200),
    ]
    assert state.saved_totals == [1200]


def test_idempotent_retry_skips_existing_calls_and_creates_zero_duplicates():
    row_ids = [str(uuid.uuid4()) for _ in range(700)]
    # First attempt commits chunk 1 (500 rows) then fails on chunk 2 (200 rows);
    # the persistence error must propagate so Temporal retries the activity.
    state = _build_harness(row_ids, fail_on_chunk=2)
    with pytest.raises(RuntimeError, match="simulated transient chunk failure"):
        _run_activity(state, row_ids)
    assert len(state.stored_calls) == 500

    # Temporal retry resumes: skips the 500 existing rows and inserts only the
    # 200 remaining.
    second = _run_activity(state, row_ids)
    assert second.error is None
    assert second.total_created == 700
    assert len(state.stored_calls) == 700
    assert len(state.stored_creates) == 700
    assert state.call_bulk_chunks[-1] == (200, 500)

    # Full second retry creates zero additional records and returns exact 1x call IDs.
    third = _run_activity(state, row_ids)
    assert third.error is None
    assert third.total_created == 700
    assert third.call_ids == second.call_ids
    assert len(state.stored_calls) == 700
    assert len(state.stored_creates) == 700


def test_scenario_without_row_ids_is_idempotent_on_retry():
    state = _build_harness([])

    first = _run_activity(state, [])
    second = _run_activity(state, [])

    assert first.error is None
    assert second.error is None
    assert first.total_created == 1
    assert second.total_created == 1
    assert second.call_ids == first.call_ids
    assert len(state.stored_calls) == 1
    assert len(state.stored_creates) == 1


def test_missing_row_logs_warning_and_still_creates_call_with_empty_row_data():
    present_id = str(uuid.uuid4())
    missing_id = str(uuid.uuid4())
    state = _build_harness(
        [present_id],
        cells_by_row={present_id: [("persona", "not-json-or-dict")]},
    )

    result = _run_activity(state, [present_id, missing_id])

    assert result.error is None
    assert result.total_created == 2
    assert any(missing_id in w for w in state.warnings)
    by_row = {c.row_id: c for c in state.stored_calls}
    assert by_row[present_id].call_metadata["row_data"] == {
        "persona": "not-json-or-dict"
    }
    assert by_row[missing_id].call_metadata["row_data"] == {}


def test_mid_loop_chunk_failure_propagates_and_retry_recovers_all_calls():
    row_ids = [str(uuid.uuid4()) for _ in range(700)]
    # Chunk 1 fails during the in-loop 500-row flush; error must propagate
    # out of the activity so Temporal's DB_RETRY_POLICY retries it.
    state = _build_harness(row_ids, fail_on_chunk=1)

    with pytest.raises(RuntimeError, match="simulated transient chunk failure"):
        _run_activity(state, row_ids)

    assert len(state.stored_calls) == 0
    assert len(state.stored_creates) == 0

    # Temporal retry persists all 700 calls cleanly across [500, 200] chunks.
    second = _run_activity(state, row_ids)

    assert second.error is None
    assert second.total_created == 700
    assert len(second.call_ids) == 700
    assert len(state.stored_calls) == 700
    assert len(state.stored_creates) == 700


def test_existing_call_without_create_call_execution_backfills_create_record():
    """An existing CallExecution lacking a CreateCallExecution gets its CreateCallExecution row."""
    state = _build_harness([])
    existing_call = SimpleNamespace(
        id=uuid.uuid4(),
        test_execution=state.te_obj,
        scenario_id=state.scenario_id,
        row_id=None,
    )
    state.stored_calls.append(existing_call)

    out = _run_activity(state, [])

    assert out.error is None
    assert out.call_ids == [str(existing_call.id)]
    assert len(state.stored_calls) == 1
    assert len(state.stored_creates) == 1
    assert str(state.stored_creates[0].call_execution_id) == str(existing_call.id)


def test_missing_second_scenario_flushes_earlier_in_scope_scenario_before_error():
    """Earlier valid scenarios are flushed before an out-of-scope scenario raises."""
    state = _build_harness([])
    other_scenario_id = uuid.uuid4()

    orig_mgr = state.modules["simulate.models"].Scenarios.objects

    class _ScopedMgr:
        def filter(self, *args, **kwargs):
            return orig_mgr.filter(*args, **kwargs)

        def select_related(self, *args):
            async def _aget(*_a, **_kw):
                raise LookupError("Scenarios matching query does not exist.")

            return SimpleNamespace(aget=_aget)

    state.modules["simulate.models"].Scenarios.objects = _ScopedMgr()

    fake_logger = SimpleNamespace(
        info=lambda *a, **kw: None,
        debug=lambda *a, **kw: None,
        warning=lambda msg, *a, **kw: state.warnings.append(str(msg)),
        error=lambda *a, **kw: None,
        exception=lambda *a, **kw: None,
    )
    inp = SimpleNamespace(
        test_execution_id=str(state.test_exec_id),
        scenarios=[
            {"id": str(state.scenario_id), "row_ids": []},
            {"id": str(other_scenario_id), "row_ids": []},
        ],
    )
    with (
        patch.dict(sys.modules, state.modules),
        patch.object(te_mod, "close_old_connections"),
        patch.object(
            te_mod, "transaction", SimpleNamespace(atomic=lambda: nullcontext())
        ),
        patch.object(
            te_mod,
            "activity",
            SimpleNamespace(
                logger=fake_logger,
                heartbeat=lambda *args: state.heartbeats.append(args),
                in_activity=lambda: True,
            ),
        ),
    ):
        out = asyncio.run(te_mod.create_call_execution_records(inp))

    assert out.error is not None
    assert "does not exist" in out.error
    assert len(state.stored_calls) == 1
    assert state.stored_calls[0].scenario_id == state.scenario_id
    assert len(state.stored_creates) == 1


def test_bounded_activity_streams_dataset_rows_in_batched_chunks_without_returning_ids():
    """create_call_execution_records_bounded streams DB rows in 500-row chunks with empty call_ids."""
    row_ids = [str(uuid.uuid4()) for _ in range(700)]
    cells = {row_ids[0]: [("persona", '{"language": "es"}'), ("topic", "refund")]}
    state = _build_harness(row_ids, cells_by_row=cells)

    result = _run_activity(
        state,
        [],
        bounded=True,
        row_count=700,
        return_call_ids=False,
    )

    assert result.error is None
    assert result.call_ids == []
    assert result.total_created == 700
    assert len(state.dataset_stream_calls) == 1
    assert state.dataset_stream_calls[0]["deleted"] is False
    assert [len(c) for c in state.row_filter_chunks] == [500, 200]
    assert [len(c) for c in state.cell_filter_chunks] == [500, 200]
    assert state.call_bulk_chunks == [(500, 500), (200, 500)]
    assert state.create_bulk_chunks == [(500, 500), (200, 500)]
    assert state.heartbeats == [
        ("creating_records", 500, 700),
        ("creating_records", 700, 700),
    ]
    assert state.saved_totals == [700]
    assert state.stored_calls[0].call_metadata["row_data"] == {
        "persona": {"language": "es"},
        "topic": "refund",
    }


def test_bounded_streamed_chunk_failure_propagates_and_retries_idempotently():
    """Bounded streamed creation propagates chunk failure and retries without duplicates or ID payload."""
    row_ids = [str(uuid.uuid4()) for _ in range(700)]
    state = _build_harness(row_ids, fail_on_chunk=2)

    with pytest.raises(RuntimeError, match="simulated transient chunk failure"):
        _run_activity(
            state,
            [],
            bounded=True,
            row_count=700,
            return_call_ids=False,
        )

    assert len(state.stored_calls) == 500
    assert len(state.stored_creates) == 500

    # Retry streams again, skips the first 500 already-persisted calls (zero prefetch
    # queries for page 1), and creates only the remaining 200.
    state.row_filter_chunks.clear()
    state.cell_filter_chunks.clear()
    second = _run_activity(
        state,
        [],
        bounded=True,
        row_count=700,
        return_call_ids=False,
    )

    assert second.error is None
    assert second.call_ids == []
    assert second.total_created == 700
    assert [len(c) for c in state.row_filter_chunks] == [200]
    assert [len(c) for c in state.cell_filter_chunks] == [200]
    assert state.call_bulk_chunks[-1] == (200, 500)
    assert len(state.stored_calls) == 700
    assert len(state.stored_creates) == 700
    assert state.saved_totals == [700]

    # Full third retry creates zero additional records and still returns count-only output.
    third = _run_activity(
        state,
        [],
        bounded=True,
        row_count=700,
        return_call_ids=False,
    )

    assert third.error is None
    assert third.call_ids == []
    assert third.total_created == 700
    assert len(state.stored_calls) == 700
    assert len(state.stored_creates) == 700
