"""Unit tests for bounded concurrent chunk dispatch in evidence reproduction."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessJob, TestExecution
from simulate.services import evidence_reproduce as repro

pytestmark = pytest.mark.unit


class _InMemoryState:
    """Minimal in-memory harness mimicking ORM queries for advance_reproduce."""

    def __init__(self, num_cases: int, *, trials: int = 1) -> None:
        self.env = SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            agent_version_id=uuid.uuid4(),
            environment_version=SimpleNamespace(id=uuid.uuid4()),
            suite_version=SimpleNamespace(id=uuid.uuid4()),
        )
        self.imp = SimpleNamespace(
            id=uuid.uuid4(),
            environment=self.env,
            reproduce_trials=trials,
            check_suite_version=None,
            check_environment_version=None,
            created_by=None,
            refresh_from_db=lambda **_kw: None,
        )
        self.cases = [
            SimpleNamespace(
                id=uuid.uuid4(),
                evidence_import=self.imp,
                position=i,
                variant=0,
                proposal_object_key=f"drafts/case-{i}.json",
                scenario_key=f"sc-{i}",
                reproduction={"status": "pending", "trials": trials},
                updated_at=timezone.now(),
            )
            for i in range(num_cases)
        ]
        self.runs: list[SimpleNamespace] = []
        self.dispatched_run_ids: list[str] = []
        self.settled_chunk_indices: list[int] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        state = self

        imp_qs = MagicMock()
        imp_qs.select_related.return_value.first.return_value = state.imp
        monkeypatch.setattr(
            repro.EvidenceImport.no_workspace_objects,
            "filter",
            lambda **_kw: imp_qs,
        )

        def _case_filter(**kw):
            qs = MagicMock()
            if "id__in" in kw:
                target_ids = set(kw["id__in"])

                def _update(**upd):
                    for c in state.cases:
                        if c.id in target_ids:
                            for k, v in upd.items():
                                setattr(c, k, v)
                    return len(target_ids)

                qs.update.side_effect = _update
            else:
                qs.order_by.return_value = list(state.cases)
            return qs

        monkeypatch.setattr(
            repro.EvidenceImportCase.no_workspace_objects,
            "filter",
            _case_filter,
        )
        monkeypatch.setattr(
            repro.EvidenceImportCase.no_workspace_objects,
            "bulk_update",
            lambda _objs, _fields: None,
        )

        def _run_filter(**_kw):
            qs = MagicMock()
            qs.select_related.return_value.order_by.return_value = sorted(
                state.runs, key=lambda r: r.chunk_index
            )
            return qs

        monkeypatch.setattr(
            repro.EvidenceReproduceRun.no_workspace_objects,
            "filter",
            _run_filter,
        )

        monkeypatch.setattr(repro, "require_harness_call_usage", lambda _env: None)
        monkeypatch.setattr(
            repro,
            "_build_private_versions",
            lambda _env, _imp, _cases: (
                SimpleNamespace(id=uuid.uuid4()),
                SimpleNamespace(id=uuid.uuid4()),
            ),
        )

        def _create_run(
            _env,
            *,
            scenario_keys,
            trials,
            idempotency_key,
            picks,
            for_agent_fix,
            reproduce_import,
            reproduce_chunk_index,
            reproduce_case_ids,
        ):
            run_id = uuid.uuid4()
            run_obj = SimpleNamespace(
                id=run_id,
                state=HostedHarnessJob.State.QUEUED,
                test_execution_id=None,
                test_execution=None,
                payload={},
            )
            repro_run = SimpleNamespace(
                id=uuid.uuid4(),
                evidence_import=reproduce_import,
                chunk_index=reproduce_chunk_index,
                case_ids=list(reproduce_case_ids),
                run=run_obj,
                run_id=run_id,
                created_at=timezone.now(),
            )
            state.runs.append(repro_run)
            return run_obj, True

        monkeypatch.setattr(repro, "create_selected_harness_run", _create_run)

        def _dispatch(run_obj):
            state.dispatched_run_ids.append(str(run_obj.id))
            run_obj.state = HostedHarnessJob.State.RUNNING

        monkeypatch.setattr(repro, "_dispatch_run", _dispatch)

        def _settle(repro_run, cases_by_id, trials):
            state.settled_chunk_indices.append(repro_run.chunk_index)
            for cid in repro_run.case_ids:
                if cid in cases_by_id:
                    cases_by_id[cid].reproduction = {
                        "status": "reproduced",
                        "trials": trials,
                        "run_id": str(repro_run.run_id),
                    }

        monkeypatch.setattr(repro, "_settle_chunk", _settle)


def test_max_concurrent_chunks_defaults_to_two_and_clamps_invalid_settings(settings):
    if hasattr(settings, "EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS"):
        delattr(settings, "EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS")
    assert repro._max_concurrent_chunks() == 2

    settings.EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS = 4
    assert repro._max_concurrent_chunks() == 4

    settings.EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS = 0
    assert repro._max_concurrent_chunks() == 1

    settings.EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS = -5
    assert repro._max_concurrent_chunks() == 1

    settings.EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS = "not-a-number"
    assert repro._max_concurrent_chunks() == 2


def test_launch_reproduce_chunks_caps_initial_dispatch_at_max_concurrent_chunks(
    monkeypatch, settings
):
    settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 1
    settings.EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS = 2
    state = _InMemoryState(num_cases=4, trials=1)
    state.install(monkeypatch)

    done = repro.advance_reproduce(str(state.imp.id))

    assert done is False
    assert [rr.chunk_index for rr in state.runs] == [0, 1]
    assert len(state.dispatched_run_ids) == 2
    assert state.cases[0].reproduction["status"] == "running"
    assert state.cases[1].reproduction["status"] == "running"
    assert state.cases[2].reproduction["status"] == "pending"
    assert state.cases[3].reproduction["status"] == "pending"


def test_advance_reproduce_dispatches_next_wave_as_active_chunks_settle_until_done(
    monkeypatch, settings
):
    settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 1
    settings.EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS = 2
    state = _InMemoryState(num_cases=4, trials=1)
    state.install(monkeypatch)

    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert [rr.chunk_index for rr in state.runs] == [0, 1]

    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert [rr.chunk_index for rr in state.runs] == [0, 1]

    state.runs[0].run.state = HostedHarnessJob.State.COMPLETED
    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert state.settled_chunk_indices == [0]
    assert [rr.chunk_index for rr in state.runs] == [0, 1, 2]
    assert state.cases[3].reproduction["status"] == "pending"

    state.runs[1].run.state = HostedHarnessJob.State.COMPLETED
    state.runs[2].run.state = HostedHarnessJob.State.COMPLETED
    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert state.settled_chunk_indices == [0, 1, 2]
    assert [rr.chunk_index for rr in state.runs] == [0, 1, 2, 3]

    state.runs[3].run.state = HostedHarnessJob.State.COMPLETED
    assert repro.advance_reproduce(str(state.imp.id)) is True
    assert state.settled_chunk_indices == [0, 1, 2, 3]
    assert all(c.reproduction["status"] == "reproduced" for c in state.cases)


def test_advance_reproduce_holds_slots_while_test_execution_is_evaluating(
    monkeypatch, settings
):
    settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 1
    settings.EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS = 2
    state = _InMemoryState(num_cases=3, trials=1)
    state.install(monkeypatch)

    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert [rr.chunk_index for rr in state.runs] == [0, 1]

    state.runs[0].run.state = HostedHarnessJob.State.COMPLETED
    state.runs[0].run.test_execution_id = uuid.uuid4()
    state.runs[0].run.test_execution = SimpleNamespace(
        status=TestExecution.ExecutionStatus.RUNNING
    )
    state.runs[0].created_at = timezone.now() - timedelta(minutes=1)
    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert state.settled_chunk_indices == []
    assert [rr.chunk_index for rr in state.runs] == [0, 1]

    state.runs[0].run.test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert state.settled_chunk_indices == [0]
    assert [rr.chunk_index for rr in state.runs] == [0, 1, 2]


def test_dispatch_failure_after_create_still_counts_toward_concurrency_cap(
    monkeypatch, settings
):
    settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 1
    settings.EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS = 2
    state = _InMemoryState(num_cases=3, trials=1)
    state.install(monkeypatch)

    dispatch_calls = 0

    def _flaky_dispatch(run):
        nonlocal dispatch_calls
        dispatch_calls += 1
        if dispatch_calls == 1:
            raise RuntimeError("broker unavailable")
        state.dispatched_run_ids.append(str(run.id))
        run.state = HostedHarnessJob.State.RUNNING

    monkeypatch.setattr(repro, "_dispatch_run", _flaky_dispatch)

    # Tick 1: chunk 0 is created (QUEUED) then dispatch raises -> case marked failed;
    # chunk 1 is created and dispatched (RUNNING). Cap of 2 holds chunk 2 pending.
    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert [rr.chunk_index for rr in state.runs] == [0, 1]
    assert state.runs[0].run.state == HostedHarnessJob.State.QUEUED
    assert state.cases[0].reproduction["status"] == "failed"
    assert state.cases[1].reproduction["status"] == "running"
    assert state.cases[2].reproduction["status"] == "pending"

    # Tick 2: chunk 0 is still non-terminal even though its case is failed; it must
    # still occupy a concurrency slot so chunk 2 is NOT launched yet.
    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert [rr.chunk_index for rr in state.runs] == [0, 1]
    assert state.cases[2].reproduction["status"] == "pending"

    # Tick 3: once chunk 0 reaches a terminal state, one slot opens and chunk 2 launches.
    state.runs[0].run.state = HostedHarnessJob.State.COMPLETED
    assert repro.advance_reproduce(str(state.imp.id)) is False
    assert [rr.chunk_index for rr in state.runs] == [0, 1, 2]
