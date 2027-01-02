import uuid
from unittest.mock import patch

import pytest
from django.test import override_settings
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from tfc.capabilities import service as capabilities_service
from tfc.capabilities import testing as capability_testing
from tfc.constants.roles import OrganizationRoles
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation
from tfc.utils.error_codes import get_error_message
from tracer.models.observability_provider import (
    ObservabilityProvider,
    ProviderChoices,
)
from tracer.models.project import Project
from tracer.views.observability_provider import ObservabilityProviderViewSet

PROVIDERS_PATH = "/tracer/observability-provider/"

preserve_capability_service = capability_testing.preserve_capability_service


def result(response):
    body = response.json()
    return body.get("result", body)


@pytest.mark.django_db
def test_observability_provider_crud_and_project_workspace(
    auth_client,
    organization,
    workspace,
):
    project_name = f"provider-project-{uuid.uuid4().hex[:8]}"

    create_response = auth_client.post(
        PROVIDERS_PATH,
        data={
            "project_name": project_name,
            "provider": ProviderChoices.RETELL,
            "enabled": True,
            "metadata": {"assistant_id": "assistant-local-test"},
        },
        format="json",
    )

    assert create_response.status_code == status.HTTP_200_OK
    created = result(create_response)
    assert created["provider"] == ProviderChoices.RETELL
    assert created["enabled"] is True
    assert created["workspace"] == str(workspace.id)
    assert created["organization"] == str(organization.id)

    project = Project.no_workspace_objects.get(id=created["project"])
    assert project.name == project_name
    assert project.trace_type == "observe"
    assert project.organization_id == organization.id
    assert project.workspace_id == workspace.id

    list_response = auth_client.get(
        PROVIDERS_PATH,
        data={"project_id": str(project.id), "page_number": 0, "page_size": 10},
    )
    assert list_response.status_code == status.HTTP_200_OK
    list_payload = result(list_response)
    assert list_payload["metadata"]["total_count"] == 1
    assert [provider["id"] for provider in list_payload["providers"]] == [created["id"]]

    detail_response = auth_client.get(f"{PROVIDERS_PATH}{created['id']}/")
    assert detail_response.status_code == status.HTTP_200_OK
    detail = result(detail_response)
    assert detail["id"] == created["id"]
    assert detail["project"] == str(project.id)

    patch_response = auth_client.patch(
        f"{PROVIDERS_PATH}{created['id']}/",
        data={"enabled": False, "metadata": {"assistant_id": "assistant-updated"}},
        format="json",
    )
    assert patch_response.status_code == status.HTTP_200_OK
    patched = result(patch_response)
    assert patched["enabled"] is False
    assert patched["metadata"] == {"assistant_id": "assistant-updated"}

    immutable_project_response = auth_client.put(
        f"{PROVIDERS_PATH}{created['id']}/",
        data={
            "project": str(uuid.uuid4()),
            "provider": ProviderChoices.RETELL,
        },
        format="json",
    )
    assert immutable_project_response.status_code == status.HTTP_400_BAD_REQUEST

    delete_response = auth_client.delete(f"{PROVIDERS_PATH}{created['id']}/")
    assert delete_response.status_code == status.HTTP_200_OK
    provider = ObservabilityProvider.all_objects.get(id=created["id"])
    assert provider.deleted is True


@pytest.mark.django_db
def test_self_hosted_default_turns_call_import_on(
    auth_client, preserve_capability_service, monkeypatch
):
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        created = auth_client.post(
            PROVIDERS_PATH,
            data={
                "project_name": f"self-hosted-{uuid.uuid4().hex[:8]}",
                "provider": ProviderChoices.VAPI,
                "enabled": True,
                "metadata": {"assistant_id": "assistant-self-hosted"},
            },
            format="json",
        )
        assert created.status_code == status.HTTP_200_OK, created.content
        url = f"{PROVIDERS_PATH}{result(created)['id']}/"
        paused = auth_client.patch(url, data={"enabled": False}, format="json")
        resumed = auth_client.patch(url, data={"enabled": True}, format="json")

    assert result(created)["enabled"] is True
    assert result(paused)["enabled"] is False
    assert resumed.status_code == status.HTTP_200_OK, resumed.content
    assert result(resumed)["enabled"] is True


@pytest.mark.django_db
def test_observability_provider_create_uses_active_non_default_workspace(
    api_client,
    organization,
    user,
):
    other_workspace = Workspace.no_workspace_objects.create(
        name="Provider Setup Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    api_client.force_authenticate(user=user)
    api_client.set_workspace(other_workspace)

    create_response = api_client.post(
        PROVIDERS_PATH,
        data={
            "project_name": f"provider-non-default-{uuid.uuid4().hex[:8]}",
            "provider": ProviderChoices.VAPI,
            "enabled": True,
            "metadata": {"assistant_id": "assistant-workspace-test"},
        },
        format="json",
    )

    assert create_response.status_code == status.HTTP_200_OK
    created = result(create_response)
    project = Project.no_workspace_objects.get(id=created["project"])
    assert created["workspace"] == str(other_workspace.id)
    assert project.workspace_id == other_workspace.id


def _assert_provider_not_found(client, provider_id):
    path = f"{PROVIDERS_PATH}{provider_id}/"
    with patch("tracer.views.observability_provider.logger") as logger:
        for response in (
            client.get(path),
            client.put(path, {"enabled": False}, format="json"),
            client.patch(path, {"enabled": False}, format="json"),
            client.delete(path),
        ):
            assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
            body = response.json()
            assert body["code"] == "not_found"
            assert body["detail"] == "Observability provider not found."
        logger.exception.assert_not_called()


@pytest.mark.django_db
def test_provider_detail_only_returns_live_providers(auth_client, observe_project):
    provider = _poller(observe_project)
    response = auth_client.get(f"{PROVIDERS_PATH}{provider.pk}/")
    assert response.status_code == status.HTTP_200_OK
    assert result(response)["id"] == str(provider.pk)

    _assert_provider_not_found(auth_client, uuid.uuid4())
    provider.delete()
    _assert_provider_not_found(auth_client, provider.pk)


@pytest.mark.django_db
def test_provider_disappears_during_update(auth_client, observe_project):
    provider = _poller(observe_project)
    with (
        patch.object(
            ObservabilityProviderViewSet,
            "perform_update",
            side_effect=ObservabilityProvider.DoesNotExist,
        ) as perform_update,
        patch("tracer.views.observability_provider.logger") as logger,
    ):
        response = _turn_off(auth_client, provider)

    perform_update.assert_called_once()
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "not_found"
    logger.exception.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method, error_code",
    [
        ("get", "OBSERVABILITY_PROVIDER_NOT_FOUND"),
        ("put", "FAILED_TO_UPDATE_OBSERVABILITY_PROVIDER"),
        ("patch", "FAILED_TO_UPDATE_OBSERVABILITY_PROVIDER"),
        ("delete", "FAILED_TO_DELETE_OBSERVABILITY_PROVIDER"),
    ],
)
def test_unexpected_provider_lookup_error_is_logged(auth_client, method, error_code):
    with (
        patch.object(
            ObservabilityProviderViewSet, "get_object", side_effect=RuntimeError
        ),
        patch("tracer.views.observability_provider.logger") as logger,
    ):
        response = getattr(auth_client, method)(f"{PROVIDERS_PATH}{uuid.uuid4()}/")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == get_error_message(error_code)
    logger.exception.assert_called_once()


@pytest.mark.django_db
def test_observability_provider_routes_hide_out_of_scope_rows(
    auth_client,
    organization,
    user,
    workspace,
):
    other_workspace = Workspace.no_workspace_objects.create(
        name="Provider Other Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_workspace_project = Project.no_workspace_objects.create(
        name="Provider Other Workspace Project",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_workspace_provider = ObservabilityProvider.no_workspace_objects.create(
        project=other_workspace_project,
        provider=ProviderChoices.RETELL,
        organization=organization,
        workspace=other_workspace,
        metadata={"assistant_id": "other-workspace"},
    )

    other_organization = Organization.objects.create(name="Provider Other Org")
    other_user = User.objects.create_user(
        email="provider-other@example.com",
        password="testpassword123",
        name="Provider Other User",
        organization=other_organization,
        organization_role=OrganizationRoles.OWNER,
    )
    other_org_workspace = Workspace.no_workspace_objects.create(
        name="Provider Other Org Workspace",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    other_org_project = Project.no_workspace_objects.create(
        name="Provider Other Org Project",
        organization=other_organization,
        workspace=other_org_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_org_provider = ObservabilityProvider.no_workspace_objects.create(
        project=other_org_project,
        provider=ProviderChoices.VAPI,
        organization=other_organization,
        workspace=other_org_workspace,
        metadata={"assistant_id": "other-org"},
    )

    list_response = auth_client.get(PROVIDERS_PATH)
    assert list_response.status_code == status.HTTP_200_OK
    assert result(list_response)["providers"] == []

    for project, provider in (
        (other_workspace_project, other_workspace_provider),
        (other_org_project, other_org_provider),
    ):
        filtered_list_response = auth_client.get(
            PROVIDERS_PATH,
            data={"project_id": str(project.id)},
        )
        assert filtered_list_response.status_code == status.HTTP_200_OK
        assert result(filtered_list_response)["providers"] == []

        _assert_provider_not_found(auth_client, provider.pk)
        assert _stored(provider) == (True, False)


MANAGED = "An environment manages this agent; change it from there"


def _poller(project):
    return ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=project.organization,
        workspace=project.workspace,
        metadata={"assistant_id": "assistant-a"},
    )


def _agent_on(provider, owner):
    """A voice agent whose production poller is ``provider``; ``owner`` made it."""
    agent = AgentDefinition.objects.create(
        agent_name="support",
        description="Agent description",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        contact_number="+12025550123",
        inbound=True,
        organization=provider.organization,
        workspace=provider.workspace,
        languages=["en"],
        production_project=provider.project,
        observability_provider=provider,
    )
    version = agent.create_version("Initial", "First version", status="active")
    if owner is not None:
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=agent.organization,
            workspace=agent.workspace,
            hash="sha256:" + "e" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
            agent_payload={"definition_owner": owner},
        )
    return agent


def _stored(provider):
    """The provider's (enabled, deleted) as the database holds them."""
    return ObservabilityProvider._base_manager.values_list("enabled", "deleted").get(
        pk=provider.pk
    )


def _turn_off(client, provider):
    return client.patch(
        f"{PROVIDERS_PATH}{provider.id}/", data={"enabled": False}, format="json"
    )


def _turn_on(client, provider):
    return client.patch(
        f"{PROVIDERS_PATH}{provider.id}/", data={"enabled": True}, format="json"
    )


def _delete(client, provider):
    return client.delete(f"{PROVIDERS_PATH}{provider.id}/")


@pytest.mark.django_db
@pytest.mark.parametrize("send", [_turn_off, _delete], ids=["patch-off", "delete"])
def test_the_poller_of_an_agent_an_environment_made_is_refused(
    auth_client, observe_project, send
):
    provider = _poller(observe_project)
    _agent_on(provider, owner="environment")

    response = send(auth_client, provider)

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", MANAGED)
    assert _stored(provider) == (True, False)


@pytest.mark.django_db
def test_reenabling_the_poller_of_an_environment_agent_is_refused(
    auth_client, observe_project
):
    provider = _poller(observe_project)
    provider.enabled = False
    provider.save(update_fields=["enabled"])
    _agent_on(provider, owner="environment")

    response = _turn_on(auth_client, provider)

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", MANAGED)
    assert _stored(provider) == (False, False)


@pytest.mark.django_db
def test_reenabling_a_non_environment_poller_reuses_single_org_scoped_agent_lookup(
    auth_client, observe_project, monkeypatch
):
    from tracer.views import observability_provider as view_mod

    provider = _poller(observe_project)
    provider.enabled = False
    provider.save(update_fields=["enabled"])
    agent = _agent_on(provider, owner="connected")

    filter_calls: list[dict] = []
    real_filter = AgentDefinition.no_workspace_objects.filter

    def tracked_filter(*args, **kwargs):
        filter_calls.append(kwargs)
        return real_filter(*args, **kwargs)

    checked_agents: list[AgentDefinition] = []
    monkeypatch.setattr(
        view_mod.AgentDefinition.no_workspace_objects, "filter", tracked_filter
    )
    monkeypatch.setattr(
        view_mod,
        "check_observability_prerequisites",
        lambda linked: checked_agents.append(linked),
    )

    response = _turn_on(auth_client, provider)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert result(response)["enabled"] is True
    assert _stored(provider) == (True, False)
    assert checked_agents == [agent]
    assert len(filter_calls) == 1
    assert filter_calls[0]["organization_id"] == provider.organization_id


@pytest.mark.django_db
@pytest.mark.parametrize("owner", [None, "connected"])
def test_the_poller_of_an_agent_no_environment_made_is_still_changed_here(
    auth_client, observe_project, owner
):
    provider = _poller(observe_project)
    _agent_on(provider, owner=owner)

    turned_off = _turn_off(auth_client, provider)

    assert turned_off.status_code == status.HTTP_200_OK, turned_off.content
    assert result(turned_off)["enabled"] is False
    assert _stored(provider) == (False, False)

    deleted = _delete(auth_client, provider)

    assert deleted.status_code == status.HTTP_200_OK, deleted.content
    assert _stored(provider) == (False, True)


@pytest.mark.django_db
def test_observability_provider_verify_actions(auth_client, monkeypatch):
    calls = []

    def fake_verify_api_key(provider, api_key):
        calls.append(("api_key", provider, api_key))
        return 200

    def fake_verify_assistant_id(provider, assistant_id, api_key):
        calls.append(("assistant_id", provider, assistant_id, api_key))
        return 400

    monkeypatch.setattr(
        "tracer.views.observability_provider.ObservabilityService.verify_api_key",
        fake_verify_api_key,
    )
    monkeypatch.setattr(
        "tracer.views.observability_provider.ObservabilityService.verify_assistant_id",
        fake_verify_assistant_id,
    )

    invalid_provider_response = auth_client.post(
        f"{PROVIDERS_PATH}verify_api_key/",
        data={"provider": "not-a-provider", "api_key": "unused"},
        format="json",
    )
    assert invalid_provider_response.status_code == status.HTTP_400_BAD_REQUEST
    assert calls == []

    api_key_response = auth_client.post(
        f"{PROVIDERS_PATH}verify_api_key/",
        data={"provider": ProviderChoices.RETELL, "api_key": "test-key"},
        format="json",
    )
    assert api_key_response.status_code == status.HTTP_200_OK

    assistant_response = auth_client.post(
        f"{PROVIDERS_PATH}verify_assistant_id/",
        data={
            "provider": ProviderChoices.RETELL,
            "api_key": "test-key",
            "assistant_id": "assistant-test",
        },
        format="json",
    )
    assert assistant_response.status_code == status.HTTP_400_BAD_REQUEST
    assert calls == [
        ("api_key", ProviderChoices.RETELL, "test-key"),
        ("assistant_id", ProviderChoices.RETELL, "assistant-test", "test-key"),
    ]


@pytest.mark.parametrize(
    "serializer_cls",
    ["VerifyApiKeyRequestSerializer", "VerifyAssistantIdRequestSerializer"],
)
@pytest.mark.parametrize(
    "provider",
    [
        ProviderChoices.TWILIO,
        ProviderChoices.OTHERS,
        ProviderChoices.ELEVEN_LABS,
    ],
)
def test_verify_request_serializer_rejects_unsupported_providers(
    serializer_cls, provider
):
    """The verify request schema only advertises VAPI/RETELL/BLAND, so an
    unsupported provider is rejected at validation (discoverable to clients),
    not at runtime."""
    import tracer.serializers.observability_provider as ser

    s = getattr(ser, serializer_cls)(
        data={
            "provider": provider,
            "api_key": "x",
            "assistant_id": "y",
            "agent_id": "z",
        }
    )
    assert not s.is_valid()
    assert "provider" in s.errors


@pytest.mark.parametrize(
    "serializer_cls",
    ["VerifyApiKeyRequestSerializer", "VerifyAssistantIdRequestSerializer"],
)
@pytest.mark.parametrize(
    "provider",
    [ProviderChoices.VAPI, ProviderChoices.RETELL, ProviderChoices.BLAND],
)
def test_verify_request_serializer_accepts_supported_providers(
    serializer_cls, provider
):
    import tracer.serializers.observability_provider as ser

    s = getattr(ser, serializer_cls)(data={"provider": provider, "api_key": "x"})
    assert s.is_valid(), s.errors


@pytest.mark.django_db
def test_creating_a_second_poller_for_an_environment_agent_project_is_refused(
    auth_client, observe_project, monkeypatch
):
    provider = _poller(observe_project)
    _agent_on(provider, owner="environment")
    monkeypatch.setattr(
        "tracer.views.observability_provider.collector_grants_enabled",
        lambda: True,
    )

    response = auth_client.post(
        PROVIDERS_PATH,
        data={
            "provider": ProviderChoices.RETELL,
            "api_key": "second-key",
            "project_name": observe_project.name,
            "enabled": True,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", MANAGED)
    assert (
        ObservabilityProvider.no_workspace_objects.filter(
            project=observe_project, deleted=False
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_archived_environment_agent_does_not_block_poller_changes(
    auth_client, observe_project
):
    provider = _poller(observe_project)
    agent = _agent_on(provider, owner="environment")
    agent.deleted = True
    agent.save(update_fields=["deleted"])

    turned_off = _turn_off(auth_client, provider)
    assert turned_off.status_code == status.HTTP_200_OK, turned_off.content
    assert result(turned_off)["enabled"] is False
    assert _stored(provider) == (False, False)

    deleted = _delete(auth_client, provider)
    assert deleted.status_code == status.HTTP_200_OK, deleted.content
    assert _stored(provider) == (False, True)


@pytest.mark.django_db
@pytest.mark.parametrize("send", [_turn_off, _delete], ids=["patch-off", "delete"])
def test_environment_owned_poller_checks_lock_the_agent_row(
    auth_client, observe_project, monkeypatch, send
):
    from django.db import transaction

    from tracer.views import observability_provider as view_mod

    provider = _poller(observe_project)
    _agent_on(provider, owner="environment")

    lock_calls: list[tuple[bool, dict]] = []
    real_filter = AgentDefinition.no_workspace_objects.filter

    class _TrackedQuerySet:
        def __init__(self, qs):
            self._qs = qs

        def order_by(self, *args, **kwargs):
            return _TrackedQuerySet(self._qs.order_by(*args, **kwargs))

        def select_for_update(self, *args, **kwargs):
            lock_calls.append((transaction.get_connection().in_atomic_block, kwargs))
            return _TrackedQuerySet(self._qs.select_for_update(*args, **kwargs))

        def first(self):
            return self._qs.first()

    monkeypatch.setattr(
        view_mod.AgentDefinition.no_workspace_objects,
        "filter",
        lambda *args, **kwargs: _TrackedQuerySet(real_filter(*args, **kwargs)),
    )

    response = send(auth_client, provider)

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert lock_calls == [(True, {"no_key": True, "of": ("self",)})]
