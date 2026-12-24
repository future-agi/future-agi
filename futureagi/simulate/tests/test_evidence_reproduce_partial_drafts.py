"""Database tests for reproducing drafted evidence cases after stop or partial draft."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    EvidenceReproduceRun,
    HarnessSuiteMember,
    HostedHarnessJob,
)
from simulate.services import evidence_drafts, evidence_reproduce
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_versioning_rollback import _built

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_harness_versioning(settings) -> None:
    settings.HARNESS_VERSIONING_ENABLED = True


def _make_import(
    lock,
    *,
    stopped: bool = False,
    stopped_reason: str | None = None,
    declared_production: bool = False,
) -> EvidenceImport:
    env = lock.environment
    return EvidenceImport.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        declared_production=declared_production,
        reproduce_trials=1,
        drafting_stopped_at=timezone.now() if stopped else None,
        drafting_stopped_reason=stopped_reason,
    )


def _add_case(
    evidence_import: EvidenceImport,
    *,
    source_id: str,
    position: int,
    status: str,
    scenario_key: str = "",
    proposal_object_key: str = "",
) -> EvidenceImportCase:
    return EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        source_id=source_id,
        position=position,
        status=status,
        scenario_key=scenario_key,
        proposal_object_key=proposal_object_key,
    )


def test_maybe_start_reproduce_runs_for_stopped_import_with_pending_cases(
    lock, monkeypatch
):
    launched: list[str] = []
    monkeypatch.setattr(
        evidence_reproduce,
        "_start_workflow_safe",
        lambda import_id: launched.append(import_id),
    )
    monkeypatch.setattr(
        evidence_reproduce.transaction,
        "on_commit",
        lambda fn, **_kw: fn(),
    )

    imp = _make_import(lock, stopped=True)
    drafted = _add_case(
        imp,
        source_id="case-drafted",
        position=0,
        status=EvidenceImportCase.Status.DRAFTED,
        scenario_key="sc-1",
        proposal_object_key="proposals/sc-1.json",
    )
    pending = _add_case(
        imp,
        source_id="case-pending",
        position=1,
        status=EvidenceImportCase.Status.PENDING,
    )

    assert evidence_reproduce.maybe_start_reproduce(str(imp.id)) is True
    assert launched == [str(imp.id)]
    drafted.refresh_from_db()
    pending.refresh_from_db()
    assert drafted.reproduction is not None
    assert drafted.reproduction["status"] == "pending"
    assert drafted.reproduction["trials"] == 1
    assert pending.reproduction is None


def test_maybe_start_reproduce_waits_while_cases_are_queued(lock, monkeypatch):
    launched: list[str] = []
    monkeypatch.setattr(
        evidence_reproduce,
        "_start_workflow_safe",
        lambda import_id: launched.append(import_id),
    )
    monkeypatch.setattr(
        evidence_reproduce.transaction,
        "on_commit",
        lambda fn, **_kw: fn(),
    )

    imp = _make_import(lock, stopped=False)
    _add_case(
        imp,
        source_id="case-drafted",
        position=0,
        status=EvidenceImportCase.Status.DRAFTED,
        scenario_key="sc-1",
        proposal_object_key="proposals/sc-1.json",
    )
    _add_case(
        imp,
        source_id="case-queued",
        position=1,
        status=EvidenceImportCase.Status.QUEUED,
    )

    assert evidence_reproduce.maybe_start_reproduce(str(imp.id)) is False
    assert launched == []


def test_sweep_triggers_reproduce_for_stopped_import_with_pending_cases(
    lock, monkeypatch
):
    started: list[str] = []
    monkeypatch.setattr(
        evidence_reproduce,
        "maybe_start_reproduce",
        lambda import_id, **_kw: started.append(import_id) or True,
    )

    imp = _make_import(lock, stopped=True)
    _add_case(
        imp,
        source_id="case-drafted",
        position=0,
        status=EvidenceImportCase.Status.DRAFTED,
        scenario_key="sc-1",
        proposal_object_key="proposals/sc-1.json",
    )
    _add_case(
        imp,
        source_id="case-pending",
        position=1,
        status=EvidenceImportCase.Status.PENDING,
    )

    evidence_drafts.sweep()

    assert str(imp.id) in started


def test_sweep_skips_partial_import_when_drafted_cases_already_reproduced(
    lock, monkeypatch
):
    started: list[str] = []
    monkeypatch.setattr(
        evidence_reproduce,
        "maybe_start_reproduce",
        lambda import_id, **_kw: started.append(import_id) or True,
    )

    imp = _make_import(lock, stopped=True)
    drafted = _add_case(
        imp,
        source_id="case-drafted",
        position=0,
        status=EvidenceImportCase.Status.DRAFTED,
        scenario_key="sc-1",
        proposal_object_key="proposals/sc-1.json",
    )
    drafted.reproduction = {"status": "reproduced", "trials": 1}
    drafted.save(update_fields=["reproduction", "updated_at"])
    _add_case(
        imp,
        source_id="case-pending",
        position=1,
        status=EvidenceImportCase.Status.PENDING,
    )

    evidence_drafts.sweep()

    assert str(imp.id) not in started


def test_production_disabled_refused_by_maybe_start_reproduce_and_sweep(
    lock, monkeypatch
):
    launched: list[str] = []
    monkeypatch.setattr(
        evidence_reproduce,
        "_start_workflow_safe",
        lambda import_id: launched.append(import_id),
    )
    monkeypatch.setattr(
        evidence_reproduce.transaction,
        "on_commit",
        lambda fn, **_kw: fn(),
    )

    stopped_imp = _make_import(
        lock,
        stopped=True,
        stopped_reason=evidence_drafts.PRODUCTION_DISABLED_STOP_REASON,
    )
    _add_case(
        stopped_imp,
        source_id="case-stopped-prod",
        position=0,
        status=EvidenceImportCase.Status.DRAFTED,
        scenario_key="sc-prod-1",
        proposal_object_key="proposals/sc-prod-1.json",
    )

    assert evidence_reproduce.maybe_start_reproduce(str(stopped_imp.id)) is False
    assert launched == []

    started: list[str] = []
    with monkeypatch.context() as m:
        m.setattr(
            evidence_reproduce,
            "maybe_start_reproduce",
            lambda import_id, **_kw: started.append(import_id) or True,
        )
        evidence_drafts.sweep()
    assert str(stopped_imp.id) not in started

    ws = lock.environment.workspace
    ws.allow_production_scenarios = False
    ws.save(update_fields=["allow_production_scenarios"])

    declared_imp = _make_import(lock, stopped=False, declared_production=True)
    _add_case(
        declared_imp,
        source_id="case-declared-prod",
        position=0,
        status=EvidenceImportCase.Status.DRAFTED,
        scenario_key="sc-prod-2",
        proposal_object_key="proposals/sc-prod-2.json",
    )

    assert evidence_reproduce.maybe_start_reproduce(str(declared_imp.id)) is False
    assert launched == []


def _put_proposal_archive(scenario_key: str) -> str:
    object_key = f"harness-suites/proposals/{scenario_key}.tar.gz"
    body = archives.pack_archive(
        {
            f"scenarios/{scenario_key}/scenario.json": json.dumps(
                {
                    "name": scenario_key,
                    "scenario_key": scenario_key,
                    "instruction": f"Reproduce {scenario_key}",
                }
            ).encode()
        }
    )
    archives.put_archive(object_key, body)
    return object_key


def test_second_reproduce_round_rebuilds_private_suite_for_newly_drafted_cases(
    user, workspace, storage, settings, monkeypatch
):
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    env = _built(user, workspace, "evidence-reproduce-r2")

    launched_workflows: list[str] = []
    monkeypatch.setattr(
        evidence_reproduce,
        "_start_workflow_safe",
        lambda import_id: launched_workflows.append(import_id),
    )
    monkeypatch.setattr(
        evidence_reproduce.transaction,
        "on_commit",
        lambda fn, **_kw: fn(),
    )
    monkeypatch.setattr(
        evidence_reproduce,
        "require_harness_call_usage",
        lambda _env: None,
    )
    monkeypatch.setattr(
        evidence_reproduce,
        "_dispatch_run",
        lambda _run: None,
    )

    launched_chunks: list[tuple[list[str], object]] = []
    created_runs: list[HostedHarnessJob] = []

    def _create_run_checking_suite(
        environment,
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
        assert picks is not None
        member_keys = set(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=picks.suite_version_id
            ).values_list("scenario_key", flat=True)
        )
        missing = set(scenario_keys) - member_keys
        if missing:
            raise HostedHarnessError(
                "scenario_not_found",
                f"Unknown scenario keys in suite: {sorted(missing)}",
                status_code=400,
            )
        run = HostedHarnessJob.no_workspace_objects.create(
            run_id=uuid.uuid4(),
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            idempotency_key=idempotency_key,
            request_digest=f"sha256:{len(created_runs):064d}",
            schema_version="v1",
            payload={},
            seed=1,
            scenario_count=len(scenario_keys),
            artifact_level="minimal",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessJob.State.RUNNING,
        )
        EvidenceReproduceRun.no_workspace_objects.create(
            evidence_import=reproduce_import,
            run=run,
            chunk_index=reproduce_chunk_index,
            case_ids=list(reproduce_case_ids),
        )
        created_runs.append(run)
        launched_chunks.append((list(scenario_keys), picks))
        return run, True

    monkeypatch.setattr(
        evidence_reproduce,
        "create_selected_harness_run",
        _create_run_checking_suite,
    )

    imp = EvidenceImport.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        reproduce_trials=1,
    )
    case_1 = _add_case(
        imp,
        source_id="case-1",
        position=0,
        status=EvidenceImportCase.Status.DRAFTED,
        scenario_key="sc-round-1",
        proposal_object_key=_put_proposal_archive("sc-round-1"),
    )
    case_2 = _add_case(
        imp,
        source_id="case-2",
        position=1,
        status=EvidenceImportCase.Status.PENDING,
    )

    # Round 1: reproduce the first partially drafted case.
    assert evidence_reproduce.maybe_start_reproduce(str(imp.id)) is True
    assert evidence_reproduce.advance_reproduce(str(imp.id)) is False

    imp.refresh_from_db()
    round1_suite_id = imp.check_suite_version_id
    assert round1_suite_id is not None
    case_1.refresh_from_db()
    assert case_1.reproduction is not None
    assert case_1.reproduction["status"] == "running"
    assert launched_chunks[0][0] == ["sc-round-1"]
    assert launched_chunks[0][1].suite_version_id == round1_suite_id

    # Finish round 1.
    created_runs[0].state = HostedHarnessJob.State.COMPLETED
    created_runs[0].save(update_fields=["state", "updated_at"])
    assert evidence_reproduce.advance_reproduce(str(imp.id)) is True

    # Draft the remaining case, then run reproduction round 2.
    case_2.status = EvidenceImportCase.Status.DRAFTED
    case_2.scenario_key = "sc-round-2"
    case_2.proposal_object_key = _put_proposal_archive("sc-round-2")
    case_2.save(
        update_fields=[
            "status",
            "scenario_key",
            "proposal_object_key",
            "updated_at",
        ]
    )

    assert evidence_reproduce.maybe_start_reproduce(str(imp.id)) is True
    assert evidence_reproduce.advance_reproduce(str(imp.id)) is False

    imp.refresh_from_db()
    round2_suite_id = imp.check_suite_version_id
    assert round2_suite_id is not None
    assert round2_suite_id != round1_suite_id

    round2_keys = set(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=round2_suite_id
        ).values_list("scenario_key", flat=True)
    )
    assert {"sc-round-1", "sc-round-2"}.issubset(round2_keys)

    assert len(launched_chunks) == 2
    assert launched_chunks[1][0] == ["sc-round-2"]
    assert launched_chunks[1][1].suite_version_id == round2_suite_id

    case_2.refresh_from_db()
    assert case_2.reproduction is not None
    assert case_2.reproduction["status"] == "running"
    assert case_2.reproduction["status"] != "failed"
