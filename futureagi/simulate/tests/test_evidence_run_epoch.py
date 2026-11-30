"""Run Epoch from any import's review reuses the Error Feed issue's job: one
AgentFixIssueJob linked to the import, the same baseline run and launch. The
issue path stays as test_agent_fix_issue pins it."""

from __future__ import annotations

import uuid

import pytest

from simulate.models import AgentFixIssueJob, EvidenceImportCase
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
