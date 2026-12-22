"""Building an environment from a connected agent: the environment binds to the
agent's chosen version, takes its source and credential names, writes nothing to
the agent, and stays pinned unless it asks to follow production."""

import copy
import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization, Workspace
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSetup,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.models.run_test import RunTest
from simulate.services import harness_agent_versions
from simulate.services.agent_connect import found_check
from simulate.services.agent_versions import (
    connected_payload,
    manual_version,
    set_production,
)
from simulate.services.alk_simulate_ingestion import (
    ALKSimulateIngestionError,
    _provision_agent_definition,
)
from simulate.services.harness_agent_versions import (
    POLICY_KEY,
    _requested_definition,
    _side_row,
    admit_reuse,
    bound_environments,
    check_creation_credentials,
    create_agent_version,
    ensure_environment_agent,
    provider_agent,
    provider_agent_key,
    reused_agent_runtime,
    stored_version_values,
)
from simulate.services.harness_credential_probes import ProbeResult
from simulate.services.harness_releases import connected_agent_connection
from simulate.services.hosted_harness import HostedHarnessError, _bound_definition
from simulate.services.hosted_harness_gateway import (
    _bound_agent_definition,
    _ExportRefused,
)
from simulate.tests import test_harness_release_fit as release_fit
from simulate.tests.test_harness_agent_creation import (
    PREFLIGHT_URL,
    _agents_page_livekit,
    _agents_page_vapi,
    _body,
    _connected_from_agents_page,
    _job,
    _livekit,
    _phone,
    _post,
    _repo,
    _vapi,
)
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    reading_on as reading_on,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_provision import _agent_state, _provision
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _connect
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,  # noqa: F401 - fixture
)
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
PUBLIC_ONLY = "simulate.services.harness_agent_changes.validate_github_source"
INSTALLED = "integrations.services.github_app.installation_connected"
retail = release_fit.retail
fitted = release_fit.fitted


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    settings.HARNESS_PROVIDER = "hosted"


@pytest.fixture
def agent(user, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )


def _link_project(definition, prefix="prod"):
    project = Project.no_workspace_objects.create(
        name=f"{prefix}-{definition.id.hex[:8]}",
        organization=definition.organization,
        workspace=definition.workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    AgentDefinition.objects.filter(id=definition.id).update(production_project=project)
    definition.refresh_from_db()
    return project


@pytest.fixture
def production(agent):
    version = _connect(agent)
    project = _link_project(agent, prefix="support-prod")
    AgentDefinition.objects.filter(id=agent.id).update(
        found_checked_at=timezone.now(),
        production_project=project,
    )
    agent.refresh_from_db()
    with patch(NUDGE):
        _preflight(version)
    version.refresh_from_db()
    return version


def test_confirming_before_any_reading_is_stored_is_refused(agent):
    _connect(agent)

    with pytest.raises(HostedHarnessError) as refused:
        found_check(agent)

    assert refused.value.code == "reading_not_finished"
    assert refused.value.status_code == status.HTTP_409_CONFLICT
    agent.refresh_from_db()
    assert agent.found_checked_at is None


def test_confirming_once_a_reading_is_stored_is_recorded(agent):
    version = _connect(agent)
    AgentVersionSetup.no_workspace_objects.create(
        agent_version=version, status=AgentVersionSetup.Status.STORED
    )

    assert found_check(agent).found_checked_at is not None


def _creation(agent, **metadata):
    return _body(metadata={"agent_definition_id": str(agent.id), **metadata})


def test_an_environment_binds_to_the_agents_production_version(
    client,
    user,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    job = _job(_post(client, workspace, _creation(agent)))

    assert job.agent_version_id == production.id
    metadata = job.payload["metadata"]
    assert metadata["agent_definition_owner"] == "connected"
    assert metadata["agent_definition_id"] == str(agent.id)
    assert metadata["build_agent_version_id"] == str(production.id)
    assert metadata[POLICY_KEY] == "pinned"
    assert job.payload["source"]["commit_sha"] == "a" * 40
    assert job.payload["source"]["repository"] == "acme/agent"
    assert AgentDefinition.objects.filter(organization=user.organization).count() == 1
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1
    assert job.payload["agent"]["secret_refs"] == {}


def test_a_retry_after_production_moved_replays_the_first_environment(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    first = _job(_post(client, workspace, _creation(agent), key="same-request"))
    second = _connect(agent, parent=production, commit="b")
    with patch(NUDGE):
        _preflight(second)
        set_production(second)

    again = _job(_post(client, workspace, _creation(agent), key="same-request"))

    assert again.id == first.id
    assert again.agent_version_id == production.id


def test_an_environment_follows_production_only_when_asked(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    job = _job(_post(client, workspace, _creation(agent, agent_policy="follow")))

    assert job.agent_version_id == production.id
    assert job.payload["metadata"][POLICY_KEY] == "follow"


def _without_workspace(definition):
    AgentDefinition.no_workspace_objects.filter(id=definition.id).update(workspace=None)
    AgentVersion.no_workspace_objects.filter(agent_definition=definition).update(
        workspace=None
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition=definition
    ).update(workspace=None)
    definition.refresh_from_db()


def _agent_count(organization):
    return AgentDefinition.no_workspace_objects.filter(
        organization=organization
    ).count()


@pytest.fixture
def other_workspace(user):
    return Workspace.objects.create(
        name="Other",
        organization=user.organization,
        is_active=True,
        created_by=user,
    )


SCOPES = pytest.mark.parametrize(
    ("agent_in", "job_in", "found"),
    [
        ("workspace", "workspace", True),
        ("workspace", "other", False),
        ("none", "workspace", True),
        ("none", "other", False),
        ("foreign_none", "workspace", False),
        ("none", "foreign", False),
    ],
)


def _foreign_default_workspace(created_by):
    return Workspace.objects.create(
        name="Elsewhere",
        organization=Organization.objects.create(name="Elsewhere"),
        is_default=True,
        is_active=True,
        created_by=created_by,
    )


def _in_organization(definition, organization):
    AgentDefinition.no_workspace_objects.filter(id=definition.id).update(
        organization=organization
    )
    AgentVersion.no_workspace_objects.filter(agent_definition=definition).update(
        organization=organization
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition=definition
    ).update(organization=organization)
    definition.refresh_from_db()


def _scoped(definition, agent_in, job_in, workspace, other_workspace):
    if agent_in in ("none", "foreign_none"):
        _without_workspace(definition)
    if agent_in == "foreign_none":
        foreign = _foreign_default_workspace(workspace.created_by)
        _in_organization(definition, foreign.organization)
    if job_in == "foreign":
        return _foreign_default_workspace(workspace.created_by)
    return workspace if job_in == "workspace" else other_workspace


def test_a_saved_agent_with_no_workspace_is_built_from_not_copied(
    client,
    user,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    _without_workspace(agent)

    with (
        patch(PUBLIC_ONLY, return_value=None) as public_only,
        patch(
            "simulate.services.harness_agent_versions.check_creation_credentials",
            wraps=check_creation_credentials,
        ) as credentials,
    ):
        job = _job(
            _post(
                client,
                workspace,
                _creation(agent, agent_version_id=str(production.id)),
            )
        )

    public_only.assert_not_called()
    credentials.assert_not_called()
    assert job.agent_version_id == production.id
    assert job.payload["source"]["commit_sha"] == "a" * 40
    metadata = job.payload["metadata"]
    assert metadata["agent_definition_owner"] == "connected"
    assert metadata["agent_definition_id"] == str(agent.id)
    assert "requested_agent_definition_id" not in metadata
    assert _agent_count(user.organization) == 1


@SCOPES
def test_a_creation_finds_its_agent_only_in_the_jobs_scope(
    user, workspace, other_workspace, agent, agent_in, job_in, found
):
    job_workspace = _scoped(agent, agent_in, job_in, workspace, other_workspace)
    job = HostedHarnessJob(organization=user.organization, workspace=job_workspace)

    definition, reason = _requested_definition(job, agent.id, "auto")

    assert (definition is not None) is found
    assert reason == (None if found else "not_found")


@SCOPES
def test_the_run_binds_the_pinned_versions_agent_only_in_the_jobs_scope(
    user, workspace, other_workspace, agent, production, agent_in, job_in, found
):
    job_workspace = _scoped(agent, agent_in, job_in, workspace, other_workspace)
    job = HostedHarnessJob(
        organization=user.organization,
        workspace=job_workspace,
        agent_version_id=production.id,
    )

    definition = _bound_definition(job)

    assert (definition is not None and definition.id == agent.id) is found


@SCOPES
def test_the_run_test_takes_the_named_agent_only_in_the_jobs_scope(
    user, workspace, other_workspace, agent, agent_in, job_in, found
):
    job_workspace = _scoped(agent, agent_in, job_in, workspace, other_workspace)

    if found:
        definition = _provision_agent_definition(
            user.organization, str(agent.id), None, "", workspace=job_workspace
        )
        assert definition.id == agent.id
    else:
        with pytest.raises(ALKSimulateIngestionError):
            _provision_agent_definition(
                user.organization, str(agent.id), None, "", workspace=job_workspace
            )
    assert AgentDefinition.no_workspace_objects.count() == 1


@SCOPES
def test_the_export_reads_the_bound_agent_only_in_the_jobs_scope(
    user, workspace, other_workspace, agent, agent_in, job_in, found
):
    job_workspace = _scoped(agent, agent_in, job_in, workspace, other_workspace)
    job = HostedHarnessJob(organization=user.organization, workspace=job_workspace)
    payload = {"metadata": {"agent_definition_id": str(agent.id)}}

    if found:
        assert _bound_agent_definition(job, payload).id == agent.id
    else:
        with pytest.raises(_ExportRefused) as refused:
            _bound_agent_definition(job, payload)
        assert refused.value.reason == "not_bound"


@SCOPES
def test_an_environment_reaches_its_agent_only_in_the_agents_scope(
    client,
    user,
    workspace,
    other_workspace,
    gates,
    agent,
    production,  # noqa: F811
    agent_in,
    job_in,
    found,
):
    environment = _job(_post(client, workspace, _creation(agent)))
    job_workspace = _scoped(agent, agent_in, job_in, workspace, other_workspace)
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        workspace=job_workspace
    )

    reached = [one.id for one in bound_environments(agent.id)]

    assert reached == ([environment.id] if found else [])


@pytest.mark.parametrize(("agent_in", "found"), [("default", True), ("other", False)])
def test_an_environment_with_no_workspace_reaches_an_agent_only_in_the_default_workspace(
    client,
    user,
    workspace,
    other_workspace,
    gates,
    agent,
    production,  # noqa: F811
    agent_in,
    found,
):
    environment = _job(_post(client, workspace, _creation(agent)))
    if agent_in == "other":
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
            workspace=other_workspace
        )
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        workspace=None
    )

    reached = [one.id for one in bound_environments(agent.id)]

    assert reached == ([environment.id] if found else [])


def test_an_agent_that_is_gone_reaches_no_environments():
    with patch(
        "simulate.services.harness_agent_versions.environment_jobs"
    ) as environments:
        reached = bound_environments(uuid.uuid4())

    assert reached == []
    environments.assert_not_called()


def test_the_run_of_a_saved_agent_with_no_workspace_binds_that_agent(
    client,
    user,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    _without_workspace(agent)
    environment = _job(_post(client, workspace, _creation(agent)))
    assert environment.payload["metadata"]["agent_definition_owner"] == "connected"

    _provision(environment, modality="text")

    environment.refresh_from_db()
    run_test = RunTest.no_workspace_objects.get(id=environment.run_test_id)
    assert run_test.agent_definition_id == agent.id
    assert _agent_count(user.organization) == 1


def test_a_creation_can_pin_a_specific_ready_version(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    second = _connect(agent, parent=production, commit="b")
    with patch(NUDGE):
        _preflight(second)
    with patch(NUDGE):
        third = _connect(agent, parent=second, commit="c")

    pinned = _job(
        _post(
            client,
            workspace,
            _creation(
                agent, agent_version_id=str(production.id), agent_policy="pinned"
            ),
        )
    )
    assert pinned.agent_version_id == production.id
    assert pinned.payload["metadata"][POLICY_KEY] == "pinned"

    not_ready = _post(
        client, workspace, _creation(agent, agent_version_id=str(third.id))
    )
    assert not_ready.status_code == status.HTTP_409_CONFLICT, not_ready.content
    assert not_ready.json()["error"] == "version_not_ready"
    assert HostedHarnessJob.no_workspace_objects.count() == 1

    held = _job(
        _post(
            client,
            workspace,
            {
                **_creation(agent, agent_version_id=str(third.id)),
                "hold_until_checked": True,
            },
        )
    )
    assert held.agent_version_id == third.id
    assert held.state == HostedHarnessJob.State.RECEIVED
    assert gates.start.call_count == 1


def _reading(job, version, name="Checkout read"):
    metadata = {
        **job.payload["metadata"],
        "design_review": {"status": "reading", "agent_version_id": str(version.id)},
    }
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        name=name,
        state=HostedHarnessJob.State.RECEIVED,
        current_stage="understanding_agent",
        payload={**job.payload, "metadata": metadata},
    )


def test_a_version_another_environment_is_still_reading_is_not_built(
    client,
    auth_client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    first = _job(_post(client, workspace, _creation(agent)))
    _reading(first, production)
    started = gates.start.call_count

    refused = _post(
        client, workspace, _creation(agent, agent_version_id=str(production.id))
    )

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    body = refused.json()
    assert body["error"] == "version_not_ready"
    assert (
        'is still being read for the environment "Checkout read"' in (body["message"])
    )
    assert "nothing was built" in body["message"]
    assert body["check_step"] == "reading"
    assert body["reading_environment"] == {
        "id": str(first.id),
        "name": "Checkout read",
    }
    assert HostedHarnessJob.no_workspace_objects.count() == 1
    assert gates.start.call_count == started

    preflight = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/",
        {"version_id": str(production.id)},
    ).json()
    version_check = next(one for one in preflight["checks"] if one["name"] == "version")
    assert preflight["ok"] is False
    assert version_check["status"] == "in_progress"
    assert (
        'still being read for the environment "Checkout read"'
        in (version_check["message"])
    )

    detail = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/versions/{production.id}/"
    ).json()
    assert detail["preflight_status"] == "passed"
    assert detail["reading_environment"] == {
        "id": str(first.id),
        "name": "Checkout read",
    }

    HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
        state=HostedHarnessJob.State.QUEUED, current_stage="queued"
    )

    built = _job(
        _post(client, workspace, _creation(agent, agent_version_id=str(production.id)))
    )
    assert built.agent_version_id == production.id
    assert (
        auth_client.get(
            f"/simulate/agent-definitions/{agent.id}/versions/{production.id}/"
        ).json()["reading_environment"]
        is None
    )


def test_a_reading_environment_does_not_refuse_its_own_bind(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    from simulate.services.harness_agent_versions import _require_ready

    first = _job(_post(client, workspace, _creation(agent)))
    _reading(first, production)
    runtime = _side_row(production.id)

    _require_ready(runtime, job_id=first.id)
    with pytest.raises(HostedHarnessError) as refused:
        _require_ready(runtime)
    assert refused.value.code == "version_not_ready"


def test_a_reading_in_another_workspace_refuses_without_naming_it(
    client,
    auth_client,
    workspace,
    other_workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    first = _job(_post(client, workspace, _creation(agent)))
    _reading(first, production, name="Other team read")
    HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
        workspace=other_workspace
    )
    assert workspace.is_default and not other_workspace.is_default
    assert production.workspace_id == workspace.id
    assert _side_row(production.id).workspace_id == workspace.id
    started = gates.start.call_count
    hidden = {"id": None, "name": None}

    refused = _post(
        client, workspace, _creation(agent, agent_version_id=str(production.id))
    )

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    body = refused.json()
    assert body["error"] == "version_not_ready"
    assert (
        "is still being read for another environment in your organization, so"
        " nothing was built" in body["message"]
    )
    assert "Other team read" not in body["message"]
    assert body["reading_environment"] == hidden
    assert HostedHarnessJob.no_workspace_objects.count() == 1
    assert gates.start.call_count == started

    preflight = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/",
        {"version_id": str(production.id)},
    ).json()
    version_check = next(one for one in preflight["checks"] if one["name"] == "version")
    assert preflight["ok"] is False
    assert version_check["status"] == "in_progress"
    assert (
        "is still being read for another environment in your organization. Wait"
        in version_check["message"]
    )
    assert "Other team read" not in version_check["message"]

    detail = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/versions/{production.id}/"
    ).json()
    assert detail["reading_environment"] == hidden
    listed = auth_client.get(f"/simulate/agent-definitions/{agent.id}/versions/").json()
    row = next(one for one in listed["results"] if one["id"] == str(production.id))
    assert row["reading_environment"] == hidden


def test_a_reading_in_another_organization_neither_refuses_nor_shows(
    client,
    auth_client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    first = _job(_post(client, workspace, _creation(agent)))
    _reading(first, production, name="Elsewhere read")
    elsewhere = Organization.objects.create(name="Elsewhere")
    HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
        organization=elsewhere, workspace=None
    )

    detail = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/versions/{production.id}/"
    ).json()
    assert detail["reading_environment"] is None
    listed = auth_client.get(f"/simulate/agent-definitions/{agent.id}/versions/").json()
    assert str(production.id) in {row["id"] for row in listed["results"]}
    assert all(row["reading_environment"] is None for row in listed["results"])

    preflight = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/",
        {"version_id": str(production.id)},
    ).json()
    version_check = next(one for one in preflight["checks"] if one["name"] == "version")
    assert version_check["status"] == "ok"
    assert "Elsewhere read" not in version_check["message"]

    built = _job(
        _post(client, workspace, _creation(agent, agent_version_id=str(production.id)))
    )
    assert built.agent_version_id == production.id


def test_an_agent_without_a_version_cannot_be_built_from(
    client,
    workspace,
    gates,
    agent,  # noqa: F811
):
    response = _post(client, workspace, _creation(agent))

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["error"] == "agent_has_no_version"


def test_build_preflight_names_the_version_its_check_and_its_code(
    auth_client, agent, production
):
    url = f"/simulate/agent-definitions/{agent.id}/build-preflight/"

    response = auth_client.get(url)

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["ok"] is True
    assert body["version_id"] == str(production.id)
    assert [one["name"] for one in body["checks"]] == ["version", "code", "credentials"]

    draft = _connect(agent, parent=production, commit="b")
    checking = auth_client.get(url, {"version_id": str(draft.id)}).json()

    assert checking["ok"] is False
    assert checking["checks"][0] == {
        "name": "version",
        "status": "in_progress",
        "message": "v2 is still checking. Wait for the check to pass before building.",
    }


def test_build_preflight_marks_pending_v1_and_found_check_as_non_failed(
    auth_client, agent
):
    version = _connect(agent)
    url = f"/simulate/agent-definitions/{agent.id}/build-preflight/"

    body = auth_client.get(url).json()
    by_name = {one["name"]: one for one in body["checks"]}

    assert body["ok"] is False
    assert body["version_id"] == str(version.id)
    assert by_name["version"] == {
        "name": "version",
        "status": "in_progress",
        "message": "v1 is still checking. Wait for the check to pass before building.",
    }
    assert by_name["found_check"] == {
        "name": "found_check",
        "status": "pending",
        "message": "check what we found about this agent first",
    }
    assert not any(one["status"] == "blocked" for one in body["checks"])

    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED)
    failed_body = auth_client.get(url).json()
    failed_by_name = {one["name"]: one for one in failed_body["checks"]}

    assert failed_body["ok"] is False
    assert failed_by_name["version"]["status"] == "blocked"
    assert failed_by_name["found_check"]["status"] == "pending"


def _code_check(auth_client, agent):
    url = f"/simulate/agent-definitions/{agent.id}/build-preflight/"
    body = auth_client.get(url).json()
    return body, next(one for one in body["checks"] if one["name"] == "code")


def test_build_preflight_lets_a_pinned_commit_build_before_its_code_is_stored(
    auth_client, agent, production
):
    body, code = _code_check(auth_client, agent)

    assert body["ok"] is True
    assert code == {
        "name": "code",
        "status": "ok",
        "message": "the commit is pinned; its code is fetched on the first build",
    }


def test_build_preflight_blocks_a_github_version_with_no_pinned_commit(
    auth_client, agent, production
):
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version=production
    )
    runtime.source = {
        key: value for key, value in runtime.source.items() if key != "commit_sha"
    }
    runtime.save(update_fields=["source"])

    body, code = _code_check(auth_client, agent)

    assert body["ok"] is False
    assert code == {
        "name": "code",
        "status": "blocked",
        "message": "no commit is pinned; sync the agent to pin one",
    }


def test_build_preflight_refuses_a_version_the_build_would_refuse(
    auth_client, client, workspace, gates, agent
):
    version = agent.create_version(
        description="p", commit_message="before versions", status="active"
    )
    url = f"/simulate/agent-definitions/{agent.id}/build-preflight/"

    body = auth_client.get(url).json()

    assert body["ok"] is False
    assert body["version_id"] == str(version.id)
    assert body["checks"][0] == {
        "name": "version",
        "status": "blocked",
        "message": (
            "v1 can't be built from here: it has no checked settings to build from,"
            " and this agent's source can't be synced"
        ),
    }
    dialog_request = _body(
        source={"kind": "provider", "visibility": "public"},
        metadata={
            "agent_definition_id": str(agent.id),
            "agent_version_id": str(version.id),
        },
    )
    built = _post(client, workspace, dialog_request)
    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_buildable"
    assert built.json()["reason"] == "unchecked"


UNCHECKED = "can't be built from here: it has no checked settings to build from"


def _made_with_nothing_to_connect(auth_client, **fields):
    """An agent made with the create form and nothing to connect: its first version
    has no checked settings."""
    response = auth_client.post(
        "/simulate/agent-definitions/create/",
        {
            "agent_name": f"Plain {uuid.uuid4().hex[:8]}",
            "commit_message": "Initial version",
            "inbound": True,
            "languages": ["en"],
            **fields,
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    return AgentDefinition.objects.get(id=response.json()["agent"]["id"])


def _refused_as_its_preflight_says(auth_client, client, workspace, gates, version):
    """A provider build naming the version is refused before anything is made, with
    the advice its build preflight gives."""
    definition = version.agent_definition
    preflight = auth_client.get(
        f"/simulate/agent-definitions/{definition.id}/build-preflight/",
        {"version_id": str(version.id)},
    ).json()

    built = _post(client, workspace, _dialog_request(definition, version))

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert (body["error"], body["reason"]) == ("version_not_buildable", "unchecked")
    assert body["agent_version_id"] == str(version.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()
    checked = preflight["checks"][0]
    assert preflight["ok"] is False
    assert (checked["name"], checked["status"]) == ("version", "blocked")
    label = f"v{version.version_number}"
    assert checked["message"].startswith(f"{label} {UNCHECKED}")
    assert body["message"] == checked["message"].replace(label, "This agent version", 1)
    return body["message"]


@pytest.mark.parametrize(
    ("fields", "advice"),
    [
        (
            {"agent_type": "voice", "provider": "vapi", "assistant_id": "asst-1"},
            ". Sync the agent to make a version that can be built",
        ),
        ({"agent_type": "text"}, ", and this agent's source can't be synced"),
    ],
    ids=["vapi-without-key", "text"],
)
def test_a_build_naming_a_first_version_with_nothing_to_connect_is_refused(
    auth_client, client, workspace, gates, fields, advice
):
    definition = _made_with_nothing_to_connect(auth_client, **fields)
    version = AgentVersion.objects.get(agent_definition=definition)

    message = _refused_as_its_preflight_says(
        auth_client, client, workspace, gates, version
    )

    assert message == f"This agent version {UNCHECKED}{advice}"


def test_a_build_naming_a_version_the_old_form_saved_is_refused(
    auth_client, client, workspace, gates
):
    definition = _made_with_nothing_to_connect(auth_client, agent_type="text")
    saved = auth_client.post(
        f"/simulate/agent-definitions/{definition.id}/versions/create/",
        {"commit_message": "From the old form", "description": "Answer briefly."},
        format="json",
    )
    assert saved.status_code == status.HTTP_201_CREATED, saved.content
    version = AgentVersion.objects.get(id=saved.json()["version"]["id"])
    assert version.version_number == 2
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).exists()

    message = _refused_as_its_preflight_says(
        auth_client, client, workspace, gates, version
    )

    assert message == (
        f"This agent version {UNCHECKED}, and this agent's source can't be synced"
    )


CHAT_URL = "https://agent.acme.test/v1/chat/completions"
CHAT_FIELDS = {
    "agent_type": "text",
    "provider": "others",
    "websocket_url": CHAT_URL,
    "model": "gpt-4o-mini",
    "description": "Answer billing questions briefly.",
}


def test_a_connected_chat_endpoint_gets_a_version_that_can_be_built(
    auth_client, client, workspace, gates
):
    definition = _made_with_nothing_to_connect(
        auth_client,
        **CHAT_FIELDS,
        authentication_method="api_key",
        api_key="sk-chat-test",
    )
    version = AgentVersion.objects.get(agent_definition=definition)
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)

    assert runtime.source_kind == HarnessAgentVersionRuntime.SourceKind.PROVIDER
    assert runtime.agent_payload["connector"] == "http"
    assert runtime.agent_payload["mode"] == "connect_only"
    assert runtime.agent_payload["config"] == {
        "url": CHAT_URL,
        "model": "gpt-4o-mini",
        "target_system_prompt": "Answer billing questions briefly.",
    }
    assert runtime.credential_names == ["ALK_RUNNER_TARGET_API_KEY"]
    assert "sk-chat-test" not in str(runtime.agent_payload)

    with patch(NUDGE):
        _preflight(version)
    body = auth_client.get(
        f"/simulate/agent-definitions/{definition.id}/build-preflight/"
    ).json()

    assert body["version_id"] == str(version.id)
    assert body["checks"][0] == {
        "name": "version",
        "status": "ok",
        "message": "v1 is ready",
    }

    _link_project(definition, prefix="chat-prod")
    job = _job(_post(client, workspace, _dialog_request(definition, version)))

    assert job.agent_version_id == version.id
    assert job.payload["agent"]["connector"] == "http"
    assert job.payload["agent"]["config"]["url"] == CHAT_URL


def test_a_chat_endpoint_with_an_upper_case_scheme_is_connected(auth_client):
    url = "HTTPS://agent.acme.test/v1/chat/completions"
    definition = _made_with_nothing_to_connect(
        auth_client, **{**CHAT_FIELDS, "websocket_url": url}
    )
    version = AgentVersion.objects.get(agent_definition=definition)
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)

    assert runtime.agent_payload["connector"] == "http"
    assert runtime.agent_payload["config"]["url"] == url


def test_editing_a_connected_chat_endpoint_makes_a_version_that_reaches_it(
    auth_client, client, workspace, gates
):
    new_url = "https://agent-v2.acme.test/v1/chat/completions"
    definition = _made_with_nothing_to_connect(
        auth_client,
        **CHAT_FIELDS,
        authentication_method="api_key",
        api_key="sk-chat-test",
    )
    first = AgentVersion.objects.get(agent_definition=definition)
    edit = f"/simulate/agent-definitions/{definition.id}/edit/"

    moved = auth_client.put(edit, {"websocket_url": new_url}, format="json")
    rotated = auth_client.put(edit, {"api_key": "sk-chat-new"}, format="json")

    assert moved.status_code == status.HTTP_200_OK, moved.content
    assert rotated.status_code == status.HTTP_200_OK, rotated.content
    versions = AgentVersion.objects.filter(agent_definition=definition)
    assert versions.count() == 3
    version = versions.order_by("-version_number").first()
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)
    assert runtime.agent_payload["connector"] == "http"
    assert runtime.agent_payload["config"] == {
        "url": new_url,
        "model": "gpt-4o-mini",
        "target_system_prompt": "Answer billing questions briefly.",
    }
    assert stored_version_values(version.id)["ALK_RUNNER_TARGET_API_KEY"] == (
        "sk-chat-new"
    )
    assert stored_version_values(first.id)["ALK_RUNNER_TARGET_API_KEY"] == (
        "sk-chat-test"
    )
    old_agent, old_secrets = connected_agent_connection(definition.organization, first)
    new_agent, new_secrets = connected_agent_connection(
        definition.organization, version
    )
    assert old_agent["config"]["url"] == CHAT_FIELDS["websocket_url"]
    assert old_secrets == {"API_KEY": "sk-chat-test"}
    assert new_agent["config"]["url"] == new_url
    assert new_secrets == {"API_KEY": "sk-chat-new"}

    with patch(NUDGE):
        _preflight(version)
    _link_project(definition, prefix="chat-edit")
    job = _job(_post(client, workspace, _dialog_request(definition, version)))

    assert job.agent_version_id == version.id
    assert job.payload["agent"]["config"]["url"] == new_url


UNREACHABLE_URLS = pytest.mark.parametrize(
    "url", ["", "wss://agent.acme.test/chat"], ids=["cleared", "not_http"]
)


@UNREACHABLE_URLS
def test_a_chat_endpoint_version_installs_at_its_pinned_url_after_the_agent_moves(
    auth_client, retail, fitted, monkeypatch, url
):
    from simulate.services import harness_provider
    from simulate.temporal import client as temporal_client

    monkeypatch.setattr(
        temporal_client, "start_hosted_harness_gateway_workflow", lambda *args: None
    )
    monkeypatch.setattr(
        harness_provider, "_validate_known_hosted_egress", lambda *args: None
    )
    retail.personas = [{"name": "Gareth Hughes"}]
    retail.save(update_fields=["personas"])
    definition = _made_with_nothing_to_connect(
        auth_client,
        **CHAT_FIELDS,
        authentication_method="api_key",
        api_key="sk-chat-test",
    )
    version = AgentVersion.objects.get(agent_definition=definition)
    with patch(NUDGE):
        _preflight(version)
    AgentDefinition.objects.filter(id=definition.id).update(websocket_url=url, model="")
    version = AgentVersion.objects.get(id=version.id)
    pinned = {
        "url": CHAT_URL,
        "model": "gpt-4o-mini",
        "target_system_prompt": "Answer billing questions briefly.",
    }

    agent, secrets = connected_agent_connection(definition.organization, version)
    installed = auth_client.post(
        f"{release_fit.ADAPTATIONS}/",
        {
            "suite_id": str(retail.id),
            "agent_version_id": str(version.id),
            "name": "Retail",
            "idempotency_key": f"adapt-{uuid.uuid4()}",
            "mode": "review",
        },
        format="json",
    )

    assert agent == {"connector": "http", "mode": "connect_only", "config": pinned}
    assert secrets == {"API_KEY": "sk-chat-test"}
    assert installed.status_code == status.HTTP_202_ACCEPTED, installed.content
    job = HostedHarnessJob.no_workspace_objects.get(
        organization=definition.organization,
        payload__metadata__adaptation__isnull=False,
    )
    assert job.payload["agent"]["connector"] == "http"
    assert job.payload["agent"]["config"]["url"] == CHAT_URL
    assert job.payload["agent"]["config"]["model"] == "gpt-4o-mini"


@UNREACHABLE_URLS
def test_a_chat_endpoint_without_an_http_url_is_told_to_reconnect_it(
    user, workspace, url
):
    definition = AgentDefinition.objects.create(
        agent_name="no-endpoint",
        provider="others",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        websocket_url=url,
        description="Answer billing questions briefly.",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    version = definition.create_version(
        description="", commit_message="before versions", status="active"
    )

    with pytest.raises(HostedHarnessError) as refused:
        connected_agent_connection(user.organization, version)

    assert refused.value.code == "adaptation_agent_unsupported"
    assert refused.value.status_code == 409
    assert refused.value.message == (
        "the chat endpoint agent needs an http:// or https:// endpoint URL; "
        "reconnect it on the Agents page"
    )


@pytest.mark.parametrize(
    ("fields", "connector", "config", "names"),
    [
        pytest.param(
            {
                "agent_type": AgentDefinition.AgentTypeChoices.TEXT,
                "websocket_url": CHAT_URL,
                "model": "gpt-4o-mini",
                "api_key": "sk-chat-old",
            },
            "http",
            {"url": CHAT_URL, "model": "gpt-4o-mini"},
            ["ALK_RUNNER_TARGET_API_KEY"],
            id="chat_endpoint",
        ),
        pytest.param(
            {
                "agent_type": AgentDefinition.AgentTypeChoices.VOICE,
                "contact_number": "+14155550199",
            },
            "phone",
            {"phone_number": "+14155550199"},
            [],
            id="phone",
        ),
    ],
)
def test_an_agent_saved_before_its_first_version_is_told_to_add_one(
    auth_client, user, workspace, fields, connector, config, names
):
    prompt = "Answer billing questions briefly."
    definition = AgentDefinition.objects.create(
        agent_name="saved-before",
        provider="others",
        description=prompt,
        inbound=True,
        organization=user.organization,
        workspace=workspace,
        **fields,
    )
    old = definition.create_version(
        description=prompt, commit_message="before versions", status="active"
    )
    url = f"/simulate/agent-definitions/{definition.id}/build-preflight/"

    before = auth_client.get(url).json()["checks"][0]["message"]

    assert before == (
        f"v1 {UNCHECKED}. Add a version of the agent to make a version that can be built"
    )

    added = auth_client.post(
        f"/simulate/agent-definitions/{definition.id}/versions/change/",
        {"kind": "manual", "prompt": prompt},
        format="json",
    )

    assert added.status_code == status.HTTP_202_ACCEPTED, added.content
    version_id = added.json()["version"]["id"]
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=version_id
    )
    assert version_id != str(old.id)
    assert runtime.agent_payload["connector"] == connector
    assert runtime.agent_payload["config"].items() >= config.items()
    assert runtime.credential_names == names


@pytest.mark.parametrize(
    ("names", "message"),
    [
        ([], "0 credential names come from the version"),
        (["API_KEY"], "1 credential name comes from the version"),
        (["API_KEY", "SECRET"], "2 credential names come from the version"),
    ],
)
def test_build_preflight_counts_credential_names_in_plain_words(
    auth_client, agent, production, names, message
):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=production
    ).update(credential_names=names, credential_fingerprints={})

    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/"
    ).json()

    credentials = next(one for one in body["checks"] if one["name"] == "credentials")
    assert credentials["message"] == message


def _lacking(version, required=("KEY", "OTHER"), **fields):
    HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
        required_variable_names=None if required is None else list(required), **fields
    )


def test_build_preflight_warns_of_the_values_a_version_lacks_and_is_still_ok(
    auth_client, agent, production
):
    _lacking(production)
    url = f"/simulate/agent-definitions/{agent.id}/build-preflight/"

    body = auth_client.get(url).json()

    assert body["ok"] is True
    [warning] = [one for one in body["checks"] if one["status"] == "warning"]
    assert warning == {
        "name": "values",
        "status": "warning",
        "message": (
            "This version has no value for KEY, OTHER. You can ignore this if the "
            "agent's Compose file or the test environment supplies them."
        ),
    }
    assert {one["status"] for one in body["checks"]} == {"ok", "warning"}

    _lacking(production, ["KEY"])
    [warning] = [
        one
        for one in auth_client.get(url).json()["checks"]
        if one["status"] == "warning"
    ]
    assert warning["message"].endswith("supplies it.")


def test_build_preflight_lists_the_missing_names_and_which_are_files(
    auth_client, agent, production
):
    _lacking(
        production,
        ["ANTHROPIC_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS_JSON", "SCAN_FILE"],
        preflight_report={"source_scan": {"required_files": ["SCAN_FILE"]}},
    )

    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/"
    ).json()

    assert body["ok"] is True
    assert body["missing"] == [
        "ANTHROPIC_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "SCAN_FILE",
    ]
    assert body["credential_files"] == [
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "SCAN_FILE",
    ]


def test_build_preflight_lists_no_missing_names_when_none_are(
    auth_client, agent, production
):
    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/"
    ).json()

    assert body["missing"] == []
    assert body["credential_files"] == []


def test_build_preflight_with_a_warning_and_a_blocked_check_is_blocked(
    auth_client, agent, production
):
    draft = _connect(agent, parent=production, commit="b")
    _lacking(
        draft,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
    )

    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/",
        {"version_id": str(draft.id)},
    ).json()

    assert body["ok"] is False
    assert {one["status"] for one in body["checks"]} == {"ok", "warning", "blocked"}


def test_build_preflight_with_a_warning_and_an_in_progress_check_is_not_ok(
    auth_client, agent, production
):
    draft = _connect(agent, parent=production, commit="b")
    _lacking(draft)

    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/",
        {"version_id": str(draft.id)},
    ).json()

    assert body["ok"] is False
    assert {one["status"] for one in body["checks"]} == {
        "ok",
        "warning",
        "in_progress",
    }


@pytest.mark.parametrize("case", ["no_list", "none_missing", "legacy"])
def test_build_preflight_warns_of_nothing(auth_client, agent, production, case):
    if case == "no_list":
        _lacking(production, None)
    elif case == "none_missing":
        _lacking(production, ["KEY"], credential_names=["KEY"])
    else:
        _lacking(
            production,
            preflight_status="legacy",
            credential_names=[],
            credential_fingerprints={},
        )

    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/"
    ).json()

    assert body["ok"] is True
    assert [one["name"] for one in body["checks"]] == ["version", "code", "credentials"]


@pytest.mark.parametrize("names", [["LIVEKIT_URL", "VAPI_API_KEY"], []])
def test_build_preflight_and_the_build_agree_on_a_legacy_version(
    client,
    auth_client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    names,
):
    # A legacy row's values belong to the environment that saved it: a version
    # whose names nothing can answer is blocked in build-preflight and refused at
    # creation alike; with no names, both let it build.
    _lacking(
        production,
        None,
        preflight_status="legacy",
        credential_names=names,
        credential_fingerprints={},
    )

    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/"
    ).json()
    response = _post(client, workspace, _creation(agent))

    [credentials] = [one for one in body["checks"] if one["name"] == "credentials"]
    if names:
        assert body["ok"] is False
        assert credentials["status"] == "blocked"
        assert response.status_code == 422
        assert response.json()["error"] == "credential_missing"
        assert response.json()["names"] == sorted(names)
        assert credentials["message"] == response.json()["message"]
    else:
        assert body["ok"] is True
        assert credentials["status"] == "ok"
        assert response.status_code == 202


def test_a_build_missing_a_required_value_makes_its_job(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    _lacking(production)

    job = _job(_post(client, workspace, _creation(agent)))

    assert job.agent_version_id == production.id


def test_build_preflight_on_an_agent_with_no_version(auth_client, agent):
    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/"
    ).json()

    assert body == {
        "ok": False,
        "version_id": None,
        "checks": [
            {
                "name": "version",
                "status": "blocked",
                "message": "This agent has no version to build from yet",
            }
        ],
    }


def test_a_guest_named_agent_never_replaces_the_connected_agent(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    environment = _job(_post(client, workspace, _creation(agent)))
    other = AgentDefinition.objects.create(
        agent_name="other",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=agent.organization,
        workspace=workspace,
    )
    before = _agent_state(agent.id)

    _provision(environment, modality="text", agent_definition_id=str(other.id))

    environment.refresh_from_db()
    run_test = RunTest.no_workspace_objects.get(id=environment.run_test_id)
    assert run_test.agent_definition_id == agent.id
    assert _agent_state(agent.id) == before


def _private(version, installation="9001"):
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)
    runtime.agent_payload = {
        **(runtime.agent_payload or {}),
        "source_access": {
            "kind": "github",
            "visibility": "private",
            "installation_id": installation,
            "repository_id": 42,
        },
    }
    runtime.save(update_fields=["agent_payload"])


def test_a_private_repository_agent_builds_with_its_stored_access(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    _private(production)

    with patch(PUBLIC_ONLY) as public_only, patch(INSTALLED, return_value=True):
        job = _job(_post(client, workspace, _creation(agent)))

    public_only.assert_not_called()
    scanned = gates.scan.call_args.args[1]["source"]
    assert scanned["visibility"] == "private"
    assert scanned["installation_id"] == "9001"
    assert job.payload["source"]["visibility"] == "private"
    assert job.payload["source"]["installation_id"] == "9001"
    assert job.payload["source"]["repository"] == "acme/agent"


def test_a_private_repository_agent_needs_its_installation_still_connected(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    _private(production)

    with patch(PUBLIC_ONLY), patch(INSTALLED, return_value=False):
        response = _post(client, workspace, _creation(agent))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["error"] == "github_installation_not_connected"
    gates.start.assert_not_called()


def test_a_creation_straight_from_a_repository_keeps_the_public_only_check(
    client,
    workspace,
    gates,
):
    with patch(PUBLIC_ONLY, return_value=None) as public_only:
        _post(client, workspace, _body())

    public_only.assert_called()


def _reads_as_browser(version):
    return patch(
        "simulate.services.agent_contracts.stored_version_contract",
        side_effect=lambda version_id: (
            {"modality": "chat", "environment_needs": ["browser"]}
            if str(version_id) == str(version.id)
            else None
        ),
    )


def test_a_browser_agent_is_not_built_into_an_environment_without_sites(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    with _reads_as_browser(production):
        response = _post(client, workspace, _creation(agent))

    assert response.status_code == 422, response.content
    assert response.json()["error"] == "browser_environment_required"
    assert not HostedHarnessJob.no_workspace_objects.filter(
        organization=agent.organization
    ).exists()


def test_a_browser_agent_is_built_into_an_environment_that_names_sites(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    body = _creation(agent)
    body["browser"] = {"allowed_sites": ["shop.example.com"]}

    with _reads_as_browser(production):
        job = _job(_post(client, workspace, body))

    assert job.agent_version_id == production.id
    assert job.payload["browser"] == {"allowed_sites": ["shop.example.com"]}


def _preflight_report(client, workspace, body):
    return client.post(
        PREFLIGHT_URL, body, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id)
    )


def test_preflight_refuses_a_browser_agent_with_no_sites(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    with _reads_as_browser(production):
        response = _preflight_report(client, workspace, _creation(agent))

    assert response.status_code == 422, response.content
    assert response.json()["error"] == "browser_environment_required"


def test_preflight_passes_a_browser_agent_with_sites(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    body = _creation(agent)
    body["browser"] = {"allowed_sites": ["shop.example.com"]}

    with _reads_as_browser(production):
        response = _preflight_report(client, workspace, body)

    assert response.status_code == 200, response.content


def test_a_chat_agent_with_sites_is_not_refused(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    # The other way round: the run reports that no browser was started.
    body = _creation(agent)
    body["browser"] = {"allowed_sites": ["shop.example.com"]}

    with patch(
        "simulate.services.agent_contracts.stored_version_contract",
        return_value={"modality": "chat"},
    ):
        assert _preflight_report(client, workspace, body).status_code == 200
        job = _job(_post(client, workspace, body))

    assert job.agent_version_id == production.id


def test_preflight_refuses_an_unreadable_version_instead_of_falling_back_to_production(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    # A version id that is not one can't be looked up: preflight refuses it as
    # version_not_readable (409) rather than falling back to production's browser reading (422).
    body = _creation(agent, agent_version_id="not-a-version")

    with _reads_as_browser(production):
        response = _preflight_report(client, workspace, body)

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["error"] == "version_not_readable"
    assert response.json()["agent_version_id"] == "not-a-version"


@pytest.fixture
def hosted(user, workspace):
    definition = AgentDefinition.objects.create(
        agent_name="harbor",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        assistant_id="asst-1",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    version = create_agent_version(
        definition,
        parent=None,
        env=None,
        source={"kind": "provider"},
        agent_payload=connected_payload(
            "vapi", target="asst-1", inbound=True, speaks_first=False
        ),
        secret_values={"VAPI_API_KEY": "val-vapi-1"},
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
    )
    with patch(NUDGE):
        _preflight(version)
    version.refresh_from_db()
    return version


def test_a_hosted_agent_builds_from_its_connect_version(
    client,
    workspace,
    gates,
    hosted,  # noqa: F811
):
    definition = hosted.agent_definition
    dialog_request = _body(
        source={"kind": "provider", "visibility": "public"},
        metadata={
            "agent_definition_id": str(definition.id),
            "agent_version_id": str(hosted.id),
        },
    )

    job = _job(_post(client, workspace, dialog_request))

    assert job.agent_version_id == hosted.id
    assert job.payload["source"]["kind"] == "provider"
    agent = job.payload["agent"]
    assert (agent["connector"], agent["mode"]) == ("vapi", "connect_only")
    assert agent["config"]["assistant_id"] == "asst-1"
    assert set(agent["secret_refs"]) == {"VAPI_API_KEY"}
    assert job.payload["metadata"]["agent_definition_owner"] == "connected"
    assert AgentVersion.objects.filter(agent_definition=definition).count() == 1


@SCOPES
def test_a_provider_agent_is_found_by_its_assistant_only_in_the_jobs_scope(
    user,
    workspace,
    other_workspace,
    hosted,  # noqa: F811
    agent_in,
    job_in,
    found,
):
    definition = hosted.agent_definition
    job_workspace = _scoped(definition, agent_in, job_in, workspace, other_workspace)
    key = provider_agent_key("vapi", "asst-1", definition.agent_type, "")

    shared = provider_agent(user.organization_id, job_workspace.id, key, lock=False)

    assert (shared is not None and shared.id == definition.id) is found


def test_a_provider_agent_is_not_found_from_a_workspace_that_does_not_exist(
    user, hosted
):
    definition = hosted.agent_definition
    _without_workspace(definition)
    key = provider_agent_key("vapi", "asst-1", definition.agent_type, "")
    assert key is not None

    assert provider_agent(user.organization_id, None, key, lock=False) == definition
    assert provider_agent(user.organization_id, uuid.uuid4(), key, lock=False) is None


@pytest.mark.parametrize(("agent_in", "found"), [("default", True), ("other", False)])
def test_a_provider_agent_is_found_with_no_workspace_only_in_the_default_workspace(
    user,
    other_workspace,
    hosted,  # noqa: F811
    agent_in,
    found,
):
    definition = hosted.agent_definition
    if agent_in == "other":
        AgentDefinition.no_workspace_objects.filter(id=definition.id).update(
            workspace=other_workspace
        )
    key = provider_agent_key("vapi", "asst-1", definition.agent_type, "")
    assert key is not None

    shared = provider_agent(user.organization_id, None, key, lock=False)

    assert (shared is not None and shared.id == definition.id) is found
    assert provider_agent(user.organization_id, uuid.uuid4(), key, lock=False) is None


def test_no_workspace_and_the_default_workspace_make_a_provider_agent_under_one_lock(
    user, workspace, other_workspace
):
    key = provider_agent_key(
        "vapi", "asst-1", AgentDefinition.AgentTypeChoices.VOICE, ""
    )
    assert key is not None

    with patch("simulate.services.harness_agent_versions.advisory_xact_lock") as lock:
        provider_agent(user.organization_id, None, key)
        provider_agent(user.organization_id, workspace.id, key)
        provider_agent(user.organization_id, other_workspace.id, key)

    no_workspace, default, other = (call.args[0] for call in lock.call_args_list)
    assert no_workspace == default
    assert other != default


def test_an_older_livekit_agent_builds_once_a_version_is_added(
    auth_client, user, workspace, settings
):
    # Re-entry off (the default): the version's own unstamped key is carried only
    # to the same destination, so the new version keeps dispatch name "old". A
    # new dispatch name needs fresh credentials (see test_voice_binding.py).
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    definition = AgentDefinition.objects.create(
        agent_name="front desk",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit_bridge",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    _link_project(definition)
    first = definition.create_version(
        description="Greet callers.", commit_message="v1", status="active"
    )
    ProviderCredentials.objects.create(
        agent_version=first,
        provider_type="livekit",
        api_key="lk-key-123456",
        api_secret="lk-secret-123456",
        server_url="wss://lk.example.com",
        agent_name="old",
    )
    url = f"/simulate/agent-definitions/{definition.id}/build-preflight/"

    assert auth_client.get(url).json()["checks"][0]["message"] == (
        "v1 can't be built from here: it has no checked settings to build from."
        " Add a version of the agent to make a version that can be built"
    )

    # A settings change that keeps the destination adds the version to build from.
    version = manual_version(definition, settings={"target_speaks_first": True})
    assert version.id != first.id
    with patch(NUDGE):
        _preflight(version)

    body = auth_client.get(url).json()
    assert body["ok"] is True, body
    assert body["version_id"] == str(version.id)
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)
    assert runtime.source_kind == HarnessAgentVersionRuntime.SourceKind.LIVEKIT
    first.refresh_from_db()
    assert first.status == AgentVersion.StatusChoices.ARCHIVED


def _owned_by(version, owner):
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)
    payload = {
        key: value
        for key, value in (runtime.agent_payload or {}).items()
        if key != "definition_owner"
    }
    if owner is not None:
        payload["definition_owner"] = owner
    HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
        agent_payload=payload
    )


@pytest.mark.parametrize("agent_in", ["workspace", "none"])
@pytest.mark.parametrize(
    ("owner", "buildable"),
    [("connected", True), ("environment", True), (None, False)],
)
def test_build_preflight_and_the_build_agree_on_a_provider_version(
    auth_client,
    client,
    user,
    workspace,
    gates,
    hosted,  # noqa: F811
    owner,
    buildable,
    agent_in,
):
    _owned_by(hosted, owner)
    definition = hosted.agent_definition
    _link_project(definition, prefix="hosted-prod")
    if agent_in == "none":
        _without_workspace(definition)

    preflight = auth_client.get(
        f"/simulate/agent-definitions/{definition.id}/build-preflight/",
        {"version_id": str(hosted.id)},
    ).json()
    built = _post(
        client,
        workspace,
        _body(
            source={"kind": "provider", "visibility": "public"},
            metadata={
                "agent_definition_id": str(definition.id),
                "agent_version_id": str(hosted.id),
            },
        ),
    )

    assert preflight["ok"] is buildable, preflight
    assert (built.status_code == status.HTTP_202_ACCEPTED) is buildable, built.content
    assert _agent_count(user.organization) == 1
    if not buildable:
        assert preflight["checks"][0] == {
            "name": "version",
            "status": "blocked",
            "message": (
                "v1 can't be built from here: its agent is not connected on the"
                " Agents page. Connect the agent to make a version that can be built"
            ),
        }
        assert built.status_code == status.HTTP_409_CONFLICT, built.content
        assert built.json()["error"] == "version_not_buildable"
        assert built.json()["reason"] == "unowned"


PROBES = "simulate.services.harness_agent_versions._probe_values"
DEAD_KEY = {"ANTHROPIC_API_KEY": "sk-dead"}


def _dead_key(values):
    if values.get("ANTHROPIC_API_KEY") != "sk-dead":
        return []
    return [
        ProbeResult(
            provider="anthropic",
            label="Anthropic",
            aliases=("ANTHROPIC_API_KEY",),
            ok=False,
            message="invalid x-api-key",
            rejected=True,
        )
    ]


def test_build_preflight_blocks_on_the_keys_its_check_found_rejected(
    auth_client, agent, production
):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=production
    ).update(preflight_report={"rejected": ["ANTHROPIC_API_KEY"]})

    with patch(PROBES) as probes:
        bodies = [
            auth_client.get(
                f"/simulate/agent-definitions/{agent.id}/build-preflight/"
            ).json()
            for _ in range(3)
        ]

    probes.assert_not_called()
    for body in bodies:
        assert body["ok"] is False
        assert body["invalid"] == ["ANTHROPIC_API_KEY"]
        keys = next(one for one in body["checks"] if one["name"] == "keys")
        assert keys["status"] == "blocked"


def test_build_preflight_never_calls_the_providers(auth_client, agent, production):
    with (
        patch(
            "simulate.services.harness_agent_versions.stored_version_values",
            return_value=DEAD_KEY,
        ),
        patch(PROBES, side_effect=_dead_key) as probes,
    ):
        body = auth_client.get(
            f"/simulate/agent-definitions/{agent.id}/build-preflight/"
        ).json()

    probes.assert_not_called()
    assert body["ok"] is True, body
    assert body["invalid"] == []


def test_a_build_from_an_agent_with_a_rejected_key_is_refused_before_any_job(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,
    production,  # noqa: F811
):
    with (
        patch(
            "simulate.services.harness_agent_versions.stored_version_values",
            return_value=DEAD_KEY,
        ),
        patch(PROBES, side_effect=_dead_key),
    ):
        response = _post(client, workspace, _creation(agent))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    body = response.json()
    assert body["error"] == "agent_preflight_failed"
    assert body["preflight_report"]["invalid"] == ["ANTHROPIC_API_KEY"]
    assert body["agent_definition_id"] == str(agent.id)
    assert "sk-dead" not in response.content.decode()
    assert not HostedHarnessJob.no_workspace_objects.exists()


def test_legacy_others_phone_agent_skips_tracing_project_check(
    auth_client, organization, workspace
):
    phone_agent = AgentDefinition.objects.create(
        agent_name="Legacy clinic line",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="others",
        contact_number="+14155550199",
        inbound=False,
        organization=organization,
        workspace=workspace,
    )
    phone_agent.create_version(
        description="Answer clinic calls.",
        commit_message="v1",
        status="active",
    )

    body = auth_client.get(
        f"/simulate/agent-definitions/{phone_agent.id}/build-preflight/"
    ).json()

    assert not any(check["name"] == "tracing_project" for check in body["checks"])


@pytest.mark.parametrize(
    ("agent_type", "said"),
    [
        (AgentDefinition.AgentTypeChoices.VOICE, "text"),
        (AgentDefinition.AgentTypeChoices.TEXT, "voice"),
    ],
)
def test_a_run_of_another_type_than_the_connected_agent_is_refused(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    agent_type,
    said,
):
    AgentDefinition.objects.filter(id=agent.id).update(agent_type=agent_type)
    environment = _job(_post(client, workspace, _creation(agent)))
    before = _agent_state(agent.id)

    with pytest.raises(HostedHarnessError) as refused:
        _provision(environment, modality=said)

    assert refused.value.code == "scenario_provision_failed"
    assert "can't run" in refused.value.message
    environment.refresh_from_db()
    assert environment.run_test_id is None
    assert _agent_state(agent.id) == before


def test_a_run_of_the_connected_agents_type_binds_to_it(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    AgentDefinition.objects.filter(id=agent.id).update(
        agent_type=AgentDefinition.AgentTypeChoices.VOICE
    )
    environment = _job(_post(client, workspace, _creation(agent)))
    before = _agent_state(agent.id)

    _provision(environment, modality="voice")

    environment.refresh_from_db()
    run_test = RunTest.no_workspace_objects.get(id=environment.run_test_id)
    assert run_test.agent_definition_id == agent.id
    assert _agent_state(agent.id) == before


@pytest.mark.parametrize(
    ("agent_type", "connector", "modality"),
    [
        (AgentDefinition.AgentTypeChoices.TEXT, "vapi", "voice"),
        (AgentDefinition.AgentTypeChoices.TEXT, "retell", "voice"),
        (AgentDefinition.AgentTypeChoices.TEXT, "livekit", "voice"),
        (AgentDefinition.AgentTypeChoices.VOICE, "mcp_client", "text"),
        (AgentDefinition.AgentTypeChoices.VOICE, "http", "text"),
        (AgentDefinition.AgentTypeChoices.VOICE, "retell_chat", "text"),
    ],
)
def test_a_connected_code_agent_with_explicit_connector_provisions_matching_modality(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    agent_type,
    connector,
    modality,
):
    AgentDefinition.objects.filter(id=agent.id).update(agent_type=agent_type)
    environment = _job(_post(client, workspace, _creation(agent)))
    payload = dict(environment.payload)
    payload["agent"] = {**(payload.get("agent") or {}), "connector": connector}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()
    before = _agent_state(agent.id)

    _provision(environment, modality=modality)

    environment.refresh_from_db()
    run_test = RunTest.no_workspace_objects.get(id=environment.run_test_id)
    assert run_test.agent_definition_id == agent.id
    assert _agent_state(agent.id) == before


@pytest.mark.parametrize(
    ("agent_type", "connector", "modality"),
    [
        (AgentDefinition.AgentTypeChoices.TEXT, "http", "voice"),
        (AgentDefinition.AgentTypeChoices.TEXT, "mcp_client", "voice"),
        (AgentDefinition.AgentTypeChoices.VOICE, "vapi", "text"),
        (AgentDefinition.AgentTypeChoices.VOICE, "retell", "text"),
    ],
)
def test_a_connected_code_agent_refuses_contradictory_explicit_connector_and_modality(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    agent_type,
    connector,
    modality,
):
    AgentDefinition.objects.filter(id=agent.id).update(agent_type=agent_type)
    environment = _job(_post(client, workspace, _creation(agent)))
    payload = dict(environment.payload)
    payload["agent"] = {**(payload.get("agent") or {}), "connector": connector}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()
    before = _agent_state(agent.id)

    with pytest.raises(HostedHarnessError) as refused:
        _provision(environment, modality=modality)

    assert refused.value.code == "scenario_provision_failed"
    assert "can't run" in refused.value.message
    environment.refresh_from_db()
    assert environment.run_test_id is None
    assert _agent_state(agent.id) == before


def test_a_connected_provider_agent_refuses_other_modality_with_explicit_connector(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    environment = _job(_post(client, workspace, _creation(agent)))
    AgentDefinition.objects.filter(id=agent.id).update(
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
    )
    payload = dict(environment.payload)
    payload["agent"] = {**(payload.get("agent") or {}), "connector": "http"}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()
    before = _agent_state(agent.id)

    with pytest.raises(HostedHarnessError) as refused:
        _provision(environment, modality="text")

    assert refused.value.code == "scenario_provision_failed"
    assert "can't run" in refused.value.message
    environment.refresh_from_db()
    assert environment.run_test_id is None
    assert _agent_state(agent.id) == before


@pytest.mark.parametrize(
    ("agent_type", "connector", "modality"),
    [
        (AgentDefinition.AgentTypeChoices.TEXT, "auto", "voice"),
        (AgentDefinition.AgentTypeChoices.TEXT, "", "voice"),
        (AgentDefinition.AgentTypeChoices.VOICE, "auto", "text"),
        (AgentDefinition.AgentTypeChoices.VOICE, "", "text"),
    ],
)
def test_connected_code_agent_refuses_mismatched_modality_with_auto_or_empty_connector(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    agent_type,
    connector,
    modality,
):
    AgentDefinition.objects.filter(id=agent.id).update(agent_type=agent_type)
    environment = _job(_post(client, workspace, _creation(agent)))
    payload = dict(environment.payload)
    payload["agent"] = {**(payload.get("agent") or {}), "connector": connector}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()
    before = _agent_state(agent.id)

    with pytest.raises(HostedHarnessError) as refused:
        _provision(environment, modality=modality)

    assert refused.value.code == "scenario_provision_failed"
    assert "can't run" in refused.value.message
    environment.refresh_from_db()
    assert environment.run_test_id is None
    assert _agent_state(agent.id) == before


def _ingest_voice_receipt(environment):
    from simulate.models import CallExecution, HostedHarnessScenario
    from simulate.services.canonical_json import canonical_digest
    from simulate.services.hosted_harness import begin_scenarios
    from simulate.services.hosted_harness_ingestion import ingest_result_receipt

    environment.refresh_from_db()
    attempt = environment.attempts.order_by("-attempt_number").first()
    registrations = list(
        HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    )
    begin_scenarios(
        attempt,
        {
            "run_test_id": str(environment.run_test_id),
            "scenario_keys": [item.scenario_key for item in registrations],
        },
    )
    registration = (
        HostedHarnessScenario.no_workspace_objects.select_related("call_execution")
        .filter(job=environment)
        .first()
    )
    assert registration is not None and registration.call_execution_id is not None
    call = CallExecution.no_workspace_objects.get(id=registration.call_execution_id)
    meta = dict(call.call_metadata or {})
    meta["call_channel"] = "chat"
    CallExecution.no_workspace_objects.filter(id=call.id).update(call_metadata=meta)
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        stage_outputs=[{"kind": "contract", "data": {"modality": "voice"}}]
    )
    attempt.job.refresh_from_db()
    body = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_key": registration.scenario_key,
        "scenario_id": str(registration.scenario_id),
        "scenario_attempt": 1,
        "world_index": None,
        "status": "completed",
        "sub_goals": [],
        "evaluations": [],
        "artifacts": [],
        "call": {
            "started_at": "2026-12-22T06:00:00Z",
            "ended_at": "2026-12-22T06:00:10Z",
            "transcript": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there"},
            ],
        },
        "failure": None,
    }
    body["digest"] = canonical_digest(body)
    with (
        patch("simulate.services.harness_usage.replay_harness_usage"),
        patch("simulate.services.hosted_harness_ingestion.dispatch_worker_read"),
        patch("simulate.services.alk_simulate_ingestion._dispatch_csat_once"),
    ):
        ingest_result_receipt(attempt, body, replay_usage=False)
    return CallExecution.no_workspace_objects.get(id=call.id)


@pytest.mark.parametrize("connector", ["vapi", "livekit"])
@pytest.mark.parametrize("fixed", [False, True])
def test_voice_receipt_preserves_connected_text_agent_type_and_repairs_call_channel(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    connector,
    fixed,
):
    AgentDefinition.objects.filter(id=agent.id).update(
        agent_type=AgentDefinition.AgentTypeChoices.TEXT
    )
    if fixed:
        AgentVersionSetup.no_workspace_objects.create(
            agent_version=production,
            status=AgentVersionSetup.Status.STORED,
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        )
    environment = _job(_post(client, workspace, _creation(agent)))
    payload = dict(environment.payload)
    payload["agent"] = {**(payload.get("agent") or {}), "connector": connector}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()

    _provision(environment, modality="voice")
    call = _ingest_voice_receipt(environment)

    refreshed = AgentDefinition.no_workspace_objects.get(id=agent.id)
    assert refreshed.agent_type == AgentDefinition.AgentTypeChoices.TEXT
    assert call.call_metadata["call_channel"] == "livekit"


def test_voice_receipt_still_promotes_auto_repository_agent_with_late_contract(
    client,
    workspace,
    gates,
):
    environment = _job(_post(client, workspace, _repo()))
    definition_id = environment.agent_version.agent_definition_id
    assert (
        AgentDefinition.no_workspace_objects.get(id=definition_id).agent_type
        == AgentDefinition.AgentTypeChoices.TEXT
    )

    _provision(environment, modality="text")
    call = _ingest_voice_receipt(environment)

    refreshed = AgentDefinition.no_workspace_objects.get(id=definition_id)
    assert refreshed.agent_type == AgentDefinition.AgentTypeChoices.VOICE
    assert call.call_metadata["call_channel"] == "livekit"


def _voice_contract_archive() -> bytes:
    import io
    import json
    import tarfile

    buf = io.BytesIO()
    raw = json.dumps({"modality": "voice"}).encode("utf-8")
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("contract.json")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


@pytest.mark.parametrize("freeze_before_provision", [False, True])
def test_voice_receipt_promotes_connected_auto_repo_agent_frozen_to_livekit(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    reading_on,
    freeze_before_provision,
):
    from simulate.services.hosted_harness_gateway import resolve_authored_connector

    AgentDefinition.objects.filter(id=agent.id).update(
        agent_type=AgentDefinition.AgentTypeChoices.TEXT
    )
    environment = _job(_post(client, workspace, _creation(agent)))
    payload = dict(environment.payload)
    payload["agent"] = {
        **(payload.get("agent") or {}),
        "connector": "auto",
        "secret_refs": {
            "LIVEKIT_URL": "s-lk-url",
            "LIVEKIT_API_KEY": "s-lk-key",
            "LIVEKIT_API_SECRET": "s-lk-secret",
        },
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()

    def _freeze_to_livekit():
        frozen = resolve_authored_connector(
            dict(environment.payload), _voice_contract_archive()
        )
        assert frozen["agent"]["connector"] == "livekit"
        assert frozen["metadata"]["connector_resolved_from_auto"] is True
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload=frozen
        )
        environment.refresh_from_db()

    if freeze_before_provision:
        _freeze_to_livekit()
    _provision(environment, modality="text")
    if not freeze_before_provision:
        _freeze_to_livekit()

    call = _ingest_voice_receipt(environment)

    refreshed = AgentDefinition.no_workspace_objects.get(id=agent.id)
    assert refreshed.agent_type == AgentDefinition.AgentTypeChoices.VOICE
    assert call.call_metadata["call_channel"] == "livekit"


@pytest.mark.parametrize("resolution_path", ["authored_livekit", "detected_vapi"])
def test_fixed_text_connected_repo_agent_refuses_voice_when_connector_resolved_from_auto(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    reading_on,
    resolution_path,
):
    from simulate.services.hosted_harness_gateway import (
        resolve_authored_connector,
        resolve_detected_connector,
    )

    AgentDefinition.objects.filter(id=agent.id).update(
        agent_type=AgentDefinition.AgentTypeChoices.TEXT
    )
    AgentVersionSetup.no_workspace_objects.create(
        agent_version=production,
        status=AgentVersionSetup.Status.STORED,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
    )
    environment = _job(_post(client, workspace, _creation(agent)))
    payload = dict(environment.payload)
    if resolution_path == "authored_livekit":
        payload["agent"] = {
            **(payload.get("agent") or {}),
            "connector": "auto",
            "secret_refs": {
                "LIVEKIT_URL": "s-lk-url",
                "LIVEKIT_API_KEY": "s-lk-key",
                "LIVEKIT_API_SECRET": "s-lk-secret",
            },
        }
        resolved = resolve_authored_connector(payload, _voice_contract_archive())
        assert resolved["agent"]["connector"] == "livekit"
    else:
        payload["agent"] = {
            **(payload.get("agent") or {}),
            "connector": "auto",
            "secret_refs": {
                "VAPI_API_KEY": "s-vapi-key",
                "VAPI_ASSISTANT_ID": "s-vapi-assistant",
            },
        }
        resolved = resolve_detected_connector(payload, ("vapi",))
        assert resolved["agent"]["connector"] == "vapi"
    assert resolved["metadata"]["connector_resolved_from_auto"] is True

    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=resolved
    )
    environment.refresh_from_db()
    before = _agent_state(agent.id)

    with pytest.raises(HostedHarnessError) as refused:
        _provision(environment, modality="voice")

    assert refused.value.code == "scenario_provision_failed"
    assert "can't run" in refused.value.message
    environment.refresh_from_db()
    assert environment.run_test_id is None
    assert _agent_state(agent.id) == before


def test_a_livekit_agent_with_no_workspace_builds_from_the_dialogs_request(
    auth_client, client, user, workspace, gates, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    definition = AgentDefinition.objects.create(
        agent_name="front desk",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit_bridge",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    _link_project(definition)
    first = definition.create_version(
        description="Greet callers.", commit_message="v1", status="active"
    )
    ProviderCredentials.objects.create(
        agent_version=first,
        provider_type="livekit",
        api_key="lk-key-123456",
        api_secret="lk-secret-123456",
        server_url="wss://lk.example.com",
        agent_name="old",
    )
    version = manual_version(definition, settings={"target_speaks_first": True})
    with patch(NUDGE):
        _preflight(version)
    _without_workspace(definition)
    preflight = auth_client.get(
        f"/simulate/agent-definitions/{definition.id}/build-preflight/",
        {"version_id": str(version.id)},
    ).json()
    dialog_request = {
        "schema_version": "futureagi.harness-job.v1",
        "scenario_count": 10,
        "artifacts": {"level": "full"},
        "source": {"kind": "provider", "visibility": "public"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "metadata": {
            "name": "front desk environment",
            "authoring_key": "front desk environment",
            "agent_definition_id": str(definition.id),
            "agent_version_id": str(version.id),
        },
    }

    job = _job(_post(client, workspace, dialog_request))

    assert preflight["ok"] is True, preflight
    assert job.agent_version_id == version.id
    assert job.payload["metadata"]["agent_definition_id"] == str(definition.id)
    assert _agent_count(user.organization) == 1


def _checked_livekit_version(user, workspace, settings):
    """A LiveKit agent's checked second version, as the build dialog offers it."""
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    definition = AgentDefinition.objects.create(
        agent_name="front desk",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit_bridge",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    _link_project(definition)
    first = definition.create_version(
        description="Greet callers.", commit_message="v1", status="active"
    )
    ProviderCredentials.objects.create(
        agent_version=first,
        provider_type="livekit",
        api_key="lk-key-123456",
        api_secret="lk-secret-123456",
        server_url="wss://lk.example.com",
        agent_name="old",
    )
    version = manual_version(definition, settings={"target_speaks_first": True})
    with patch(NUDGE):
        _preflight(version)
    return definition, AgentVersion.no_workspace_objects.get(id=version.id)


def _without_stored(version, missing):
    """The version as one saved without its prompt or dispatch name."""
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)
    payload = dict(runtime.agent_payload)
    payload["config"] = {
        name: value
        for name, value in (payload.get("config") or {}).items()
        if name != missing
    }
    source = dict(runtime.source or {})
    if missing == "agent_name":
        source.pop("agent_name", None)
        snapshot = dict(version.configuration_snapshot or {})
        snapshot["livekit_agent_name"] = ""
        snapshot["assistant_id"] = ""
        AgentVersion.no_workspace_objects.filter(id=version.id).update(
            configuration_snapshot=snapshot
        )
        ProviderCredentials.objects.filter(agent_version=version).update(agent_name="")
    else:
        AgentVersion.no_workspace_objects.filter(id=version.id).update(description="")
    HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
        agent_payload=payload, source=source
    )


def _dialog_request(definition, version):
    return {
        "schema_version": "futureagi.harness-job.v1",
        "scenario_count": 10,
        "artifacts": {"level": "full"},
        "source": {"kind": "provider", "visibility": "public"},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "metadata": {
            "name": "front desk environment",
            "authoring_key": "front desk environment",
            "agent_definition_id": str(definition.id),
            "agent_version_id": str(version.id),
        },
    }


@pytest.mark.parametrize(
    ("missing", "code", "says"),
    [
        ("target_system_prompt", "agent_prompt_missing", "has no prompt"),
        (
            "agent_name",
            "livekit_agent_name_missing",
            "has no LiveKit dispatch agent name",
        ),
    ],
)
def test_a_livekit_version_missing_a_field_is_refused_by_name_before_any_job(
    auth_client, client, user, workspace, gates, settings, missing, code, says
):
    definition, version = _checked_livekit_version(user, workspace, settings)
    _without_stored(version, missing)
    named = f"Version {version.version_name or f'v{version.version_number}'} {says}"

    preflight = auth_client.get(
        f"/simulate/agent-definitions/{definition.id}/build-preflight/",
        {"version_id": str(version.id)},
    ).json()
    checked = client.post(
        "/simulate/api/harness-jobs/preflight/",
        _dialog_request(definition, version),
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    built = _post(client, workspace, _dialog_request(definition, version))

    assert preflight["ok"] is False, preflight
    blocked = next(one for one in preflight["checks"] if one["name"] == code)
    assert blocked["status"] == "blocked"
    assert blocked["message"].startswith(named)
    assert "make the version that has one production" in blocked["message"]
    for refused in (checked, built):
        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
        body = refused.json()
        assert body["error"] == code
        assert body["message"].startswith(named)
        assert body["agent_version_id"] == str(version.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()


def test_a_build_naming_a_version_it_cannot_read_builds_no_other(
    client, user, workspace, gates, settings
):
    definition, version = _checked_livekit_version(user, workspace, settings)

    with patch(
        "simulate.services.harness_provider._connected_build_source",
        side_effect=ValueError("unreadable"),
    ):
        built = _post(client, workspace, _dialog_request(definition, version))

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_readable"
    assert built.json()["agent_version_id"] == str(version.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    assert _agent_count(user.organization) == 1


@pytest.mark.parametrize(
    "selection", ["unknown", "malformed", "other-agent", "deleted"]
)
def test_a_build_naming_no_version_of_the_agent_is_refused_before_any_job(
    client, user, workspace, gates, settings, selection
):
    definition, version = _checked_livekit_version(user, workspace, settings)
    request = _dialog_request(definition, version)
    if selection == "other-agent":
        _, other_version = _checked_livekit_version(user, workspace, settings)
        named = str(other_version.id)
    elif selection == "deleted":
        version.delete()
        named = str(version.id)
    elif selection == "unknown":
        named = str(uuid.uuid4())
    else:
        named = "not-a-version-id"
    request["metadata"]["agent_version_id"] = named
    agent_count = _agent_count(user.organization)

    with (
        patch(
            "simulate.services.harness_provider._connected_build_source"
        ) as read_version,
        patch(
            "simulate.services.harness_agent_versions.apply_agent_version"
        ) as apply_version,
    ):
        checked = client.post(
            "/simulate/api/harness-jobs/preflight/",
            request,
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        built = _post(client, workspace, request)

    for refused in (checked, built):
        assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
        body = refused.json()
        assert body["error"] == "version_not_readable"
        assert body["agent_version_id"] == named
    # Neither reads the production version in its place.
    read_version.assert_not_called()
    apply_version.assert_not_called()
    assert not HostedHarnessJob.no_workspace_objects.exists()
    assert _agent_count(user.organization) == agent_count


def test_a_production_switch_after_admission_builds_and_reviews_the_admitted_version(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    second = _connect(agent, parent=production, commit="b")
    agent.refresh_from_db()
    assert agent.active_version.id == production.id
    reviewed = {}

    def switch_production(runtime):
        # Admission resolved production; it moves before the job is made.
        reviewed["admitted"] = runtime.agent_version_id
        with patch(NUDGE):
            _preflight(second)
            second.refresh_from_db()
            if second.status != AgentVersion.StatusChoices.ACTIVE:
                set_production(second)
        return {"agent": "as read"}

    with (
        patch(
            "simulate.services.harness_design_review.review_contract_for",
            side_effect=switch_production,
        ),
        patch("simulate.services.harness_design_review.begin_design_review") as review,
    ):
        job = _job(_post(client, workspace, _creation(agent)))

    agent.refresh_from_db()
    assert agent.active_version.id == second.id
    assert reviewed["admitted"] == production.id
    assert job.agent_version_id == production.id
    metadata = job.payload["metadata"]
    assert metadata["build_agent_version_id"] == str(production.id)
    assert metadata["admitted_agent_version_id"] == str(production.id)
    # The request named no version, and the job still says so.
    assert "agent_version_id" not in metadata
    review_job, review_runtime, review_contract = review.call_args.args
    assert review_job.id == job.id
    assert review_runtime.agent_version_id == production.id
    assert review_contract == {"agent": "as read"}


def test_a_same_key_replay_uses_the_original_version_not_the_production_of_now(
    client, user, workspace, gates, settings
):
    definition, admitted = _checked_livekit_version(user, workspace, settings)
    if admitted.status != AgentVersion.StatusChoices.ACTIVE:
        set_production(admitted)
    # A LiveKit build of the agent that names no version: it builds production.
    request = _dialog_request(definition, admitted)
    del request["metadata"]["agent_version_id"]
    del request["source"]
    request["agent"] = {
        "connector": "livekit",
        "mode": "connect_only",
        "config": {
            "agent_name": "front-desk",
            "target_system_prompt": "Greet callers.",
            "livekit_url": "wss://lk.example.com",
        },
        "secret_refs": {},
    }
    request["credential_values"] = {
        "LIVEKIT_API_KEY": "val-lk-key",
        "LIVEKIT_API_SECRET": "val-lk-secret",
    }
    first = _job(_post(client, workspace, copy.deepcopy(request), key="same-request"))
    assert first.agent_version_id == admitted.id
    # A newer version becomes production, and it has no prompt to build with.
    newer = manual_version(definition, settings={"target_speaks_first": False})
    with patch(NUDGE):
        _preflight(newer)
        newer.refresh_from_db()
        if newer.status != AgentVersion.StatusChoices.ACTIVE:
            set_production(newer)
    _without_stored(newer, "target_system_prompt")
    definition.refresh_from_db()
    assert definition.active_version.id == newer.id

    again = _post(client, workspace, copy.deepcopy(request), key="same-request")

    replayed = _job(again)
    assert replayed.id == first.id
    assert replayed.agent_version_id == admitted.id
    assert HostedHarnessJob.no_workspace_objects.count() == 1


def test_a_same_key_replay_of_a_reused_livekit_agent_uses_the_original_version(
    auth_client, client, user, workspace, gates, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    connected = _agents_page_livekit(auth_client)
    assert connected.status_code == 201, connected.content
    definition = AgentDefinition.no_workspace_objects.get(
        id=connected.json()["agent"]["id"]
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition.id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    # A LiveKit build naming no agent reuses the connected one's production.
    request = _livekit()
    first = _job(_post(client, workspace, copy.deepcopy(request), key="same-request"))
    admitted = first.agent_version
    assert admitted.agent_definition_id == definition.id
    # A newer version becomes production, and it has no prompt to build with.
    newer = manual_version(definition, settings={"target_speaks_first": False})
    with patch(NUDGE):
        _preflight(newer)
        newer.refresh_from_db()
        if newer.status != AgentVersion.StatusChoices.ACTIVE:
            set_production(newer)
    _without_stored(newer, "target_system_prompt")
    definition.refresh_from_db()
    assert definition.active_version.id == newer.id

    with patch(
        "simulate.services.harness_agent_versions.admit_reuse",
        wraps=admit_reuse,
    ) as resolved:
        again = _post(client, workspace, copy.deepcopy(request), key="same-request")

    replayed = _job(again)
    assert replayed.id == first.id
    assert replayed.agent_version_id == admitted.id
    assert HostedHarnessJob.no_workspace_objects.count() == 1
    # The replay never resolves production again.
    resolved.assert_not_called()


def test_a_same_key_replay_naming_a_reused_agents_discarded_version_gets_its_job(
    auth_client, client, user, workspace, gates, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    connected = _agents_page_livekit(auth_client)
    assert connected.status_code == 201, connected.content
    definition = AgentDefinition.no_workspace_objects.get(
        id=connected.json()["agent"]["id"]
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition.id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    named = manual_version(definition, settings={"target_speaks_first": False})
    with patch(NUDGE):
        _preflight(named)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=named).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED
    )
    # A LiveKit build naming no agent, but a version of the one it reuses.
    request = _livekit()
    request["metadata"] = {
        **(request.get("metadata") or {}),
        "agent_version_id": str(named.id),
    }
    first = _job(_post(client, workspace, copy.deepcopy(request), key="same-request"))
    assert first.agent_version_id == named.id
    # The version is discarded since, so a new build of it is refused.
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=named).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
    )
    fresh = _post(client, workspace, copy.deepcopy(request))
    assert fresh.status_code == status.HTTP_409_CONFLICT, fresh.content

    again = _post(client, workspace, copy.deepcopy(request), key="same-request")

    replayed = _job(again)
    assert replayed.id == first.id
    assert replayed.agent_version_id == named.id
    assert HostedHarnessJob.no_workspace_objects.count() == 1


@pytest.mark.parametrize(
    ("since", "refused_with"),
    [
        pytest.param(
            "discarded", status.HTTP_409_CONFLICT, id="discarded_regression_guard"
        ),
        ("unstored", status.HTTP_409_CONFLICT),
        ("without_prompt", status.HTTP_400_BAD_REQUEST),
    ],
)
def test_a_same_key_replay_naming_an_agents_version_gets_its_job_as_it_reads_now(
    client, user, workspace, gates, settings, since, refused_with
):
    """The ``discarded`` case is a regression guard: a replay of a discarded version
    already got its job before the replay was looked up first, and must keep it."""
    definition, version = _checked_livekit_version(user, workspace, settings)
    request = _dialog_request(definition, version)
    first = _job(_post(client, workspace, copy.deepcopy(request), key="same-request"))
    assert first.agent_version_id == version.id
    # The version is discarded, has nothing stored, or lost its prompt since: a
    # new build of it is refused.
    stored = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    )
    if since == "discarded":
        stored.update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
        )
    elif since == "unstored":
        stored.delete()
    else:
        _without_stored(version, "target_system_prompt")
    fresh = _post(client, workspace, copy.deepcopy(request))
    assert fresh.status_code == refused_with, fresh.content

    again = _post(client, workspace, copy.deepcopy(request), key="same-request")

    replayed = _job(again)
    assert replayed.id == first.id
    assert replayed.agent_version_id == version.id
    assert HostedHarnessJob.no_workspace_objects.count() == 1


@pytest.mark.parametrize(
    ("agent_block", "values"),
    [
        (
            {
                "connector": "phone",
                "mode": "connect_only",
                "config": {
                    "phone_number": "+14155550100",
                    "target_system_prompt": "You are the clinic line.",
                },
                "secret_refs": {},
            },
            None,
        ),
        (
            {
                "connector": "livekit",
                "mode": "connect_only",
                "config": {
                    "agent_name": "caller-supplied",
                    "target_system_prompt": "You are LiveKit support.",
                    "livekit_url": "wss://lk.example.com",
                },
                "secret_refs": {},
            },
            {"LIVEKIT_API_KEY": "val-lk-key", "LIVEKIT_API_SECRET": "val-lk-secret"},
        ),
    ],
    ids=["phone", "livekit"],
)
def test_a_named_version_with_no_stored_settings_never_builds_from_the_request(
    client, user, workspace, gates, settings, agent_block, values
):
    definition, _ = _checked_livekit_version(user, workspace, settings)
    # The version from before checks: nothing stored to build it from.
    legacy = AgentVersion.no_workspace_objects.get(
        agent_definition=definition, version_number=1
    )
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=legacy
    ).exists()
    request = _dialog_request(definition, legacy)
    del request["source"]
    request["agent"] = agent_block
    if values is not None:
        request["credential_values"] = values
    label = legacy.version_name or f"v{legacy.version_number}"

    built = _post(client, workspace, request)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["agent_version_id"] == str(legacy.id)
    assert body["message"].startswith(f"Version {label} has no stored settings")
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()


def test_an_auto_build_with_a_livekit_url_naming_an_unstored_version_is_livekit(
    user, workspace, gates, settings
):
    from simulate.services.harness_provider import _unstored_version_refusal

    definition, _ = _checked_livekit_version(user, workspace, settings)
    legacy = AgentVersion.no_workspace_objects.get(
        agent_definition=definition, version_number=1
    )
    payload = {
        # The launch runs `auto` with a LiveKit URL as LiveKit.
        "agent": {
            "connector": "auto",
            "config": {"livekit_url": "wss://lk.example.com"},
            "secret_refs": {},
        },
        "metadata": {
            "agent_definition_id": str(definition.id),
            "agent_version_id": str(legacy.id),
        },
    }

    refusal = _unstored_version_refusal(user.organization.id, workspace, payload)
    payload["agent"]["config"] = {}
    without_url = _unstored_version_refusal(user.organization.id, workspace, payload)

    assert refusal is not None
    assert refusal.code == "version_not_buildable"
    assert refusal.details["agent_version_id"] == str(legacy.id)
    assert without_url is None


def test_a_version_named_with_a_reused_agent_is_the_one_reviewed_and_built(
    auth_client, client, user, workspace, gates, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    connected = _agents_page_livekit(auth_client)
    assert connected.status_code == 201, connected.content
    definition = AgentDefinition.no_workspace_objects.get(
        id=connected.json()["agent"]["id"]
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition.id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    production = AgentVersion.no_workspace_objects.get(
        agent_definition=definition, version_number=1
    )
    named = manual_version(definition, settings={"target_speaks_first": False})
    with patch(NUDGE):
        _preflight(named)
    unnamed = _livekit()
    reused = reused_agent_runtime(user.organization.id, workspace.id, unnamed)
    if reused is None or reused.agent_version_id != production.id:
        set_production(production)
        reused = reused_agent_runtime(user.organization.id, workspace.id, unnamed)
    # Naming no version, the build reuses production, which is not the named one.
    assert reused.agent_version_id == production.id
    checked = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=named)
    assert checked.preflight_status == HarnessAgentVersionRuntime.PreflightStatus.PASSED
    # A LiveKit build naming no agent, but a version of the one it reuses.
    request = _livekit()
    request["metadata"] = {
        **(request.get("metadata") or {}),
        "agent_version_id": str(named.id),
    }
    reviewed = []

    def review_contract(runtime):
        reviewed.append(runtime.agent_version_id)

    with (
        patch(
            "simulate.services.harness_design_review.review_contract_for",
            side_effect=review_contract,
        ),
        patch("simulate.services.harness_design_review.begin_design_review"),
    ):
        job = _job(_post(client, workspace, request))

    assert reviewed == [named.id]
    assert job.agent_version_id == named.id
    metadata = job.payload["metadata"]
    assert metadata["build_agent_version_id"] == str(named.id)
    assert "admitted_agent_version_id" not in metadata


def test_a_version_of_another_agent_named_with_a_reused_agent_is_refused(
    auth_client, client, user, workspace, gates, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    connected = _agents_page_livekit(auth_client)
    assert connected.status_code == 201, connected.content
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=connected.json()["agent"]["id"]
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    _, elsewhere = _checked_livekit_version(user, workspace, settings)
    request = _livekit()
    request["metadata"] = {
        **(request.get("metadata") or {}),
        "agent_version_id": str(elsewhere.id),
    }

    built = _post(client, workspace, request)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_readable"
    assert built.json()["agent_version_id"] == str(elsewhere.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()


def test_an_agent_removed_after_admission_is_refused_never_made_again(
    client,
    user,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    def removed_first(job, **kwargs):
        # Admission read and pinned the agent's version; the agent goes before
        # the bind.
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(deleted=True)
        return ensure_environment_agent(job, **kwargs)

    with patch(
        "simulate.services.harness_agent_versions.ensure_environment_agent",
        side_effect=removed_first,
    ):
        response = _post(client, workspace, _creation(agent))

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert body["error"] == "version_not_readable"
    assert body["agent_version_id"] == str(production.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    assert list(
        AgentDefinition.no_workspace_objects.filter(
            organization=user.organization
        ).values_list("id", flat=True)
    ) == [agent.id]


def test_a_named_livekit_version_not_checked_yet_is_refused_with_versioning_off(
    client, user, workspace, gates, settings
):
    definition, version = _checked_livekit_version(user, workspace, settings)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING)
    settings.HARNESS_VERSIONING_ENABLED = False

    built = _post(client, workspace, _dialog_request(definition, version))

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_ready"
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()


def _unstored_phone_draft(user, workspace):
    """A phone agent's draft saved with its credentials but no stored settings, and
    a phone build naming it."""
    definition = AgentDefinition.objects.create(
        agent_name="clinic line",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="others",
        contact_number="+14155550100",
        inbound=False,
        organization=user.organization,
        workspace=workspace,
    )
    draft = definition.create_version(
        description="Answer clinic calls.", commit_message="v1", status="draft"
    )
    request = _dialog_request(definition, draft)
    del request["source"]
    request["agent"] = {
        "connector": "phone",
        "mode": "connect_only",
        "config": {
            "phone_number": "+14155550100",
            "target_system_prompt": "You are the clinic line.",
        },
        "secret_refs": {},
    }
    return draft, request


def test_a_named_phone_draft_with_nothing_stored_never_builds_from_the_request(
    client, user, workspace, gates
):
    draft, request = _unstored_phone_draft(user, workspace)

    built = _post(client, workspace, request)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["agent_version_id"] == str(draft.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()


def test_the_checks_say_a_named_phone_draft_with_nothing_stored_is_not_buildable(
    client, user, workspace, gates
):
    _, request = _unstored_phone_draft(user, workspace)

    checked = client.post(
        "/simulate/api/harness-jobs/preflight/",
        request,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    body = checked.json()
    version_check = next(one for one in body["checks"] if one["id"] == "version")
    assert version_check["status"] == "failed"
    assert version_check["reason_code"] == "version_not_buildable"
    assert body["ready_to_submit"] is False


def test_the_checks_say_a_named_livekit_version_is_not_checked_yet(
    client, user, workspace, gates, settings
):
    definition, version = _checked_livekit_version(user, workspace, settings)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING)

    checked = client.post(
        "/simulate/api/harness-jobs/preflight/",
        _dialog_request(definition, version),
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    body = checked.json()
    version_check = next(one for one in body["checks"] if one["id"] == "version")
    assert version_check["status"] == "failed"
    assert version_check["reason_code"] == "version_not_ready"
    assert body["ready_to_submit"] is False


@pytest.mark.parametrize("since", ["pending", "agent_name"])
def test_the_checks_and_the_build_agree_on_a_livekit_version_stored_by_provider(
    client, user, workspace, gates, settings, since
):
    definition, version = _checked_livekit_version(user, workspace, settings)
    stored = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    )
    runtime = stored.get()
    # A LiveKit version stored under the provider kind.
    stored.update(
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        source={**(runtime.source or {}), "provider": "livekit"},
    )
    if since == "pending":
        # Its check still pending.
        stored.update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING
        )
    else:
        # Saved without its dispatch name.
        _without_stored(version, since)

    checked = client.post(
        "/simulate/api/harness-jobs/preflight/",
        _dialog_request(definition, version),
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    built = _post(client, workspace, _dialog_request(definition, version))

    if since == "pending":
        body = checked.json()
        version_check = next(one for one in body["checks"] if one["id"] == "version")
        assert version_check["status"] == "failed"
        assert version_check["reason_code"] == "version_not_ready"
        assert body["ready_to_submit"] is False
        assert built.status_code == status.HTTP_409_CONFLICT, built.content
        assert built.json()["error"] == "version_not_ready"
    else:
        # Both refuse it by name, with the same code.
        for refused in (checked, built):
            assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
            body = refused.json()
            assert body["error"] == "livekit_agent_name_missing"
            assert body["agent_version_id"] == str(version.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()


def test_the_bind_holds_the_version_until_its_pin_is_saved(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    # Held, a discard of the version waits for the pin and then sees it.
    with (
        patch(
            "simulate.services.harness_agent_versions._side_row", wraps=_side_row
        ) as side_row,
        patch("simulate.services.harness_design_review.begin_design_review"),
    ):
        job = _job(_post(client, workspace, _creation(agent)))

    assert job.agent_version_id == production.id
    assert any(
        call.args == (production.id,) and call.kwargs.get("lock") is True
        for call in side_row.call_args_list
    )


def _livekit_url_build():
    # The launch runs `auto` with a LiveKit URL as LiveKit.
    return _body(config={"livekit_url": "wss://lk.example.com"})


@pytest.mark.parametrize(
    "made",
    [_livekit, _phone, _livekit_url_build],
    ids=["livekit", "phone", "auto_livekit_url"],
)
def test_a_voice_build_naming_a_connected_text_agent_is_refused_before_review(
    client,
    user,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
    made,
):
    # A voice connector naming a text agent: the bind could never use it.
    request = made()
    request["metadata"] = {
        **(request.get("metadata") or {}),
        "agent_definition_id": str(agent.id),
    }

    with (
        patch("simulate.services.harness_design_review.review_contract_for") as read,
        patch("simulate.services.harness_design_review.begin_design_review") as review,
    ):
        built = _post(client, workspace, request)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "agent_type_mismatch"
    read.assert_not_called()
    review.assert_not_called()
    assert not HostedHarnessJob.no_workspace_objects.exists()
    assert list(
        AgentDefinition.no_workspace_objects.filter(
            organization=user.organization
        ).values_list("id", flat=True)
    ) == [agent.id]
    assert list(
        AgentVersion.no_workspace_objects.filter(agent_definition=agent).values_list(
            "id", flat=True
        )
    ) == [production.id]


def test_an_admitted_agent_that_cannot_be_bound_is_refused_never_made_again(
    client,
    user,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    # Admission pinned production; at the bind the agent reads as of another type.
    with patch(
        "simulate.services.harness_agent_versions._requested_definition",
        return_value=(None, "modality"),
    ):
        response = _post(client, workspace, _creation(agent))

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert body["error"] == "version_not_readable"
    assert body["agent_version_id"] == str(production.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    assert list(
        AgentDefinition.no_workspace_objects.filter(
            organization=user.organization
        ).values_list("id", flat=True)
    ) == [agent.id]


UNSTORED_PRODUCTION_BUILDS = pytest.mark.parametrize(
    ("agent_block", "values"),
    [
        (
            {
                "connector": "phone",
                "mode": "connect_only",
                "config": {
                    "phone_number": "+14155550100",
                    "target_system_prompt": "You are the clinic line.",
                },
                "secret_refs": {},
            },
            None,
        ),
        (
            {
                "connector": "livekit",
                "mode": "connect_only",
                "config": {
                    "agent_name": "caller-supplied",
                    "target_system_prompt": "You are LiveKit support.",
                    "livekit_url": "wss://lk.example.com",
                },
                "secret_refs": {},
            },
            {"LIVEKIT_API_KEY": "val-lk-key", "LIVEKIT_API_SECRET": "val-lk-secret"},
        ),
        (
            # The launch runs `auto` with a LiveKit URL as LiveKit.
            {
                "connector": "auto",
                "config": {"livekit_url": "wss://lk.example.com"},
                "secret_refs": {},
            },
            None,
        ),
    ],
    ids=["phone", "livekit", "auto_livekit_url"],
)


def _unstored_production_build(user, workspace, settings, agent_block, values):
    """A build naming only a connected LiveKit agent whose production version is
    the one from before checks, with nothing stored to build it from."""
    definition, checked = _checked_livekit_version(user, workspace, settings)
    first = AgentVersion.no_workspace_objects.get(
        agent_definition=definition, version_number=1
    )
    # Production is the version from before checks; the checked one is not.
    AgentVersion.no_workspace_objects.filter(id=checked.id).update(
        status=AgentVersion.StatusChoices.DRAFT
    )
    AgentVersion.no_workspace_objects.filter(id=first.id).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    definition.refresh_from_db()
    assert definition.active_version.id == first.id
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=first
    ).exists()
    request = _dialog_request(definition, first)
    del request["metadata"]["agent_version_id"]
    request["agent"] = copy.deepcopy(agent_block)
    if agent_block["connector"] == "auto":
        # `auto` needs a source when no version is named; the refusal comes first.
        request["source"] = {
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "commit_sha": "a" * 40,
            "visibility": "public",
        }
    else:
        del request["source"]
    if values is not None:
        request["credential_values"] = dict(values)
    return first, request


@UNSTORED_PRODUCTION_BUILDS
def test_a_build_naming_only_the_agent_never_builds_an_unstored_production(
    client, user, workspace, gates, settings, agent_block, values
):
    first, request = _unstored_production_build(
        user, workspace, settings, agent_block, values
    )

    built = _post(client, workspace, request)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["agent_version_id"] == str(first.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()


@UNSTORED_PRODUCTION_BUILDS
def test_the_bind_never_builds_an_unstored_production_admission_let_through(
    client, user, workspace, gates, settings, agent_block, values
):
    _, request = _unstored_production_build(
        user, workspace, settings, agent_block, values
    )

    # Admission resolves no version and refuses nothing; the bind still refuses
    # the unstored one.
    with (
        patch(
            "simulate.services.harness_provider._connected_build_runtime",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_provider._unstored_agent_refusal",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_agent_versions._bind_connected_version",
            wraps=harness_agent_versions._bind_connected_version,
        ) as bind,
    ):
        built = _post(client, workspace, request)

    bind.assert_called_once()

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_buildable"
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()


def test_a_vapi_build_naming_a_connected_text_agent_makes_its_own_as_before(
    client,
    user,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    # A Vapi creation naming a text agent: nothing of it is pinned or reviewed.
    request = _vapi()
    request["metadata"] = {
        **(request.get("metadata") or {}),
        "agent_definition_id": str(agent.id),
    }

    with patch("simulate.services.harness_design_review.review_contract_for") as read:
        job = _job(_post(client, workspace, request))

    read.assert_not_called()
    assert job.agent_version.agent_definition_id != agent.id
    assert "admitted_agent_version_id" not in job.payload["metadata"]
    assert list(
        AgentVersion.no_workspace_objects.filter(agent_definition=agent).values_list(
            "id", flat=True
        )
    ) == [production.id]


def test_a_vapi_build_naming_a_connected_text_agents_version_builds_nothing(
    client,
    user,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    # A Vapi creation naming a text agent's version: the bind can't use the agent,
    # and no agent is made in its place to build something else.
    request = _vapi()
    request["metadata"] = {
        **(request.get("metadata") or {}),
        "agent_definition_id": str(agent.id),
        "agent_version_id": str(production.id),
    }

    built = _post(client, workspace, request)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_readable"
    assert body["agent_version_id"] == str(production.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()
    assert list(
        AgentDefinition.no_workspace_objects.filter(
            organization=user.organization
        ).values_list("id", flat=True)
    ) == [agent.id]


def test_a_vapi_build_naming_a_reused_agents_unstored_version_binds_it_as_before(
    auth_client, client, user, workspace, gates
):
    connected = _agents_page_vapi(auth_client)
    assert connected.status_code == 201, connected.content
    definition = AgentDefinition.no_workspace_objects.get(
        id=connected.json()["agent"]["id"]
    )
    first = AgentVersion.no_workspace_objects.get(
        agent_definition=definition, version_number=1
    )
    draft = definition.create_version(
        description="Answer support calls.", commit_message="v2", status="draft"
    )
    AgentVersion.no_workspace_objects.filter(id=first.id).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=first).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED
    )
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=draft
    ).exists()
    # Naming no version, the build reuses production, which is not the named one.
    reused = reused_agent_runtime(user.organization.id, workspace.id, _vapi())
    assert reused is not None
    assert reused.agent_version_id == first.id
    # A Vapi build naming no agent, but a version of the one it reuses.
    request = _vapi()
    request["metadata"] = {
        **(request.get("metadata") or {}),
        "agent_version_id": str(draft.id),
    }

    job = _job(_post(client, workspace, request))

    assert job.agent_version_id == draft.id
    assert job.payload["metadata"]["agent_definition_owner"] == "connected"
    assert _agent_count(user.organization) == 1


def test_a_livekit_build_naming_a_reused_agents_unstored_draft_builds_nothing(
    auth_client, client, user, workspace, gates
):
    connected = _agents_page_livekit(auth_client)
    assert connected.status_code == 201, connected.content
    definition = AgentDefinition.no_workspace_objects.get(
        id=connected.json()["agent"]["id"]
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition.id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    first = AgentVersion.no_workspace_objects.get(
        agent_definition=definition, version_number=1
    )
    draft = definition.create_version(
        description="Greet callers.", commit_message="v2", status="draft"
    )
    AgentVersion.no_workspace_objects.filter(id=first.id).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=draft
    ).exists()
    # A LiveKit build naming no agent, but a draft of the one it reuses.
    request = _livekit()
    request["metadata"] = {
        **(request.get("metadata") or {}),
        "agent_version_id": str(draft.id),
    }

    built = _post(client, workspace, request)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["agent_version_id"] == str(draft.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()


def test_an_auto_livekit_build_naming_a_reused_repository_agents_draft_builds_nothing(
    client, user, workspace, gates, settings
):
    from simulate.services.harness_provider import _reused_build_runtime

    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True
    connected = _connected_from_agents_page(user, workspace)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=connected.version.id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    draft = connected.definition.create_version(
        description="Greet callers.", commit_message="v2", status="draft"
    )
    AgentVersion.no_workspace_objects.filter(id=connected.version.id).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=draft
    ).exists()
    # A build naming no agent reuses the repository's connected one, and names a
    # draft of it with nothing stored.
    request = _repo()
    request["metadata"]["agent_version_id"] = str(draft.id)
    # With no LiveKit URL, production is read in its place, as before.
    reused = _reused_build_runtime(user.organization.id, workspace, request)
    # The launch runs `auto` with a LiveKit URL as LiveKit.
    request["agent"]["config"] = {"livekit_url": "wss://lk.example.com"}

    built = _post(client, workspace, request)

    assert reused.agent_version_id == connected.version.id
    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["agent_version_id"] == str(draft.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()


def _unstored_agent_build(user, workspace, connector):
    """A LiveKit or phone build naming only an agent never connected on the Agents
    page, whose one version, a draft saved with no settings, has nothing stored."""
    draft, request = _unstored_phone_draft(user, workspace)
    del request["metadata"]["agent_version_id"]
    if connector == "livekit":
        request["agent"] = {
            "connector": "livekit",
            "mode": "connect_only",
            "config": {
                "agent_name": "caller-supplied",
                "target_system_prompt": "You are LiveKit support.",
                "livekit_url": "wss://lk.example.com",
            },
            "secret_refs": {},
        }
        request["credential_values"] = {
            "LIVEKIT_API_KEY": "val-lk-key",
            "LIVEKIT_API_SECRET": "val-lk-secret",
        }
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=draft.agent_definition_id
    ).exists()
    return draft, request


@pytest.mark.parametrize("connector", ["phone", "livekit"])
def test_a_build_naming_only_an_agent_with_nothing_stored_never_builds(
    client, user, workspace, gates, connector
):
    draft, request = _unstored_agent_build(user, workspace, connector)

    built = _post(client, workspace, request)

    # Refused at the bind: the request's own number or worker never stands in.
    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    # The body the checks give for the same refusal.
    assert body["reason"] == "unchecked"
    assert body["agent_version_id"] == str(draft.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()
    assert _agent_count(user.organization) == 1


@pytest.mark.parametrize("connector", ["phone", "livekit"])
def test_the_checks_say_an_agent_with_nothing_stored_is_not_buildable(
    client, user, workspace, gates, connector
):
    _, request = _unstored_agent_build(user, workspace, connector)

    checked = client.post(
        "/simulate/api/harness-jobs/preflight/",
        request,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    body = checked.json()
    version_check = next(one for one in body["checks"] if one["id"] == "version")
    assert version_check["status"] == "failed"
    assert version_check["reason_code"] == "version_not_buildable"
    assert body["ready_to_submit"] is False


def test_an_auto_livekit_build_naming_a_bare_draft_is_refused_with_versioning_off(
    client, user, workspace, gates, settings
):
    settings.HARNESS_VERSIONING_ENABLED = False
    definition = AgentDefinition.objects.create(
        agent_name="front desk",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit_bridge",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    # A draft saved with no settings: nothing stored to build it from.
    draft = definition.create_version(
        description="Greet callers.", commit_message="v1", status="draft"
    )
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=draft
    ).exists()
    request = _dialog_request(definition, draft)
    # The launch runs `auto` with a LiveKit URL as LiveKit.
    request["agent"] = {
        "connector": "auto",
        "config": {"livekit_url": "wss://lk.example.com"},
        "secret_refs": {},
    }
    request["source"] = {
        "kind": "github",
        "repository": "acme/agent",
        "ref": "main",
        "commit_sha": "a" * 40,
        "visibility": "public",
    }

    checked = client.post(
        "/simulate/api/harness-jobs/preflight/",
        copy.deepcopy(request),
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    built = _post(client, workspace, request)

    # The checks say so too.
    report = checked.json()
    version_check = next(one for one in report["checks"] if one["id"] == "version")
    assert version_check["status"] == "failed"
    assert version_check["reason_code"] == "version_not_buildable"
    assert report["ready_to_submit"] is False
    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["agent_version_id"] == str(draft.id)
    assert not HostedHarnessJob.no_workspace_objects.exists()
    gates.start.assert_not_called()
