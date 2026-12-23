"""Tests for held-back counting when pre-stamp sources are imported after margin."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models import Organization
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Dataset, Row
from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessSuiteMember,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    TestExecution,
)
from simulate.services.harness_verify import READ_STAMP_MARGIN, _after_stamp
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.test_connected_source_lifecycle import _connector_payload
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.models.trace_session import TraceSession

pytestmark = pytest.mark.django_db


def _make_environment(user, workspace, settings) -> HostedHarnessJob:
    settings.HARNESS_VERSIONING_ENABLED = False
    job, _ = create_hosted_job(
        user.organization,
        _connector_payload("repo", user, workspace),
        idempotency_key=f"late-import-{uuid4().hex}",
        workspace=workspace,
    )
    return job


def _attach_scenario_member(
    environment: HostedHarnessJob,
    *,
    scenario_key: str,
    created_at,
) -> HostedHarnessScenario:
    from simulate.models.harness_versioning import (
        HarnessSuiteVersion,
        VersionOrigin,
        VersionStatus,
    )

    scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=environment,
        scenario_key=scenario_key,
    )
    HostedHarnessScenario.no_workspace_objects.filter(pk=scenario.pk).update(
        created_at=created_at
    )
    suite_version = HarnessSuiteVersion.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.AUTHORING,
        hash=f"{uuid4().hex}{uuid4().hex}",
        archive_object_key=f"suite-{uuid4().hex}.tar.gz",
        archive_sha256="a" * 64,
        archive_size=10,
    )
    HarnessSuiteMember.no_workspace_objects.create(
        suite_version=suite_version,
        scenario=scenario,
        scenario_key=scenario_key,
        number=1,
        content={"folder": f"scenarios/{scenario_key}"},
    )
    return scenario


def test_dataset_row_readable_before_stamp_imported_after_margin_is_counted(
    user, workspace, settings
):
    environment = _make_environment(user, workspace, settings)
    stamp = timezone.now()
    after_margin = stamp + READ_STAMP_MARGIN + timedelta(minutes=5)

    dataset = Dataset.no_workspace_objects.create(
        name="Held-back dataset",
        organization=user.organization,
        workspace=workspace,
    )
    old_row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    new_row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    Row._base_manager.filter(pk=old_row.pk).update(
        created_at=stamp - timedelta(hours=1)
    )
    Row._base_manager.filter(pk=new_row.pk).update(created_at=after_margin)

    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.DATASET,
        dataset=dataset,
    )
    old_case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=0,
        source_id=str(old_row.id),
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_old_row",
    )
    new_case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=1,
        source_id=str(new_row.id),
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_new_row",
    )
    EvidenceImportCase._base_manager.filter(pk__in=[old_case.pk, new_case.pk]).update(
        created_at=after_margin
    )

    _attach_scenario_member(
        environment, scenario_key="from_old_row", created_at=after_margin
    )
    _attach_scenario_member(
        environment, scenario_key="from_new_row", created_at=after_margin
    )

    unread = _after_stamp(
        environment,
        {"from_old_row": after_margin, "from_new_row": after_margin},
        stamp,
    )
    assert unread == ["from_new_row"]


def test_missing_or_foreign_org_dataset_row_fails_closed(user, workspace, settings):
    environment = _make_environment(user, workspace, settings)
    stamp = timezone.now()
    after_margin = stamp + READ_STAMP_MARGIN + timedelta(minutes=5)

    dataset = Dataset.no_workspace_objects.create(
        name="Own dataset",
        organization=user.organization,
        workspace=workspace,
    )
    other_org = Organization.objects.create(name=f"Other org {uuid4().hex[:6]}")
    other_dataset = Dataset.no_workspace_objects.create(
        name="Foreign dataset",
        organization=other_org,
    )
    foreign_new_row = Row.no_workspace_objects.create(dataset=other_dataset, order=0)
    Row._base_manager.filter(pk=foreign_new_row.pk).update(created_at=after_margin)

    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.DATASET,
        dataset=dataset,
    )
    missing_case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=0,
        source_id=str(uuid4()),
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_missing_row",
    )
    foreign_case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=1,
        source_id=str(foreign_new_row.id),
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_foreign_row",
    )
    EvidenceImportCase._base_manager.filter(
        pk__in=[missing_case.pk, foreign_case.pk]
    ).update(created_at=after_margin)
    _attach_scenario_member(
        environment, scenario_key="from_missing_row", created_at=after_margin
    )
    _attach_scenario_member(
        environment, scenario_key="from_foreign_row", created_at=after_margin
    )

    unread = _after_stamp(
        environment,
        {"from_missing_row": after_margin, "from_foreign_row": after_margin},
        stamp,
    )
    assert unread == []


def test_failing_case_from_pre_stamp_run_imported_late_is_counted(
    user, workspace, settings
):
    environment = _make_environment(user, workspace, settings)
    stamp = timezone.now()
    after_margin = stamp + READ_STAMP_MARGIN + timedelta(minutes=5)

    run_test = RunTest.no_workspace_objects.create(
        name="Failing case run",
        organization=user.organization,
        workspace=workspace,
    )
    old_run = TestExecution.no_workspace_objects.create(
        run_test=run_test, status="completed"
    )
    new_run = TestExecution.no_workspace_objects.create(
        run_test=run_test, status="completed"
    )
    TestExecution._base_manager.filter(pk=old_run.pk).update(
        created_at=stamp - timedelta(hours=1)
    )
    TestExecution._base_manager.filter(pk=new_run.pk).update(created_at=after_margin)

    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.FAILING_CASE,
    )
    old_case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=0,
        source_id="call-old",
        source_run_id=old_run.id,
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_old_run",
    )
    new_case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=1,
        source_id="call-new",
        source_run_id=new_run.id,
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_new_run",
    )
    EvidenceImportCase._base_manager.filter(pk__in=[old_case.pk, new_case.pk]).update(
        created_at=after_margin
    )
    _attach_scenario_member(
        environment, scenario_key="from_old_run", created_at=after_margin
    )
    _attach_scenario_member(
        environment, scenario_key="from_new_run", created_at=after_margin
    )

    unread = _after_stamp(
        environment,
        {"from_old_run": after_margin, "from_new_run": after_margin},
        stamp,
    )
    assert unread == ["from_new_run"]


def test_observe_post_stamp_session_on_old_project_stays_unread(
    user, workspace, settings
):
    environment = _make_environment(user, workspace, settings)
    stamp = timezone.now()
    after_margin = stamp + READ_STAMP_MARGIN + timedelta(minutes=5)

    old_project = Project.no_workspace_objects.create(
        name="Long-lived Observe project",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    Project._base_manager.filter(pk=old_project.pk).update(
        created_at=stamp - timedelta(days=90)
    )
    old_session = TraceSession.no_workspace_objects.create(project=old_project)
    new_session = TraceSession.no_workspace_objects.create(project=old_project)
    TraceSession._base_manager.filter(pk=old_session.pk).update(
        created_at=stamp - timedelta(hours=2)
    )
    TraceSession._base_manager.filter(pk=new_session.pk).update(created_at=after_margin)

    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.SESSION,
        project=old_project,
    )
    old_case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=0,
        source_id=str(old_session.id),
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_old_session",
    )
    new_case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=1,
        source_id=str(new_session.id),
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_new_session",
    )
    EvidenceImportCase._base_manager.filter(pk__in=[old_case.pk, new_case.pk]).update(
        created_at=after_margin
    )
    _attach_scenario_member(
        environment, scenario_key="from_old_session", created_at=after_margin
    )
    _attach_scenario_member(
        environment, scenario_key="from_new_session", created_at=after_margin
    )

    unread = _after_stamp(
        environment,
        {"from_old_session": after_margin, "from_new_session": after_margin},
        stamp,
    )
    assert unread == ["from_new_session"]


def test_error_feed_group_uses_first_seen_when_earlier_than_created_at(
    user, workspace, settings
):
    environment = _make_environment(user, workspace, settings)
    stamp = timezone.now()
    after_margin = stamp + READ_STAMP_MARGIN + timedelta(minutes=5)

    project = Project.no_workspace_objects.create(
        name="Error feed project",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    group = TraceErrorGroup.no_workspace_objects.create(
        project=project,
        cluster_id="cluster-1",
        error_type="timeout",
        first_seen=stamp - timedelta(hours=3),
    )
    TraceErrorGroup._base_manager.filter(pk=group.pk).update(created_at=after_margin)

    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.ERROR_FEED,
        project=project,
        source_issue=group,
    )
    case = EvidenceImportCase.no_workspace_objects.create(
        evidence_import=evidence_import,
        position=0,
        source_id="trace-1",
        source_issue_id=group.id,
        status=EvidenceImportCase.Status.ADDED,
        scenario_key="from_old_error_group",
    )
    EvidenceImportCase._base_manager.filter(pk=case.pk).update(created_at=after_margin)
    _attach_scenario_member(
        environment, scenario_key="from_old_error_group", created_at=after_margin
    )

    unread = _after_stamp(environment, {"from_old_error_group": after_margin}, stamp)
    assert unread == []
