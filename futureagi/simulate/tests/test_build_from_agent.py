"""Building an environment from a connected agent: the environment binds to the
agent's chosen version, takes its source and credential names, writes nothing to
the agent, and stays pinned unless it asks to follow production."""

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
    bound_environments,
    check_creation_credentials,
    create_agent_version,
    provider_agent,
    provider_agent_key,
)
from simulate.services.harness_credential_probes import ProbeResult
from simulate.services.hosted_harness import HostedHarnessError, _bound_definition
from simulate.services.hosted_harness_gateway import (
    _bound_agent_definition,
    _ExportRefused,
)
from simulate.tests.test_harness_agent_creation import (
    PREFLIGHT_URL,
    _body,
    _job,
    _post,
)
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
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
    blocked = auth_client.get(url, {"version_id": str(draft.id)}).json()

    assert blocked["ok"] is False
    assert blocked["checks"][0] == {
        "name": "version",
        "status": "blocked",
        "message": "v2 is still checking. Wait for the check to pass before building.",
    }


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
            "v1 can't be built from here: it was made before agent versions were"
            " checked. Sync the agent to make a version that can be built"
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
    _lacking(draft)

    body = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/build-preflight/",
        {"version_id": str(draft.id)},
    ).json()

    assert body["ok"] is False
    assert {one["status"] for one in body["checks"]} == {"ok", "warning", "blocked"}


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


def test_preflight_leaves_a_version_it_cannot_look_up_to_the_build(
    client,
    workspace,
    gates,
    agent,
    production,  # noqa: F811
):
    # A version id that is not one can't be looked up, so the pair check has no version to read.
    body = _creation(agent, agent_version_id="not-a-version")

    with _reads_as_browser(production):
        response = _preflight_report(client, workspace, body)

    assert response.status_code == 200, response.content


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
        "v1 can't be built from here: it was made before agent versions were"
        " checked. Add a version of the agent to make a version that can be built"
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
