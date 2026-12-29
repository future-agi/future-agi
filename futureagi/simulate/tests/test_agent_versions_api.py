"""The Agents page's version endpoints: a change by kind, production, retry and
discard, the richer list, and an environment's follow-or-pin policy."""

import io
import tarfile
import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_versions import (
    credentials_version,
    discard_version,
    manual_version,
    set_production,
    upload_version,
    version_at_head,
)
from simulate.services.harness_agent_changes import HeadResult
from simulate.services.harness_agent_versions import (
    POLICY_KEY,
    create_agent_version,
    rejected_value_names,
)
from simulate.services.harness_credential_probes import ProbeResult
from simulate.services.hosted_harness_gateway import _source_object_key
from simulate.tests.test_agent_overview_api import _environment
from simulate.tests.test_code_archives import storage as storage  # noqa: F401
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _completed, _connect

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
CODE_DIGEST = "simulate.services.agent_versions._code_digest"
Trigger = HarnessAgentVersionRuntime.Trigger
Status = HarnessAgentVersionRuntime.PreflightStatus


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def production(agent):
    version = _connect(agent)
    with patch(NUDGE):
        _preflight(version)
    version.refresh_from_db()
    return version


def _change(client, agent, **body):
    return client.post(f"{AGENTS}{agent.id}/versions/change/", body, format="json")


def test_sync_at_the_head_is_up_to_date(auth_client, agent, production):
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "a" * 40),
    ):
        response = _change(auth_client, agent, kind="sync")

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["up_to_date"] is True
    assert body["version"]["id"] == str(production.id)
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1


def test_sync_at_a_new_head_makes_a_draft_from_production(
    auth_client, agent, production
):
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "b" * 40),
    ) as head:
        response = _change(auth_client, agent, kind="sync")

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    body = response.json()
    assert body["created"] is True
    assert body["version"]["status"] == "draft"
    assert body["version"]["source"]["commit_sha"] == "b" * 40
    assert head.call_args.args[:2] == ("acme/agent", "main")
    production.refresh_from_db()
    assert production.status == "active"


@pytest.mark.parametrize(
    "head_status, http_status, code",
    [
        ("error", status.HTTP_503_SERVICE_UNAVAILABLE, "source_unreachable"),
        ("rate_limited", status.HTTP_429_TOO_MANY_REQUESTS, "github_rate_limited"),
    ],
)
def test_sync_refuses_a_branch_it_cannot_read(
    auth_client, agent, production, head_status, http_status, code
):
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult(head_status),
    ):
        response = _change(auth_client, agent, kind="sync")

    assert response.status_code == http_status
    assert response.json()["code"] == code


def test_a_change_needs_the_fields_of_its_kind(auth_client, agent, production):
    assert (
        _change(auth_client, agent, kind="upload").status_code
        == status.HTTP_400_BAD_REQUEST
    )
    assert (
        _change(auth_client, agent, kind="sync", prompt="x").status_code
        == status.HTTP_400_BAD_REQUEST
    )
    assert (
        _change(auth_client, agent, kind="credentials", secret_values={}).status_code
        == status.HTTP_400_BAD_REQUEST
    )


def test_a_prompt_edit_is_refused_for_a_code_agent(auth_client, agent, production):
    response = _change(auth_client, agent, kind="manual", prompt="Be brief.")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "prompt_in_source"


def test_a_credentials_change_makes_a_version_that_reuses_the_source(
    auth_client, agent, production
):
    response = _change(
        auth_client, agent, kind="credentials", secret_values={"DB_URL": "pg://x"}
    )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    body = response.json()
    assert body["created"] is True
    assert body["version"]["source"]["commit_sha"] == "a" * 40
    assert body["version"]["version_number"] == 2


def test_the_list_carries_origin_check_production_and_environments(
    auth_client, agent, production
):
    environment = _completed(_environment(agent, 1), production)
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "b" * 40),
    ):
        _change(auth_client, agent, kind="sync")

    response = auth_client.get(f"{AGENTS}{agent.id}/versions/")

    assert response.status_code == status.HTTP_200_OK
    rows = {row["version_number"]: row for row in response.json()["results"]}
    assert rows[1]["origin"] == "connect"
    assert rows[1]["preflight_status"] == "passed"
    assert rows[1]["in_production"] is True
    assert rows[1]["environments_count"] == 1
    assert rows[1]["source"] == {
        "kind": "github",
        "repository": "acme/agent",
        "ref": "main",
        "commit_sha": "a" * 40,
    }
    assert rows[2]["origin"] == "sync"
    assert rows[2]["preflight_status"] == "pending"
    assert rows[2]["in_production"] is False
    assert rows[2]["environments_count"] == 0
    assert environment.agent_version_id == production.id


def test_production_needs_a_passed_check_then_moves_following_environments(
    auth_client, agent, production
):
    from simulate.services.agent_setup import store_agent
    from simulate.services.hosted_harness import BUILD_PIN_KEY
    from simulate.tests.test_agent_setup_service import source_agent

    following = _completed(_environment(agent, 1), production)
    assert store_agent(
        agent_version_id=production.id, agent=source_agent(), sdk_version="0.2.3"
    )
    HostedHarnessJob.no_workspace_objects.filter(id=following.id).update(
        payload={
            **following.payload,
            "metadata": {
                **following.payload.get("metadata", {}),
                BUILD_PIN_KEY: str(production.id),
                POLICY_KEY: "follow",
            },
        }
    )
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "b" * 40),
    ):
        second_id = _change(auth_client, agent, kind="sync").json()["version"]["id"]
    second = AgentVersion.objects.get(id=second_id)

    refused = auth_client.post(f"{AGENTS}{agent.id}/versions/{second.id}/production/")
    assert refused.status_code == status.HTTP_409_CONFLICT
    assert refused.json()["code"] == "version_not_ready"

    assert store_agent(
        agent_version_id=second.id, agent=source_agent(), sdk_version="0.2.3"
    )
    with patch(NUDGE):
        _preflight(second, patches=None)
    with patch(NUDGE):
        response = auth_client.post(
            f"{AGENTS}{agent.id}/versions/{second.id}/production/"
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["version"]["is_active"] is True
    second.refresh_from_db()
    production.refresh_from_db()
    following.refresh_from_db()
    assert second.status == "active"
    assert production.status == "archived"
    assert following.agent_version_id == second.id


def test_discard_refuses_production_and_retry_requeues_a_check(
    auth_client, agent, production, django_capture_on_commit_callbacks
):
    refused = auth_client.post(f"{AGENTS}{agent.id}/versions/{production.id}/discard/")
    assert refused.status_code == status.HTTP_409_CONFLICT
    assert refused.json()["code"] == "version_in_production"

    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "b" * 40),
    ):
        draft_id = _change(auth_client, agent, kind="sync").json()["version"]["id"]

    with (
        patch("simulate.services.harness_agent_versions._schedule_preflight") as queued,
        django_capture_on_commit_callbacks(execute=True),
    ):
        retried = auth_client.post(f"{AGENTS}{agent.id}/versions/{draft_id}/retry/")
    assert retried.status_code == status.HTTP_202_ACCEPTED, retried.content
    assert queued.called

    discarded = auth_client.post(f"{AGENTS}{agent.id}/versions/{draft_id}/discard/")
    assert discarded.status_code == status.HTTP_200_OK, discarded.content
    assert AgentVersion.objects.filter(id=draft_id, deleted=False).exists()
    rows = {
        row["id"]: row
        for row in auth_client.get(f"{AGENTS}{agent.id}/versions/").json()["results"]
    }
    assert rows[draft_id]["preflight_status"] == "discarded"


def test_agents_page_discard_has_no_environment_context(auth_client, agent, production):
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "b" * 40),
    ):
        draft_id = _change(auth_client, agent, kind="sync").json()["version"]["id"]
    draft = AgentVersion.objects.get(id=draft_id)

    with patch("simulate.services.agent_versions.discard_agent_version") as discard:
        discard_version(draft)

    discard.assert_called_once_with(draft, by_environment=None)


def test_an_environment_can_pin_to_a_version_and_follow_production_again(
    auth_client, agent, production
):
    environment = _completed(_environment(agent, 1), production)
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "b" * 40),
    ):
        second_id = _change(auth_client, agent, kind="sync").json()["version"]["id"]
    second = AgentVersion.objects.get(id=second_id)
    with patch(NUDGE):
        _preflight(second)
    url = f"/simulate/api/harness-environments/{environment.id}/agent-policy/"

    pinned = auth_client.post(
        url, {"policy": "pinned", "version_id": str(production.id)}, format="json"
    )
    assert pinned.status_code == status.HTTP_200_OK, pinned.content
    assert pinned.json()["policy"] == "pinned"
    environment.refresh_from_db()
    assert environment.payload["metadata"][POLICY_KEY] == "pinned"
    assert environment.agent_version_id == production.id

    with patch(NUDGE):
        auth_client.post(f"{AGENTS}{agent.id}/versions/{second.id}/production/")
    environment.refresh_from_db()
    assert environment.agent_version_id == production.id

    followed = auth_client.post(url, {"policy": "follow"}, format="json")
    assert followed.status_code == status.HTTP_200_OK, followed.content
    environment.refresh_from_db()
    assert environment.payload["metadata"][POLICY_KEY] == "follow"
    assert environment.agent_version_id == second.id
    assert followed.json()["agent_version"]["id"] == str(second.id)


def test_a_version_of_another_agent_cannot_be_pinned(auth_client, agent, production):
    environment = _completed(_environment(agent, 1), production)
    other = AgentDefinition.objects.create(
        agent_name="other",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=agent.organization,
        workspace=agent.workspace,
    )
    foreign = other.create_version(description="p", commit_message="v1")

    response = auth_client.post(
        f"/simulate/api/harness-environments/{environment.id}/agent-policy/",
        {"policy": "pinned", "version_id": str(foreign.id)},
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert HostedHarnessJob.objects.get(id=environment.id).agent_version_id == (
        production.id
    )


def test_sync_is_refused_for_an_agent_without_a_github_source(auth_client, agent):
    agent.create_version(description="p", commit_message="v1", status="active")

    response = _change(auth_client, agent, kind="sync")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "sync_unsupported"


def test_retry_needs_a_checked_version(auth_client, agent):
    bare = agent.create_version(description="p", commit_message="v1", status="active")

    response = auth_client.post(f"{AGENTS}{agent.id}/versions/{bare.id}/retry/")

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "version_not_checked"


def test_a_prompt_edit_makes_a_version_for_a_built_in_agent_once(auth_client, agent):
    agent.create_version(
        description="Old prompt.", commit_message="v1", status="active"
    )

    created = _change(auth_client, agent, kind="manual", prompt="New prompt.")
    assert created.status_code == status.HTTP_202_ACCEPTED, created.content
    assert created.json()["version"]["description"] == "New prompt."

    same = _change(auth_client, agent, kind="manual", prompt="New prompt.")
    assert same.status_code == status.HTTP_200_OK
    assert same.json()["up_to_date"] is True


@pytest.mark.usefixtures("storage")
def test_upload_refuses_a_missing_archive_and_keeps_the_same_one(
    auth_client, agent, production
):
    import uuid

    missing = _change(
        auth_client, agent, kind="upload", archive_artifact_id=str(uuid.uuid4())
    )

    assert missing.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert missing.json()["code"] == "archive_source_not_found"


def test_compatibility_needs_a_known_environment(auth_client, agent, production):
    import uuid

    url = f"{AGENTS}{agent.id}/versions/{production.id}/compatibility/"

    assert (
        auth_client.get(url, {"environment_id": "not-a-uuid"}).status_code
        == status.HTTP_400_BAD_REQUEST
    )
    missing = auth_client.get(url, {"environment_id": str(uuid.uuid4())})
    assert missing.status_code == status.HTTP_404_NOT_FOUND
    assert missing.json()["code"] == "environment_not_found"


def test_another_organization_sees_none_of_the_version_endpoints(
    agent, production, organization
):
    from rest_framework.test import APIClient

    from accounts.models import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    other_org = Organization.objects.create(name="Other Org")
    other = User.objects.create_user(
        email="other-org@futureagi.com",
        password="testpassword123",
        name="Other",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=other, organization=other_org, defaults={"role": OrganizationRoles.OWNER}
    )
    theirs = APIClient()
    theirs.force_authenticate(user=other)
    base = f"{AGENTS}{agent.id}/versions/{production.id}/"

    assert (
        theirs.post(
            f"{AGENTS}{agent.id}/versions/change/", {"kind": "sync"}, format="json"
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert theirs.post(f"{base}production/").status_code == status.HTTP_404_NOT_FOUND
    assert theirs.post(f"{base}retry/").status_code == status.HTTP_404_NOT_FOUND
    assert theirs.post(f"{base}discard/").status_code == status.HTTP_404_NOT_FOUND
    assert theirs.get(f"{base}code/tree/").status_code == status.HTTP_404_NOT_FOUND
    assert (
        theirs.get(f"{AGENTS}{agent.id}/build-preflight/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert agent.versions.count() == 1


def test_the_old_agent_page_leaves_a_connected_agents_versions_alone(
    auth_client, agent, production
):
    created = auth_client.post(
        f"{AGENTS}{agent.id}/versions/create/",
        {"commit_message": "from the old page"},
        format="json",
    )
    activated = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{production.id}/activate/"
    )

    for response in (created, activated):
        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        assert response.json()["code"] == "use_agents_page"
    assert agent.versions.count() == 1
    production.refresh_from_db()
    assert production.status == "active"
    assert auth_client.get(f"{AGENTS}{agent.id}/").json()["connected"] is True


def test_an_agent_an_environment_made_has_no_production_here(
    auth_client, agent, production
):
    from simulate.services.agent_overview import environment_name

    environment = _completed(_environment(agent, 1), production)
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=production)
    runtime.agent_payload = {**runtime.agent_payload, "definition_owner": "environment"}
    runtime.save(update_fields=["agent_payload"])

    refused = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{production.id}/production/"
    )

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    assert refused.json()["code"] == "managed_by_environment"
    production.refresh_from_db()
    assert production.status == "active"
    detail = auth_client.get(f"{AGENTS}{agent.id}/").json()
    assert detail["managed_by"] == {
        "id": str(environment.id),
        "name": environment_name(environment),
    }
    assert detail["managed_by_environment"] is True


def test_an_agent_an_environment_made_reads_as_managed_where_its_tab_lists_none(
    auth_client, agent, production, organization, user
):
    from accounts.models.workspace import Workspace

    environment = _completed(_environment(agent, 1), production)
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=production)
    runtime.agent_payload = {**runtime.agent_payload, "definition_owner": "environment"}
    runtime.save(update_fields=["agent_payload"])
    other = Workspace.objects.create(
        name="Other", organization=organization, is_active=True, created_by=user
    )
    type(environment).no_workspace_objects.filter(id=environment.id).update(
        workspace=other
    )

    detail = auth_client.get(f"{AGENTS}{agent.id}/").json()

    # Which environment manages it is not shown here, but that one does is: the
    # page offers no production change the server would refuse.
    assert detail["environment_count"] == 0
    assert detail["managed_by"] is None
    assert detail["managed_by_environment"] is True


def test_an_agent_connected_here_is_managed_by_no_environment(
    auth_client, agent, production
):
    _completed(_environment(agent, 1), production)

    detail = auth_client.get(f"{AGENTS}{agent.id}/").json()
    assert detail["managed_by"] is None
    assert detail["managed_by_environment"] is False


def test_a_version_made_here_for_an_environments_agent_stays_that_environments(
    auth_client, agent, production
):
    environment = _completed(_environment(agent, 1), production)
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=production)
    runtime.agent_payload = {**runtime.agent_payload, "definition_owner": "environment"}
    runtime.save(update_fields=["agent_payload"])
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "b" * 40),
    ):
        second_id = _change(auth_client, agent, kind="sync").json()["version"]["id"]
    second = AgentVersion.objects.get(id=second_id)
    assert (
        HarnessAgentVersionRuntime.objects.get(agent_version=second).agent_payload[
            "definition_owner"
        ]
        == "environment"
    )

    with patch(NUDGE) as nudge:
        _preflight(second)

    production.refresh_from_db()
    environment.refresh_from_db()
    assert production.status == "active"
    assert environment.agent_version_id == production.id
    assert [
        (str(call.args[0]), str(call.args[1]), call.kwargs.get("default_moved"))
        for call in nudge.call_args_list
    ] == [(str(environment.id), str(second.id), False)]


def test_sync_reads_a_not_modified_head_as_the_branch_head(
    auth_client, agent, production
):
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("not_modified", "a" * 40),
    ):
        unchanged = _change(auth_client, agent, kind="sync")

    assert unchanged.status_code == status.HTTP_200_OK, unchanged.content
    assert unchanged.json()["up_to_date"] is True

    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("not_modified", "c" * 40),
    ):
        moved = _change(auth_client, agent, kind="sync")

    assert moved.status_code == status.HTTP_202_ACCEPTED, moved.content
    assert moved.json()["version"]["source"]["commit_sha"] == "c" * 40


def test_sync_of_a_missing_branch_is_not_retried(auth_client, agent, production):
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("not_found"),
    ):
        response = _change(auth_client, agent, kind="sync")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "source_not_found"
    assert response.json()["retryable"] is False


def _private(version, installation_id="42"):
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=version)
    runtime.agent_payload = {
        **runtime.agent_payload,
        "source_access": {
            "visibility": "private",
            "installation_id": installation_id,
            "repository_id": 7,
        },
    }
    runtime.save(update_fields=["agent_payload"])


def test_sync_of_a_private_repository_needs_this_workspaces_installation(
    auth_client, agent, production
):
    _private(production)

    with (
        patch(
            "simulate.services.harness_agent_changes.github_head",
            return_value=HeadResult("ok", "b" * 40),
        ) as public_head,
        patch("integrations.services.github_app.branch_head") as private_head,
    ):
        response = _change(auth_client, agent, kind="sync")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "github_installation_not_connected"
    assert not public_head.called
    assert not private_head.called


def test_sync_of_a_private_repository_reads_the_head_with_the_installation(
    auth_client, agent, production, user
):
    from integrations.models import (
        ConnectionStatus,
        IntegrationConnection,
        IntegrationPlatform,
    )
    from integrations.services.credentials import CredentialManager

    IntegrationConnection.no_workspace_objects.create(
        organization=agent.organization,
        workspace=agent.workspace,
        created_by=user,
        platform=IntegrationPlatform.GITHUB,
        display_name="acme",
        host_url="https://github.com",
        encrypted_credentials=CredentialManager.encrypt({"installation_id": "42"}),
        external_project_name="42",
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )
    _private(production)

    with (
        patch("simulate.services.harness_agent_changes.github_head") as public_head,
        patch(
            "integrations.services.github_app.branch_head", return_value="a" * 40
        ) as private_head,
    ):
        response = _change(auth_client, agent, kind="sync")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["up_to_date"] is True
    assert not public_head.called
    assert private_head.call_args.args == ("42",)
    assert private_head.call_args.kwargs["repository_id"] == 7


def test_a_synced_version_keeps_the_repository_id(auth_client, agent, production, user):
    from integrations.models import (
        ConnectionStatus,
        IntegrationConnection,
        IntegrationPlatform,
    )
    from integrations.services.credentials import CredentialManager

    IntegrationConnection.no_workspace_objects.create(
        organization=agent.organization,
        workspace=agent.workspace,
        created_by=user,
        platform=IntegrationPlatform.GITHUB,
        display_name="acme",
        host_url="https://github.com",
        encrypted_credentials=CredentialManager.encrypt({"installation_id": "42"}),
        external_project_name="42",
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )
    _private(production)

    with patch("integrations.services.github_app.branch_head", return_value="b" * 40):
        response = _change(auth_client, agent, kind="sync")

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    body = response.json()["version"]
    assert "repository_id" not in body["source"]
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=body["id"]
    )
    assert runtime.agent_payload["source_access"]["repository_id"] == 7
    assert runtime.source["commit_sha"] == "b" * 40


@pytest.mark.parametrize(
    "secret_values",
    [
        {"PATH": "x"},
        {"1BAD": "x"},
        {"SIMULATOR_KEY": "x"},
        {f"NAME_{index}": "x" for index in range(101)},
    ],
)
def test_a_credentials_change_refuses_names_the_runner_cannot_take(
    auth_client, agent, production, secret_values
):
    response = _change(
        auth_client, agent, kind="credentials", secret_values=secret_values
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1


def test_the_same_credentials_again_report_no_new_version(
    auth_client, agent, production
):
    first = _change(
        auth_client, agent, kind="credentials", secret_values={"DB_URL": "pg://x"}
    )
    again = _change(
        auth_client, agent, kind="credentials", secret_values={"DB_URL": "pg://x"}
    )

    assert first.status_code == status.HTTP_202_ACCEPTED, first.content
    assert again.status_code == status.HTTP_200_OK, again.content
    assert again.json()["created"] is False
    assert again.json()["version"]["id"] == first.json()["version"]["id"]


def test_following_production_waits_while_the_environment_builds(
    auth_client, agent, production
):
    from simulate.services.agent_setup import store_agent
    from simulate.tests.test_agent_setup_service import source_agent

    environment = _completed(_environment(agent, 1), production)
    second = _connect(
        agent,
        parent=production,
        commit="b",
        trigger=HarnessAgentVersionRuntime.Trigger.SYNC,
    )
    assert store_agent(
        agent_version_id=second.id, agent=source_agent(), sdk_version="0.2.3"
    )
    with patch(NUDGE):
        _preflight(second)
        auth_client.post(f"{AGENTS}{agent.id}/versions/{second.id}/production/")
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        state=HostedHarnessJob.State.RUNNING
    )

    response = auth_client.post(
        f"/simulate/api/harness-environments/{environment.id}/agent-policy/",
        {"policy": "follow"},
        format="json",
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["error"] == "environment_busy"
    environment.refresh_from_db()
    assert environment.agent_version_id == production.id
    assert POLICY_KEY not in environment.payload.get("metadata", {})


def test_a_version_named_with_follow_is_refused(auth_client, agent, production):
    environment = _completed(_environment(agent, 1), production)

    response = auth_client.post(
        f"/simulate/api/harness-environments/{environment.id}/agent-policy/",
        {"policy": "follow", "version_id": str(production.id)},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def _versions(agent):
    return AgentVersion.objects.filter(agent_definition=agent).count()


def _failed(version):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=Status.FAILED)


def _side_row(version):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)


def _in_production(version):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=Status.PASSED)
    with patch(NUDGE):
        set_production(version)


def test_the_trigger_label_names_a_trigger_and_passes_an_unknown_one_through():
    from simulate.services.harness_agent_versions import trigger_label

    assert trigger_label(Trigger.SYNC) == "Synced"
    assert trigger_label(Trigger.PUSH) == "Source pushed"
    assert trigger_label("something_else") == "something_else"


class TestVersionAtHead:
    def test_the_production_commit_is_production(self, agent, production):
        version, created = version_at_head(agent, "A" * 40, trigger=Trigger.PUSH)

        assert (version.id, created) == (production.id, False)
        assert _versions(agent) == 1

    def test_a_new_commit_gets_one_version_whoever_looks_first(self, agent, production):
        made, created = version_at_head(agent, "c" * 40, trigger=Trigger.PUSH)
        again, created_again = version_at_head(agent, "c" * 40, trigger=Trigger.SYNC)

        assert created is True
        assert created_again is False
        assert again.id == made.id
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=made
        )
        assert runtime.trigger == Trigger.PUSH
        assert runtime.source["commit_sha"] == "c" * 40
        assert _versions(agent) == 2

    def test_a_new_commit_with_the_same_code_is_still_made_and_marked(
        self, agent, production
    ):
        with patch(CODE_DIGEST, return_value="sha256:same"):
            version, created = version_at_head(agent, "c" * 40, trigger=Trigger.SYNC)

        runtime = _side_row(version)
        assert created is True
        assert version.id != production.id
        assert (
            runtime.agent_payload["no_code_changes_from"] == production.version_number
        )
        assert runtime.agent_payload["code_digest"] == "sha256:same"
        assert "No code changes from" in version.commit_message
        assert _versions(agent) == 2

    def test_a_new_commit_with_changed_code_is_not_marked(self, agent, production):
        def digest(_definition, _source, commit_sha):
            return "sha256:new" if commit_sha == "d" * 40 else "sha256:old"

        with patch(CODE_DIGEST, side_effect=digest):
            version, created = version_at_head(agent, "d" * 40, trigger=Trigger.PUSH)

        runtime = _side_row(version)
        assert created is True
        assert "no_code_changes_from" not in runtime.agent_payload
        assert runtime.agent_payload["code_digest"] == "sha256:new"
        assert "No code changes from" not in version.commit_message

    def test_an_unreadable_code_tree_makes_the_version_with_no_mark(
        self, agent, production
    ):
        with patch(CODE_DIGEST, return_value=None):
            version, created = version_at_head(agent, "e" * 40, trigger=Trigger.SYNC)

        runtime = _side_row(version)
        assert created is True
        assert "no_code_changes_from" not in runtime.agent_payload
        assert "code_digest" not in runtime.agent_payload

    def test_the_same_commit_makes_no_version_and_needs_no_digest(
        self, agent, production
    ):
        with patch(CODE_DIGEST) as digest:
            version, created = version_at_head(agent, "A" * 40, trigger=Trigger.SYNC)

        assert (version.id, created) == (production.id, False)
        digest.assert_not_called()

    def test_a_version_made_at_the_commit_otherwise_is_the_commits_version(
        self, agent, production
    ):
        synced = _connect(
            agent,
            parent=production,
            commit="b",
            trigger=Trigger.SYNC,
            prompt="A prompt the head would not be made with.",
        )

        version, created = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)

        assert (version.id, created) == (synced.id, False)
        assert _versions(agent) == 2

    def test_a_pending_version_whose_check_stalled_is_queued_again(
        self, agent, production, django_capture_on_commit_callbacks
    ):
        from datetime import timedelta

        from django.utils import timezone

        from simulate.services.harness_agent_versions import _WAIT_LIMIT

        schedule = "simulate.services.harness_agent_versions._schedule_preflight"
        with patch(schedule), django_capture_on_commit_callbacks(execute=True):
            stalled, created = version_at_head(agent, "b" * 40, trigger=Trigger.SYNC)
        assert created
        rows = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=stalled
        )

        with (
            patch(schedule) as scheduled,
            django_capture_on_commit_callbacks(execute=True),
        ):
            version, created = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)
        assert (version.id, created) == (stalled.id, False)
        scheduled.assert_not_called()

        rows.update(
            check_started_at=timezone.now() - _WAIT_LIMIT - timedelta(minutes=1)
        )
        with (
            patch(schedule) as scheduled,
            django_capture_on_commit_callbacks(execute=True),
        ):
            version, created = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)

        assert (version.id, created) == (stalled.id, False)
        assert scheduled.call_args.args == (stalled.id,)
        assert rows.get().check_started_at > timezone.now() - timedelta(minutes=1)
        assert _versions(agent) == 2

    def test_a_sync_after_a_failed_check_at_the_commit_makes_a_new_version(
        self, agent, production
    ):
        pushed, _ = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)
        _failed(pushed)

        version, created = version_at_head(agent, "b" * 40, trigger=Trigger.SYNC)

        assert created is True
        assert version.id != pushed.id
        assert _versions(agent) == 3

    def test_a_failed_check_at_the_commit_stands_for_the_next_poll_or_push(
        self, agent, production
    ):
        pushed, _ = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)
        _failed(pushed)

        first, first_created = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)
        second, second_created = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)

        assert (first.id, first_created) == (pushed.id, False)
        assert (second.id, second_created) == (pushed.id, False)
        assert _versions(agent) == 2

    def test_a_discarded_version_at_the_commit_does_not_stand_for_a_push(
        self, agent, production
    ):
        pushed, _ = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=pushed
        ).update(preflight_status=Status.DISCARDED)

        version, created = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)

        assert created is True
        assert version.id != pushed.id

    def test_a_version_at_the_commit_with_the_old_credentials_does_not_stand_for_it(
        self, agent, production
    ):
        pushed, _ = version_at_head(agent, "b" * 40, trigger=Trigger.PUSH)
        rotated = credentials_version(agent, secret_values={"DB_URL": "pg://rotated"})
        _in_production(rotated)

        version, created = version_at_head(agent, "b" * 40, trigger=Trigger.SYNC)

        assert created is True
        assert version.id not in (pushed.id, rotated.id)
        assert _side_row(version).source["commit_sha"] == "b" * 40
        assert (
            _side_row(version).credential_set_hash
            == _side_row(rotated).credential_set_hash
        )
        assert (
            _side_row(version).credential_set_hash
            != _side_row(pushed).credential_set_hash
        )


def _packed(files):
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as tar:
        for path, data in files.items():
            member = tarfile.TarInfo(f"source/{path}")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return body.getvalue()


def _uploaded(objects, organization_id, body):
    artifact = str(uuid.uuid4())
    objects.put_object(
        "bucket",
        _source_object_key(organization_id, artifact),
        io.BytesIO(body),
        len(body),
    )
    return artifact


AGENT_FILES = {"agent.py": b"print('agent')", "README.md": b"Support agent"}
OTHER_FILES = {"agent.py": b"print('another agent')"}


@pytest.fixture
def uploads(storage):  # noqa: F811
    return storage


class TestUploadVersion:
    @pytest.fixture
    def uploaded(self, agent, uploads):
        artifact = _uploaded(uploads, agent.organization_id, _packed(AGENT_FILES))
        return create_agent_version(
            agent,
            parent=None,
            env=None,
            source={"kind": "archive", "archive_artifact_id": artifact},
            agent_payload={"connector": "auto", "config": {}},
            trigger=Trigger.CONNECT,
        )

    def test_the_same_folder_again_makes_no_version(self, agent, uploads, uploaded):
        artifact = _uploaded(uploads, agent.organization_id, _packed(AGENT_FILES))

        version = upload_version(agent, archive_artifact_id=uuid.UUID(artifact))

        assert version.id == uploaded.id
        assert _versions(agent) == 1

    def test_the_same_folder_after_a_provider_key_changed_makes_one_version(
        self, agent, uploads, uploaded
    ):
        fingerprints = {"VAPI_API_KEY": "changed"}
        newer = upload_version(
            agent,
            archive_artifact_id=uuid.UUID(
                _uploaded(uploads, agent.organization_id, _packed(OTHER_FILES))
            ),
        )
        # Only the fingerprints show a provider key, not the set's hash.
        HarnessAgentVersionRuntime.objects.filter(agent_version_id=newer.id).update(
            credential_fingerprints=fingerprints
        )
        AgentVersion.objects.filter(id=newer.id).update(status="active")
        artifact = _uploaded(uploads, agent.organization_id, _packed(AGENT_FILES))

        version = upload_version(agent, archive_artifact_id=uuid.UUID(artifact))

        assert version.id not in (uploaded.id, newer.id)
        assert _versions(agent) == 3

    def test_the_new_upload_is_read_once_however_many_versions_it_is_compared_with(
        self, agent, uploads, uploaded
    ):
        from simulate.services.harness_versioning import archives

        for _ in range(3):
            other = _uploaded(uploads, agent.organization_id, _packed(OTHER_FILES))
            upload_version(agent, archive_artifact_id=uuid.UUID(other))
        artifact = _uploaded(uploads, agent.organization_id, _packed(AGENT_FILES))
        reads = []

        def counted(key):
            reads.append(key)
            return original(key)

        original = archives.get_archive
        with patch.object(archives, "get_archive", side_effect=counted):
            version = upload_version(agent, archive_artifact_id=uuid.UUID(artifact))

        assert version.id == uploaded.id
        assert reads.count(_source_object_key(agent.organization_id, artifact)) == 1

    def test_other_files_make_a_version(self, agent, uploads, uploaded):
        artifact = _uploaded(uploads, agent.organization_id, _packed(OTHER_FILES))

        version = upload_version(agent, archive_artifact_id=uuid.UUID(artifact))

        assert version.id != uploaded.id
        assert _versions(agent) == 2

    def test_an_older_upload_with_the_same_files_is_that_version(
        self, agent, uploads, uploaded
    ):
        other = upload_version(
            agent,
            archive_artifact_id=uuid.UUID(
                _uploaded(uploads, agent.organization_id, _packed(OTHER_FILES))
            ),
        )
        artifact = _uploaded(uploads, agent.organization_id, _packed(AGENT_FILES))

        version = upload_version(agent, archive_artifact_id=uuid.UUID(artifact))

        assert other.id != uploaded.id
        assert version.id == uploaded.id
        assert _versions(agent) == 2

    def test_the_files_of_a_version_with_the_old_credentials_make_a_version(
        self, agent, uploads, uploaded
    ):
        _in_production(uploaded)
        other = upload_version(
            agent,
            archive_artifact_id=uuid.UUID(
                _uploaded(uploads, agent.organization_id, _packed(OTHER_FILES))
            ),
        )
        rotated = credentials_version(agent, secret_values={"DB_URL": "pg://rotated"})
        _in_production(rotated)
        artifact = _uploaded(uploads, agent.organization_id, _packed(OTHER_FILES))

        version = upload_version(agent, archive_artifact_id=uuid.UUID(artifact))

        assert version.id not in (uploaded.id, other.id, rotated.id)
        assert _side_row(version).source["archive_artifact_id"] == artifact
        assert (
            _side_row(version).credential_set_hash
            == _side_row(rotated).credential_set_hash
        )

    def test_a_failed_upload_version_is_not_reused(self, agent, uploads, uploaded):
        _failed(uploaded)
        artifact = _uploaded(uploads, agent.organization_id, _packed(AGENT_FILES))

        version = upload_version(agent, archive_artifact_id=uuid.UUID(artifact))

        assert version.id != uploaded.id

    @pytest.mark.parametrize("stored", [b"not a tar archive", None])
    def test_an_upload_that_cannot_be_read_counts_as_different(
        self, agent, uploads, uploaded, stored
    ):
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=uploaded
        )
        key = _source_object_key(
            agent.organization_id, runtime.source["archive_artifact_id"]
        )
        if stored is None:
            uploads.objects.pop(key)
        else:
            uploads.objects[key] = stored
        artifact = _uploaded(uploads, agent.organization_id, _packed(AGENT_FILES))

        version = upload_version(agent, archive_artifact_id=uuid.UUID(artifact))

        assert version.id != uploaded.id
        assert _versions(agent) == 2


@pytest.mark.parametrize("snapshot_label", ["vapi", ""])
@pytest.mark.parametrize(
    "change",
    [
        {"kind": "manual", "prompt": "Use short sentences."},
        {"kind": "credentials", "secret_values": {"VAPI_API_KEY": "new-example"}},
    ],
)
def test_change_without_runtime_refuses_an_unproven_parent(
    auth_client, agent, snapshot_label, change, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
    agent.agent_type = AgentDefinition.AgentTypeChoices.VOICE
    agent.provider = "vapi"
    agent.assistant_id = "dispatch"
    agent.save()
    parent = agent.create_version("Initial prompt", "Initial version", status="active")
    parent.configuration_snapshot["provider"] = snapshot_label
    parent.save(update_fields=["configuration_snapshot"])
    ProviderCredentials.objects.create(
        agent_version=parent,
        provider_type="vapi",
        assistant_id="dispatch",
        api_key="old-example",
    )

    response = _change(auth_client, agent, **change)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "credentials_need_reentry"
    assert _versions(agent) == 1
    assert parent.credentials.get_api_key() == "old-example"


def test_non_voice_provider_row_keeps_agents_page_change_compatibility(
    auth_client, agent, settings
):
    """A legacy row must not route a non-voice provider through voice binding."""
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    agent.agent_type = AgentDefinition.AgentTypeChoices.VOICE
    agent.provider = "others"
    agent.assistant_id = "legacy-target"
    agent.save(update_fields=["agent_type", "provider", "assistant_id"])
    parent = agent.create_version("Initial prompt", "Initial version", status="active")
    ProviderCredentials.objects.create(agent_version=parent, provider_type="vapi")

    response = _change(auth_client, agent, kind="manual", prompt="New prompt.")

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    child = AgentVersion.objects.get(pk=response.json()["version"]["id"])
    assert child.id != parent.id
    assert child.description == "New prompt."
    assert child.credentials.provider_type == "vapi"


@pytest.mark.parametrize(
    "provider, alias",
    [
        ("vapi", "VAPI_API_KEY"),
        ("bland", "VAPI_API_KEY"),
        ("retell", "RETELL_API_KEY"),
        ("livekit_bridge", "LIVEKIT_API_KEY"),
    ],
)
def test_change_without_runtime_stamps_the_childs_own_binding(
    auth_client, agent, provider, alias
):
    agent.agent_type = AgentDefinition.AgentTypeChoices.VOICE
    agent.provider = provider
    agent.save()
    parent = agent.create_version("Initial prompt", "Initial version", status="active")
    credentials = (
        {"livekit_api_key": "old-example", "livekit_api_secret": "secret-example"}
        if provider == "livekit_bridge"
        else {"api_key": "old-example"}
    )
    response = auth_client.put(
        f"{AGENTS}{agent.pk}/edit/",
        {"provider": provider, "assistant_id": "dispatch", **credentials},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK

    response = _change(
        auth_client, agent, kind="credentials", secret_values={alias: "new-example"}
    )

    assert response.status_code == status.HTTP_202_ACCEPTED
    child = AgentVersion.objects.get(pk=response.json()["version"]["id"])
    assert child.configuration_snapshot["provider"] == provider
    binding = child.configuration_snapshot["_voice_binding"]
    assert binding["version"] == str(child.pk)
    assert binding["row"] == str(child.credentials.pk)
    assert binding["target"] == "dispatch"
    assert child.credentials.get_api_key() == "new-example"
    parent.refresh_from_db()
    assert child.credentials.pk != parent.credentials.pk
    assert parent.credentials.get_api_key() == "old-example"


@pytest.fixture
def livekit_agent(organization, workspace):
    definition = AgentDefinition.objects.create(
        agent_name="front desk",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit",
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    version = definition.create_version(
        description="Greet callers.", commit_message="v1", status="active"
    )
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="livekit",
        api_key="lk-key-123456",
        api_secret="lk-secret-123456",
        server_url="wss://lk.example.com",
        agent_name="old",
    )
    version.configuration_snapshot = version.create_snapshot(version.commit_message)
    version.save(update_fields=["configuration_snapshot"])
    return definition


class TestConfiguredAgentWithoutSideRow:
    def test_a_new_livekit_destination_needs_fresh_credentials(
        self, auth_client, livekit_agent, settings
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
        response = _change(
            auth_client, livekit_agent, kind="manual", settings={"agent_name": "new"}
        )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json()["code"] == "credentials_need_reentry"
        assert _versions(livekit_agent) == 1

    def test_a_prompt_edit_makes_a_livekit_version(self, livekit_agent):
        version = manual_version(livekit_agent, prompt="Greet callers by name.")

        runtime = _side_row(version)
        assert version.description == "Greet callers by name."
        assert runtime.source_kind == HarnessAgentVersionRuntime.SourceKind.LIVEKIT
        assert runtime.agent_payload["connector"] == "livekit"
        assert runtime.agent_payload["config"]["agent_name"] == "old"
        assert {"LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"} <= set(
            runtime.credential_fingerprints
        )
        assert (
            runtime.agent_payload["config"]["target_system_prompt"]
            == "Greet callers by name."
        )

    def test_the_same_settings_make_one_version_that_can_be_built(self, livekit_agent):
        parent = livekit_agent.active_version

        version = manual_version(livekit_agent, settings={"agent_name": "old"})
        again = manual_version(livekit_agent, settings={"agent_name": "old"})

        assert version.id != parent.id
        assert (
            _side_row(version).source_kind
            == HarnessAgentVersionRuntime.SourceKind.LIVEKIT
        )
        # The repeat save makes no second version: it returns the current version.
        assert again.id in {parent.id, version.id}
        assert _versions(livekit_agent) == 2

    def test_the_same_settings_backfill_once_for_legacy_agent(self, livekit_agent):
        parent = livekit_agent.active_version

        first = manual_version(livekit_agent, settings={"agent_name": "old"})
        assert _side_row(first) is not None
        assert _versions(livekit_agent) == 2

        second = manual_version(livekit_agent, settings={"agent_name": "old"})
        assert second.id in {parent.id, first.id}
        assert _versions(livekit_agent) == 2


PROBES = "simulate.services.harness_agent_versions._probe_values"


def _probes(*, retryable=False):
    def probe(values):
        if "ANTHROPIC_API_KEY" not in values:
            return []
        return [
            ProbeResult(
                provider="anthropic",
                label="Anthropic",
                aliases=("ANTHROPIC_API_KEY",),
                ok=values["ANTHROPIC_API_KEY"] != "sk-dead",
                message="invalid x-api-key",
                retryable=retryable,
                rejected=values["ANTHROPIC_API_KEY"] == "sk-dead" and not retryable,
            )
        ]

    return probe


def test_a_rejected_key_makes_no_version(auth_client, agent, production):
    with patch(PROBES, side_effect=_probes()):
        response = _change(
            auth_client,
            agent,
            kind="credentials",
            secret_values={"ANTHROPIC_API_KEY": "sk-dead"},
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    body = response.json()
    assert body["code"] == "credentials_rejected"
    assert body["details"]["invalid"] == ["ANTHROPIC_API_KEY"]
    assert "sk-dead" not in response.content.decode()
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 1


def test_a_key_the_provider_accepts_makes_a_version(auth_client, agent, production):
    with patch(PROBES, side_effect=_probes()):
        response = _change(
            auth_client,
            agent,
            kind="credentials",
            secret_values={"ANTHROPIC_API_KEY": "sk-live"},
        )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 2


def test_a_provider_that_cannot_be_reached_does_not_stop_the_save(
    auth_client, agent, production
):
    with patch(PROBES, side_effect=_probes(retryable=True)):
        response = _change(
            auth_client,
            agent,
            kind="credentials",
            secret_values={"ANTHROPIC_API_KEY": "sk-dead"},
        )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content


def test_only_the_changed_names_are_held_against_a_save():
    with patch(PROBES, side_effect=_probes()):
        assert rejected_value_names({"anthropic_api_key": "sk-dead"}) == [
            "ANTHROPIC_API_KEY"
        ]
        assert (
            rejected_value_names(
                {"ANTHROPIC_API_KEY": "sk-dead", "DB_URL": "pg://x"},
                among=["DB_URL"],
            )
            == []
        )


def test_passed_auto_version_exposes_can_settle_connector_and_settles_on_retry(
    auth_client, agent, production
):
    runtime = _side_row(production)
    runtime.preflight_status = Status.PASSED
    runtime.agent_payload = {**(runtime.agent_payload or {}), "connector": "auto"}
    runtime.credential_names = ["VAPI_API_KEY"]
    runtime.preflight_report = {"source_scan": {"detected_connectors": ["vapi"]}}
    runtime.save(
        update_fields=[
            "preflight_status",
            "agent_payload",
            "credential_names",
            "preflight_report",
        ]
    )

    listed = auth_client.get(f"{AGENTS}{agent.id}/versions/")
    assert listed.status_code == status.HTTP_200_OK, listed.content
    row = next(
        item for item in listed.json()["results"] if item["id"] == str(production.id)
    )
    assert row["can_settle_connector"] is True

    retried = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{production.id}/retry/", {}, format="json"
    )
    assert retried.status_code == status.HTTP_202_ACCEPTED, retried.content
    assert retried.json()["message"] == "Connector settled"

    runtime.refresh_from_db()
    agent.refresh_from_db()
    assert runtime.agent_payload["connector"] == "vapi"
    assert agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE
    assert agent.provider == "vapi"

    listed_after = auth_client.get(f"{AGENTS}{agent.id}/versions/")
    row_after = next(
        item
        for item in listed_after.json()["results"]
        if item["id"] == str(production.id)
    )
    assert row_after["can_settle_connector"] is False

    second_retry = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{production.id}/retry/", {}, format="json"
    )
    assert second_retry.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert second_retry.json()["code"] == "version_not_retryable"


def test_passed_auto_version_without_complete_detected_provider_cannot_settle(
    auth_client, agent, production
):
    runtime = _side_row(production)
    runtime.preflight_status = Status.PASSED
    runtime.agent_payload = {**(runtime.agent_payload or {}), "connector": "auto"}
    runtime.credential_names = []
    runtime.preflight_report = {"source_scan": {"detected_connectors": ["vapi"]}}
    runtime.save(
        update_fields=[
            "preflight_status",
            "agent_payload",
            "credential_names",
            "preflight_report",
        ]
    )

    listed = auth_client.get(f"{AGENTS}{agent.id}/versions/")
    assert listed.status_code == status.HTTP_200_OK, listed.content
    row = next(
        item for item in listed.json()["results"] if item["id"] == str(production.id)
    )
    assert row["can_settle_connector"] is False

    retried = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{production.id}/retry/", {}, format="json"
    )
    assert retried.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert retried.json()["code"] == "version_not_retryable"


def test_passed_auto_version_with_livekit_provider_row_and_vapi_blob_cannot_settle(
    auth_client, agent, production
):
    ProviderCredentials.objects.create(
        agent_version=production,
        provider_type="livekit",
        server_url="wss://livekit.example.com",
        api_key="lk-key",
        api_secret="lk-secret",
    )
    runtime = _side_row(production)
    runtime.preflight_status = Status.PASSED
    runtime.agent_payload = {**(runtime.agent_payload or {}), "connector": "auto"}
    runtime.credential_names = ["VAPI_API_KEY"]
    runtime.credential_fingerprints = {
        "LIVEKIT_URL": "fp-url",
        "LIVEKIT_API_KEY": "fp-key",
        "LIVEKIT_API_SECRET": "fp-secret",
        "VAPI_API_KEY": "fp-vapi",
    }
    runtime.preflight_report = {"source_scan": {"detected_connectors": ["vapi"]}}
    runtime.save(
        update_fields=[
            "preflight_status",
            "agent_payload",
            "credential_names",
            "credential_fingerprints",
            "preflight_report",
        ]
    )

    listed = auth_client.get(f"{AGENTS}{agent.id}/versions/")
    assert listed.status_code == status.HTTP_200_OK, listed.content
    row = next(
        item for item in listed.json()["results"] if item["id"] == str(production.id)
    )
    assert row["can_settle_connector"] is False

    retried = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{production.id}/retry/", {}, format="json"
    )
    assert retried.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert retried.json()["code"] == "version_not_retryable"

    runtime.refresh_from_db()
    agent.refresh_from_db()
    assert runtime.agent_payload["connector"] == "auto"
    assert agent.agent_type == AgentDefinition.AgentTypeChoices.TEXT


def test_passed_auto_version_with_legacy_provider_row_without_fingerprints_cannot_settle(
    auth_client, agent, production
):
    ProviderCredentials.objects.create(
        agent_version=production,
        provider_type="livekit",
        server_url="wss://livekit.example.com",
        api_key="lk-key",
        api_secret="lk-secret",
    )
    runtime = _side_row(production)
    runtime.preflight_status = Status.PASSED
    runtime.agent_payload = {**(runtime.agent_payload or {}), "connector": "auto"}
    runtime.credential_names = ["VAPI_API_KEY"]
    runtime.credential_fingerprints = {}
    runtime.preflight_report = {"source_scan": {"detected_connectors": ["vapi"]}}
    runtime.save(
        update_fields=[
            "preflight_status",
            "agent_payload",
            "credential_names",
            "credential_fingerprints",
            "preflight_report",
        ]
    )

    listed = auth_client.get(f"{AGENTS}{agent.id}/versions/")
    assert listed.status_code == status.HTTP_200_OK, listed.content
    row = next(
        item for item in listed.json()["results"] if item["id"] == str(production.id)
    )
    assert row["can_settle_connector"] is False

    retried = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{production.id}/retry/", {}, format="json"
    )
    assert retried.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert retried.json()["code"] == "version_not_retryable"
