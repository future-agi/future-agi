"""Run Epoch from any import's review reuses the Error Feed issue's job: one
AgentFixIssueJob linked to the import, the same baseline run and launch. The
issue path stays as test_agent_fix_issue pins it."""

from __future__ import annotations

import uuid

import pytest

from simulate.models import AgentFixIssueJob, EvidenceImportCase, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix_issue import IssueJobPhase
from simulate.selectors import agent_fix_issue as reads
from simulate.services import agent_fix_issue as jobs
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_agent_fix_api import entitled as entitled
from simulate.tests.test_agent_fix_issue import LAUNCH, _drafted, _import
from simulate.tests.test_agent_fix_issue import boundaries as boundaries
from simulate.tests.test_agent_fix_issue import issues_entitled as issues_entitled
from simulate.tests.test_agent_fix_issue import project as project
from simulate.tests.test_agent_fix_services import (
    _receipts,
)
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

pytestmark = pytest.mark.django_db


def _reviewed(environment, project, *, statuses=("pending",)):
    """A session import with no issue; its first case drafted."""
    made = _import(
        environment,
        None,
        [str(uuid.uuid4()) for _ in statuses],
        project=project,
        kind="session",
    )
    cases = list(made.cases.order_by("position"))
    for case, status in zip(cases, statuses, strict=True):
        if status != "pending":
            EvidenceImportCase.objects.filter(id=case.id).update(status=status)
    return made, _drafted(environment, cases[0])


def test_a_run_epoch_from_an_import_makes_one_job_linked_to_it(
    environment, project, user, boundaries, django_capture_on_commit_callbacks
):
    made, case = _reviewed(environment, project)

    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )

    [only] = AgentFixIssueJob.no_workspace_objects.all()
    assert only.id == job.id
    assert only.evidence_import_id == made.id
    assert only.sample == []
    assert made.source_issue_id is None
    assert reads.issue_job_phase(only) == IssueJobPhase.MEASURING
    assert EvidenceImportCase.objects.get(id=case.id).status == "added"
    boundaries.dispatch.assert_called_once()
    boundaries.workflow.assert_called_once_with(str(job.id))


def test_run_epoch_waits_for_drafting_and_keeps_no_job(
    environment, project, user, django_capture_on_commit_callbacks
):
    made, case = _reviewed(environment, project, statuses=("pending", "queued"))

    with pytest.raises(HostedHarnessError) as refused:
        jobs.run_import_epoch(made, case_ids=[str(case.id)], launch=LAUNCH, user=user)

    assert refused.value.code == "evidence_drafting_busy"
    assert not AgentFixIssueJob.no_workspace_objects.exists()


def test_the_epoch_launches_from_the_imports_baseline_with_no_issue(
    environment, project, user, boundaries, temporal, django_capture_on_commit_callbacks
):
    made, case = _reviewed(environment, project)
    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )
    job.refresh_from_db()
    baseline = job.baseline_run
    _receipts(baseline, {case.scenario_key: {"refunded": False}})
    HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
        state="completed"
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert jobs.advance_issue_job(str(job.id)) is True

    job.refresh_from_db()
    epoch = job.fix_run
    assert epoch.source_run_id == baseline.id
    assert epoch.request["target_scenario_keys"] == [case.scenario_key]
    assert [one["import_id"] for one in epoch.request["evidence"]] == [str(made.id)]
    assert reads.issue_job_phase(job) == IssueJobPhase.LAUNCHED
    temporal.start.assert_called_once_with(str(epoch.id))
