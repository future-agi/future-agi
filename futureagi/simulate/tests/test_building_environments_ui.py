"""Regression tests for TH-13979: building environments agent linkage and scenario counts."""

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.db.models.query import QuerySet
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from accounts.models import Organization, Workspace
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
)
from simulate.services.harness_environment import (
    _agent as overview_agent,
)
from simulate.services.harness_environment import (
    _agents_by_metadata_definition,
    _agents_by_version,
    _metadata_agent_definition_id,
    _metadata_agent_version_id,
    _row_agent,
    scenario_count,
)
from simulate.services.harness_scenarios import index_scenarios
from simulate.tests.test_agent_overview_api import (
    ENVIRONMENTS,
    _agent,
    _environment,
)
from simulate.tests.test_harness_environment_list_filters import _get, _payload, _set

State = HostedHarnessJob.State


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("state", "stage", "requested", "registered", "expected"),
    [
        (State.PROVISIONING, "generating_scenarios", 30, 1, 30),
        (State.PROVISIONING, "generating_scenarios", 30, 12, 30),
        (State.PROVISIONING, "validating_environment", 30, 12, 30),
        (State.PROVISIONING, "validating_scenarios", 30, 29, 30),
        (State.RETRY_WAIT, "generating_scenarios", 30, 12, 30),
        (State.RETRY_WAIT, "running", 30, 12, 12),
        (State.QUEUED, "queued", 30, 0, 30),
        (State.COMPLETED, "completed", 30, 12, 12),
        (State.COMPLETED, "completed", 30, 35, 35),
        (State.RUNNING, "running", 30, 12, 12),
        (State.FAILED, "generating_scenarios", 30, 12, 12),
        (State.CANCELED, "generating_scenarios", 30, 12, 12),
    ],
)
def test_scenario_count_uses_target_during_authoring_and_registered_after(
    state, stage, requested, registered, expected
):
    job = HostedHarnessJob(
        id=uuid4(),
        state=state,
        current_stage=stage,
        scenario_count=requested,
    )
    assert scenario_count(job, registered=registered) == expected


def test_metadata_agent_id_extractors_handle_all_supported_keys_and_bad_values():
    version_id = uuid4()
    definition_id = uuid4()

    for metadata in (
        {"build_agent_version_id": str(version_id)},
        {"agent_version_id": str(version_id)},
        {"admitted_agent_version_id": str(version_id)},
        {"design_review": {"agent_version_id": str(version_id)}},
        {"adaptation": {"agent_version_id": str(version_id)}},
    ):
        job = HostedHarnessJob(id=uuid4(), payload={"metadata": metadata})
        assert _metadata_agent_version_id(job) == version_id

    job = HostedHarnessJob(
        id=uuid4(),
        payload={
            "metadata": {
                "agent_version_id": "not-a-uuid",
                "agent_definition_id": str(definition_id),
            }
        },
    )
    assert _metadata_agent_version_id(job) is None
    assert _metadata_agent_definition_id(job) == definition_id
    assert (
        _metadata_agent_definition_id(HostedHarnessJob(id=uuid4(), payload={})) is None
    )


def test_row_agent_resolves_metadata_version_and_definition_with_tenant_isolation():
    org_id = uuid4()
    other_org_id = uuid4()
    ws_id = uuid4()
    other_ws_id = uuid4()
    version_id = uuid4()
    foreign_version_id = uuid4()
    other_ws_version_id = uuid4()
    def_id = uuid4()
    other_def_id = uuid4()
    other_ws_def_id = uuid4()

    job_by_version = HostedHarnessJob(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=ws_id,
        payload={"metadata": {"admitted_agent_version_id": str(version_id)}},
    )
    job_cross_org_version = HostedHarnessJob(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=ws_id,
        payload={"metadata": {"agent_version_id": str(foreign_version_id)}},
    )
    job_cross_ws_version = HostedHarnessJob(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=ws_id,
        payload={"metadata": {"agent_version_id": str(other_ws_version_id)}},
    )
    job_by_def = HostedHarnessJob(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=ws_id,
        payload={"metadata": {"agent_definition_id": str(other_def_id)}},
    )
    job_cross_ws_def = HostedHarnessJob(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=ws_id,
        payload={"metadata": {"agent_definition_id": str(other_ws_def_id)}},
    )
    jobs = [
        job_by_version,
        job_cross_org_version,
        job_cross_ws_version,
        job_by_def,
        job_cross_ws_def,
    ]

    def fake_iter(queryset):
        if queryset.model is AgentVersion:
            return iter(
                [
                    (version_id, def_id, "oss-e2e-react-agent", org_id, ws_id),
                    (foreign_version_id, uuid4(), "Foreign Agent", other_org_id, ws_id),
                    (
                        other_ws_version_id,
                        uuid4(),
                        "Other Workspace Agent",
                        org_id,
                        other_ws_id,
                    ),
                ]
            )
        if queryset.model is AgentDefinition:
            return iter(
                [
                    (org_id, ws_id, other_def_id, "oss-e2e-crewai-game-builder"),
                    (org_id, other_ws_id, other_ws_def_id, "Other Workspace Def"),
                ]
            )
        return iter(())

    with patch.object(QuerySet, "__iter__", fake_iter):
        build_agents = _agents_by_version(jobs)
        metadata_agents = _agents_by_metadata_definition(jobs, build_agents)

    assert _row_agent(job_by_version, {}, build_agents, metadata_agents) == {
        "id": str(def_id),
        "name": "oss-e2e-react-agent",
    }
    assert _row_agent(job_cross_org_version, {}, build_agents, metadata_agents) is None
    assert _row_agent(job_cross_ws_version, {}, build_agents, metadata_agents) is None
    assert _row_agent(job_by_def, {}, build_agents, metadata_agents) == {
        "id": str(other_def_id),
        "name": "oss-e2e-crewai-game-builder",
    }
    assert _row_agent(job_cross_ws_def, {}, build_agents, metadata_agents) is None


def _detail(auth_client, workspace, env_id):
    response = auth_client.get(
        f"{ENVIRONMENTS}{env_id}/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _building_job(agent, minute, *, scenario_count=30, stage="generating_scenarios"):
    job = _environment(agent, minute)
    return _set(
        job,
        run_test=None,
        state=State.PROVISIONING,
        current_stage=stage,
        scenario_count=scenario_count,
    )


def _index_partial(job, count):
    index_scenarios(
        job,
        [
            {"scenario_key": f"case-{i}", "name": f"Case {i}", "instruction": "Run"}
            for i in range(1, count + 1)
        ],
    )


@pytest.mark.django_db
def test_building_environment_with_metadata_agent_version_names_agent_in_list_and_detail(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "oss-e2e-react-agent")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    build = _payload(
        _building_job(agent, 1),
        metadata={"admitted_agent_version_id": str(version.id)},
    )
    assert build.run_test_id is None
    assert build.agent_version_id is None

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    detail = _detail(auth_client, workspace, build.id)

    assert rows[str(build.id)]["agent"] == {
        "id": str(agent.id),
        "name": "oss-e2e-react-agent",
    }
    assert detail["overview"]["agent"]["id"] == str(agent.id)
    assert detail["overview"]["agent"]["name"] == "oss-e2e-react-agent"
    assert detail["overview"]["agent"]["active_version"] == "v1"


@pytest.mark.django_db
def test_building_environment_with_metadata_agent_definition_names_agent_in_list_and_detail(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "oss-e2e-crewai-game-builder")
    build = _payload(
        _building_job(agent, 2),
        metadata={"agent_definition_id": str(agent.id)},
    )

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    detail = _detail(auth_client, workspace, build.id)

    assert rows[str(build.id)]["agent"] == {
        "id": str(agent.id),
        "name": "oss-e2e-crewai-game-builder",
    }
    assert detail["overview"]["agent"]["id"] == str(agent.id)
    assert detail["overview"]["agent"]["name"] == "oss-e2e-crewai-game-builder"


@pytest.mark.django_db
def test_metadata_agent_fallback_ignores_other_org_workspace_and_deleted_agents(
    auth_client, organization, workspace, user
):
    other_org = Organization.objects.create(name="Other Org")
    foreign = _agent(other_org, None, "Foreign Agent")
    foreign_v = foreign.create_version(
        description="p", commit_message="v1", status="active"
    )
    other_ws = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_ws_agent = _agent(organization, other_ws, "Other Workspace Agent")
    other_ws_v = other_ws_agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    deleted = _agent(organization, workspace, "Deleted Agent")
    deleted_v = deleted.create_version(
        description="p", commit_message="v1", status="active"
    )
    AgentDefinition._base_manager.filter(id=deleted.id).update(deleted=True)

    anchor = _agent(organization, workspace, "Anchor")
    foreign_job = _payload(
        _building_job(anchor, 3),
        metadata={
            "agent_version_id": str(foreign_v.id),
            "agent_definition_id": str(foreign.id),
        },
    )
    other_ws_job = _payload(
        _building_job(anchor, 4),
        metadata={
            "agent_version_id": str(other_ws_v.id),
            "agent_definition_id": str(other_ws_agent.id),
        },
    )
    deleted_job = _payload(
        _building_job(anchor, 5),
        metadata={
            "agent_version_id": str(deleted_v.id),
            "agent_definition_id": str(deleted.id),
        },
    )

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    assert rows[str(foreign_job.id)]["agent"] is None
    assert rows[str(other_ws_job.id)]["agent"] is None
    assert rows[str(deleted_job.id)]["agent"] is None
    assert overview_agent(foreign_job) is None
    assert overview_agent(other_ws_job) is None
    assert overview_agent(deleted_job) is None


@pytest.mark.django_db
def test_linked_environment_with_workspaceless_run_test_resolves_agent(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Legacy Linked Agent")
    env = _environment(agent, 5)
    RunTest._base_manager.filter(id=env.run_test_id).update(workspace=None)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    detail = _detail(auth_client, workspace, env.id)

    assert rows[str(env.id)]["agent"] == {
        "id": str(agent.id),
        "name": "Legacy Linked Agent",
    }
    assert detail["overview"]["agent"]["name"] == "Legacy Linked Agent"


@pytest.mark.django_db
def test_building_environment_scenario_count_matches_target_despite_partial_indexing(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "oss-e2e-react-agent")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    build = _set(
        _building_job(agent, 6, scenario_count=30, stage="generating_scenarios"),
        agent_version=version,
    )
    # Gateway polls index scenarios incrementally while authoring is still running.
    _index_partial(build, 1)
    assert HostedHarnessScenario.no_workspace_objects.filter(job=build).count() == 1

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    detail = _detail(auth_client, workspace, build.id)
    assert rows[str(build.id)]["scenario_count"] == 30
    assert detail["overview"]["scenario_count"] == 30

    _index_partial(build, 12)
    _set(build, current_stage="validating_scenarios")
    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    detail = _detail(auth_client, workspace, build.id)
    assert rows[str(build.id)]["scenario_count"] == 30
    assert detail["overview"]["scenario_count"] == 30

    # Retry wait during authoring keeps the target count; during a run, registered count wins.
    _set(build, state=State.RETRY_WAIT, current_stage="validating_scenarios")
    assert scenario_count(build) == 30
    _set(build, state=State.RETRY_WAIT, current_stage="running")
    assert scenario_count(build) == 12

    # Once completed (e.g. capped by yield) or failed, registered count becomes the truth.
    _set(build, state=State.COMPLETED, current_stage="completed")
    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    detail = _detail(auth_client, workspace, build.id)
    assert rows[str(build.id)]["scenario_count"] == 12
    assert detail["overview"]["scenario_count"] == 12

    _set(build, state=State.FAILED, current_stage="generating_scenarios")
    assert scenario_count(build) == 12


@pytest.mark.django_db
def test_an_environment_whose_every_scenario_was_removed_reports_none(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "oss-e2e-react-agent")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    emptied, never = (
        _set(
            _building_job(agent, minute, scenario_count=2),
            agent_version=version,
            state=State.COMPLETED,
            current_stage="completed",
        )
        for minute in (7, 8)
    )
    _index_partial(emptied, 2)
    # An edit that removes every scenario saves an empty suite.
    index_scenarios(emptied, [], prune=True)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}
    detail = _detail(auth_client, workspace, emptied.id)
    assert rows[str(emptied.id)]["scenario_count"] == 0
    assert detail["overview"]["scenario_count"] == 0
    assert scenario_count(emptied) == 0
    # One that never registered a scenario still reports the count it asked for.
    assert rows[str(never.id)]["scenario_count"] == 2
    assert scenario_count(never) == 2


@pytest.mark.django_db
def test_metadata_agent_lookup_query_count_is_constant_with_page_size(
    auth_client, organization, workspace, django_assert_num_queries
):
    agent = _agent(organization, workspace, "Batch Agent")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    for minute in range(6):
        _payload(
            _building_job(agent, minute),
            metadata=(
                {"design_review": {"agent_version_id": str(version.id)}}
                if minute % 2 == 0
                else {"agent_definition_id": str(agent.id)}
            ),
        )

    _get(auth_client, workspace, limit=2)
    _get(auth_client, workspace, limit=6)
    with CaptureQueriesContext(connection) as small:
        first = _get(auth_client, workspace, limit=2)
    with django_assert_num_queries(len(small)):
        page = _get(auth_client, workspace, limit=6)

    assert len(first["results"]) == 2
    assert len(page["results"]) == 6
    for row in page["results"]:
        assert row["agent"] == {"id": str(agent.id), "name": "Batch Agent"}
