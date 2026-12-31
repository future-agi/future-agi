"""Unit tests ensuring start_drafting caps synchronous batch chaining to one batch per request."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services import evidence_drafts


@pytest.mark.unit
def test_start_next_batch_stops_after_one_batch_when_max_batches_is_one() -> None:
    import_id = uuid.uuid4()
    env_id = uuid.uuid4()
    case_1 = SimpleNamespace(
        id=uuid.uuid4(), status="queued", parts=[], variant=0, source_id="s1"
    )

    cases_qs = MagicMock()
    cases_qs.filter.return_value.order_by.return_value.__getitem__.return_value = [
        case_1
    ]
    cases_qs.select_for_update.return_value.filter.return_value.order_by.return_value = [
        case_1
    ]
    cases_qs.select_for_update.return_value.filter.return_value.exclude.return_value = []
    cases_qs.filter.return_value.exists.return_value = True

    imp = SimpleNamespace(
        id=import_id,
        environment_id=env_id,
        drafting_job_id=None,
        drafting_stopped_at=None,
        starting_data="ready",
        cases=cases_qs,
    )
    imp_qs = MagicMock()
    imp_qs.filter.return_value.select_related.return_value.first.return_value = imp
    imp_qs.select_for_update.return_value.select_related.return_value.get.return_value = imp

    @contextmanager
    def _fake_atomic():
        yield

    on_commit_callbacks: list = []
    read_calls = 0

    def _counting_read_batch_evidence(*_a, **_kw):
        nonlocal read_calls
        read_calls += 1
        return {}

    scheduled_continuations: list[str] = []

    def _mark_duplicate(_locked, batch_cases, *_a, **_kw) -> None:
        for batch_case in batch_cases:
            batch_case.status = "duplicate"

    with (
        patch.object(evidence_drafts.transaction, "atomic", _fake_atomic),
        patch.object(
            evidence_drafts.transaction,
            "on_commit",
            side_effect=lambda fn: on_commit_callbacks.append(fn),
        ),
        patch(
            "simulate.services.evidence_drafts.EvidenceImport",
            SimpleNamespace(
                no_workspace_objects=imp_qs,
                StartingData=SimpleNamespace(BLOCKED="blocked"),
            ),
        ),
        patch(
            "simulate.services.evidence_drafts.EvidenceImportCase",
            SimpleNamespace(Status=SimpleNamespace(QUEUED="queued")),
        ),
        patch.object(
            evidence_drafts,
            "read_batch_evidence",
            side_effect=_counting_read_batch_evidence,
        ),
        patch.object(evidence_drafts, "_block"),
        patch.object(
            evidence_drafts,
            "_schedule_next_batch_continuation",
            side_effect=lambda iid: scheduled_continuations.append(iid),
        ),
        patch(
            "simulate.services.evidence_import.require_import_production_scenarios_allowed"
        ),
        patch("simulate.services.evidence_import.lock_import_environment"),
        patch(
            "simulate.services.evidence_import.read_batch",
            side_effect=_mark_duplicate,
        ),
        patch.object(evidence_drafts, "schedule_import_update") as import_update,
    ):
        result = evidence_drafts.start_next_batch(str(import_id), max_batches=1)
        assert len(on_commit_callbacks) == 1
        on_commit_callbacks[0]()

    assert result is None
    assert read_calls == 1
    assert scheduled_continuations == [str(import_id)]
    import_update.assert_called_once_with(import_id, evidence_import=imp)


@pytest.mark.unit
def test_start_drafting_passes_max_batches_one_to_start_next_batch() -> None:
    import_id = uuid.uuid4()
    org_id = uuid.uuid4()
    case_1 = SimpleNamespace(id=uuid.uuid4(), status="pending", shows="")

    waiting_qs = MagicMock()
    waiting_qs.order_by.return_value = [case_1]
    cases_mgr = MagicMock()
    cases_mgr.filter.return_value = waiting_qs
    cases_mgr.filter.return_value.exists.return_value = False

    locked = SimpleNamespace(
        id=import_id,
        organization_id=org_id,
        environment=SimpleNamespace(id=uuid.uuid4()),
        drafting_job_id=None,
        source_kind="observe",
        goal="failures",
        cases=cases_mgr,
        save=MagicMock(),
    )
    imp_qs = MagicMock()
    imp_qs.select_related.return_value.filter.return_value.first.return_value = locked
    imp_qs.select_for_update.return_value.select_related.return_value.get.return_value = locked

    @contextmanager
    def _fake_atomic():
        yield

    with (
        patch.object(evidence_drafts.transaction, "atomic", _fake_atomic),
        patch(
            "simulate.services.evidence_drafts.EvidenceImport",
            SimpleNamespace(
                no_workspace_objects=imp_qs,
                SourceKind=SimpleNamespace(DATASET="dataset"),
            ),
        ),
        patch(
            "simulate.services.evidence_drafts.EvidenceImportCase",
            SimpleNamespace(
                objects=MagicMock(),
                Status=SimpleNamespace(PENDING="pending", QUEUED="queued"),
            ),
        ),
        patch("simulate.services.evidence_drafts.require_harness_authoring"),
        patch(
            "simulate.services.evidence_import.require_import_production_scenarios_allowed"
        ),
        patch.object(evidence_drafts.drafts, "drafts_apply", return_value=True),
        patch.object(
            evidence_drafts, "start_next_batch", return_value=None
        ) as mock_next,
    ):
        evidence_drafts.start_drafting(
            SimpleNamespace(id=import_id, organization_id=org_id),
            None,
            user=SimpleNamespace(id=uuid.uuid4()),
            endpoint_base_url="https://api.example.com",
        )

    mock_next.assert_called_once()
    assert mock_next.call_args.kwargs.get("max_batches") == 1


@pytest.mark.unit
def test_blocked_starting_data_only_blocks_current_batch_and_schedules_continuation() -> (
    None
):
    import_id = uuid.uuid4()
    env_id = uuid.uuid4()
    case_1 = SimpleNamespace(
        id=uuid.uuid4(), status="queued", parts=[], variant=0, source_id="s1"
    )

    cases_qs = MagicMock()
    cases_qs.filter.return_value.order_by.return_value.__getitem__.return_value = [
        case_1
    ]
    cases_qs.select_for_update.return_value.filter.return_value.order_by.return_value = [
        case_1
    ]
    cases_qs.select_for_update.return_value.filter.return_value.exclude.return_value = []
    cases_qs.filter.return_value.exists.return_value = True

    imp = SimpleNamespace(
        id=import_id,
        environment_id=env_id,
        drafting_job_id=None,
        drafting_stopped_at=None,
        starting_data="blocked",
        cases=cases_qs,
    )
    imp_qs = MagicMock()
    imp_qs.filter.return_value.select_related.return_value.first.return_value = imp
    imp_qs.select_for_update.return_value.select_related.return_value.get.return_value = imp

    @contextmanager
    def _fake_atomic():
        yield

    on_commit_callbacks: list = []
    scheduled_continuations: list[str] = []

    with (
        patch.object(evidence_drafts.transaction, "atomic", _fake_atomic),
        patch.object(
            evidence_drafts.transaction,
            "on_commit",
            side_effect=lambda fn: on_commit_callbacks.append(fn),
        ),
        patch(
            "simulate.services.evidence_drafts.EvidenceImport",
            SimpleNamespace(
                no_workspace_objects=imp_qs,
                StartingData=SimpleNamespace(BLOCKED="blocked"),
            ),
        ),
        patch(
            "simulate.services.evidence_drafts.EvidenceImportCase",
            SimpleNamespace(Status=SimpleNamespace(QUEUED="queued")),
        ),
        patch.object(evidence_drafts, "read_batch_evidence", return_value={}),
        patch.object(evidence_drafts, "_block") as mock_block,
        patch.object(
            evidence_drafts,
            "_schedule_next_batch_continuation",
            side_effect=lambda iid: scheduled_continuations.append(iid),
        ),
        patch(
            "simulate.services.evidence_import.require_import_production_scenarios_allowed"
        ),
        patch("simulate.services.evidence_import.lock_import_environment"),
        patch("simulate.services.evidence_import.read_batch"),
    ):
        result = evidence_drafts.start_next_batch(str(import_id), max_batches=1)
        assert len(on_commit_callbacks) == 1
        on_commit_callbacks[0]()

    assert result is None
    mock_block.assert_called_once_with([case_1], evidence_drafts.NO_STARTING_STATE)
    assert scheduled_continuations == [str(import_id)]


@pytest.mark.unit
def test_schedule_next_batch_continuation_uses_deduped_per_import_task() -> None:
    import_id = str(uuid.uuid4())
    with patch("simulate.tasks.evidence_drafts.schedule_next_batch") as mock_schedule:
        evidence_drafts._schedule_next_batch_continuation(import_id)
    mock_schedule.assert_called_once_with(import_id)
