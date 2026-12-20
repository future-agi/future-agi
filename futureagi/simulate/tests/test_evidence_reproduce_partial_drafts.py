"""Database tests for reproducing drafted evidence cases after stop or partial draft."""

from __future__ import annotations

import pytest
from django.utils import timezone

from simulate.models import EvidenceImport, EvidenceImportCase
from simulate.services import evidence_drafts, evidence_reproduce

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_harness_versioning(settings) -> None:
    settings.HARNESS_VERSIONING_ENABLED = True


def _make_import(lock, *, stopped: bool = False) -> EvidenceImport:
    env = lock.environment
    return EvidenceImport.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        reproduce_trials=1,
        drafting_stopped_at=timezone.now() if stopped else None,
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
        lambda fn: fn(),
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
        lambda fn: fn(),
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
