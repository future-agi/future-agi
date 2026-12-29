"""Tests enforcing workspace allow_production_scenarios across existing evidence imports."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentDefinition,
    AgentFixIssueJob,
    EvidenceImport,
    EvidenceImportCase,
)
from simulate.selectors.evidence_review import STOPPED_MESSAGES
from simulate.services import agent_fix_issue as issue_jobs
from simulate.services import evidence_drafts
from simulate.services.evidence_import import add_to_suite
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_agent_fix_issue import LAUNCH, _drafted, _import
from simulate.tests.test_agent_fix_issue import boundaries as boundaries
from simulate.tests.test_agent_fix_issue import project as project
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


def _disable_production_scenarios(environment) -> None:
    ws = environment.workspace
    assert ws is not None
    ws.allow_production_scenarios = False
    ws.save(update_fields=["allow_production_scenarios"])


def test_start_drafting_refuses_existing_production_import_when_disabled(
    environment, project, user
):
    made = _import(
        environment, None, [str(uuid.uuid4())], project=project, kind="session"
    )
    case = made.cases.get()
    _disable_production_scenarios(environment)

    with (
        patch("simulate.services.evidence_drafts.require_harness_authoring"),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        evidence_drafts.start_drafting(made, [str(case.id)], user=user)

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "production_scenarios_disabled"
    case.refresh_from_db()
    assert case.status == EvidenceImportCase.Status.PENDING


def test_start_drafting_refuses_declared_production_transcript_when_disabled(
    environment, user
):
    made = EvidenceImport.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        declared_production=True,
        created_by=user,
    )
    case = EvidenceImportCase.objects.create(
        evidence_import=made,
        position=0,
        source_id=str(uuid.uuid4()),
        status=EvidenceImportCase.Status.PENDING,
    )
    _disable_production_scenarios(environment)

    with (
        patch("simulate.services.evidence_drafts.require_harness_authoring"),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        evidence_drafts.start_drafting(made, [str(case.id)], user=user)

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "production_scenarios_disabled"
    case.refresh_from_db()
    assert case.status == EvidenceImportCase.Status.PENDING


def test_start_next_batch_stops_active_production_import_without_reading_observe(
    environment, project, user
):
    made = _import(
        environment, None, [str(uuid.uuid4())], project=project, kind="session"
    )
    case = made.cases.get()
    EvidenceImportCase.objects.filter(id=case.id).update(
        status=EvidenceImportCase.Status.QUEUED
    )
    _disable_production_scenarios(environment)

    with patch("simulate.services.evidence_drafts.read_batch_evidence") as read_observe:
        result = evidence_drafts.start_next_batch(str(made.id), user=user)

    assert result is None
    read_observe.assert_not_called()
    made.refresh_from_db()
    case.refresh_from_db()
    assert made.drafting_stopped_at is not None
    assert made.drafting_stopped_reason == "prod_disabled"
    assert STOPPED_MESSAGES.get(made.drafting_stopped_reason)
    assert case.status == EvidenceImportCase.Status.PENDING


@pytest.mark.parametrize("for_agent_fix", [False, True])
def test_add_to_suite_refuses_production_import_when_disabled(
    environment, project, user, for_agent_fix
):
    made = _import(
        environment, None, [str(uuid.uuid4())], project=project, kind="session"
    )
    case = _drafted(environment, made.cases.get())
    _disable_production_scenarios(environment)

    with pytest.raises(HostedHarnessError) as exc_info:
        add_to_suite(
            made,
            [str(case.id)],
            expected={},
            idempotency_key=f"prod-disabled-{for_agent_fix}",
            user=user,
            for_agent_fix=for_agent_fix,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "production_scenarios_disabled"
    case.refresh_from_db()
    assert case.status == EvidenceImportCase.Status.DRAFTED


def test_run_import_epoch_refuses_production_import_when_disabled(
    environment, project, user, boundaries
):
    made = _import(
        environment, None, [str(uuid.uuid4())], project=project, kind="session"
    )
    case = _drafted(environment, made.cases.get())
    _disable_production_scenarios(environment)

    blocker = issue_jobs.import_epoch_blocker(
        EvidenceImport.no_workspace_objects.select_related(
            "environment__workspace", "project"
        ).get(id=made.id)
    )
    assert blocker is not None
    assert blocker.status_code == 403
    assert blocker.code == "production_scenarios_disabled"

    with pytest.raises(HostedHarnessError) as exc_info:
        issue_jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "production_scenarios_disabled"
    assert not AgentFixIssueJob.no_workspace_objects.filter(
        evidence_import=made
    ).exists()


def test_non_production_transcript_add_to_suite_allowed_when_production_disabled(
    environment, user
):
    _disable_production_scenarios(environment)
    transcript_import = EvidenceImport.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        declared_production=False,
        created_by=user,
    )
    transcript_case = _drafted(
        environment,
        EvidenceImportCase.objects.create(
            evidence_import=transcript_import,
            position=0,
            source_id=str(uuid.uuid4()),
            status=EvidenceImportCase.Status.PENDING,
        ),
    )

    assert issue_jobs.import_epoch_blocker(transcript_import) is None
    saved = add_to_suite(
        transcript_import,
        [str(transcript_case.id)],
        expected={},
        idempotency_key="non-prod-transcript-add",
        user=user,
    )
    assert isinstance(saved, bool)
    transcript_case.refresh_from_db()
    assert transcript_case.status == EvidenceImportCase.Status.ADDED


def test_non_production_sim_project_run_import_epoch_allowed_when_production_disabled(
    environment, user, boundaries, django_capture_on_commit_callbacks
):
    _disable_production_scenarios(environment)
    sim_project = Project.objects.create(
        name="SimObserveProject",
        organization=environment.organization,
        workspace=environment.workspace,
        trace_type="observe",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        simulation_agent=AgentDefinition.objects.create(
            agent_name="SimAgent",
            organization=environment.organization,
            workspace=environment.workspace,
            inbound=True,
        ),
    )
    sim_import = _import(
        environment, None, [str(uuid.uuid4())], project=sim_project, kind="session"
    )
    sim_case = _drafted(environment, sim_import.cases.get())

    assert issue_jobs.import_epoch_blocker(sim_import) is None
    with (
        patch("simulate.services.harness_usage._require_harness_action"),
        patch(
            "simulate.services.agent_fix_issue.org_epoch_admission_blocker",
            return_value=None,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        job = issue_jobs.run_import_epoch(
            sim_import, case_ids=[str(sim_case.id)], launch=LAUNCH, user=user
        )
    assert job.evidence_import_id == sim_import.id
