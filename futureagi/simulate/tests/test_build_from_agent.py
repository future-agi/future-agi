"""Building an environment from a connected agent: the environment binds to the
agent's chosen version, takes its source and credential names, writes nothing to
the agent, and stays pinned unless it asks to follow production."""

import copy
import uuid
from contextlib import ExitStack, contextmanager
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
    connect_kind,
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
    RECORDED_AT_BUILD,
    _requested_definition,
    bound_environments,
    check_creation_credentials,
    connected_agent,
    create_agent_version,
    provider_agent,
    provider_agent_key,
    record_version_at_build,
    version_build_refusal,
    version_recording_plan,
    version_values_for,
)
from simulate.services.harness_credential_probes import ProbeResult
from simulate.services.harness_design_review import refreshed_agent
from simulate.services.hosted_harness import HostedHarnessError, _bound_definition
from simulate.services.hosted_harness_gateway import (
    _bound_agent_definition,
    _ExportRefused,
)
from simulate.services.provider_profile import _safe
from simulate.tests.test_harness_agent_creation import (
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
from simulate.tests.test_provider_sync import READ, VAPI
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
        "message": "v2 is pending",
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

    # A full LiveKit row: the first build of v1 would check and record it, so the
    # preflight warns and lets the build go.
    before = auth_client.get(url).json()
    assert before["ok"] is True, before
    assert before["checks"][0] == {
        "name": "version",
        "status": "warning",
        "message": "v1 is checked when you build it",
    }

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


# --- a version made before versions were recorded is recorded by its first build ---

Status = HarnessAgentVersionRuntime.PreflightStatus
Trigger = HarnessAgentVersionRuntime.Trigger
AGENTS = "/simulate/agent-definitions/"
CHECKS = "simulate.services.harness_provider.run_preflight_checks"
RUN_CHECK = "simulate.services.harness_agent_versions._run_preflight"
# What recording a version never does: queue a check, move production, read or store
# a document, or write the version's keys or snapshot.
UNTOUCHED_CALLS = (
    "simulate.services.harness_agent_versions._schedule_preflight",
    "simulate.services.harness_agent_versions.activate_agent_version",
    "simulate.services.harness_agent_versions.make_production",
    "simulate.services.harness_agent_versions.resnapshot_version",
    "simulate.services.agent_versions.store_provider_document",
    "simulate.services.agent_definition.sync_provider_credentials",
    "simulate.tasks.harness_agent_versions.schedule_agent_document_reading",
)
LIVEKIT_ROW = {
    "provider_type": "livekit",
    "api_key": "lk-key-123456",
    "api_secret": "lk-secret-123456",
    "server_url": "wss://lk.example.com",
    "agent_name": "front-desk",
}
# Each kind an older version can be recorded as: its agent's columns, its own provider
# row, what the new-version form sends for that row, and what the build then runs.
KINDS = {
    "vapi": {
        "agent": {"agent_type": "voice", "provider": "vapi", "assistant_id": "asst-1"},
        "row": {
            "provider_type": "vapi",
            "api_key": "val-vapi-1",
            "assistant_id": "asst-1",
        },
        "form": {"api_key": "val-vapi-1"},
        "connector": "vapi",
        "names": {"VAPI_API_KEY"},
    },
    "retell": {
        "agent": {
            "agent_type": "voice",
            "provider": "retell",
            "assistant_id": "agent-1",
        },
        "row": {
            "provider_type": "retell",
            "api_key": "val-retell-1",
            "assistant_id": "agent-1",
        },
        "form": {"api_key": "val-retell-1"},
        "connector": "retell",
        "names": {"RETELL_API_KEY"},
    },
    "livekit_bridge": {
        "agent": {"agent_type": "voice", "provider": "livekit_bridge"},
        "row": LIVEKIT_ROW,
        "form": {
            "livekit_url": "wss://lk.example.com",
            "livekit_api_key": "lk-key-123456",
            "livekit_api_secret": "lk-secret-123456",
            "livekit_agent_name": "front-desk",
        },
        "connector": "livekit",
        "names": {"LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"},
    },
    "phone": {
        "agent": {
            "agent_type": "voice",
            "provider": "phone",
            "contact_number": "+14155550100",
        },
        "row": None,
        "form": {},
        "connector": "phone",
        "names": set(),
    },
}
FAILED_CHECKS = (
    [
        {
            "id": "credentials_valid",
            "label": "Credentials accepted by provider",
            "status": "failed",
            "missing": [],
        }
    ],
    {"missing": [], "report": {}},
    [{"provider": "vapi", "ok": False, "aliases": ["VAPI_API_KEY"]}],
    None,
    ([], [], 0, []),
)
UNCHECKED_MESSAGE = (
    "v1 can't be built from here: it was made before agent versions were checked."
)
UNOWNED_MESSAGE = (
    "v1 can't be built from here: its agent is not connected on the Agents page."
    " Connect the agent to make a version that can be built"
)


def _older_agent(user, workspace, *, row=None, organization=None, **fields):
    """An agent's first version made by the model, before versions were recorded,
    with its own provider row."""
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name=f"older {uuid.uuid4().hex[:8]}",
        inbound=True,
        organization=organization or user.organization,
        workspace=workspace,
        **fields,
    )
    version = definition.create_version(
        description="Greet callers.", commit_message="v1", status="active"
    )
    if row is not None:
        ProviderCredentials.objects.create(agent_version=version, **row)
    return version


def _model_version(user, workspace, kind):
    return _older_agent(user, workspace, row=KINDS[kind]["row"], **KINDS[kind]["agent"])


def _older_version(auth_client, user, workspace, kind, route):
    """A version of ``kind`` made the way agents were versioned before versions were
    recorded: by the model, by the create form's plain branch then the new-version
    form, or by the new-version form on an older agent."""
    spec = KINDS[kind]
    if route == "model":
        return _model_version(user, workspace, kind)
    if route == "form":
        created = auth_client.post(
            f"{AGENTS}create/",
            {
                "agent_name": f"Plain {uuid.uuid4().hex[:8]}",
                "commit_message": "Initial version",
                "inbound": True,
                "languages": ["en"],
                "agent_type": "text",
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.content
        agent_id = created.json()["agent"]["id"]
        assert not _rows(agent_id).exists()
    else:
        agent_id = _older_agent(user, workspace, agent_type="text").agent_definition_id
    added = auth_client.post(
        f"{AGENTS}{agent_id}/versions/create/",
        {
            "commit_message": "Add the target",
            "description": "Greet callers.",
            **spec["agent"],
            **spec["form"],
        },
        format="json",
    )
    assert added.status_code == status.HTTP_201_CREATED, added.content
    assert not _rows(agent_id).exists()
    return (
        AgentVersion.no_workspace_objects.filter(agent_definition_id=agent_id)
        .order_by("-version_number")
        .first()
    )


def _metadata(version):
    return {
        "agent_definition_id": str(version.agent_definition_id),
        "agent_version_id": str(version.id),
    }


def _naming(version):
    return _body(
        source={"kind": "provider", "visibility": "public"}, metadata=_metadata(version)
    )


def _rows(definition_id):
    return HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition_id
    )


def _side_of(version):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)


def _preflight_of(auth_client, version):
    return auth_client.get(
        f"{AGENTS}{version.agent_definition_id}/build-preflight/",
        {"version_id": str(version.id)},
    ).json()


def _stored_state(definition_id):
    """Everything of an agent recording a version must leave as it is."""
    definition = AgentDefinition.no_workspace_objects.get(id=definition_id)
    versions = AgentVersion.no_workspace_objects.filter(
        agent_definition_id=definition_id
    ).order_by("version_number")
    rows = ProviderCredentials.objects.filter(
        agent_version__agent_definition_id=definition_id
    ).order_by("created_at")
    return {
        "agent": (
            definition.provider,
            definition.assistant_id,
            definition.agent_type,
            definition.contact_number,
            definition.updated_at,
        ),
        "active": getattr(definition.active_version, "id", None),
        "versions": [
            (
                one.id,
                one.status,
                one.description,
                one.commit_message,
                one.configuration_snapshot,
                one.updated_at,
            )
            for one in versions
        ],
        "rows": [
            (
                one.id,
                one.agent_version_id,
                one.provider_type,
                one.api_key,
                one.api_secret,
                one.assistant_id,
                one.server_url,
                one.agent_name,
                one.updated_at,
            )
            for one in rows
        ],
    }


@contextmanager
def _watched():
    with ExitStack() as stack:
        yield [stack.enter_context(patch(target)) for target in UNTOUCHED_CALLS]


def _passed_row(version):
    """The row a build records for ``version``, saved as a racing build would."""
    definition = AgentDefinition.no_workspace_objects.get(
        id=version.agent_definition_id
    )
    row = version_recording_plan(definition, version)
    row.preflight_status = Status.PASSED
    row.save()
    return row


def _racing_check(version, raced):
    def check(*args, **kwargs):
        raced.append(_passed_row(version).id)
        return True, {"checks": [], "missing": [], "invalid": [], "error": None}

    return check


@pytest.mark.parametrize("route", ["model", "form", "older"])
@pytest.mark.parametrize("kind", list(KINDS))
def test_an_older_version_is_checked_and_recorded_by_its_first_build(
    auth_client, client, user, workspace, gates, kind, route
):
    version = _older_version(auth_client, user, workspace, kind, route)
    definition_id = version.agent_definition_id
    before = _stored_state(definition_id)

    with _watched() as spies:
        job = _job(_post(client, workspace, _naming(version)))

    [runtime] = _rows(definition_id)
    assert runtime.agent_version_id == version.id
    assert runtime.preflight_status == Status.PASSED
    assert runtime.trigger == Trigger.BACKFILL
    assert runtime.agent_payload[RECORDED_AT_BUILD] is True
    assert "definition_owner" not in runtime.agent_payload
    assert runtime.agent_payload["connector"] == KINDS[kind]["connector"]
    assert set(runtime.credential_fingerprints) == KINDS[kind]["names"]
    assert runtime.credential_names == []
    assert _stored_state(definition_id) == before
    assert not connected_agent(definition_id)
    for spy in spies:
        spy.assert_not_called()
    assert job.agent_version_id == version.id
    assert job.payload["agent"]["connector"] == KINDS[kind]["connector"]
    assert set(job.payload["agent"]["secret_refs"]) == KINDS[kind]["names"]
    assert job.payload["metadata"]["build_agent_version_id"] == str(version.id)


def test_a_second_build_of_a_recorded_version_reuses_its_row(
    client, user, workspace, gates
):
    version = _model_version(user, workspace, "vapi")
    _job(_post(client, workspace, _naming(version)))
    first = _side_of(version)

    with patch(RUN_CHECK) as check:
        again = _job(_post(client, workspace, _naming(version)))

    check.assert_not_called()
    second = _side_of(version)
    assert (second.id, second.hash, second.preflighted_at) == (
        first.id,
        first.hash,
        first.preflighted_at,
    )
    assert _rows(version.agent_definition_id).count() == 1
    assert again.agent_version_id == version.id


def test_twin_versions_with_the_same_settings_are_recorded_apart(
    client, user, workspace, gates
):
    first = _model_version(user, workspace, "vapi")
    second = first.agent_definition.create_version(
        description=first.description, commit_message="v2", status="archived"
    )
    ProviderCredentials.objects.create(agent_version=second, **KINDS["vapi"]["row"])

    for version in (first, second):
        assert _job(_post(client, workspace, _naming(version))).agent_version_id == (
            version.id
        )

    rows = {row.agent_version_id: row for row in _rows(first.agent_definition_id)}
    assert set(rows) == {first.id, second.id}
    assert rows[first.id].hash != rows[second.id].hash
    assert (
        rows[first.id].credential_fingerprints
        == rows[second.id].credential_fingerprints
    )


def test_a_row_a_racing_build_saved_first_is_the_one_built(
    client, user, workspace, gates
):
    version = _model_version(user, workspace, "vapi")
    raced: list = []

    with patch(RUN_CHECK, side_effect=_racing_check(version, raced)):
        job = _job(_post(client, workspace, _naming(version)))

    assert _side_of(version).id == raced[0]
    assert _rows(version.agent_definition_id).count() == 1
    assert job.agent_version_id == version.id


def test_a_row_saved_between_the_check_and_the_save_is_read_back(user, workspace):
    version = _model_version(user, workspace, "vapi")
    raced: list = []

    with (
        patch(RUN_CHECK, side_effect=_racing_check(version, raced)),
        # Neither look finds the racing row: only the save does.
        patch("simulate.services.harness_agent_versions._side_row", return_value=None),
    ):
        recorded = record_version_at_build(
            user.organization_id, workspace.id, _metadata(version), user
        )

    assert recorded is not None
    assert recorded.id == raced[0]
    assert _rows(version.agent_definition_id).count() == 1


def test_a_version_failing_its_check_is_refused_and_a_passing_retry_builds(
    client, user, workspace, gates
):
    version = _model_version(user, workspace, "vapi")

    with patch(CHECKS, return_value=FAILED_CHECKS):
        refused = _post(client, workspace, _naming(version))

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    body = refused.json()
    assert body["error"] == "version_not_ready"
    assert body["preflight_status"] == "failed"
    assert body["report"]["invalid"] == ["VAPI_API_KEY"]
    assert [one["status"] for one in body["report"]["checks"]] == ["failed"]
    assert "val-vapi-1" not in refused.content.decode()
    assert not _rows(version.agent_definition_id).exists()
    assert not HostedHarnessJob.no_workspace_objects.exists()

    job = _job(_post(client, workspace, _naming(version)))

    assert job.agent_version_id == version.id
    assert _side_of(version).preflight_status == Status.PASSED


# The cases with nothing to record: today's refusal and message stand.
UNRECORDABLE = {
    "text": ({"agent_type": "text"}, None),
    "vapi-without-key": (
        {"agent_type": "voice", "provider": "vapi", "assistant_id": "asst-1"},
        {"provider_type": "vapi", "assistant_id": "asst-1"},
    ),
    "vapi-without-assistant": (
        {"agent_type": "voice", "provider": "vapi", "contact_number": "+14155550100"},
        {"provider_type": "vapi", "api_key": "val-vapi-1"},
    ),
    "retell-chat-on-a-vapi-row": (
        {"agent_type": "text", "provider": "retell_chat", "assistant_id": "agent-1"},
        {"provider_type": "vapi", "api_key": "val-vapi-1", "assistant_id": "agent-1"},
    ),
    "websocket": (
        {
            "agent_type": "voice",
            "provider": "others",
            "contact_number": "+14155550100",
            "websocket_url": "wss://agent.example.com/ws",
        },
        None,
    ),
    "bland": (
        {"agent_type": "voice", "provider": "bland", "assistant_id": "asst-1"},
        {"provider_type": "vapi", "api_key": "val-vapi-1", "assistant_id": "asst-1"},
    ),
    # Vapi with a key, on a text agent: the build could not bind it.
    "vapi-on-a-text-agent": (
        {"agent_type": "text", "provider": "vapi", "assistant_id": "asst-1"},
        KINDS["vapi"]["row"],
    ),
    "empty-snapshot": (KINDS["vapi"]["agent"], KINDS["vapi"]["row"]),
}


@pytest.mark.parametrize("case", list(UNRECORDABLE))
def test_a_version_that_cannot_be_recorded_is_still_refused_as_unchecked(
    auth_client, client, user, workspace, gates, case
):
    fields, row = UNRECORDABLE[case]
    version = _older_agent(user, workspace, row=row, **fields)
    if case == "empty-snapshot":
        AgentVersion.no_workspace_objects.filter(id=version.id).update(
            configuration_snapshot={}
        )

    preflight = _preflight_of(auth_client, version)
    with patch(RUN_CHECK) as check:
        built = _post(client, workspace, _naming(version))

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_buildable"
    assert built.json()["reason"] == "unchecked"
    check.assert_not_called()
    assert not _rows(version.agent_definition_id).exists()
    assert preflight["ok"] is False
    assert preflight["checks"][0]["message"].startswith(UNCHECKED_MESSAGE)


@pytest.mark.parametrize(
    "case",
    ["other_workspace", "other_organization", "deleted_version", "deleted_agent"],
)
def test_a_version_out_of_the_requests_reach_is_refused_and_never_recorded(
    client, user, workspace, gates, case
):
    vapi = KINDS["vapi"]
    if case == "other_workspace":
        elsewhere = Workspace.objects.create(
            name="Other", organization=user.organization, created_by=user
        )
        version = _older_agent(user, elsewhere, row=vapi["row"], **vapi["agent"])
    elif case == "other_organization":
        theirs = Organization.objects.create(name="Other Org")
        their_workspace = Workspace.objects.create(
            name="Theirs", organization=theirs, created_by=user
        )
        version = _older_agent(
            user,
            their_workspace,
            organization=theirs,
            row=vapi["row"],
            **vapi["agent"],
        )
    else:
        version = _model_version(user, workspace, "vapi")
        model = AgentVersion if case == "deleted_version" else AgentDefinition
        model._base_manager.filter(
            id=version.id if case == "deleted_version" else version.agent_definition_id
        ).update(deleted=True)

    with patch(RUN_CHECK) as check:
        built = _post(client, workspace, _naming(version))

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_buildable"
    check.assert_not_called()
    assert not HarnessAgentVersionRuntime._base_manager.filter(
        agent_version_id=version.id
    ).exists()


@pytest.mark.parametrize(
    "flag", ["HARNESS_VERSIONING_ENABLED", "HARNESS_RECORD_VERSION_AT_BUILD"]
)
def test_with_recording_off_an_older_version_is_refused_as_before(
    auth_client, client, settings, user, workspace, gates, flag
):
    setattr(settings, flag, False)
    version = _model_version(user, workspace, "vapi")

    preflight = _preflight_of(auth_client, version)
    with patch(RUN_CHECK) as check:
        built = _post(client, workspace, _naming(version))

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_buildable"
    assert built.json()["reason"] == "unchecked"
    check.assert_not_called()
    assert not _rows(version.agent_definition_id).exists()
    assert preflight["checks"][0]["message"] == (
        f"{UNCHECKED_MESSAGE} Sync the agent to make a version that can be built"
    )


@pytest.mark.parametrize(
    "flag", ["HARNESS_VERSIONING_ENABLED", "HARNESS_RECORD_VERSION_AT_BUILD"]
)
def test_a_recorded_version_reads_as_unowned_once_recording_is_off(
    auth_client, client, settings, user, workspace, gates, flag
):
    version = _model_version(user, workspace, "vapi")
    _job(_post(client, workspace, _naming(version)))
    setattr(settings, flag, False)

    preflight = _preflight_of(auth_client, version)
    built = _post(client, workspace, _naming(version))

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_buildable"
    assert built.json()["reason"] == "unowned"
    assert preflight["ok"] is False
    assert preflight["checks"][0]["message"] == UNOWNED_MESSAGE
    assert _rows(version.agent_definition_id).count() == 1


def test_build_preflight_and_the_build_agree_on_an_older_version(
    auth_client, client, user, workspace, gates
):
    version = _model_version(user, workspace, "vapi")

    before = _preflight_of(auth_client, version)
    job = _job(_post(client, workspace, _naming(version)))
    after = _preflight_of(auth_client, version)

    # A warning until built, so the Build dialog sends the build: the build's own
    # check decides, then the version is ready.
    assert before["ok"] is True, before
    assert before["checks"][0] == {
        "name": "version",
        "status": "warning",
        "message": "v1 is checked when you build it",
    }
    assert job.agent_version_id == version.id
    assert after["ok"] is True, after
    assert after["checks"][0]["message"] == "v1 is ready"


def _older_form_copy(auth_client, version, body):
    """A copy of ``version``'s agent made on the older new-version form."""
    agent_id = version.agent_definition_id
    created = auth_client.post(
        f"{AGENTS}{agent_id}/versions/create/", body, format="json"
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    copied = AgentVersion.no_workspace_objects.get(id=created.json()["version"]["id"])
    row = ProviderCredentials.objects.filter(agent_version=copied).first()
    return {
        "status": copied.status,
        "versions": AgentVersion.no_workspace_objects.filter(
            agent_definition_id=agent_id
        ).count(),
        "holds_key": bool(row is not None and row.api_key),
        "connected": connected_agent(agent_id),
    }


def test_the_older_form_copies_a_recorded_version_only_with_its_key_typed(
    auth_client, client, user, workspace, gates
):
    version = _model_version(user, workspace, "vapi")
    never_built = _model_version(user, workspace, "vapi")
    _job(_post(client, workspace, _naming(version)))
    agent_id = version.agent_definition_id

    # Made by the model, so its own row is not a proven binding and the copy's plan
    # carries none of it. No key typed: the copy would be the agent's active version
    # without the key that row holds, so it is refused, naming the key to type.
    for message in ("after the build", "and again"):
        refused = auth_client.post(
            f"{AGENTS}{agent_id}/versions/create/",
            {"commit_message": message},
            format="json",
        )
        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
        assert refused.json()["code"] == "credentials_need_reentry"
        assert refused.json()["details"] == {"names": ["VAPI_API_KEY"]}
    # A change of the agent typing no key starts from the recorded version and is
    # refused as well: the agent never becomes connected without the key.
    changed = auth_client.post(
        f"{AGENTS}{agent_id}/versions/change/",
        {"kind": "manual", "prompt": "Greet callers warmly."},
        format="json",
    )
    assert changed.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, changed.content
    assert changed.json()["code"] == "credentials_need_reentry"

    versions = AgentVersion.no_workspace_objects.filter(agent_definition_id=agent_id)
    assert list(versions.values_list("id", flat=True)) == [version.id]
    version.refresh_from_db()
    assert version.status == AgentVersion.StatusChoices.ACTIVE
    assert not connected_agent(agent_id)
    assert auth_client.get(f"{AGENTS}{agent_id}/").json()["connected"] is False
    assert _rows(agent_id).count() == 1

    # The key typed afresh: the copy is made, active and holding a key, as on an
    # agent never built.
    body = {"commit_message": "with the key", "api_key": "val-vapi-2"}
    outcomes = [
        _older_form_copy(auth_client, one, body) for one in (version, never_built)
    ]

    assert outcomes[0] == outcomes[1]
    assert outcomes[0] == {
        "status": AgentVersion.StatusChoices.ACTIVE,
        "versions": 2,
        "holds_key": True,
        "connected": False,
    }
    version.refresh_from_db()
    assert version.status == AgentVersion.StatusChoices.ARCHIVED
    assert _rows(agent_id).count() == 1


def _changed(auth_client, definition_id, body):
    """What a change of the agent made, without its ids."""
    response = auth_client.post(
        f"{AGENTS}{definition_id}/versions/change/", body, format="json"
    )
    assert response.status_code in (
        status.HTTP_200_OK,
        status.HTTP_202_ACCEPTED,
    ), response.content
    answer = response.json()
    version = AgentVersion.no_workspace_objects.get(id=answer["version"]["id"])
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).first()
    stored = (runtime.agent_payload or {}) if runtime is not None else {}
    return {
        "status": response.status_code,
        "created": answer["created"],
        "version_number": version.version_number,
        "source_kind": getattr(runtime, "source_kind", None),
        "source": getattr(runtime, "source", None),
        "connector": stored.get("connector"),
        "config": stored.get("config"),
        "owner": stored.get("definition_owner"),
        "recorded": RECORDED_AT_BUILD in stored,
        "has_parent_row": getattr(runtime, "parent_id", None) is not None,
        "names": sorted(getattr(runtime, "credential_fingerprints", None) or {}),
        "trigger": getattr(runtime, "trigger", None),
    }


FRESH_KEYS = {
    "vapi": {"VAPI_API_KEY": "val-vapi-2"},
    "livekit_bridge": {
        "LIVEKIT_URL": "wss://lk.example.com",
        "LIVEKIT_API_KEY": "lk-key-654321",
        "LIVEKIT_API_SECRET": "lk-secret-654321",
    },
}


@pytest.mark.parametrize("kind", list(FRESH_KEYS))
def test_a_change_typing_the_keys_after_a_recorded_build_is_made_as_on_one_never_built(
    auth_client, client, user, workspace, gates, kind
):
    recorded = _model_version(user, workspace, kind)
    never_built = _model_version(user, workspace, kind)
    _job(_post(client, workspace, _naming(recorded)))
    assert _side_of(recorded).agent_payload[RECORDED_AT_BUILD] is True
    body = {"kind": "credentials", "secret_values": FRESH_KEYS[kind]}

    outcomes = []
    for version in (recorded, never_built):
        with patch(READ, return_value=_safe(copy.deepcopy(VAPI))):
            # The same change twice: the second takes what the first made.
            outcomes.append(
                [
                    _changed(auth_client, version.agent_definition_id, body)
                    for _ in range(2)
                ]
            )

    # The same change, its key names included: every key is typed, so the version
    # made from the recorded row holds what one made on an agent never built holds,
    # and none of it is the recorded row's.
    assert outcomes[0] == outcomes[1]
    assert [one["names"] for one in outcomes[0]] == [sorted(FRESH_KEYS[kind])] * 2
    first, again = outcomes[0]
    assert (first["created"], again["created"]) == (True, False)
    assert first["owner"] == "connected"
    assert first["recorded"] is False
    assert first["has_parent_row"] is False
    assert not AgentVersionSetup.no_workspace_objects.filter(
        agent_version=recorded
    ).exists()


SUPERSEDED_MESSAGE = (
    "v1 can't be built from here: a build checked it before the agent got a version"
    " of its own. Build the agent's current version instead"
)


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("vapi", {"kind": "sync"}),
        ("livekit_bridge", {"kind": "manual", "prompt": "Greet callers warmly."}),
        ("vapi", {"kind": "credentials", "secret_values": FRESH_KEYS["vapi"]}),
    ],
    ids=["sync", "manual", "credentials"],
)
def test_the_end_state_of_a_change_after_a_recorded_build(
    auth_client, client, user, workspace, gates, kind, body
):
    refused = body["kind"] != "credentials"
    recorded = _model_version(user, workspace, kind)
    never_built = _model_version(user, workspace, kind) if refused else None
    _job(_post(client, workspace, _naming(recorded)))
    agent_id = recorded.agent_definition_id

    with patch(READ, return_value=_safe(copy.deepcopy(VAPI))):
        response = auth_client.post(
            f"{AGENTS}{agent_id}/versions/change/", body, format="json"
        )

    versions = AgentVersion.no_workspace_objects.filter(agent_definition_id=agent_id)
    if refused:
        # No key typed: a version made from the recorded row would hold none of its
        # keys, so the change is refused until they are typed again. The agent
        # keeps its one version, which is still production and still builds.
        refused_with = response.status_code
        assert refused_with == status.HTTP_422_UNPROCESSABLE_ENTITY, response.content
        assert response.json()["code"] == "credentials_need_reentry"
        assert list(versions.values_list("id", flat=True)) == [recorded.id]
        recorded.refresh_from_db()
        assert recorded.status == AgentVersion.StatusChoices.ACTIVE
        assert _rows(agent_id).count() == 1
        assert not connected_agent(agent_id)
        preflight = _preflight_of(auth_client, recorded)
        assert preflight["ok"] is True, preflight
        assert preflight["checks"][0]["message"] == "v1 is ready"
        # On an agent never built the same change carries the version's own key.
        with patch(READ, return_value=_safe(copy.deepcopy(VAPI))):
            made = _changed(auth_client, never_built.agent_definition_id, body)
        assert made["created"] is True
        assert made["names"] == sorted(KINDS[kind]["names"])
        return
    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    changed = AgentVersion.no_workspace_objects.get(id=response.json()["version"]["id"])
    assert versions.count() == 2

    # The new version's check, as the scheduled task runs it.
    with patch(NUDGE):
        result = _preflight(changed)

    assert result.status == Status.PASSED
    recorded.refresh_from_db()
    changed.refresh_from_db()
    # The agent's first checked version is production, as on an agent never built.
    assert changed.status == AgentVersion.StatusChoices.ACTIVE
    assert recorded.status == AgentVersion.StatusChoices.ARCHIVED
    current = auth_client.get(f"{AGENTS}{agent_id}/build-preflight/").json()
    assert current["ok"] is True, current
    assert current["version_id"] == str(changed.id)
    assert current["checks"][0]["message"] == "v2 is ready"
    # The recorded version now belongs to a connected agent: the preflight and the
    # build both refuse it, for the same reason the stamp would.
    old = _preflight_of(auth_client, recorded)
    assert old["ok"] is False
    assert old["checks"][0] == {
        "name": "version",
        "status": "blocked",
        "message": SUPERSEDED_MESSAGE,
    }
    built = _post(client, workspace, _naming(recorded))
    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    assert built.json()["error"] == "version_not_buildable"
    assert built.json()["reason"] == "unowned"


# --- unit: the recorded row, the refusal and the connect rules ----------------------


@pytest.mark.parametrize(
    ("versioning", "recording", "refusal"),
    [(True, True, None), (True, False, "unowned"), (False, True, "unowned")],
)
def test_a_recorded_row_is_buildable_only_while_recording_is_on(
    settings, user, workspace, hosted, versioning, recording, refusal
):
    version = _model_version(user, workspace, "vapi")
    _passed_row(version)
    _owned_by(hosted, None)
    settings.HARNESS_VERSIONING_ENABLED = versioning
    settings.HARNESS_RECORD_VERSION_AT_BUILD = recording

    assert version_build_refusal(version.agent_definition_id, _side_of(version)) == (
        refusal
    )
    # A row without the marker answers as it always did.
    assert (
        version_build_refusal(hosted.agent_definition_id, _side_of(hosted)) == "unowned"
    )


def test_a_version_made_from_a_recorded_parent_starts_as_from_no_row(user, workspace):
    parent = _model_version(user, workspace, "vapi")
    _passed_row(parent)

    # Without the key typed again it is refused: it could hold none of the parent's.
    with pytest.raises(HostedHarnessError) as refused:
        create_agent_version(
            parent.agent_definition,
            parent=parent,
            env=None,
            prompt="Book rooms politely.",
            trigger=Trigger.PROMPT,
        )
    assert refused.value.code == "credentials_need_reentry"
    assert refused.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert not connected_agent(parent.agent_definition_id)

    child = create_agent_version(
        parent.agent_definition,
        parent=parent,
        env=None,
        prompt="Book rooms politely.",
        secret_values={"VAPI_API_KEY": "val-vapi-2"},
        trigger=Trigger.PROMPT,
    )

    runtime = _side_of(child)
    assert child.id != parent.id
    assert runtime.agent_payload["definition_owner"] == "connected"
    assert RECORDED_AT_BUILD not in runtime.agent_payload
    assert runtime.parent_id is None
    assert runtime.diff is None
    # The recorded row lends the version made from it no value: it holds only what is
    # typed for it, here the new key.
    assert set(runtime.credential_fingerprints) == {"VAPI_API_KEY"}
    assert version_values_for(runtime, child.id, job=None) == {
        "VAPI_API_KEY": "val-vapi-2"
    }


PINS_A_PROFILE = "simulate.services.harness_design_review._pins_a_profile"
PROVIDER_SYNC = "simulate.services.agent_versions.provider_sync"


def test_a_design_review_never_syncs_a_recorded_version(user, workspace):
    version = _model_version(user, workspace, "vapi")
    recorded = _passed_row(version)

    # Even where a profile is pinned, as a stored reading of the version makes it.
    with patch(PINS_A_PROFILE, return_value=True), patch(PROVIDER_SYNC) as sync:
        current = refreshed_agent(recorded)

    assert current is recorded
    sync.assert_not_called()
    assert not connected_agent(version.agent_definition_id)
    assert _rows(version.agent_definition_id).count() == 1


@pytest.mark.parametrize(
    ("fields", "row"),
    [
        (KINDS["vapi"]["agent"], KINDS["vapi"]["row"]),
        (KINDS["retell"]["agent"], KINDS["retell"]["row"]),
        (
            {
                "agent_type": "text",
                "provider": "retell_chat",
                "assistant_id": "agent-1",
            },
            KINDS["retell"]["row"],
        ),
        ({"agent_type": "voice", "provider": "livekit"}, LIVEKIT_ROW),
        ({"agent_type": "voice", "provider": "livekit_bridge"}, LIVEKIT_ROW),
        (KINDS["phone"]["agent"], None),
        (
            {
                "agent_type": "voice",
                "provider": "others",
                "contact_number": "+14155550100",
            },
            None,
        ),
        UNRECORDABLE["vapi-without-key"],
        UNRECORDABLE["websocket"],
        (
            {
                "agent_type": "voice",
                "provider": "phone",
                "contact_number": "+14155550100",
                "assistant_id": "asst-1",
            },
            None,
        ),
        ({"agent_type": "text", "provider": "livekit"}, LIVEKIT_ROW),
        UNRECORDABLE["text"],
    ],
    ids=[
        "vapi",
        "retell",
        "retell-chat",
        "livekit",
        "livekit-bridge",
        "phone",
        "others-number",
        "vapi-without-key",
        "others-websocket",
        "phone-with-assistant",
        "livekit-text",
        "text",
    ],
)
def test_a_version_is_recorded_through_the_connector_the_create_form_connects(
    user, workspace, fields, row
):
    version = _older_agent(user, workspace, row=row, **fields)
    form = {**fields, "api_key": (row or {}).get("api_key", "")}

    plan = version_recording_plan(version.agent_definition, version)

    assert (plan.agent_payload["connector"] if plan is not None else None) == (
        connect_kind(form)
    )
    # Planning reads only.
    assert not _rows(version.agent_definition_id).exists()


def test_an_agent_whose_type_cannot_run_the_connector_is_not_recorded(user, workspace):
    fields, row = UNRECORDABLE["vapi-on-a-text-agent"]
    version = _older_agent(user, workspace, row=row, **fields)

    # The create form would connect it; the build could not bind it, so it stays
    # refused rather than recorded.
    assert connect_kind({**fields, "api_key": row["api_key"]}) == "vapi"
    assert version_recording_plan(version.agent_definition, version) is None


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
