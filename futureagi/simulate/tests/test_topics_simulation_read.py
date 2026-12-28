"""What Topics reads of a fix Simulate tried (tracer.services.topics
.simulations): an epoch run on an import of a topic's sessions, a retry of
it included, gives the topic its winner's pass rate with the fix and before
it. Built on this app's own fix-run fixtures."""

from __future__ import annotations

import uuid

import pytest
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentFixCandidate,
    AgentFixIssueJob,
    AgentFixRun,
    EvidenceImport,
    EvidenceImportCase,
)
from simulate.tests.test_agent_fix_services import _fix_run
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from tracer.models.project import Project
from tracer.models.topics import Topic
from tracer.services.topics import loop, simulations, store

pytestmark = pytest.mark.django_db


@pytest.fixture
def project(environment):
    return Project.objects.create(
        name="Support agent",
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _sorted_into(project, topic, sessions):
    for session in sessions:
        fact = store.upsert_fact(
            project, "sessions", session, started_at=timezone.now()
        )
        store.assign(
            project,
            topic.lens,
            fact,
            str(topic.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )


def _tried(environment, source_run, project, sessions, *, topic=None):
    """Simulate fix on ``sessions`` (of ``topic``'s page, where given): an
    import, a Run Epoch job whose first epoch failed, and its retry, whose winner
    passes 90% of the target cases against 20% before."""
    imported = EvidenceImport.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        project=project,
        source_kind=EvidenceImport.SourceKind.SESSION,
        selection={"topic": loop.topic_reference(topic)} if topic else None,
    )
    for position, session in enumerate(sessions):
        EvidenceImportCase.no_workspace_objects.create(
            evidence_import=imported, position=position, source_id=session
        )
    now = timezone.now()
    first = _fix_run(source_run, state=AgentFixRun.State.FAILED, finished_at=now)
    retry = _fix_run(
        source_run,
        state=AgentFixRun.State.READY,
        retried_from=first,
        finished_at=now,
    )
    AgentFixIssueJob.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        evidence_import=imported,
        sample=[],
        fix_run=first,
    )
    AgentFixCandidate.no_workspace_objects.create(
        fix_run=retry,
        attempt=1,
        agent_version_id=retry.base_agent_version_id,
        patch_object_key="fixes/attempt-1.patch",
        outcome=AgentFixCandidate.Outcome.WINNER,
        verdict={"accepted": True, "reason": "", "target_pass_rate": [0.2, 0.9]},
    )
    return retry


def test_a_retried_epochs_winner_is_its_topics_result(environment, source_run, project):
    refunds = Topic.objects.create(project=project, lens="want", name="Refunds")
    sessions = [str(uuid.uuid4()) for _ in range(3)]
    _sorted_into(project, refunds, sessions)
    # Observe hands the ids over as it lists them: any spelling of the uuid.
    retry = _tried(
        environment, source_run, project, [session.upper() for session in sessions]
    )

    [result] = simulations.simulation_results(project, "want")

    assert result["topic_id"] == str(refunds.id)
    assert (result["with_fix"], result["was"]) == (0.9, 0.2)
    assert result["fix_run_id"] == str(retry.id)
    assert result["environment_id"] == str(environment.id)
    # Another lens has no topic holding these sessions.
    assert simulations.simulation_results(project, "short") == []


def test_an_epoch_on_a_topics_tests_is_not_told_as_anothers_own(
    environment, source_run, project
):
    """What users want and where the AI falls short sort the same sessions: the
    topic whose page sent them has the result, the other says whose it is."""
    prompts = Topic.objects.create(project=project, lens="want", name="Prompts")
    ignored = Topic.objects.create(project=project, lens="short", name="Ignored")
    merged = Topic.objects.create(project=project, lens="want", name="Prompt ideas")
    sessions = [str(uuid.uuid4()) for _ in range(4)]
    _sorted_into(project, prompts, sessions)
    _sorted_into(project, ignored, sessions[:3])
    _tried(environment, source_run, project, sessions, topic=merged)
    Topic.objects.filter(id=merged.id).update(status="merged", merged_into=prompts)

    [own] = simulations.simulation_results(project, "want")
    [other] = simulations.simulation_results(project, "short")

    assert (own["topic_id"], own["through"]) == (str(prompts.id), None)
    assert (own["held"], own["tried"]) == (4, 4)
    assert (other["topic_id"], other["through"]) == (str(ignored.id), "Prompts")
    assert (other["held"], other["tried"]) == (3, 4)


def test_a_dismissed_epoch_is_no_result(environment, source_run, project):
    refunds = Topic.objects.create(project=project, lens="want", name="Refunds")
    sessions = [str(uuid.uuid4())]
    _sorted_into(project, refunds, sessions)
    retry = _tried(environment, source_run, project, sessions)
    AgentFixRun.no_workspace_objects.filter(id=retry.id).update(
        closed_as=AgentFixRun.ClosedAs.DISMISSED
    )

    assert simulations.simulation_results(project, "want") == []
