"""Tests for evidence reproduce job cancellation and in-flight verdict cleanup."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from simulate.models import (
    EvidenceImportCase,
    EvidenceReproduceRun,
    HostedHarnessJob,
)
from simulate.selectors import evidence_review as rev
from simulate.services import evidence_import as ei
from simulate.services import evidence_reproduce as er
from simulate.tests.test_evidence_drafts import _certifies, _landed
from simulate.tests.test_evidence_drafts import cases as cases
from simulate.tests.test_evidence_drafts import environment as environment
from simulate.tests.test_evidence_drafts import storage as storage
from simulate.tests.test_evidence_drafts import versioning_on as versioning_on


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

    import_model = SimpleNamespace(no_workspace_objects=qs_import)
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

    import_model = SimpleNamespace(no_workspace_objects=qs_import)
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

    import_model = SimpleNamespace(no_workspace_objects=qs_import)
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


def test_advance_reproduce_relaunches_canceled_chunk_with_fresh_idempotency_key() -> (
    None
):
    env = SimpleNamespace(id="env-1")
    imp = SimpleNamespace(
        id="imp-1",
        environment=env,
        reproduce_trials=1,
        refresh_from_db=MagicMock(),
    )
    settled_case = SimpleNamespace(
        id="case-settled",
        proposal_object_key="obj/settled",
        scenario_key="scen-settled",
        reproduction={"status": "reproduced", "trials": 1},
    )
    restored_case = SimpleNamespace(
        id="case-restored",
        proposal_object_key="obj/restored",
        scenario_key="scen-restored",
        reproduction=None,
    )
    canceled_chunk = SimpleNamespace(
        chunk_index=0,
        case_ids=["case-settled", "case-restored"],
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
    qs_cases.order_by.return_value = [settled_case, restored_case]
    qs_cases.update.return_value = 1

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = qs_runs
    qs_runs.order_by.return_value = [canceled_chunk]

    import_model = SimpleNamespace(no_workspace_objects=qs_import)
    case_model = SimpleNamespace(
        Status=er.EvidenceImportCase.Status, no_workspace_objects=qs_cases
    )
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)
    fresh_run = SimpleNamespace(
        id="run-fresh-1", state=er.HostedHarnessJob.State.QUEUED
    )

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceImportCase", case_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
        patch.object(er, "_settle_chunk") as settle_mock,
        patch.object(er, "require_harness_call_usage"),
        patch.object(
            er,
            "_build_private_versions",
            return_value=(SimpleNamespace(id="ev-1"), SimpleNamespace(id="sv-1")),
        ),
        patch.object(
            er,
            "create_selected_harness_run",
            return_value=(fresh_run, True),
        ) as create_run_mock,
        patch.object(er, "_dispatch_run") as dispatch_mock,
    ):
        done = er.advance_reproduce("imp-1")

    settle_mock.assert_not_called()
    canceled_chunk.delete.assert_called_once()
    create_run_mock.assert_called_once()
    kwargs = create_run_mock.call_args.kwargs
    assert kwargs["idempotency_key"] == "evidence-repro:imp-1:c0:rrun-canceled-0"
    assert kwargs["scenario_keys"] == ["scen-restored"]
    assert kwargs["reproduce_case_ids"] == ["case-restored"]
    dispatch_mock.assert_called_once_with(fresh_run)
    assert done is False


def test_advance_reproduce_does_not_relaunch_externally_canceled_running_chunk() -> (
    None
):
    env = SimpleNamespace(id="env-1")
    imp = SimpleNamespace(
        id="imp-1",
        environment=env,
        reproduce_trials=1,
        refresh_from_db=MagicMock(),
    )
    running_case = SimpleNamespace(
        id="case-running",
        proposal_object_key="obj/running",
        scenario_key="scen-running",
        reproduction={
            "status": "running",
            "trials": 1,
            "run_id": "run-ext-canceled-0",
        },
    )
    canceled_chunk = SimpleNamespace(
        chunk_index=0,
        case_ids=["case-running"],
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
        delete=MagicMock(),
        run=SimpleNamespace(
            id="run-ext-canceled-0",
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
    qs_cases.order_by.return_value = [running_case]

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = qs_runs
    qs_runs.order_by.return_value = [canceled_chunk]

    import_model = SimpleNamespace(no_workspace_objects=qs_import)
    case_model = SimpleNamespace(
        Status=er.EvidenceImportCase.Status, no_workspace_objects=qs_cases
    )
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceImportCase", case_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
        patch.object(er, "_settle_chunk") as settle_mock,
        patch.object(er, "_launch_reproduce_chunks") as launch_mock,
    ):
        done = er.advance_reproduce("imp-1")

    settle_mock.assert_called_once()
    canceled_chunk.delete.assert_not_called()
    launch_mock.assert_not_called()
    assert done is True


def test_launch_reproduce_chunks_skips_queued_dispatch_for_cancelled_empty_chunk() -> (
    None
):
    env = SimpleNamespace(id="env-1")
    imp = SimpleNamespace(
        id="imp-skip-1",
        environment=env,
        reproduce_trials=1,
        refresh_from_db=MagicMock(),
    )
    queued_empty_run = SimpleNamespace(
        id="run-empty-0", state=er.HostedHarnessJob.State.QUEUED
    )
    existing_by_chunk = {
        0: SimpleNamespace(
            chunk_index=0, run_id="run-empty-0", run=queued_empty_run, case_ids=[]
        )
    }

    with patch.object(er, "_dispatch_run") as dispatch_mock:
        er._launch_reproduce_chunks(
            imp,
            [],
            existing_by_chunk,
            skip_dispatch_chunk_indices={0},
        )

    dispatch_mock.assert_not_called()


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
    imp = SimpleNamespace(
        id="imp-1",
        pk="imp-1",
        environment_id="env-1",
        selection={},
        drafting_job_id=None,
    )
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
        ei.discard_open_cases(imp, promotion_reads=ei.RepeatReads())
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
    qs_imp_disc.get.return_value = imp
    with (
        patch.object(
            ei,
            "EvidenceImport",
            SimpleNamespace(no_workspace_objects=qs_imp_disc),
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
        deleted = ei.discard_evidence_import(imp, promotion_reads=ei.RepeatReads())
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
            imp, ["rej-1"], reason="not relevant", promotion_reads=ei.RepeatReads()
        )
    clear_mock.assert_called_once_with(["rej-1"], now)


@pytest.mark.django_db
def test_add_to_suite_clears_pending_reproduction_and_preserves_settled_in_db(
    environment, cases, storage, user
) -> None:
    drafted, other = _landed(environment, cases, storage)
    EvidenceImportCase.objects.filter(id=drafted.id).update(
        reproduction={"status": "running", "trials": 3, "run_id": "run-inflight"}
    )
    EvidenceImportCase.objects.filter(id=other.id).update(
        reproduction={"status": "reproduced", "trials": 3, "run_id": "run-settled"}
    )

    with _certifies():
        saved = ei.add_to_suite(
            drafted.evidence_import,
            [str(drafted.id)],
            expected={},
            idempotency_key="add-repro-clear-db-1",
            user=user,
        )

    assert saved is True
    drafted.refresh_from_db()
    assert drafted.status == EvidenceImportCase.Status.ADDED
    assert drafted.reproduction is None

    # Settled verdicts are preserved by _clear_pending_reproduction's JSONField lookup.
    ei._clear_pending_reproduction([other.id], timezone.now())
    other.refresh_from_db()
    assert other.reproduction == {
        "status": "reproduced",
        "trials": 3,
        "run_id": "run-settled",
    }


@pytest.mark.django_db
def test_cancel_unreject_relaunches_with_fresh_idempotency_key_in_db(
    environment, cases, storage
) -> None:
    drafted, other = _landed(environment, cases, storage)
    imp = drafted.evidence_import
    imp.reproduce_trials = 1
    imp.save(update_fields=["reproduce_trials", "updated_at"])

    EvidenceImportCase.objects.filter(id=drafted.id).update(
        reproduction={"status": "running", "trials": 1, "run_id": "run-old"}
    )
    EvidenceImportCase.objects.filter(id=other.id).update(
        reproduction={"status": "reproduced", "trials": 1, "run_id": "run-settled"}
    )
    deadline = timezone.now() + timedelta(hours=1)
    canceled_job = HostedHarnessJob.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        run_id=uuid.uuid4(),
        idempotency_key=f"evidence-repro:{imp.id}:c0",
        request_digest="sha256:" + "0" * 64,
        schema_version="v1",
        payload={},
        seed=1,
        scenario_count=1,
        artifact_level="minimal",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        state=HostedHarnessJob.State.CANCELED,
    )
    EvidenceReproduceRun.no_workspace_objects.create(
        evidence_import=imp,
        run=canceled_job,
        chunk_index=0,
        case_ids=[str(drafted.id)],
    )

    ei.reject_cases(
        imp,
        [str(drafted.id)],
        reason="temporary reject",
        promotion_reads=ei.RepeatReads(),
    )
    drafted.refresh_from_db()
    assert drafted.status == EvidenceImportCase.Status.REJECTED
    assert drafted.reproduction is None

    ei.unreject_cases(imp, [str(drafted.id)], repeat_reads=ei.RepeatReads())
    drafted.refresh_from_db()
    assert drafted.status == EvidenceImportCase.Status.DRAFTED

    fresh_run = HostedHarnessJob.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        run_id=uuid.uuid4(),
        idempotency_key=f"evidence-repro:{imp.id}:c0:r{canceled_job.id}",
        request_digest="sha256:" + "1" * 64,
        schema_version="v1",
        payload={},
        seed=1,
        scenario_count=1,
        artifact_level="minimal",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        state=HostedHarnessJob.State.QUEUED,
    )
    with (
        patch.object(er, "require_harness_call_usage"),
        patch.object(
            er,
            "_build_private_versions",
            return_value=(
                SimpleNamespace(id=environment.environment_version_id),
                SimpleNamespace(id=environment.suite_version_id),
            ),
        ),
        patch.object(
            er,
            "create_selected_harness_run",
            return_value=(fresh_run, True),
        ) as create_run_mock,
        patch.object(er, "_dispatch_run") as dispatch_mock,
    ):
        done = er.advance_reproduce(str(imp.id))

    assert done is False
    assert not EvidenceReproduceRun.no_workspace_objects.filter(
        run=canceled_job
    ).exists()
    create_run_mock.assert_called_once()
    kwargs = create_run_mock.call_args.kwargs
    assert kwargs["idempotency_key"] == f"evidence-repro:{imp.id}:c0:r{canceled_job.id}"
    assert kwargs["scenario_keys"] == [drafted.scenario_key]
    assert kwargs["reproduce_case_ids"] == [str(drafted.id)]
    dispatch_mock.assert_called_once_with(fresh_run)
    drafted.refresh_from_db()
    assert drafted.reproduction is not None
    assert drafted.reproduction["status"] == "running"
    assert drafted.reproduction["run_id"] == str(fresh_run.id)


def _make_harness_job(
    environment,
    *,
    idempotency_key: str,
    state: str,
    digest_char: str,
) -> HostedHarnessJob:
    return HostedHarnessJob.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        run_id=uuid.uuid4(),
        idempotency_key=idempotency_key,
        request_digest="sha256:" + digest_char * 64,
        schema_version="v1",
        payload={},
        seed=1,
        scenario_count=1,
        artifact_level="minimal",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        state=state,
    )


def _create_extra_drafted_cases(
    imp, count: int, *, start_pos: int = 10
) -> list[EvidenceImportCase]:
    created: list[EvidenceImportCase] = []
    for offset in range(count):
        idx = start_pos + offset
        created.append(
            EvidenceImportCase.no_workspace_objects.create(
                evidence_import=imp,
                position=idx,
                source_id=f"src-chunk-{idx}",
                status=EvidenceImportCase.Status.DRAFTED,
                proposal_object_key=f"obj/chunk-{idx}.json",
                scenario_key=f"scen-chunk-{idx}",
            )
        )
    return created


@pytest.mark.django_db
def test_multi_chunk_relaunch_targets_only_canceled_link_unsettled_cases_in_db(
    environment, cases, storage
) -> None:
    """Restoring 1 case from canceled L0 while sibling L1 is in flight launches only
    that restored case and excludes cases already owned by non-terminal L1."""
    c0, c1 = _landed(environment, cases, storage)
    imp = c0.evidence_import
    imp.reproduce_trials = 1
    imp.save(update_fields=["reproduce_trials", "updated_at"])
    c2, c3 = _create_extra_drafted_cases(imp, 2)

    job0 = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c0",
        state=HostedHarnessJob.State.CANCELED,
        digest_char="a",
    )
    job1 = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c1",
        state=HostedHarnessJob.State.RUNNING,
        digest_char="b",
    )
    EvidenceReproduceRun.no_workspace_objects.create(
        evidence_import=imp,
        run=job0,
        chunk_index=0,
        case_ids=[str(c0.id), str(c1.id)],
    )
    EvidenceReproduceRun.no_workspace_objects.create(
        evidence_import=imp,
        run=job1,
        chunk_index=1,
        case_ids=[str(c2.id), str(c3.id)],
    )
    inflight_payload = {"status": "running", "trials": 1, "run_id": str(job1.id)}
    EvidenceImportCase.objects.filter(id__in=[c2.id, c3.id]).update(
        reproduction=inflight_payload
    )

    ei.reject_cases(
        imp,
        [str(c0.id), str(c1.id)],
        reason="reject chunk 0",
        promotion_reads=ei.RepeatReads(),
    )
    ei.unreject_cases(imp, [str(c0.id)], repeat_reads=ei.RepeatReads())

    fresh_run = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c0:r{job0.id}",
        state=HostedHarnessJob.State.QUEUED,
        digest_char="c",
    )
    with (
        patch.object(er, "_chunk_size", return_value=2),
        patch.object(er, "_max_concurrent_chunks", return_value=3),
        patch.object(er, "require_harness_call_usage"),
        patch.object(
            er,
            "_build_private_versions",
            return_value=(
                SimpleNamespace(id=environment.environment_version_id),
                SimpleNamespace(id=environment.suite_version_id),
            ),
        ),
        patch.object(
            er,
            "create_selected_harness_run",
            return_value=(fresh_run, True),
        ) as create_run_mock,
        patch.object(er, "_dispatch_run") as dispatch_mock,
    ):
        done = er.advance_reproduce(str(imp.id))

    assert done is False
    create_run_mock.assert_called_once()
    kwargs = create_run_mock.call_args.kwargs
    assert kwargs["reproduce_chunk_index"] == 0
    assert kwargs["idempotency_key"] == f"evidence-repro:{imp.id}:c0:r{job0.id}"
    assert kwargs["scenario_keys"] == [c0.scenario_key]
    assert kwargs["reproduce_case_ids"] == [str(c0.id)]
    dispatch_mock.assert_called_once_with(fresh_run)
    for sibling in (c2, c3):
        sibling.refresh_from_db()
        assert sibling.reproduction == inflight_payload


@pytest.mark.django_db
def test_multi_chunk_relaunch_does_not_strand_cases_when_earlier_chunks_shrink_in_db(
    environment, cases, storage
) -> None:
    """When earlier chunks shrink below a canceled link's chunk_index, restoring a case
    from the later chunk still relaunches that exact case instead of stranding it."""
    c0, c1 = _landed(environment, cases, storage)
    imp = c0.evidence_import
    imp.reproduce_trials = 1
    imp.save(update_fields=["reproduce_trials", "updated_at"])
    c2, c3, c4, c5 = _create_extra_drafted_cases(imp, 4)

    job0 = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c0",
        state=HostedHarnessJob.State.CANCELED,
        digest_char="1",
    )
    job1 = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c1",
        state=HostedHarnessJob.State.CANCELED,
        digest_char="2",
    )
    job2 = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c2",
        state=HostedHarnessJob.State.CANCELED,
        digest_char="3",
    )
    EvidenceReproduceRun.no_workspace_objects.create(
        evidence_import=imp,
        run=job0,
        chunk_index=0,
        case_ids=[str(c0.id), str(c1.id)],
    )
    EvidenceReproduceRun.no_workspace_objects.create(
        evidence_import=imp,
        run=job1,
        chunk_index=1,
        case_ids=[str(c2.id), str(c3.id)],
    )
    EvidenceReproduceRun.no_workspace_objects.create(
        evidence_import=imp,
        run=job2,
        chunk_index=2,
        case_ids=[str(c4.id), str(c5.id)],
    )

    ei.reject_cases(
        imp,
        [str(c.id) for c in (c0, c1, c2, c3, c4, c5)],
        reason="reject all",
        promotion_reads=ei.RepeatReads(),
    )
    ei.unreject_cases(imp, [str(c4.id)], repeat_reads=ei.RepeatReads())

    fresh_run = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c2:r{job2.id}",
        state=HostedHarnessJob.State.QUEUED,
        digest_char="4",
    )
    with (
        patch.object(er, "_chunk_size", return_value=2),
        patch.object(er, "_max_concurrent_chunks", return_value=3),
        patch.object(er, "require_harness_call_usage"),
        patch.object(
            er,
            "_build_private_versions",
            return_value=(
                SimpleNamespace(id=environment.environment_version_id),
                SimpleNamespace(id=environment.suite_version_id),
            ),
        ),
        patch.object(
            er,
            "create_selected_harness_run",
            return_value=(fresh_run, True),
        ) as create_run_mock,
        patch.object(er, "_dispatch_run") as dispatch_mock,
    ):
        done = er.advance_reproduce(str(imp.id))

    assert done is False
    create_run_mock.assert_called_once()
    kwargs = create_run_mock.call_args.kwargs
    assert kwargs["reproduce_chunk_index"] == 2
    assert kwargs["idempotency_key"] == f"evidence-repro:{imp.id}:c2:r{job2.id}"
    assert kwargs["scenario_keys"] == [c4.scenario_key]
    assert kwargs["reproduce_case_ids"] == [str(c4.id)]
    dispatch_mock.assert_called_once_with(fresh_run)


@pytest.mark.django_db
def test_multi_chunk_prelaunch_failure_marks_only_target_unsettled_cases_failed_in_db(
    environment, cases, storage
) -> None:
    """Pre-launch failure fails only the canceled link's unsettled target cases,
    leaving settled verdicts and in-flight sibling chunk cases untouched."""
    c0, c1 = _landed(environment, cases, storage)
    imp = c0.evidence_import
    imp.reproduce_trials = 1
    imp.save(update_fields=["reproduce_trials", "updated_at"])
    c2, c3 = _create_extra_drafted_cases(imp, 2)

    settled_payload = {
        "status": "reproduced",
        "trials": 1,
        "run_id": "run-settled-0",
    }
    job0 = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c0",
        state=HostedHarnessJob.State.CANCELED,
        digest_char="d",
    )
    job1 = _make_harness_job(
        environment,
        idempotency_key=f"evidence-repro:{imp.id}:c1",
        state=HostedHarnessJob.State.RUNNING,
        digest_char="e",
    )
    inflight_payload = {"status": "running", "trials": 1, "run_id": str(job1.id)}
    EvidenceImportCase.objects.filter(id=c0.id).update(reproduction=None)
    EvidenceImportCase.objects.filter(id=c1.id).update(reproduction=settled_payload)
    EvidenceImportCase.objects.filter(id__in=[c2.id, c3.id]).update(
        reproduction=inflight_payload
    )
    EvidenceReproduceRun.no_workspace_objects.create(
        evidence_import=imp,
        run=job0,
        chunk_index=0,
        case_ids=[str(c0.id), str(c1.id)],
    )
    EvidenceReproduceRun.no_workspace_objects.create(
        evidence_import=imp,
        run=job1,
        chunk_index=1,
        case_ids=[str(c2.id), str(c3.id)],
    )

    with (
        patch.object(er, "_chunk_size", return_value=2),
        patch.object(er, "_max_concurrent_chunks", return_value=3),
        patch.object(
            er,
            "require_harness_call_usage",
            side_effect=RuntimeError("usage check failed"),
        ),
    ):
        done = er.advance_reproduce(str(imp.id))

    assert done is False
    c0.refresh_from_db()
    assert c0.reproduction is not None
    assert c0.reproduction["status"] == "failed"
    c1.refresh_from_db()
    assert c1.reproduction == settled_payload
    for sibling in (c2, c3):
        sibling.refresh_from_db()
        assert sibling.reproduction == inflight_payload
