import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization
from accounts.models.workspace import Workspace
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from integrations.services.github_app import GitHubAppError, _repositories_key
from integrations.services.source_hosts import Repository
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSetup,
    CallExecution,
    HarnessAgentVersionRuntime,
    HarnessEnvironmentVersion,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.selectors.agent_environments import OWNER, environment_jobs, owned_by
from simulate.services.agent_setup import store_agent
from simulate.services.hosted_harness import (
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    register_attempt,
)
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_harness_provider import _v1_payload
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project
from tracer.services.observability_switch import PREREQUISITES, ObservabilityRefused

AGENTS = "/simulate/agent-definitions/"
ENVIRONMENTS = "/simulate/api/harness-environments/"
START = timezone.now() - timedelta(days=30)


def _agent(organization, workspace, name, provider="vapi"):
    return AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description=f"{name} prompt",
        provider=provider,
        organization=organization,
        workspace=workspace,
    )


def _run_test(agent, name="Suite"):
    return RunTest.objects.create(
        name=name,
        agent_definition=agent,
        organization=agent.organization,
        workspace=agent.workspace,
    )


def _at(model, row, minutes):
    model.all_objects.filter(id=row.id).update(
        created_at=START + timedelta(minutes=minutes)
    )


def _job(run_test, *, minutes, environment=None, execution=None, kind="github"):
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=run_test.organization,
        workspace=run_test.workspace,
        run_test=run_test,
        environment=environment,
        test_execution=execution,
        name=f"env-{minutes}",
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={"source": {"kind": kind}, "metadata": {}},
    )
    _at(HostedHarnessJob, job, minutes)
    return job


def _environment(agent, minutes, kind="github"):
    return _job(_run_test(agent, f"suite-{minutes}"), minutes=minutes, kind=kind)


def _pinned_environment(agent, minutes):
    version = agent.create_version(
        description="p", commit_message=f"v{minutes}", status="active"
    )
    job = _job(_run_test(agent, f"pinned-{minutes}"), minutes=minutes)
    HostedHarnessJob.all_objects.filter(id=job.id).update(
        run_test=None, agent_version=version
    )
    return job


def _execution(run_test, minutes, **fields):
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=run_test.agent_definition,
        **{"status": TestExecution.ExecutionStatus.COMPLETED, **fields},
    )
    _at(TestExecution, execution, minutes)
    return execution


def _receipts(job, *statuses):
    """A receipt and its graded call per status."""
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    scenario = Scenarios.objects.create(
        name="Graded",
        source="seed",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=job.organization,
        workspace=job.workspace,
    )
    for index, receipt_status in enumerate(statuses):
        HostedHarnessReceipt.objects.create(
            job=job,
            attempt=attempt,
            scenario=HostedHarnessScenario.objects.create(
                job=job,
                scenario_key=f"scenario-{index}",
                call_execution=CallExecution.objects.create(
                    test_execution=job.test_execution,
                    scenario=scenario,
                    status=CallExecution.CallStatus.COMPLETED,
                    simulation_call_type=CallExecution.SimulationCallType.TEXT,
                    call_metadata={"harness_outcome_status": receipt_status},
                ),
            ),
            attempt_number=1,
            digest="sha256:" + str(index).zfill(64),
            status=receipt_status,
            body={},
        )


def _rows(auth_client):
    response = auth_client.get(AGENTS, {"limit": 50})
    assert response.status_code == status.HTTP_200_OK, response.content
    return {row["agent_name"]: row for row in response.json()["results"]}


@pytest.mark.django_db
def test_list_tells_a_code_agent_from_a_hosted_one(
    auth_client, organization, workspace
):
    code = _agent(organization, workspace, "Harbor Hotels", provider="")
    version = code.create_version(description="", commit_message="v1", status="active")
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")
    built = _environment(code, 1, kind="archive")
    hosted = _agent(organization, workspace, "Northwind")
    hosted.create_version(description="p", commit_message="v1", status="active")
    hosted.create_version(description="p2", commit_message="v2", status="active")

    rows = _rows(auth_client)

    assert {
        key: rows["Harbor Hotels"][key]
        for key in ("agent_kind", "source", "version_count", "environment_count")
    } == {
        "agent_kind": "source",
        "source": "archive",
        "version_count": 1,
        "environment_count": 1,
    }
    assert rows["Harbor Hotels"]["environments"] == [
        {"id": str(built.id), "name": "env-1"}
    ]
    assert {
        key: rows["Northwind"][key]
        for key in ("agent_kind", "source", "version_count", "environment_count")
    } == {
        "agent_kind": None,
        "source": "vapi",
        "version_count": 2,
        "environment_count": 0,
    }
    assert rows["Northwind"]["environments"] == []
    assert "environment_name" not in rows["Northwind"]


@pytest.mark.django_db
def test_a_code_agent_without_an_environment_takes_its_newest_version_source(
    auth_client, organization, workspace
):
    upload = _agent(organization, workspace, "Fresh Upload", provider="")
    first = upload.create_version(description="", commit_message="v1", status="draft")
    second = upload.create_version(description="", commit_message="v2", status="draft")
    store_agent(agent_version_id=second.id, agent=source_agent(), sdk_version="0.2.3")
    for version, kind in ((first, "github"), (second, "archive")):
        HarnessAgentVersionRuntime.objects.create(
            agent_version=version,
            agent_definition=upload,
            organization=organization,
            hash="sha256:" + str(version.version_number) * 64,
            source_kind=kind,
            trigger="creation",
        )

    row = _rows(auth_client)["Fresh Upload"]

    assert (row["agent_kind"], row["source"], row["environment_count"]) == (
        "source",
        "archive",
        0,
    )


@pytest.mark.django_db
def test_a_code_agent_whose_first_reading_failed_keeps_its_source(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Unread Repo", provider="")
    version = agent.create_version(description="", commit_message="v1", status="draft")
    HarnessAgentVersionRuntime.objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=organization,
        hash="sha256:" + "1" * 64,
        source_kind="github",
        trigger="connect",
    )

    row = _rows(auth_client)["Unread Repo"]

    assert (row["agent_kind"], row["source"]) == (None, "github")


@pytest.mark.django_db
def test_list_counts_every_environment_and_lists_the_five_oldest(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Busy Agent")
    environments = [_environment(agent, minutes) for minutes in (6, 2, 4, 1, 5, 3)]
    gone = _environment(agent, 0)
    HostedHarnessJob.all_objects.filter(id=gone.id).update(deleted=True)
    _job(environments[0].run_test, minutes=9, environment=environments[0])

    row = _rows(auth_client)["Busy Agent"]

    assert row["environment_count"] == 6
    assert [entry["name"] for entry in row["environments"]] == [
        "env-1",
        "env-2",
        "env-3",
        "env-4",
        "env-5",
    ]


def _observed(agent, user, *, enabled=True, link_production=False):
    project = Project.objects.create(
        name=f"{agent.agent_name} observe",
        organization=agent.organization,
        workspace=agent.workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        user=user,
    )
    row = ObservabilityProvider.objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=enabled,
        organization=agent.organization,
        workspace=agent.workspace,
    )
    fields = {"observability_provider": row}
    if link_production:
        fields["production_project"] = project
    AgentDefinition.objects.filter(id=agent.id).update(**fields)
    return project


def _names_in_order(auth_client, **filters):
    response = auth_client.get(AGENTS, {"limit": 50, **filters})
    assert response.status_code == status.HTTP_200_OK, response.content
    return [row["agent_name"] for row in response.json()["results"]]


def _names(auth_client, **filters):
    return sorted(_names_in_order(auth_client, **filters))


@pytest.mark.django_db
def test_list_filters_by_type_source_environments_and_observe_project(
    auth_client, organization, workspace, user
):
    _agent(organization, workspace, "Vapi Line")
    retell = _agent(organization, workspace, "Retell Line", provider="retell")
    AgentDefinition.objects.filter(id=retell.id).update(
        agent_type=AgentDefinition.AgentTypeChoices.VOICE
    )
    code = _agent(organization, workspace, "Harbor Hotels", provider="")
    version = code.create_version(description="", commit_message="v1", status="active")
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")
    _environment(code, 1, kind="archive")
    observed = _agent(organization, workspace, "Observed", provider="bland")
    _observed(observed, user, link_production=True)
    switched_off = _agent(organization, workspace, "Switched Off", provider="bland")
    _observed(switched_off, user, enabled=False)
    project_gone = _agent(organization, workspace, "Project Gone", provider="bland")
    project = _observed(project_gone, user, link_production=True)
    Project.objects.filter(id=project.id).update(deleted=True)
    everyone = sorted(
        [
            "Vapi Line",
            "Retell Line",
            "Harbor Hotels",
            "Observed",
            "Switched Off",
            "Project Gone",
        ]
    )

    assert _names(auth_client, agent_type="voice") == ["Retell Line"]
    assert _names(auth_client, source=["vapi", "retell"]) == [
        "Retell Line",
        "Vapi Line",
    ]
    assert _names(auth_client, source="archive") == ["Harbor Hotels"]
    assert _names(auth_client, environments="with") == ["Harbor Hotels"]
    assert _names(auth_client, environments=["with", "without"]) == everyone
    assert _names(auth_client, observe="linked") == ["Observed"]
    assert _names(auth_client, observe="not_linked") == [
        name for name in everyone if name != "Observed"
    ]
    assert _names(auth_client, observe=["linked", "not_linked"]) == everyone
    assert _names(auth_client, observe=["not_linked", "linked"]) == everyone
    assert _names(
        auth_client, source="bland", environments="without", observe="not_linked"
    ) == ["Project Gone", "Switched Off"]


@pytest.mark.django_db
def test_the_source_filter_finds_phone_agents(auth_client, organization, workspace):
    _agent(organization, workspace, "Phone Line", provider="phone")
    _agent(organization, workspace, "Vapi Line")

    assert _names(auth_client, source="phone") == ["Phone Line"]
    assert _names(auth_client, source=["phone", "vapi"]) == ["Phone Line", "Vapi Line"]


@pytest.mark.django_db
def test_the_observe_filter_reads_each_agent_the_way_its_column_does(
    auth_client, organization, workspace, user
):
    linked_code = _code_agent(organization, workspace, "Code Linked")
    _observed(linked_code, user, enabled=False)
    AgentDefinition.objects.filter(id=linked_code.id).update(
        production_project=_observe_project(organization, workspace, "Production")
    )
    unlinked_code = _code_agent(organization, workspace, "Code Switched On")
    _observed(unlinked_code, user)
    hosted = _agent(organization, workspace, "Hosted Live", provider="bland")
    _observed(hosted, user, link_production=True)
    removed = _agent(
        organization, workspace, "Hosted Project Deleted", provider="bland"
    )
    removed_project = _observed(removed, user, link_production=True)
    Project.all_objects.filter(id=removed_project.id).update(deleted=True)

    assert _names(auth_client, observe="linked") == ["Code Linked", "Hosted Live"]
    assert _names(auth_client, observe="not_linked") == [
        "Code Switched On",
        "Hosted Project Deleted",
    ]
    rows = _rows(auth_client)
    assert rows["Code Linked"]["observe_project"]["name"] == "Production"
    assert rows["Code Switched On"]["observe_project"] is None
    assert rows["Hosted Live"]["observe_project"] is not None
    assert rows["Hosted Project Deleted"]["observe_project"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "filters",
    [
        {"environments": "sometimes"},
        {"source": "not-a-source"},
        {"source": ["vapi", "not-a-source"]},
        {"observe": "maybe"},
        {"agent_type": "fax"},
        {"ordering": "organization_id"},
        {"ordering": "--agent_name"},
    ],
)
def test_list_rejects_a_filter_value_it_does_not_know(auth_client, filters):
    response = auth_client.get(AGENTS, filters)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


@pytest.mark.django_db
def test_the_livekit_source_covers_bridged_livekit_agents(
    auth_client, organization, workspace
):
    _agent(organization, workspace, "Direct", provider="livekit")
    _agent(organization, workspace, "Bridged", provider="livekit_bridge")
    _agent(organization, workspace, "Hosted")

    assert _names(auth_client, source="livekit") == ["Bridged", "Direct"]


@pytest.mark.django_db
def test_an_environment_without_a_test_yet_still_holds_its_agent(
    auth_client, organization, workspace
):
    pinned = _agent(organization, workspace, "Pinned")
    _pinned_environment(pinned, 1)
    _agent(organization, workspace, "Idle")

    assert _names(auth_client, environments="with") == ["Pinned"]
    assert _names(auth_client, environments="without") == ["Idle"]
    assert _rows(auth_client)["Pinned"]["environment_count"] == 1

    response = auth_client.delete(
        AGENTS, {"agent_ids": [str(pinned.id)]}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["skipped_agent_ids"] == [str(pinned.id)]
    pinned.refresh_from_db()
    assert pinned.deleted is False


@pytest.mark.django_db
def test_a_filtered_list_counts_and_pages_only_the_matching_agents(
    auth_client, organization, workspace
):
    for index in range(5):
        _agent(organization, workspace, f"Retell {index}", provider="retell")
    for index in range(3):
        _agent(organization, workspace, f"Vapi {index}")

    pages = [
        auth_client.get(AGENTS, {"source": "retell", "limit": 2, "page": page})
        for page in (1, 2, 3)
    ]

    for response in pages:
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["count"] == 5
    names = [row["agent_name"] for page in pages for row in page.json()["results"]]
    assert sorted(names) == [f"Retell {index}" for index in range(5)]
    assert len(set(names)) == 5
    assert [len(page.json()["results"]) for page in pages] == [2, 2, 1]


def _ordered_names(auth_client, ordering):
    names = []
    for page in (1, 2):
        response = auth_client.get(
            AGENTS, {"ordering": ordering, "limit": 2, "page": page}
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        names += [row["agent_name"] for row in response.json()["results"]]
    return names


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("ordering", "expected"),
    [
        ("agent_name", ["alpha", "Bravo", "Charlie", "delta"]),
        ("agent_type", ["Charlie", "alpha", "Bravo", "delta"]),
        ("source", ["Bravo", "delta", "alpha", "Charlie"]),
        ("latest_version", ["Bravo", "alpha", "delta", "Charlie"]),
        ("observe_project", ["delta", "alpha", "Charlie", "Bravo"]),
        ("environment_count", ["Charlie", "Bravo", "alpha", "delta"]),
        ("updated_at", ["alpha", "Bravo", "Charlie", "delta"]),
        ("created_at", ["delta", "Charlie", "Bravo", "alpha"]),
        ("-agent_name", ["delta", "Charlie", "Bravo", "alpha"]),
        ("-agent_type", ["delta", "Bravo", "Charlie", "alpha"]),
        ("-source", ["alpha", "delta", "Bravo", "Charlie"]),
        ("-latest_version", ["delta", "alpha", "Bravo", "Charlie"]),
        ("-observe_project", ["alpha", "delta", "Charlie", "Bravo"]),
        ("-environment_count", ["delta", "alpha", "Charlie", "Bravo"]),
        ("-updated_at", ["delta", "Charlie", "Bravo", "alpha"]),
        ("-created_at", ["alpha", "Bravo", "Charlie", "delta"]),
    ],
)
def test_ordering_ranks_every_agent_before_paging(
    auth_client, organization, workspace, user, ordering, expected
):
    voice = AgentDefinition.AgentTypeChoices.VOICE
    text = AgentDefinition.AgentTypeChoices.TEXT
    # Name, provider, type, inbound, versions, tracing project, environments.
    agents = [
        ("alpha", "vapi", text, True, 2, "Zulu traces", 1),
        ("Bravo", "bland", voice, True, 1, None, 0),
        ("Charlie", "", text, True, 0, None, 0),
        ("delta", "retell", voice, False, 3, "acme traces", 2),
    ]
    for index, row in enumerate(agents):
        name, provider, agent_type, inbound, versions, project, environments = row
        agent = _agent(organization, workspace, name, provider=provider)
        for number in range(versions):
            agent.create_version(
                description="p", commit_message=f"v{number}", status="active"
            )
        for number in range(environments):
            _environment(agent, index * 10 + number)
        AgentDefinition.objects.filter(id=agent.id).update(
            agent_type=agent_type,
            inbound=inbound,
            production_project=project
            and _observe_project(organization, workspace, project),
            updated_at=START + timedelta(days=index),
            created_at=START - timedelta(days=index),
        )

    assert _ordered_names(auth_client, ordering) == expected


@pytest.mark.django_db
def test_ordering_by_source_ranks_a_code_agent_by_its_listed_source(
    auth_client, organization, workspace
):
    _agent(organization, workspace, "Vapi Line")
    _agent(organization, workspace, "Retell Line", provider="retell")
    _agent(organization, workspace, "Bland Line", provider="bland")
    upload = _agent(organization, workspace, "Harbor Hotels", provider="")
    _environment(upload, 1, kind="archive")

    assert _ordered_names(auth_client, "source") == [
        "Bland Line",
        "Retell Line",
        "Harbor Hotels",
        "Vapi Line",
    ]
    assert _names_in_order(
        auth_client, ordering="-source", source=["archive", "vapi"]
    ) == ["Vapi Line", "Harbor Hotels"]


@pytest.mark.django_db
def test_a_pinned_agent_stays_first_under_an_ordering(
    auth_client, organization, workspace
):
    _agent(organization, workspace, "Alpha")
    pinned = _agent(organization, workspace, "Zulu")
    _agent(organization, workspace, "Bravo")

    assert _names_in_order(
        auth_client, ordering="agent_name", agent_definition_id=str(pinned.id)
    ) == ["Zulu", "Alpha", "Bravo"]


@pytest.mark.django_db
def test_bulk_delete_skips_agents_still_used_in_an_environment(
    auth_client, organization, workspace
):
    tested = _agent(organization, workspace, "Northwind")
    tested_version = tested.create_version(
        description="p", commit_message="v1", status="active"
    )
    _environment(tested, 1)
    _environment(tested, 2)
    also_tested = _agent(organization, workspace, "Harbor Hotels")
    _environment(also_tested, 3)
    idle = _agent(organization, workspace, "Spare")
    idle_version = idle.create_version(
        description="p", commit_message="v1", status="active"
    )

    response = auth_client.delete(
        AGENTS,
        {"agent_ids": [str(tested.id), str(idle.id), str(also_tested.id)]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert (body["agents_updated"], body["versions_updated"]) == (1, 1)
    assert body["skipped_agent_ids"] == [str(tested.id), str(also_tested.id)]
    for row in (idle, idle_version):
        row.refresh_from_db()
        assert row.deleted is True
    for row in (tested, tested_version, also_tested):
        row.refresh_from_db()
        assert row.deleted is False
    assert _names(auth_client) == ["Harbor Hotels", "Northwind"]


@pytest.mark.django_db
def test_bulk_delete_of_only_tested_agents_deletes_nothing(
    auth_client, organization, workspace
):
    tested = _agent(organization, workspace, "Northwind")
    _environment(tested, 1)

    response = auth_client.delete(
        AGENTS, {"agent_ids": [str(tested.id)]}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert (body["agents_updated"], body["versions_updated"]) == (0, 0)
    assert body["skipped_agent_ids"] == [str(tested.id)]
    tested.refresh_from_db()
    assert tested.deleted is False


@pytest.mark.django_db
def test_bulk_delete_removes_idle_agents_with_their_versions(
    auth_client, organization, workspace
):
    free = _agent(organization, workspace, "Free")
    free_version = free.create_version(
        description="p", commit_message="v1", status="active"
    )
    left_behind = _agent(organization, workspace, "Environment Gone")
    gone = _environment(left_behind, 2)
    HostedHarnessJob.all_objects.filter(id=gone.id).update(deleted=True)
    already_gone = _agent(organization, workspace, "Already Gone")
    AgentDefinition.objects.filter(id=already_gone.id).update(deleted=True)

    response = auth_client.delete(
        AGENTS,
        {"agent_ids": [str(free.id), str(left_behind.id), str(already_gone.id)]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert (body["agents_updated"], body["versions_updated"]) == (2, 1)
    assert body["skipped_agent_ids"] == []
    for row in (free, free_version, left_behind):
        row.refresh_from_db()
        assert row.deleted is True
    assert _names(auth_client) == []


@pytest.mark.django_db
def test_detail_reports_kind_source_count_and_the_switch(
    auth_client, organization, workspace, user
):
    agent = _agent(organization, workspace, "Northwind")
    _environment(agent, 1)
    project = Project.objects.create(
        name="northwind",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        user=user,
    )
    row = ObservabilityProvider.objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    AgentDefinition.objects.filter(id=agent.id).update(observability_provider=row)

    def detail():
        response = auth_client.get(f"{AGENTS}{agent.id}/")
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        return (
            body["agent_kind"],
            body["source"],
            body["environment_count"],
            body["observability_enabled"],
        )

    assert detail() == (None, "vapi", 1, True)
    Project.objects.filter(id=project.id).update(deleted=True)
    assert detail() == (None, "vapi", 1, False)
    AgentDefinition.objects.filter(id=agent.id).update(observability_provider=None)
    assert detail() == (None, "vapi", 1, False)


@pytest.mark.django_db
def test_runs_list_environment_and_simulate_runs_newest_first(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    environment = _environment(agent, 1)
    first = _execution(environment.run_test, 10, agent_version=version)
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        test_execution=first
    )
    second = _execution(environment.run_test, 20)
    rerun = _job(
        environment.run_test, minutes=20, environment=environment, execution=second
    )
    _receipts(rerun, "passed", "passed", "failed", "errored", "skipped")
    old = _run_test(agent, "Old refill check")
    legacy = _execution(old, 30)
    removed = _execution(old, 40)
    TestExecution.all_objects.filter(id=removed.id).update(deleted=True)

    response = auth_client.get(f"{AGENTS}{agent.id}/runs/")

    assert response.status_code == status.HTTP_200_OK, response.content
    runs = response.json()["results"]
    assert [run["test_execution_id"] for run in runs] == [
        str(legacy.id),
        str(second.id),
        str(first.id),
    ]
    assert runs[0] | {"started_at": None, "completed_at": None} == {
        "kind": "simulate",
        "test_execution_id": str(legacy.id),
        "run_test_id": str(old.id),
        "run_test_name": "Old refill check",
        "run_number": 1,
        "status": "completed",
        "stop": None,
        "status_reason": None,
        "environment": None,
        "agent_version": None,
        "environment_version": None,
        "partial": None,
        "outcome_passed": None,
        "outcome_failed": None,
        "outcome_errored": None,
        "outcome_skipped": None,
        "outcome_cancelled": None,
        "outcome_no_score": None,
        # A run without receipts has no counts here: no verdict and no rate.
        "outcome_status": None,
        "pass_rate": None,
        "scored": None,
        # Its trials as the run's own page reads them: none ran to a verdict yet.
        "trials_passed": 0,
        "trials_evaluated": 0,
        "trials_inconclusive": 0,
        "trials_excluded_not_comparable": 0,
        "trial_pass_rate": None,
        # No scenario ran, and no completed run of its run test came before it.
        "scenarios_passed": 0,
        "scenarios_flaky": 0,
        "scenarios_failed": 0,
        "scenarios_running": 0,
        "scenarios_not_scored": 0,
        "scenario_pass_rate": None,
        "previous_run_id": None,
        "delta_scenario_pass_rate": None,
        "delta_trial_pass_rate": None,
        "delta_flaky": None,
        # Its pass rate as the run's own page and compare read it: no call passed or failed yet.
        "graded_passed": 0,
        "graded_measured": 0,
        "graded_pass_rate": None,
        "started_at": None,
        "completed_at": None,
    }
    assert (runs[1]["kind"], runs[1]["run_number"], runs[1]["environment"]) == (
        "environment",
        2,
        {"id": str(environment.id), "name": "env-1"},
    )
    # Infrastructure errors are reported separately from genuine failures and excluded from scoring.
    assert (
        runs[1]["outcome_passed"],
        runs[1]["outcome_failed"],
        runs[1]["outcome_errored"],
        runs[1]["outcome_skipped"],
    ) == (2, 1, 1, 1)
    # The failed receipt makes the verdict failed; the skipped receipt remains in the base.
    assert (runs[1]["outcome_status"], runs[1]["pass_rate"], runs[1]["scored"]) == (
        "failed",
        50,
        4,
    )
    assert (runs[2]["run_number"], runs[2]["agent_version"]) == (
        1,
        {"id": str(version.id), "version_number": version.version_number},
    )
    assert (runs[2]["outcome_passed"], runs[2]["outcome_failed"]) == (0, 0)


@pytest.mark.django_db
def test_runs_of_a_deleted_test_are_left_out(auth_client, organization, workspace):
    agent = _agent(organization, workspace, "Northwind")
    kept = _execution(_run_test(agent, "Kept"), 10)
    removed_test = _run_test(agent, "Removed")
    _execution(removed_test, 20)
    RunTest.all_objects.filter(id=removed_test.id).update(deleted=True)

    runs = auth_client.get(f"{AGENTS}{agent.id}/runs/").json()["results"]

    assert [run["test_execution_id"] for run in runs] == [str(kept.id)]


@pytest.mark.django_db
def test_runs_of_a_deleted_environment_are_left_out_and_the_count_agrees(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    live = _environment(agent, 1)
    live_run = _execution(live.run_test, 10)
    HostedHarnessJob.no_workspace_objects.filter(id=live.id).update(
        test_execution=live_run
    )
    gone = _environment(agent, 2)
    own_run = _execution(gone.run_test, 20)
    HostedHarnessJob.no_workspace_objects.filter(id=gone.id).update(
        test_execution=own_run
    )
    rerun_execution = _execution(gone.run_test, 30)
    _job(gone.run_test, minutes=30, environment=gone, execution=rerun_execution)
    HostedHarnessJob.all_objects.filter(id=gone.id).update(deleted=True)

    runs = auth_client.get(f"{AGENTS}{agent.id}/runs/").json()["results"]
    detail = auth_client.get(f"{AGENTS}{agent.id}/").json()

    assert [run["test_execution_id"] for run in runs] == [str(live_run.id)]
    assert detail["environment_count"] == 1


@pytest.mark.django_db
def test_an_environment_of_a_deleted_test_is_not_counted(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    live = _environment(agent, 1)
    gone = _environment(agent, 2)
    RunTest.all_objects.filter(id=gone.run_test_id).update(deleted=True)

    detail = auth_client.get(f"{AGENTS}{agent.id}/").json()
    row = _rows(auth_client)["Northwind"]

    assert detail["environment_count"] == 1
    assert row["environment_count"] == 1
    assert [ref["id"] for ref in row["environments"]] == [str(live.id)]


@pytest.mark.django_db
def test_runs_limit_defaults_to_five_and_rejects_out_of_range(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    suite = _run_test(agent)
    for minutes in range(7):
        _execution(suite, minutes)
    url = f"{AGENTS}{agent.id}/runs/"

    assert len(auth_client.get(url).json()["results"]) == 5
    assert len(auth_client.get(url, {"limit": 2}).json()["results"]) == 2
    for limit in (0, 21, "many"):
        response = auth_client.get(url, {"limit": limit})
        assert response.status_code == status.HTTP_400_BAD_REQUEST, limit


@pytest.mark.django_db
def test_runs_of_an_agent_in_another_organization_404(auth_client, workspace):
    stranger = Organization.objects.create(name="Other Organization")
    foreign = AgentDefinition.no_workspace_objects.create(
        agent_name="Foreign",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="x",
        organization=stranger,
    )

    for url in (f"{AGENTS}{foreign.id}/runs/", f"{AGENTS}{uuid.uuid4()}/runs/"):
        response = auth_client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND, url


@pytest.mark.django_db
def test_environments_filter_by_agent_and_carry_their_last_run(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    tested = _environment(agent, 1)
    _execution(tested.run_test, 10)
    latest = _execution(tested.run_test, 20)
    rerun = _job(tested.run_test, minutes=20, environment=tested, execution=latest)
    _receipts(rerun, "passed", "failed")
    untested = _environment(agent, 2)
    other = _environment(_agent(organization, workspace, "Other"), 3)
    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}

    response = auth_client.get(
        ENVIRONMENTS, {"agent_definition_id": agent.id}, **headers
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["id"]: row for row in response.json()["results"]}
    assert set(rows) == {str(tested.id), str(untested.id)}
    last_run = rows[str(tested.id)]["last_run"]
    assert (last_run["test_execution_id"], last_run["run_number"]) == (
        str(latest.id),
        2,
    )
    assert (last_run["outcome_passed"], last_run["outcome_failed"]) == (1, 1)
    assert (last_run["trial_pass_rate"], last_run["trials_evaluated"]) == (50.0, 2)
    # The pass rate the agent's pages show: the run page's, over the calls that passed or failed.
    assert (last_run["graded_pass_rate"], last_run["graded_measured"]) == (50.0, 2)
    assert rows[str(untested.id)]["last_run"] is None
    everything = auth_client.get(ENVIRONMENTS, **headers).json()["results"]
    assert {row["id"] for row in everything} == {
        str(tested.id),
        str(untested.id),
        str(other.id),
    }
    assert all("last_run" in row for row in everything)


def _tested_environment(agent, minutes):
    """An environment whose last run made one call, as the list's last-run column reads it."""
    environment = _environment(agent, minutes)
    execution = _execution(environment.run_test, minutes + 10)
    rerun = _job(
        environment.run_test,
        minutes=minutes + 10,
        environment=environment,
        execution=execution,
    )
    _receipts(rerun, "passed")
    return environment


@pytest.mark.django_db
def test_the_environments_list_reads_last_runs_in_the_same_queries_however_many_rows(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
    for minutes in (1, 2):
        _tested_environment(agent, minutes * 100)
    with CaptureQueriesContext(connection) as two:
        auth_client.get(ENVIRONMENTS, **headers)
    for minutes in range(3, 9):
        _tested_environment(agent, minutes * 100)

    with CaptureQueriesContext(connection) as eight:
        response = auth_client.get(ENVIRONMENTS, **headers)

    rows = response.json()["results"]
    assert len(rows) == 8
    assert all(row["last_run"]["trials_passed"] == 1 for row in rows)
    assert len(eight.captured_queries) == len(two.captured_queries)


def _graded_environment(agent, minutes, eval_outputs):
    """An environment whose finished last run holds one call and one eval."""
    environment = _environment(agent, minutes)
    template = EvalTemplate.objects.create(
        name=f"graded-{uuid.uuid4().hex[:8]}",
        organization=agent.organization,
        workspace=agent.workspace,
        config={"output": "score"},
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )
    config = SimulateEvalConfig.objects.create(
        name="Graded eval",
        eval_template=template,
        run_test=environment.run_test,
        mapping={},
    )
    execution = _execution(environment.run_test, minutes, completed_at=timezone.now())
    _job(
        environment.run_test,
        minutes=minutes,
        environment=environment,
        execution=execution,
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=Scenarios.objects.create(
            name="Graded",
            source="seed",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=agent.organization,
            workspace=agent.workspace,
        ),
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={"harness_outcome_status": "passed"},
        eval_outputs=eval_outputs(str(config.id)),
    )
    return environment, str(config.id)


@pytest.mark.django_db
def test_an_environments_last_run_is_graded_by_its_own_evals_only(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    passing, passing_eval = _graded_environment(
        agent, 1, lambda eval_id: {eval_id: {"status": "completed", "output": 0.9}}
    )
    failing, failing_eval = _graded_environment(
        agent, 2, lambda eval_id: {eval_id: {"status": "completed", "output": 0.1}}
    )
    # The passing run also stores a failing score under the other run test's eval.
    call = CallExecution.objects.get(test_execution__run_test=passing.run_test)
    call.eval_outputs[failing_eval] = {"status": "completed", "output": 0.1}
    call.save(update_fields=["eval_outputs"])

    response = auth_client.get(
        ENVIRONMENTS,
        {"agent_definition_id": agent.id},
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["id"]: row["last_run"] for row in response.json()["results"]}
    passing_run, failing_run = rows[str(passing.id)], rows[str(failing.id)]
    assert (passing_run["trial_pass_rate"], passing_run["trials_evaluated"]) == (
        100.0,
        1,
    )
    assert (failing_run["trial_pass_rate"], failing_run["trials_evaluated"]) == (
        0.0,
        1,
    )


@pytest.mark.django_db
def test_environments_reject_an_agent_id_that_is_not_a_uuid(auth_client, workspace):
    response = auth_client.get(
        ENVIRONMENTS,
        {"agent_definition_id": "not-a-uuid"},
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_edit_passes_the_switch_through(auth_client, organization, workspace):
    agent = _agent(organization, workspace, "Northwind")
    url = f"{AGENTS}{agent.id}/edit/"

    with patch("simulate.views.agent_definition.set_agent_observability") as switch:
        on = auth_client.put(url, {"observability_enabled": True}, format="json")
        off = auth_client.put(url, {"observability_enabled": False}, format="json")
        untouched = auth_client.put(url, {"agent_name": "Northwind 2"}, format="json")

    assert (on.status_code, off.status_code, untouched.status_code) == (200, 200, 200)
    assert [call.kwargs["enabled"] for call in switch.call_args_list] == [True, False]
    assert all(
        call.kwargs["agent_definition"].id == agent.id for call in switch.call_args_list
    )
    assert all(call.kwargs["workspace"] == workspace for call in switch.call_args_list)


def _signed_in(organization, workspace, *, org_role, org_level, ws_role, ws_level):
    """A client that goes through the real login and auth class, unlike the
    forced-auth fixture, so the workspace write-role check actually runs."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership

    member = User.objects.create_user(
        email=f"switch-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Switch tester",
        organization=organization,
        organization_role=org_role,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": ws_role,
            "level": ws_level,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": member.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.mark.django_db
def test_a_workspace_viewer_cannot_flip_the_switch_or_save_anything(
    organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    viewer = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )

    with patch("simulate.views.agent_definition.set_agent_observability") as switch:
        response = viewer.put(
            f"{AGENTS}{agent.id}/edit/",
            {"observability_enabled": True, "agent_name": "Renamed"},
            format="json",
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.data["detail"] == (
        "Viewers can't edit an agent. Ask a workspace admin for the Member role."
    )
    switch.assert_not_called()
    agent.refresh_from_db()
    assert agent.agent_name == "Northwind"


@pytest.mark.django_db
def test_a_workspace_member_can_still_flip_the_switch(organization, workspace):
    agent = _agent(organization, workspace, "Northwind")
    member = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    with patch("simulate.views.agent_definition.set_agent_observability") as switch:
        response = member.put(
            f"{AGENTS}{agent.id}/edit/",
            {"observability_enabled": True},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert [call.kwargs["enabled"] for call in switch.call_args_list] == [True]


@pytest.mark.django_db
def test_a_refused_switch_saves_nothing_from_the_same_edit(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    refusal = ObservabilityRefused([PREREQUISITES["credential"]])

    with patch(
        "simulate.views.agent_definition.set_agent_observability", side_effect=refusal
    ):
        response = auth_client.put(
            f"{AGENTS}{agent.id}/edit/",
            {"observability_enabled": True, "agent_name": "Renamed"},
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "API key is required" in response.json()["message"]
    agent.refresh_from_db()
    assert agent.agent_name == "Northwind"


@pytest.mark.django_db
def test_version_detail_leaves_the_stored_agent_to_its_own_endpoint(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Harbor Hotels", provider="")
    stored = agent.create_version(description="", commit_message="v1", status="active")
    store_agent(agent_version_id=stored.id, agent=source_agent(), sdk_version="0.2.3")
    bare = agent.create_version(description="", commit_message="v2", status="active")

    for version in (stored, bare):
        detail = auth_client.get(f"{AGENTS}{agent.id}/versions/{version.id}/")
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert "agent_details" not in detail.json()
    endpoint = auth_client.get(f"{AGENTS}{agent.id}/versions/{stored.id}/agent/")
    assert endpoint.status_code == status.HTTP_200_OK, endpoint.content
    assert endpoint.json()


@pytest.mark.django_db
def test_version_detail_masks_the_key_wherever_it_is_saved(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    own = agent.create_version(description="p", commit_message="v1", status="active")
    ProviderCredentials.objects.create(
        agent_version=own, provider_type="vapi", api_key="sk-version-key-123456"
    )
    legacy_agent = _agent(organization, workspace, "Legacy")
    legacy = legacy_agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    ProviderCredentials.objects.create(
        agent_definition=legacy_agent,
        provider_type="vapi",
        api_key="sk-legacy-key-654321",
    )
    keyless_agent = _agent(organization, workspace, "Keyless")
    keyless = keyless_agent.create_version(
        description="p", commit_message="v1", status="active"
    )

    def key(owner, version):
        return auth_client.get(f"{AGENTS}{owner.id}/versions/{version.id}/").json()[
            "api_key"
        ]

    for value, secret in (
        (key(agent, own), "sk-version-key-123456"),
        (key(legacy_agent, legacy), "sk-legacy-key-654321"),
    ):
        assert value and value != secret and secret not in value
    assert key(keyless_agent, keyless) is None


@pytest.mark.django_db
def test_a_run_records_the_version_it_resolves_and_a_pin_still_wins(
    organization, workspace
):
    from simulate.services.alk_simulate_ingestion import resolved_agent_version

    agent = _agent(organization, workspace, "Northwind")
    first = agent.create_version(description="p", commit_message="v1", status="active")
    suite = _run_test(agent)
    assert resolved_agent_version(suite) == first
    second = agent.create_version(
        description="p2", commit_message="v2", status="active"
    )
    assert resolved_agent_version(suite) == second
    suite.agent_version = first
    assert resolved_agent_version(suite) == first
    assert resolved_agent_version(RunTest(name="prompt run")) is None


@pytest.mark.django_db
def test_each_environment_run_records_the_latest_version_at_launch(user, workspace):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key="versions-environment",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Versions suite",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "scenario-a",
                    "name": "A",
                    "role": "customer",
                    "situation": "First situation",
                    "outcome": "First outcome",
                    "persona": {"name": "A"},
                }
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/authored.tar.gz",
    }
    environment.payload = payload
    environment.state = environment.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    agent = environment.run_test.agent_definition
    first = agent.latest_version or agent.create_version(
        description="p", commit_message="v1", status="active"
    )

    with override_settings(HARNESS_MAX_ARTIFACT_BYTES=10_737_418_240):
        before, _ = create_selected_harness_run(
            environment, scenario_keys=["scenario-a"], trials=1, idempotency_key="one"
        )
        second = agent.create_version(
            description="p2", commit_message="v2", status="active"
        )
        after, _ = create_selected_harness_run(
            environment, scenario_keys=["scenario-a"], trials=1, idempotency_key="two"
        )

    assert before.test_execution.agent_version_id == first.id
    assert after.test_execution.agent_version_id == second.id
    environment.run_test.refresh_from_db()
    assert environment.run_test.agent_version_id is None


def _environment_version(environment, number):
    return HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        version_number=number,
        status="active",
        origin="authoring",
        hash="sha256:" + str(number) * 64,
        archive_object_key=f"harness/environments/{number}.tar.gz",
        archive_sha256="",
        archive_size=0,
    )


def _register(environment, *keys, minutes):
    for key in keys:
        row = HostedHarnessScenario.objects.create(job=environment, scenario_key=key)
        _at(HostedHarnessScenario, row, minutes)


def _run_of(environment, minutes, keys):
    execution = _execution(environment.run_test, minutes, total_scenarios=len(keys))
    job = _job(
        environment.run_test,
        minutes=minutes,
        environment=environment,
        execution=execution,
    )
    job.payload = {**job.payload, "metadata": {"selected_scenario_keys": list(keys)}}
    # Trials multiply the calls, not the scenarios a run picked.
    job.scenario_count = len(keys) * 3
    job.save(update_fields=["payload", "scenario_count"])
    return execution, job


@pytest.mark.django_db
def test_runs_carry_the_environment_version_and_say_when_they_were_partial(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    environment = _environment(agent, 1)
    _register(environment, "a", "b", "c", "d", minutes=2)
    full, full_job = _run_of(environment, 10, ["a", "b", "c", "d"])
    full_job.environment_version = _environment_version(environment, 7)
    full_job.save(update_fields=["environment_version"])
    some, _ = _run_of(environment, 20, ["a", "b"])
    _register(environment, "e", minutes=30)
    simulate = _execution(_run_test(agent, "Old suite"), 40)

    response = auth_client.get(f"{AGENTS}{agent.id}/runs/", {"limit": 5})

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["test_execution_id"]: row for row in response.json()["results"]}
    assert rows[str(full.id)]["environment_version"]["version_number"] == 7
    # Every scenario the environment had then, though it gained one later.
    assert rows[str(full.id)]["partial"] is False
    assert rows[str(some.id)]["environment_version"] is None
    assert rows[str(some.id)]["partial"] is True
    assert rows[str(simulate.id)]["environment_version"] is None
    assert rows[str(simulate.id)]["partial"] is None


@pytest.mark.django_db
def test_a_scenario_removed_after_a_run_still_counts_for_that_run(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    environment = _environment(agent, 1)
    _register(environment, "a", "b", minutes=2)
    run, _ = _run_of(environment, 10, ["a"])
    removed = HostedHarnessScenario.objects.get(job=environment, scenario_key="b")
    HostedHarnessScenario.all_objects.filter(id=removed.id).update(
        deleted=True, deleted_at=START + timedelta(minutes=20)
    )

    rows = auth_client.get(f"{AGENTS}{agent.id}/runs/").json()["results"]

    assert [
        row["partial"] for row in rows if row["test_execution_id"] == str(run.id)
    ] == [True]


@pytest.mark.django_db
def _scenario_reads(captured):
    return [
        query["sql"]
        for query in captured.captured_queries
        if 'FROM "simulate_hosted_harness_scenario"' in query["sql"]
    ]


def test_run_summaries_read_every_environment_s_scenarios_in_one_query(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    for minutes in (1, 2, 3):
        environment = _environment(agent, minutes)
        _register(environment, "a", "b", minutes=minutes)
        _run_of(environment, minutes + 10, ["a"])
    url = f"{AGENTS}{agent.id}/runs/"
    with CaptureQueriesContext(connection) as one_page:
        auth_client.get(url, {"limit": 1})
    with CaptureQueriesContext(connection) as three_pages:
        response = auth_client.get(url, {"limit": 3})

    assert len(response.json()["results"]) == 3
    # The environments' scenarios are read once for the whole page and never grow
    # with the page size.
    assert len(_scenario_reads(one_page)) == len(_scenario_reads(three_pages)) == 1


@pytest.mark.django_db
def test_environments_carry_the_version_each_is_pinned_to(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    pinned = _environment(agent, 1)
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    pinned.agent_version = version
    pinned.save(update_fields=["agent_version"])
    unpinned = _environment(agent, 2)

    response = auth_client.get(
        ENVIRONMENTS,
        {"agent_definition_id": agent.id},
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["id"]: row for row in response.json()["results"]}
    assert rows[str(pinned.id)]["agent_version"] == {
        "id": str(version.id),
        "version_number": 1,
    }
    assert rows[str(unpinned.id)]["agent_version"] == {
        "id": str(version.id),
        "version_number": 1,
    }


@pytest.mark.django_db
def test_a_version_cannot_be_deleted_whether_or_not_an_environment_pins_it(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    agent.create_version(description="p", commit_message="v1", status="active")
    pinned = agent.create_version(description="p", commit_message="v2", status="draft")
    environment = _environment(agent, 1)
    environment.agent_version = pinned
    environment.save(update_fields=["agent_version"])

    refused = auth_client.delete(f"{AGENTS}{agent.id}/versions/{pinned.id}/delete/")
    assert refused.status_code == status.HTTP_410_GONE, refused.content
    pinned.refresh_from_db()
    assert pinned.deleted is False


@pytest.mark.django_db
def test_an_agent_with_environments_cannot_be_deleted_one_at_a_time(
    auth_client, organization, workspace
):
    tested = _agent(organization, workspace, "Northwind")
    _environment(tested, 1)
    _environment(tested, 2)
    free = _agent(organization, workspace, "Spare")

    single = auth_client.delete(f"{AGENTS}{tested.id}/delete/")
    assert single.status_code == status.HTTP_409_CONFLICT, single.content
    assert single.json()["code"] == "agent_in_use"
    assert single.json()["detail"] == (
        "Northwind is still tested by an environment, so it can't be deleted."
    )
    operations = auth_client.delete(
        f"/simulate/api/agent-definition-operations/{tested.id}/"
    )
    assert operations.status_code == status.HTTP_409_CONFLICT, operations.content
    assert operations.json()["code"] == "agent_in_use"
    tested.refresh_from_db()
    assert tested.deleted is False

    assert (
        auth_client.delete(f"{AGENTS}{free.id}/delete/").status_code
        == status.HTTP_200_OK
    )
    free.refresh_from_db()
    assert free.deleted is True


@pytest.mark.django_db
def test_an_agent_its_tab_shows_no_environment_for_is_still_kept_while_one_tests_it(
    auth_client, organization, workspace, user
):
    # Deleting asks whether anything tests the agent, not what its tab lists: an adaptation
    # the list hides, or a build the viewer's list doesn't show, still holds it.
    adapted = _agent(organization, workspace, "Adapted only")
    adaptation = _environment(adapted, 1)
    HostedHarnessJob.all_objects.filter(id=adaptation.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        payload={
            **adaptation.payload,
            "metadata": {
                "adaptation": {"mode": "run"},
                "adaptation_result": {"run": {"job_id": str(uuid.uuid4())}},
            },
        },
    )
    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, is_active=True, created_by=user
    )
    elsewhere = _agent(organization, workspace, "Built elsewhere")
    HostedHarnessJob.all_objects.filter(id=_environment(elsewhere, 2).id).update(
        workspace=sibling
    )

    rows = _rows(auth_client)
    for agent in (adapted, elsewhere):
        assert _list(auth_client, agent) == []
        assert rows[agent.agent_name]["environment_count"] == 0
        refused = auth_client.delete(f"{AGENTS}{agent.id}/delete/")
        assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
        assert refused.json()["code"] == "agent_in_use"
        # The tab lists none of what tests it, so the refusal names no count and asks
        # for nothing the page shows.
        assert refused.json()["detail"] == (
            f"{agent.agent_name} is still tested by an environment, so it can't be deleted."
        )
        operations = auth_client.delete(
            f"/simulate/api/agent-definition-operations/{agent.id}/"
        )
        assert operations.status_code == status.HTTP_409_CONFLICT, operations.content
        agent.refresh_from_db()
        assert agent.deleted is False


@pytest.mark.django_db
def test_an_agent_reads_as_tested_wherever_the_server_keeps_it(
    auth_client, organization, workspace, user
):
    # The page offers Delete only where the server would delete: the rows and the detail
    # say whether anything still tests the agent, even what its tab doesn't list.
    adapted = _agent(organization, workspace, "Adapted only")
    adaptation = _environment(adapted, 1)
    HostedHarnessJob.all_objects.filter(id=adaptation.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        payload={
            **adaptation.payload,
            "metadata": {
                "adaptation": {"mode": "run"},
                "adaptation_result": {"run": {"job_id": str(uuid.uuid4())}},
            },
        },
    )
    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, is_active=True, created_by=user
    )
    elsewhere = _agent(organization, workspace, "Built elsewhere")
    HostedHarnessJob.all_objects.filter(id=_environment(elsewhere, 2).id).update(
        workspace=sibling
    )
    listed = _agent(organization, workspace, "Listed")
    _environment(listed, 3)
    untested = _agent(organization, workspace, "Untested")

    rows = _rows(auth_client)
    for agent, tested in (
        (adapted, True),
        (elsewhere, True),
        (listed, True),
        (untested, False),
    ):
        assert rows[agent.agent_name]["tested_by_environment"] is tested
        detail = auth_client.get(f"{AGENTS}{agent.id}/")
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert detail.json()["tested_by_environment"] is tested
        deleted = auth_client.delete(f"{AGENTS}{agent.id}/delete/")
        assert (deleted.status_code == status.HTTP_409_CONFLICT) is tested


@pytest.mark.django_db
def test_a_request_sees_exactly_its_workspace_or_only_jobs_with_none(
    organization, workspace, user
):
    # scope_jobs guards many views: a request with a workspace sees only that workspace's
    # jobs, and one with none sees only jobs that have no workspace.
    from types import SimpleNamespace

    from simulate.services.harness_provider import scope_jobs

    agent = _agent(organization, workspace, "Scoped jobs")
    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, is_active=True, created_by=user
    )
    here, there, nowhere = (_environment(agent, minutes) for minutes in (1, 2, 3))
    HostedHarnessJob.all_objects.filter(id=there.id).update(workspace=sibling)
    HostedHarnessJob.all_objects.filter(id=nowhere.id).update(workspace=None)
    jobs = HostedHarnessJob.no_workspace_objects.filter(
        id__in=[here.id, there.id, nowhere.id]
    )

    def seen(scope):
        request = SimpleNamespace(workspace=scope, headers={})
        return set(scope_jobs(jobs, request).values_list("id", flat=True))

    assert seen(workspace) == {here.id}
    assert seen(sibling) == {there.id}
    assert seen(None) == {nowhere.id}


@pytest.mark.django_db
def test_the_owner_rule_reads_the_same_as_a_count_and_as_a_filter(
    organization, workspace
):
    agent = _agent(organization, workspace, "Owned")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    unlinked = _environment(agent, 1)
    HostedHarnessJob.all_objects.filter(id=unlinked.id).update(
        run_test=None, agent_version=version
    )
    linked = _environment(agent, 2)
    gone = _environment(agent, 3)
    RunTest.all_objects.filter(id=gone.run_test_id).update(deleted=True)
    orphan = _environment(agent, 4)
    HostedHarnessJob.all_objects.filter(id=orphan.id).update(
        run_test=None, agent_version=None
    )
    _environment(_agent(organization, workspace, "Someone else"), 5)

    as_count = {
        job.id
        for job in environment_jobs().annotate(_owner=OWNER).filter(_owner=agent.id)
    }
    as_filter = {job.id for job in environment_jobs().filter(owned_by(agent.id))}

    assert as_count == as_filter == {unlinked.id, linked.id}


@pytest.mark.django_db
def test_the_count_and_the_list_use_the_same_scope(
    auth_client, organization, workspace, user
):
    agent = _agent(organization, workspace, "Scoped")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    here = _environment(agent, 1)
    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, is_active=True, created_by=user
    )
    for minutes, linked in ((2, True), (3, False)):
        job = _environment(agent, minutes)
        fields = {"workspace": sibling}
        if not linked:
            fields.update(run_test=None, agent_version=version)
        HostedHarnessJob.all_objects.filter(id=job.id).update(**fields)

    listed = [row["id"] for row in _list(auth_client, agent)]
    row = _rows(auth_client)["Scoped"]

    assert listed == [str(here.id)]
    assert _detail(auth_client, agent)["environment_count"] == len(listed)
    assert row["environment_count"] == len(listed)
    assert [entry["id"] for entry in row["environments"]] == listed


@pytest.mark.django_db
def test_version_detail_says_where_a_code_version_was_read_from(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Harbor Hotels", provider="")
    code = agent.create_version(description="", commit_message="v1", status="active")
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=code,
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "a" * 64,
        source_kind="github",
        trigger="creation",
        source={
            "repository": "https://github.com/acme/hotel-agent",
            "ref": "main",
            "commit_sha": "b" * 40,
            "installation_id": 175787687,
        },
    )
    bare = agent.create_version(description="", commit_message="v2", status="draft")

    detail = auth_client.get(f"{AGENTS}{agent.id}/versions/{code.id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert detail.json()["source"] == {
        "kind": "github",
        "repository": "https://github.com/acme/hotel-agent",
        "ref": "main",
        "commit_sha": "b" * 40,
    }
    assert (
        auth_client.get(f"{AGENTS}{agent.id}/versions/{bare.id}/").json()["source"]
        is None
    )


def _observe_project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _code_agent(organization, workspace, name, **stored):
    agent = _agent(organization, workspace, name, provider="")
    version = agent.create_version(description="", commit_message="v1", status="active")
    store_agent(
        agent_version_id=version.id, agent=source_agent(**stored), sdk_version="0.2.3"
    )
    return agent


def _link(client, agent, project_id, **fields):
    return client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"production_project_id": project_id, **fields},
        format="json",
    )


def _detail(client, agent):
    return client.get(f"{AGENTS}{agent.id}/").json()


@pytest.mark.django_db
def test_a_code_agent_links_and_unlinks_its_production_project(
    auth_client, organization, workspace
):
    agent = _code_agent(organization, workspace, "Harbor Hotels")
    chosen = _observe_project(organization, workspace, "Harbor production")
    other = _observe_project(organization, workspace, "Harbor staging")

    assert _detail(auth_client, agent)["observe_project"] is None

    linked = _link(auth_client, agent, str(chosen.id))
    assert linked.status_code == status.HTTP_200_OK, linked.content
    detail_project = _detail(auth_client, agent)["observe_project"]
    assert detail_project["id"] == str(chosen.id)
    assert detail_project["name"] == "Harbor production"
    assert "has_traces" in detail_project

    moved = _link(auth_client, agent, str(other.id))
    assert moved.status_code == status.HTTP_200_OK, moved.content
    assert _detail(auth_client, agent)["observe_project"]["name"] == "Harbor staging"

    unlinked = _link(auth_client, agent, None)
    assert unlinked.status_code == status.HTTP_200_OK, unlinked.content
    assert _detail(auth_client, agent)["observe_project"] is None


@pytest.mark.django_db
def test_linking_and_unlinking_leave_simulation_export_as_it_was(
    auth_client, organization, workspace
):
    agent = _code_agent(organization, workspace, "Harbor Hotels")
    chosen = _observe_project(organization, workspace, "Harbor production")
    url = f"{AGENTS}{agent.id}/edit/"
    switched_on = auth_client.put(url, {"observability_enabled": True}, format="json")
    assert switched_on.status_code == status.HTTP_200_OK, switched_on.content

    _link(auth_client, agent, str(chosen.id))
    assert _detail(auth_client, agent)["observability_enabled"] is True
    _link(auth_client, agent, None)
    assert _detail(auth_client, agent)["observability_enabled"] is True


@pytest.mark.django_db
def test_turning_simulation_export_off_keeps_the_production_project(
    auth_client, organization, workspace
):
    agent = _code_agent(organization, workspace, "Harbor Hotels")
    chosen = _observe_project(organization, workspace, "Harbor production")
    _link(auth_client, agent, str(chosen.id))

    # What the agent config form sends on every save.
    saved = auth_client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"agent_name": "Harbor Hotels", "observability_enabled": False},
        format="json",
    )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    body = _detail(auth_client, agent)
    assert body["observability_enabled"] is False
    assert body["observe_project"]["id"] == str(chosen.id)
    assert body["observe_project"]["name"] == "Harbor production"
    assert "has_traces" in body["observe_project"]


@pytest.mark.django_db
def test_a_code_agent_without_instrumentation_can_still_link(
    auth_client, organization, workspace
):
    agent = _code_agent(
        organization, workspace, "Harbor Hotels", instrumentation="none"
    )
    chosen = _observe_project(organization, workspace, "Harbor production")

    linked = _link(auth_client, agent, str(chosen.id))

    assert linked.status_code == status.HTTP_200_OK, linked.content
    assert _detail(auth_client, agent)["observability_enabled"] is False


@pytest.mark.django_db
def test_a_deleted_production_project_reads_as_not_linked(
    auth_client, organization, workspace
):
    agent = _code_agent(organization, workspace, "Harbor Hotels")
    chosen = _observe_project(organization, workspace, "Harbor production")
    _link(auth_client, agent, str(chosen.id))

    Project.all_objects.filter(id=chosen.id).update(deleted=True)

    assert _detail(auth_client, agent)["observe_project"] is None


@pytest.mark.django_db
def test_a_hosted_agent_links_its_production_project_and_syncs_provider(
    auth_client, organization, workspace
):
    hosted = _agent(organization, workspace, "Northwind")
    original = _observe_project(organization, workspace, "Northwind initial")
    _pulling(hosted, original, enabled=True, link_production=True)
    replacement = _observe_project(organization, workspace, "Northwind production")

    linked = _link(auth_client, hosted, str(replacement.id), agent_name="Renamed")

    assert linked.status_code == status.HTTP_200_OK, linked.content
    hosted.refresh_from_db()
    assert hosted.agent_name == "Renamed"
    assert hosted.production_project_id == replacement.id
    assert hosted.observability_provider.project_id == replacement.id
    detail_project = _detail(auth_client, hosted)["observe_project"]
    assert detail_project["id"] == str(replacement.id)
    assert detail_project["name"] == "Northwind production"


@pytest.mark.django_db
def test_linking_refuses_a_project_outside_the_agent_s_workspace(
    auth_client, organization, workspace, user
):
    code = _code_agent(organization, workspace, "Harbor Hotels")
    missing = _link(auth_client, code, str(uuid.uuid4()))
    assert missing.status_code == status.HTTP_400_BAD_REQUEST, missing.content
    assert "not found" in missing.json()["detail"]

    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, is_active=True, created_by=user
    )
    in_sibling = _observe_project(organization, sibling, "Sibling production")
    elsewhere = _observe_project(
        Organization.objects.create(name="Elsewhere"), None, "Not ours"
    )
    for project in (in_sibling, elsewhere):
        refused = _link(auth_client, code, str(project.id))
        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    code.refresh_from_db()
    assert code.production_project_id is None


def _pulling(agent, project, *, enabled=True, link_production=False):
    row = ObservabilityProvider.objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=enabled,
        organization=agent.organization,
        workspace=agent.workspace,
    )
    fields = {"observability_provider": row}
    if link_production:
        fields["production_project"] = project
    AgentDefinition.objects.filter(id=agent.id).update(**fields)


@pytest.mark.django_db
def test_the_list_names_each_agent_s_observe_project_by_kind(
    auth_client, organization, workspace
):
    code = _code_agent(organization, workspace, "Harbor Hotels")
    production = _observe_project(organization, workspace, "Harbor production")
    _link(auth_client, code, str(production.id))
    # The switch's own project for a code agent is not where its traces land.
    _pulling(code, _observe_project(organization, workspace, "Harbor Hotels"))
    unlinked = _code_agent(organization, workspace, "Page Turner Books")
    hosted = _agent(organization, workspace, "Northwind")
    pulled = _observe_project(organization, workspace, "Northwind calls")
    _pulling(hosted, pulled, link_production=True)
    switched_off = _agent(organization, workspace, "Clinic")
    clinic_calls = _observe_project(organization, workspace, "Clinic calls")
    _pulling(switched_off, clinic_calls, enabled=False, link_production=True)
    legacy_unlinked = _agent(organization, workspace, "Legacy")

    rows = _rows(auth_client)

    assert rows["Harbor Hotels"]["observe_project"] == {
        "id": str(production.id),
        "name": "Harbor production",
    }
    assert rows["Page Turner Books"]["observe_project"] is None
    assert rows["Northwind"]["observe_project"] == {
        "id": str(pulled.id),
        "name": "Northwind calls",
    }
    assert rows["Clinic"]["observe_project"] == {
        "id": str(clinic_calls.id),
        "name": "Clinic calls",
    }
    assert rows["Legacy"]["observe_project"] is None
    assert unlinked.production_project_id is None
    assert legacy_unlinked.production_project_id is None


@pytest.mark.django_db
def test_the_list_reads_observe_projects_without_a_query_per_agent(
    auth_client, organization, workspace, django_assert_max_num_queries
):
    for index in range(3):
        agent = _agent(organization, workspace, f"Hosted {index}")
        _pulling(
            agent,
            _observe_project(organization, workspace, f"Calls {index}"),
            link_production=True,
        )
    with CaptureQueriesContext(connection) as one_more:
        _rows(auth_client)
    agent = _agent(organization, workspace, "Hosted 3")
    _pulling(
        agent,
        _observe_project(organization, workspace, "Calls 3"),
        link_production=True,
    )

    with django_assert_max_num_queries(len(one_more.captured_queries)):
        assert len(_rows(auth_client)) == 4


@pytest.mark.django_db
def test_the_list_says_which_environments_epoch_can_pick_without_a_query_per_row(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Epoch picks")
    # Uploaded and GitHub, with no agent version yet; a hosted agent never.
    for minutes, kind in enumerate(("github", "archive", "provider", "remote"), 1):
        _environment(agent, minutes, kind=kind)

    # The list reads the annotation; a read per row would call this.
    with patch(
        "simulate.services.agent_fix_agents.pickable_kind",
        side_effect=AssertionError("read per row"),
    ):
        rows = _list(auth_client, agent)

    assert {row["name"]: row["epoch_pickable"] for row in rows} == {
        "env-1": True,
        "env-2": True,
        "env-3": False,
        "env-4": False,
    }


def _list(client, agent):
    response = client.get(ENVIRONMENTS, {"agent_definition_id": str(agent.id)})
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["results"]


def test_an_agent_version_cannot_be_deleted(auth_client, organization, workspace):
    agent = _agent(organization, workspace, "kept")
    version = agent.create_version(description="p", commit_message="v1")

    response = auth_client.delete(
        f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/delete/"
    )

    assert response.status_code == status.HTTP_410_GONE, response.content
    assert response.json()["code"] == "version_delete_removed"
    assert response["Deprecation"] == "true"
    assert AgentVersion.objects.filter(id=version.id, deleted=False).exists()

    missing = auth_client.delete(
        f"/simulate/agent-definitions/{agent.id}/versions/{uuid.uuid4()}/delete/"
    )
    assert missing.status_code == status.HTTP_404_NOT_FOUND


def test_overview_reports_the_environment_pin_not_the_latest_version(
    organization, workspace
):
    from simulate.services.harness_environment import _agent as overview_agent

    agent = _agent(organization, workspace, "pinned")
    first = agent.create_version(description="p", commit_message="v1", status="active")
    agent.create_version(description="p2", commit_message="v2", status="active")
    environment = _environment(agent, 1)

    assert overview_agent(environment)["active_version"] == "v2"

    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        agent_version=first
    )
    environment.refresh_from_db()

    assert overview_agent(environment)["active_version"] == "v1"
    assert overview_agent(environment)["versions_count"] == 2


def test_environment_rows_carry_their_policy(auth_client, organization, workspace):
    from simulate.services.harness_agent_versions import POLICY_KEY

    agent = _agent(organization, workspace, "policies")
    following = _environment(agent, 1)
    pinned = _environment(agent, 2)
    unchosen = _environment(agent, 3)
    for environment, policy in ((following, "follow"), (pinned, "pinned")):
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={**environment.payload, "metadata": {POLICY_KEY: policy}}
        )

    response = auth_client.get(
        "/simulate/api/harness-environments/", {"agent_definition_id": str(agent.id)}
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["id"]: row["agent_policy"] for row in response.json()["results"]}
    assert rows == {
        str(following.id): "follow",
        str(pinned.id): "pinned",
        str(unchosen.id): "pinned",
    }


@pytest.mark.django_db
def test_a_queued_build_without_a_test_yet_still_holds_its_agent(
    auth_client, organization, workspace
):
    queued = _agent(organization, workspace, "Queued")
    version = queued.create_version(
        description="p", commit_message="v1", status="active"
    )
    job = _environment(queued, 1)
    HostedHarnessJob.all_objects.filter(id=job.id).update(
        run_test=None, agent_version=version
    )

    assert _rows(auth_client)["Queued"]["environment_count"] == 1
    single = auth_client.delete(f"{AGENTS}{queued.id}/delete/")

    assert single.status_code == status.HTTP_409_CONFLICT, single.content
    assert single.json()["code"] == "agent_in_use"
    for row in (queued, version):
        row.refresh_from_db()
        assert row.deleted is False


@pytest.mark.django_db
def test_the_agent_tab_lists_every_build_of_the_agent_and_its_count_agrees(
    auth_client, organization, workspace
):
    # A build is linked to a test only once its scenarios are submitted. One that fails, is
    # cancelled or is still running before that holds its agent through the version it was built
    # from, and the agent's tab lists it, as the agent's count already counts it.
    agent = _agent(organization, workspace, "Tabbed")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )
    early = {}
    for minutes, state in enumerate(
        (
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
            HostedHarnessJob.State.RUNNING,
        ),
        1,
    ):
        job = _environment(agent, minutes)
        HostedHarnessJob.all_objects.filter(id=job.id).update(
            run_test=None, agent_version=version, state=state
        )
        early[state] = job
    linked = _environment(agent, 4)
    gone = _environment(agent, 5)
    RunTest.all_objects.filter(id=gone.run_test_id).update(deleted=True)
    # Another agent's builds, linked or not, and a build with neither a test nor a version.
    other = _agent(organization, workspace, "Elsewhere")
    others = _environment(other, 6)
    others_early = _environment(other, 7)
    HostedHarnessJob.all_objects.filter(id=others_early.id).update(
        run_test=None,
        agent_version=other.create_version(
            description="p", commit_message="v1", status="active"
        ),
    )
    orphan = _environment(agent, 8)
    HostedHarnessJob.all_objects.filter(id=orphan.id).update(
        run_test=None, agent_version=None
    )
    # Deleted builds, linked or not, are neither listed nor counted.
    removed = _environment(agent, 9)
    removed_early = _environment(agent, 10)
    HostedHarnessJob.all_objects.filter(id=removed.id).update(deleted=True)
    HostedHarnessJob.all_objects.filter(id=removed_early.id).update(
        run_test=None, agent_version=version, deleted=True
    )

    listed = {row["id"] for row in _list(auth_client, agent)}
    detail = auth_client.get(f"{AGENTS}{agent.id}/").json()
    rows = _rows(auth_client)

    assert listed == {str(job.id) for job in (*early.values(), linked)}
    assert detail["environment_count"] == len(listed)
    assert rows["Tabbed"]["environment_count"] == len(listed)
    listed_other = {row["id"] for row in _list(auth_client, other)}
    assert listed_other == {str(others.id), str(others_early.id)}
    assert rows["Elsewhere"]["environment_count"] == len(listed_other)
    # The main Environments page, with no agent asked for, is unchanged: every build.
    everything = {
        row["id"]
        for row in auth_client.get(ENVIRONMENTS, {"limit": 50}).json()["results"]
    }
    assert listed | {str(others.id), str(others_early.id), str(gone.id)} <= everything
    assert str(orphan.id) in everything


@pytest.mark.django_db
def test_an_adaptation_the_list_hides_is_not_counted_either(
    auth_client, organization, workspace
):
    # Pending automatic adaptations and unfinished review adaptations are listed. The
    # agent's count follows the same rule, whether the adaptation holds the agent through a
    # test or through its version.
    agent = _agent(organization, workspace, "Adapted")
    version = agent.create_version(
        description="p", commit_message="v1", status="active"
    )

    def adaptation(minutes, adaptation, state, *, linked):
        job = _environment(agent, minutes)
        fields = {
            "payload": {**job.payload, "metadata": {"adaptation": adaptation}},
            "state": state,
        }
        if not linked:
            fields.update(run_test=None, agent_version=version)
        HostedHarnessJob.all_objects.filter(id=job.id).update(**fields)
        return job

    State = HostedHarnessJob.State
    shown = [
        _environment(agent, 1),
        adaptation(2, {"mode": "review"}, State.RUNNING, linked=True),
        adaptation(3, {"mode": "review"}, State.FAILED, linked=False),
    ]
    for minutes, linked in ((4, True), (5, False)):
        shown.append(adaptation(minutes, {"mode": "run"}, State.RUNNING, linked=linked))
        adaptation(minutes + 2, {}, State.RUNNING, linked=linked)
        adaptation(minutes + 4, {"mode": "review"}, State.COMPLETED, linked=linked)

    listed = {row["id"] for row in _list(auth_client, agent)}

    assert listed == {str(job.id) for job in shown}
    assert _detail(auth_client, agent)["environment_count"] == len(listed)
    assert _rows(auth_client)["Adapted"]["environment_count"] == len(listed)


@pytest.mark.django_db
def test_a_simulate_run_shows_no_pass_rate_even_with_finished_calls(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "No receipts")
    legacy = _execution(_run_test(agent, "Old suite"), 5)
    scenario = Scenarios.objects.create(
        name="Old scenario",
        source="test",
        organization=organization,
        workspace=workspace,
    )
    for call_status in (
        CallExecution.CallStatus.COMPLETED,
        CallExecution.CallStatus.FAILED,
    ):
        CallExecution.objects.create(
            test_execution=legacy, scenario=scenario, status=call_status
        )

    [run] = auth_client.get(f"{AGENTS}{agent.id}/runs/").json()["results"]

    # No counts for a run without receipts, so no verdict and no rate, whatever its calls did.
    assert (run["outcome_status"], run["pass_rate"], run["scored"]) == (
        None,
        None,
        None,
    )


@pytest.mark.django_db
def test_detail_tracing_setup_returns_entry_packages_and_github_access(
    auth_client, organization, workspace, user, settings
):
    settings.GITHUB_APP_SLUG = "future-agi-app"
    settings.GITHUB_APP_CLIENT_ID = "client-id"
    settings.GITHUB_APP_CLIENT_SECRET = "client-secret"
    cache.clear()
    IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.GITHUB,
        display_name="acme",
        host_url="https://github.com",
        encrypted_credentials=CredentialManager.encrypt({"installation_id": "42"}),
        external_project_name="42",
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )

    connected_agent = AgentDefinition.objects.create(
        agent_name="LangGraph Bot",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    connected_version = connected_agent.create_version(
        description="v1",
        commit_message="init",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=connected_version,
        agent_definition=connected_agent,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "a" * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        source={"repository": "acme/bot", "ref": "refs/heads/main"},
        agent_payload={
            "entry": "src/agent.py",
            "source_access": {"visibility": "private", "installation_id": "42"},
        },
    )
    AgentVersionSetup.objects.create(
        agent_version=connected_version,
        status=AgentVersionSetup.Status.STORED,
        origin=AgentVersionSetup.Origin.READING,
        model_provider="anthropic",
        raw_setup={"framework": {"name": "langgraph", "version": "0.2", "label": None}},
    )

    pasted_agent = AgentDefinition.objects.create(
        agent_name="External Public Repo",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    pasted_version = pasted_agent.create_version(
        description="v1",
        commit_message="init",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=pasted_version,
        agent_definition=pasted_agent,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "b" * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        source={"repository": "external/open-agent", "ref": "refs/heads/main"},
        agent_payload={
            "entry": "main.py",
            "source_access": {"visibility": "public"},
        },
    )
    AgentVersionSetup.objects.create(
        agent_version=pasted_version,
        status=AgentVersionSetup.Status.STORED,
        origin=AgentVersionSetup.Origin.READING,
        model_provider="google",
        raw_setup={
            "framework": {"name": "pydantic_ai", "version": None, "label": None}
        },
    )

    connected_public_agent = AgentDefinition.objects.create(
        agent_name="Connected Public Repo",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    connected_public_version = connected_public_agent.create_version(
        description="v1",
        commit_message="init",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=connected_public_version,
        agent_definition=connected_public_agent,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "c" * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        source={"repository": "acme/public-bot", "ref": "refs/heads/main"},
        agent_payload={
            "entry": "bot.py",
            "source_access": {"visibility": "public", "repository_id": 101},
        },
    )

    connected_resp = auth_client.get(f"{AGENTS}{connected_agent.id}/")
    assert connected_resp.status_code == status.HTTP_200_OK, connected_resp.content
    assert connected_resp.json()["tracing_setup"] == {
        "entry": "src/agent.py",
        "instrumentor_packages": ["traceAI-langchain", "traceAI-anthropic"],
        "github_write_access": True,
        "github_app_configured": True,
    }

    installed_repos = [
        Repository(
            id=101,
            full_name="acme/public-bot",
            default_branch="main",
            private=False,
        )
    ]

    with (
        patch(
            "integrations.services.github_app._paged",
            return_value=iter(
                [
                    {
                        "id": 101,
                        "full_name": "acme/public-bot",
                        "default_branch": "main",
                        "private": False,
                    }
                ]
            ),
        ),
        patch(
            "integrations.services.github_app.installation_credential",
        ),
    ):
        cache.clear()
        public_connected_resp = auth_client.get(f"{AGENTS}{connected_public_agent.id}/")
        assert public_connected_resp.status_code == status.HTTP_200_OK, (
            public_connected_resp.content
        )
        assert public_connected_resp.json()["tracing_setup"] == {
            "entry": "bot.py",
            "instrumentor_packages": [],
            "github_write_access": True,
            "github_app_configured": True,
        }
        assert cache.get(_repositories_key("42")) == installed_repos

    pasted_resp = auth_client.get(f"{AGENTS}{pasted_agent.id}/")
    assert pasted_resp.status_code == status.HTTP_200_OK, pasted_resp.content
    assert pasted_resp.json()["tracing_setup"] == {
        "entry": "main.py",
        "instrumentor_packages": ["traceAI-pydantic-ai", "traceAI-google-genai"],
        "github_write_access": False,
        "github_app_configured": True,
    }

    cache.clear()
    with patch(
        "integrations.services.github_app._installation_repositories",
        side_effect=GitHubAppError("github_unreachable", "timeout", retryable=True),
    ):
        failed_lookup_resp = auth_client.get(f"{AGENTS}{connected_public_agent.id}/")
        assert failed_lookup_resp.status_code == status.HTTP_200_OK, (
            failed_lookup_resp.content
        )
        assert (
            failed_lookup_resp.json()["tracing_setup"]["github_write_access"] is False
        )
        assert cache.get(_repositories_key("42")) is None

    cache.clear()


def _metadata_only_build(agent, minutes, **fields):
    job = _environment(agent, minutes)
    HostedHarnessJob.all_objects.filter(id=job.id).update(
        run_test=None,
        agent_version=None,
        state=HostedHarnessJob.State.FAILED,
        payload={
            "source": {"kind": "github"},
            "metadata": {"agent_definition_id": str(agent.id)},
        },
        **fields,
    )
    job.refresh_from_db()
    return job


def _tab_ids(auth_client, workspace, agent):
    response = auth_client.get(
        ENVIRONMENTS,
        {"agent_definition_id": str(agent.id), "limit": 50},
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return {row["id"] for row in response.json()["results"]}


@pytest.mark.django_db
def test_agents_page_counts_only_the_same_tenant_build_with_no_version(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    other_org = Organization.objects.create(name="Other Tenant Org")
    sibling = Workspace.objects.create(organization=organization, name="Sibling")
    _metadata_only_build(agent, 1, organization=other_org, workspace=None)
    _metadata_only_build(agent, 2, workspace=sibling)
    own = _metadata_only_build(agent, 3)

    row = _rows(auth_client)["Northwind"]

    assert row["environment_count"] == 1
    assert {env["id"] for env in row["environments"]} == {str(own.id)}
    assert _tab_ids(auth_client, workspace, agent) == {str(own.id)}
    assert "Northwind" in _names(auth_client, environments="with")
    assert "Northwind" not in _names(auth_client, environments="without")


@pytest.mark.django_db
def test_agents_page_counts_a_build_with_no_version_as_its_tab_lists_it(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    failed = _metadata_only_build(agent, 1)
    pinned = _pinned_environment(agent, 2)

    row = _rows(auth_client)["Northwind"]

    tab = _tab_ids(auth_client, workspace, agent)
    assert tab == {str(failed.id), str(pinned.id)}
    assert row["environment_count"] == len(tab)
    assert {env["id"] for env in row["environments"]} == tab
    assert "Northwind" in _names(auth_client, environments="with")
    assert "Northwind" not in _names(auth_client, environments="without")


@pytest.mark.django_db
def test_build_with_no_version_alone_still_lets_the_agent_be_deleted(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    failed = _metadata_only_build(agent, 1)

    row = _rows(auth_client)["Northwind"]

    assert row["environment_count"] == 1
    assert {env["id"] for env in row["environments"]} == {str(failed.id)}
    assert row["tested_by_environment"] is False
    deleted = auth_client.delete(f"{AGENTS}{agent.id}/delete/")
    assert deleted.status_code == status.HTTP_200_OK, deleted.content
    agent.refresh_from_db()
    assert agent.deleted is True
