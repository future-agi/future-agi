"""Tests for evidence reproduce job cancellation and in-flight verdict cleanup."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.selectors import evidence_review as rev
from simulate.services import evidence_import as ei
from simulate.services import evidence_reproduce as er


def test_advance_reproduce_cancels_active_runs_when_import_deleted() -> None:
    active_run = SimpleNamespace(
        run_id="run-deleted-1",
        run=SimpleNamespace(
            id="run-deleted-1", state=er.HostedHarnessJob.State.RUNNING
        ),
    )

    qs_import = MagicMock()
    qs_import.select_related.return_value = qs_import
    qs_import.filter.return_value = qs_import
    qs_import.first.return_value = None

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = [active_run]

    import_model = SimpleNamespace(
        Status=er.EvidenceImport.Status, no_workspace_objects=qs_import
    )
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
        patch.object(er, "_cancel_run_safe") as cancel_mock,
    ):
        er.advance_reproduce("imp-deleted")

    cancel_mock.assert_called_once_with(str(active_run.run.id))


def test_advance_reproduce_cancels_active_runs_when_no_drafted_cases_remain() -> None:
    imp = SimpleNamespace(id="imp-1", reproduce_trials=2)
    active_run = SimpleNamespace(
        run_id="run-orphan-1",
        run=SimpleNamespace(id="run-orphan-1", state=er.HostedHarnessJob.State.RUNNING),
    )

    qs_import = MagicMock()
    qs_import.select_related.return_value = qs_import
    qs_import.filter.return_value = qs_import
    qs_import.first.return_value = imp

    qs_cases = MagicMock()
    qs_cases.filter.return_value = qs_cases
    qs_cases.order_by.return_value = []

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = [active_run]

    import_model = SimpleNamespace(
        Status=er.EvidenceImport.Status, no_workspace_objects=qs_import
    )
    case_model = SimpleNamespace(
        Status=er.EvidenceImportCase.Status, no_workspace_objects=qs_cases
    )
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceImportCase", case_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
        patch.object(er, "_cancel_run_safe") as cancel_mock,
    ):
        er.advance_reproduce("imp-1")

    cancel_mock.assert_called_once_with(str(active_run.run.id))


def test_advance_reproduce_cancels_chunk_run_when_all_chunk_cases_left_drafted() -> (
    None
):
    imp = SimpleNamespace(id="imp-1", reproduce_trials=1)
    kept_case = SimpleNamespace(
        id="case-kept",
        proposal_object_key="obj/kept",
        scenario_key="scen-kept",
        reproduction={"status": "reproduced"},
    )
    orphaned_chunk = SimpleNamespace(
        chunk_index=0,
        case_ids=["case-added-earlier"],
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
        run=SimpleNamespace(
            id="run-chunk-0",
            state=er.HostedHarnessJob.State.QUEUED,
            test_execution_id=None,
            test_execution=None,
        ),
    )

    qs_import = MagicMock()
    qs_import.select_related.return_value = qs_import
    qs_import.filter.return_value = qs_import
    qs_import.first.return_value = imp

    qs_cases = MagicMock()
    qs_cases.filter.return_value = qs_cases
    qs_cases.order_by.return_value = [kept_case]

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = qs_runs
    qs_runs.order_by.return_value = [orphaned_chunk]

    import_model = SimpleNamespace(
        Status=er.EvidenceImport.Status, no_workspace_objects=qs_import
    )
    case_model = SimpleNamespace(
        Status=er.EvidenceImportCase.Status, no_workspace_objects=qs_cases
    )
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceImportCase", case_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
        patch.object(er, "_cancel_run_safe") as cancel_mock,
        patch.object(er, "_launch_reproduce_chunks") as launch_mock,
    ):
        done = er.advance_reproduce("imp-1")

    cancel_mock.assert_called_once_with(str(orphaned_chunk.run.id))
    launch_mock.assert_not_called()
    assert done is True


def test_advance_reproduce_relaunches_canceled_chunk_when_rejected_case_restored() -> (
    None
):
    imp = SimpleNamespace(id="imp-1", reproduce_trials=1)
    restored_case = SimpleNamespace(
        id="case-restored",
        proposal_object_key="obj/restored",
        scenario_key="scen-restored",
        reproduction=None,
    )
    canceled_chunk = SimpleNamespace(
        chunk_index=0,
        case_ids=["case-restored"],
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
        delete=MagicMock(),
        run=SimpleNamespace(
            id="run-canceled-0",
            state=er.HostedHarnessJob.State.CANCELED,
            test_execution_id=None,
            test_execution=None,
        ),
    )

    qs_import = MagicMock()
    qs_import.select_related.return_value = qs_import
    qs_import.filter.return_value = qs_import
    qs_import.first.return_value = imp

    qs_cases = MagicMock()
    qs_cases.filter.return_value = qs_cases
    qs_cases.order_by.return_value = [restored_case]

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = qs_runs
    qs_runs.order_by.return_value = [canceled_chunk]

    import_model = SimpleNamespace(
        Status=er.EvidenceImport.Status, no_workspace_objects=qs_import
    )
    case_model = SimpleNamespace(
        Status=er.EvidenceImportCase.Status, no_workspace_objects=qs_cases
    )
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceImportCase", case_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
        patch.object(er, "_settle_chunk") as settle_mock,
        patch.object(er, "_launch_reproduce_chunks", return_value=True) as launch_mock,
    ):
        done = er.advance_reproduce("imp-1")

    settle_mock.assert_not_called()
    canceled_chunk.delete.assert_called_once()
    launch_mock.assert_called_once()
    assert done is False


def test_evidence_review_counts_reproducing_only_for_drafted_cases() -> None:
    case_status = rev.EvidenceImportCase.Status
    now = datetime(2026, 12, 19, tzinfo=UTC)

    def _make_case(cid: str, status: str, repro: dict | None) -> SimpleNamespace:
        return SimpleNamespace(
            id=cid,
            status=status,
            reproduction=repro,
            source_id=f"src-{cid}",
            source_ref=f"ref-{cid}",
            source_unit="session",
            source_issue_id=None,
            source_run_id=None,
            source_scenario_key=f"scen-{cid}",
            reason_code="",
            reason="",
            scenario_name=f"Scenario {cid}",
            shows="",
            variant=0,
            variant_of_id=None,
            merged_into_id=None,
        )

    imp = SimpleNamespace(
        id="imp-rev-1",
        source_kind="observe",
        project_id="proj-1",
        dataset_id=None,
        created_at=now,
        drafting_job_id=None,
        drafting_batches_done=1,
        drafting_stopped_at=None,
        drafting_stopped_reason="",
        reproduce_trials=3,
        goal="goal",
        starting_data={},
        suite="default",
        tags=[],
        environment=SimpleNamespace(id="env-1"),
    )

    non_drafted_cases = [
        _make_case("c1", case_status.ADDED, {"status": "running"}),
        _make_case("c2", case_status.REJECTED, {"status": "pending"}),
        _make_case("c3", case_status.ADDED, {"status": "reproduced"}),
    ]

    qs_cases = MagicMock()
    qs_cases.filter.return_value = qs_cases
    qs_cases.defer.return_value = qs_cases
    qs_cases.order_by.return_value = non_drafted_cases

    qs_job = MagicMock()
    qs_job.filter.return_value = qs_job
    qs_job.select_related.return_value = qs_job
    qs_job.order_by.return_value = qs_job
    qs_job.first.return_value = None

    case_model = SimpleNamespace(Status=case_status, no_workspace_objects=qs_cases)
    job_model = SimpleNamespace(no_workspace_objects=qs_job)

    with (
        patch.object(rev, "EvidenceImportCase", case_model),
        patch.object(rev, "AgentFixIssueJob", job_model),
        patch.object(
            rev, "readable_import_cases", side_effect=lambda _i, c, *_a, **_kw: c
        ),
        patch.object(rev, "_source_issue_map", return_value={}),
        patch.object(rev, "in_flight_case_ids", return_value=set()),
        patch.object(rev, "_names", return_value={}),
        patch.object(rev, "_source_name", return_value="Observe"),
        patch.object(rev, "is_production", return_value=True),
        patch.object(rev, "is_simulated", return_value=False),
        patch.object(rev, "STOPPED_MESSAGES", {}),
        patch("simulate.selectors.agent_fix_issue.launch_defaults", return_value={}),
    ):
        result_settled = rev.import_review(imp, epoch_blocker=None)

    assert result_settled["reproducing"] is False
    assert result_settled["reproduce_progress"] == {
        "total": 1,
        "done": 1,
        "reproduced": 1,
        "not_reproduced": 0,
        "inconclusive": 0,
        "failed": 0,
    }

    qs_cases.order_by.return_value = [
        *non_drafted_cases,
        _make_case("c4", case_status.DRAFTED, {"status": "running"}),
    ]
    with (
        patch.object(rev, "EvidenceImportCase", case_model),
        patch.object(rev, "AgentFixIssueJob", job_model),
        patch.object(
            rev, "readable_import_cases", side_effect=lambda _i, c, *_a, **_kw: c
        ),
        patch.object(rev, "_source_issue_map", return_value={}),
        patch.object(rev, "in_flight_case_ids", return_value=set()),
        patch.object(rev, "_names", return_value={}),
        patch.object(rev, "_source_name", return_value="Observe"),
        patch.object(rev, "is_production", return_value=True),
        patch.object(rev, "is_simulated", return_value=False),
        patch.object(rev, "STOPPED_MESSAGES", {}),
        patch("simulate.selectors.agent_fix_issue.launch_defaults", return_value={}),
    ):
        result_active = rev.import_review(imp, epoch_blocker=None)

    assert result_active["reproducing"] is True
    assert result_active["reproduce_progress"]["total"] == 2
    assert result_active["reproduce_progress"]["done"] == 1


def test_evidence_import_clears_inflight_reproduction_on_all_case_transitions() -> None:
    now = datetime(2026, 12, 19, tzinfo=UTC)

    # 1. Direct _clear_pending_reproduction behavior
    qs_objects = MagicMock()
    qs_filtered = MagicMock()
    qs_objects.filter.return_value = qs_filtered
    case_model = SimpleNamespace(
        Status=ei.EvidenceImportCase.Status, objects=qs_objects
    )
    with patch.object(ei, "EvidenceImportCase", case_model):
        ei._clear_pending_reproduction([], now)
        qs_objects.filter.assert_not_called()

        ei._clear_pending_reproduction(["c1", "c2"], now)
        qs_objects.filter.assert_called_once_with(
            id__in=["c1", "c2"],
            reproduction__status__in=("pending", "running"),
        )
        qs_filtered.update.assert_called_once_with(reproduction=None, updated_at=now)

    # 2. merge_cases
    imp = SimpleNamespace(id="imp-1", pk="imp-1", environment_id="env-1", selection={})
    locked_cases = [SimpleNamespace(id="keep-1"), SimpleNamespace(id="drop-2")]
    qs_merge = MagicMock()
    qs_merge.filter.return_value = qs_merge
    with (
        patch.object(
            ei,
            "EvidenceImportCase",
            SimpleNamespace(Status=ei.EvidenceImportCase.Status, objects=qs_merge),
        ),
        patch.object(ei.transaction, "atomic", return_value=nullcontext()),
        patch.object(ei, "lock_import_environment", MagicMock()),
        patch.object(ei, "_locked_cases", return_value=locked_cases),
        patch.object(ei.timezone, "now", return_value=now),
        patch.object(ei, "_clear_pending_reproduction") as clear_mock,
    ):
        ei.merge_cases(imp, ["keep-1", "drop-2"], keep="keep-1")
    clear_mock.assert_called_once_with(["drop-2"], now)

    # 3. discard_open_cases
    qs_open = MagicMock()
    qs_open.filter.return_value = qs_open
    qs_open.select_for_update.return_value = qs_open
    qs_open.values_list.return_value = ["open-1", "open-2"]
    with (
        patch.object(
            ei,
            "EvidenceImportCase",
            SimpleNamespace(Status=ei.EvidenceImportCase.Status, objects=qs_open),
        ),
        patch.object(ei.transaction, "atomic", return_value=nullcontext()),
        patch.object(ei, "lock_import_environment", MagicMock()),
        patch.object(ei, "_promote_duplicates", MagicMock()),
        patch.object(ei.timezone, "now", return_value=now),
        patch.object(ei, "_clear_pending_reproduction") as clear_mock,
    ):
        ei.discard_open_cases(imp, repeat_reads=ei.RepeatReads())
    clear_mock.assert_called_once_with(["open-1", "open-2"], now)

    # 4. discard_evidence_import (non-deleted branch with open cases)
    qs_disc = MagicMock()
    qs_disc.filter.return_value = qs_disc
    qs_disc.select_for_update.return_value = qs_disc
    qs_disc.values_list.return_value = ["disc-1"]
    qs_disc.exists.return_value = True
    qs_imp_disc = MagicMock()
    qs_imp_disc.select_for_update.return_value = qs_imp_disc
    qs_imp_disc.filter.return_value = qs_imp_disc
    qs_imp_disc.first.return_value = imp
    with (
        patch.object(
            ei,
            "EvidenceImport",
            SimpleNamespace(
                Status=ei.EvidenceImport.Status, no_workspace_objects=qs_imp_disc
            ),
        ),
        patch.object(
            ei,
            "EvidenceImportCase",
            SimpleNamespace(Status=ei.EvidenceImportCase.Status, objects=qs_disc),
        ),
        patch.object(ei.transaction, "atomic", return_value=nullcontext()),
        patch.object(ei, "lock_import_environment", MagicMock()),
        patch.object(ei, "stop_drafting", MagicMock()),
        patch.object(ei, "_promote_duplicates", MagicMock()),
        patch.object(ei.timezone, "now", return_value=now),
        patch.object(ei, "_clear_pending_reproduction") as clear_mock,
    ):
        deleted = ei.discard_evidence_import(imp, repeat_reads=ei.RepeatReads())
    assert deleted is False
    clear_mock.assert_called_once_with(["disc-1"], now)

    # 5. redraft_stale_cases
    qs_stale = MagicMock()
    qs_stale.filter.return_value = qs_stale
    qs_stale.values_list.return_value = ["stale-1"]
    with (
        patch.object(
            ei,
            "EvidenceImportCase",
            SimpleNamespace(Status=ei.EvidenceImportCase.Status, objects=qs_stale),
        ),
        patch.object(ei.transaction, "atomic", return_value=nullcontext()),
        patch.object(
            ei, "lock_import_environment", return_value=SimpleNamespace(id="env-1")
        ),
        patch.object(ei, "_stale_drafts", return_value=MagicMock()),
        patch.object(ei.timezone, "now", return_value=now),
        patch.object(ei, "_clear_pending_reproduction") as clear_mock,
    ):
        ei.redraft_stale_cases(imp)
    clear_mock.assert_called_once_with(["stale-1"], now)

    # 6. reject_cases
    rej_case = SimpleNamespace(
        id="rej-1",
        status=ei.EvidenceImportCase.Status.DRAFTED,
        reason="",
        reason_code="",
        updated_at=now,
    )
    qs_rej = MagicMock()
    qs_rej.filter.return_value = qs_rej
    with (
        patch.object(
            ei,
            "EvidenceImportCase",
            SimpleNamespace(Status=ei.EvidenceImportCase.Status, objects=qs_rej),
        ),
        patch.object(ei.transaction, "atomic", return_value=nullcontext()),
        patch.object(ei, "lock_import_environment", MagicMock()),
        patch.object(ei, "_locked_cases", return_value=[rej_case]),
        patch.object(ei, "_promote_duplicates", return_value=[]),
        patch.object(ei.timezone, "now", return_value=now),
        patch.object(ei, "_clear_pending_reproduction") as clear_mock,
    ):
        ei.reject_cases(
            imp, ["rej-1"], reason="not relevant", repeat_reads=ei.RepeatReads()
        )
    clear_mock.assert_called_once_with(["rej-1"], now)
