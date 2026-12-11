"""Real-HTTP regressions for leaving a voice provider with stored secrets."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from agentcc.services.credential_manager import mask_key
from model_hub.models.ai_model import AIModel
from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.voice_binding import Reason, Refused, resolve_voice_binding
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project
from tracer.services.observability_providers import ObservabilityService

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

EDIT_URL = "/simulate/agent-definitions/{}/edit/"
OPERATIONS_URL = "/simulate/api/agent-definition-operations/{}/"
VERSION_CREATE_URL = "/simulate/agent-definitions/{}/versions/create/"


@pytest.fixture(autouse=True)
def reentry_off(settings):
    """Run with the production default (re-entry off) unless overridden."""
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False


def _assert_no_simulate_writes(queries):
    prefixes = ('UPDATE "simulate_', 'INSERT INTO "simulate_', 'DELETE FROM "simulate_')
    assert not any(query["sql"].lstrip().startswith(prefixes) for query in queries)


def _seed_unstamped_voice_agent(
    organization, workspace, provider: str, *, key: str = "AC1234:stored-voice-secret"
):
    """Create an unstamped voice agent whose stored secret is unproven."""
    is_livekit = provider in ("livekit", "livekit_bridge")
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider=provider,
        agent_type="voice",
        agent_name=f"Switch {provider} agent",
        description="Initial settings",
        contact_number="+12025550123",
        inbound=True,
        languages=["en"],
        authentication_method="api_key",
        assistant_id="" if is_livekit else "asst-original",
        api_key="" if is_livekit else key,
    )
    version = agent.create_version("Initial", "First version", status="active")
    if is_livekit:
        version.configuration_snapshot.update(
            provider=provider, livekit_url="", livekit_agent_name=""
        )
        version.save(update_fields=["configuration_snapshot"])
        row = ProviderCredentials.objects.create(
            agent_version=version,
            provider_type="livekit",
            server_url="wss://room.example",
            agent_name="dispatch",
            api_key=key,
            api_secret="stored-livekit-secret-value",
        )
    elif provider == "retell":
        # Legacy definition-owned Retell row without its own target is unproven.
        row = ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type="retell",
            assistant_id="",
            api_key=key,
        )
    else:
        row = ProviderCredentials.objects.create(
            agent_version=version,
            provider_type="vapi",
            assistant_id="asst-original",
            api_key=key,
        )
    resolved = resolve_voice_binding(
        organization_id=agent.organization_id,
        workspace=agent.workspace,
        definition_id=agent.pk,
        expected_provider=provider,
        purpose="import",
    )
    assert resolved == Refused(Reason.AMBIGUOUS)
    return agent, version, row


def _switch_payload(
    source_provider: str, target_provider: str, key_mode: str, key: str
):
    payload: dict[str, object] = {"provider": target_provider}
    is_livekit = source_provider in ("livekit", "livekit_bridge")
    if key_mode == "masked":
        if is_livekit:
            payload["livekit_api_key"] = mask_key(key)
            payload["livekit_api_secret"] = "********"
        else:
            payload["api_key"] = mask_key(key)
    elif key_mode == "blank":
        if is_livekit:
            payload["api_key"] = ""
            payload["livekit_api_key"] = ""
            payload["livekit_api_secret"] = ""
        else:
            payload["api_key"] = ""
    return payload


@pytest.mark.parametrize(
    "source_provider", ["vapi", "bland", "retell", "livekit", "livekit_bridge"]
)
@pytest.mark.parametrize("key_mode", ["omitted", "masked", "blank"])
def test_edit_refuses_leaving_voice_provider_without_new_key(
    auth_client, organization, workspace, source_provider, key_mode
):
    stored_key = "AC1234:stored-voice-secret"
    agent, version, row = _seed_unstamped_voice_agent(
        organization, workspace, source_provider, key=stored_key
    )
    agent_before = AgentDefinition.objects.filter(pk=agent.pk).values().get()
    version_before = AgentVersion.objects.filter(pk=version.pk).values().get()
    row_before = ProviderCredentials.objects.filter(pk=row.pk).values().get()
    payload = _switch_payload(source_provider, "eleven_labs", key_mode, stored_key)

    with CaptureQueriesContext(connection) as queries:
        response = auth_client.put(EDIT_URL.format(agent.pk), payload, format="json")

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "credential_destination_changed"
    _assert_no_simulate_writes(queries)
    assert AgentDefinition.objects.filter(pk=agent.pk).values().get() == agent_before
    assert AgentVersion.objects.filter(pk=version.pk).values().get() == version_before
    assert ProviderCredentials.objects.filter(pk=row.pk).values().get() == row_before


@pytest.mark.parametrize("endpoint", ["operations_patch", "version_create"])
@pytest.mark.parametrize("source_provider", ["vapi", "bland", "retell", "livekit"])
@pytest.mark.parametrize("target_provider", ["eleven_labs", "twilio", "others"])
def test_patch_and_version_create_refuse_leaving_voice_providers(
    auth_client, organization, workspace, endpoint, source_provider, target_provider
):
    stored_key = "AC1234:stored-voice-secret"
    agent, version, row = _seed_unstamped_voice_agent(
        organization, workspace, source_provider, key=stored_key
    )
    row_before = ProviderCredentials.objects.filter(pk=row.pk).values().get()
    key_mode = "masked" if endpoint == "operations_patch" else "omitted"
    payload = _switch_payload(source_provider, target_provider, key_mode, stored_key)

    if endpoint == "operations_patch":
        response = auth_client.patch(
            OPERATIONS_URL.format(agent.pk), payload, format="json"
        )
    else:
        payload["commit_message"] = "Switch provider"
        response = auth_client.post(
            VERSION_CREATE_URL.format(agent.pk), payload, format="json"
        )

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "credential_destination_changed"
    assert agent.versions.count() == 1
    assert agent.active_version.pk == version.pk
    agent.refresh_from_db()
    assert agent.provider == source_provider
    assert ProviderCredentials.objects.filter(pk=row.pk).values().get() == row_before


@pytest.mark.parametrize(
    ("source_provider", "target_provider"),
    [
        ("vapi", "bland"),
        ("bland", "retell"),
        ("retell", "livekit"),
        ("livekit", "vapi"),
    ],
)
@pytest.mark.parametrize("key_mode", ["omitted", "masked", "blank"])
def test_edit_refuses_switching_between_voice_providers_without_key(
    auth_client, organization, workspace, source_provider, target_provider, key_mode
):
    stored_key = "AC1234:stored-voice-secret"
    agent, _version, row = _seed_unstamped_voice_agent(
        organization, workspace, source_provider, key=stored_key
    )
    row_before = ProviderCredentials.objects.filter(pk=row.pk).values().get()
    payload = _switch_payload(source_provider, target_provider, key_mode, stored_key)

    response = auth_client.put(EDIT_URL.format(agent.pk), payload, format="json")

    assert response.status_code == 400, response.content
    assert agent.versions.count() == 1
    agent.refresh_from_db()
    assert agent.provider == source_provider
    assert ProviderCredentials.objects.filter(pk=row.pk).values().get() == row_before


def test_pre_versioned_and_stale_snapshot_voice_agents_refuse_switch(
    auth_client, organization, workspace
):
    pre_version = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="vapi",
        agent_type="voice",
        agent_name="Pre-version vapi",
        description="Initial",
        contact_number="+12025550123",
        inbound=True,
        languages=["en"],
        api_key="pre-version-vapi-secret",
        assistant_id="asst-pre",
    )
    first = auth_client.put(
        EDIT_URL.format(pre_version.pk),
        {"provider": "eleven_labs"},
        format="json",
    )
    assert first.status_code == 400, first.content
    assert first.json()["code"] == "credential_destination_changed"
    pre_version.refresh_from_db()
    assert pre_version.provider == "vapi"
    assert pre_version.api_key == "pre-version-vapi-secret"

    stale = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="vapi",
        agent_type="voice",
        agent_name="Stale snapshot vapi",
        description="Initial",
        contact_number="+12025550123",
        inbound=True,
        languages=["en"],
        api_key="stale-snap-vapi-secret",
    )
    version = stale.create_version("Initial", "v1", status="active")
    version.configuration_snapshot["provider"] = ""
    version.save(update_fields=["configuration_snapshot"])

    second = auth_client.put(
        EDIT_URL.format(stale.pk),
        {"provider": "twilio", "api_key": None},
        format="json",
    )
    assert second.status_code == 400, second.content
    assert second.json()["code"] == "credential_destination_changed"
    stale.refresh_from_db()
    assert stale.provider == "vapi"
    assert stale.api_key == "stale-snap-vapi-secret"


def test_non_storage_switch_refuses_without_fresh_key_and_replaces_with_fresh_key(
    auth_client, organization, workspace
):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="eleven_labs",
        agent_type="voice",
        agent_name="ElevenLabs agent",
        description="Initial",
        contact_number="+12025550123",
        inbound=True,
        languages=["en"],
        api_key="el-original-secret",
        assistant_id="el-agent-1",
    )
    version = agent.create_version("Initial", "v1", status="active")
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="el-agent-1",
        api_key="el-original-secret",
    )

    for payload in (
        {"provider": "twilio"},
        {"provider": "twilio", "api_key": mask_key("el-original-secret")},
        {"provider": "twilio", "api_key": ""},
    ):
        refused = auth_client.put(EDIT_URL.format(agent.pk), payload, format="json")
        assert refused.status_code == 400, refused.content
        assert refused.json()["code"] == "credential_destination_changed"

    replaced = auth_client.put(
        EDIT_URL.format(agent.pk),
        {"provider": "twilio", "api_key": "AC999:fresh-twilio-token"},
        format="json",
    )
    assert replaced.status_code == 200, replaced.content
    agent.refresh_from_db()
    assert agent.provider == "twilio"
    assert agent.api_key == "AC999:fresh-twilio-token"
    stored = ProviderCredentials.objects.get(agent_version=version)
    assert stored.get_api_key() == "AC999:fresh-twilio-token"


def test_keyless_livekit_agent_can_switch_to_others_cleanly(
    auth_client, organization, workspace
):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="livekit",
        agent_type="voice",
        agent_name="Keyless LiveKit",
        description="Initial",
        contact_number="+12025550123",
        inbound=True,
        languages=["en"],
    )
    version = agent.create_version("Initial", "v1", status="active")
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="livekit",
        server_url="wss://empty.example",
        agent_name="dispatch",
        api_key="",
        api_secret="",
    )

    response = auth_client.put(
        EDIT_URL.format(agent.pk),
        {"provider": "others"},
        format="json",
    )

    assert response.status_code == 200, response.content
    agent.refresh_from_db()
    assert agent.provider == "others"
    creds = ProviderCredentials.objects.get(agent_version=version)
    assert creds.provider_type == "vapi"
    assert creds.api_key == ""
    assert creds.api_secret == ""


@pytest.mark.parametrize("source_provider", ["vapi", "bland", "retell", "livekit"])
@pytest.mark.parametrize(
    "target_provider", [ProviderChoices.ELEVEN_LABS, ProviderChoices.TWILIO]
)
def test_switch_with_observability_and_poller_never_sends_old_key(
    auth_client, organization, workspace, source_provider, target_provider
):
    stored_key = "AC1234:stored-voice-secret"
    agent, _version, _row = _seed_unstamped_voice_agent(
        organization, workspace, source_provider, key=stored_key
    )
    before_obs_count = ObservabilityProvider.no_workspace_objects.count()

    # Step 1: Attempting to leave the voice provider and turn on observability fails.
    response = auth_client.put(
        EDIT_URL.format(agent.pk),
        {"provider": target_provider.value, "observability_enabled": True},
        format="json",
    )
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "credential_destination_changed"
    assert ObservabilityProvider.no_workspace_objects.count() == before_obs_count
    agent.refresh_from_db()
    assert agent.provider == source_provider
    assert agent.observability_provider_id is None

    # Step 2: Even if a mismatched observability row exists for the target provider,
    # its poller never sends the secret stored for the original voice provider.
    project = Project.objects.create(
        name=f"Observe {source_provider} to {target_provider}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    obs_provider = ObservabilityProvider.objects.create(
        project=project,
        provider=target_provider,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    AgentDefinition.objects.filter(pk=agent.pk).update(
        observability_provider=obs_provider
    )

    with (
        patch("tracer.services.observability_providers.requests.get") as mock_get,
        patch("tracer.services.observability_providers.requests.post") as mock_post,
    ):
        logs = ObservabilityService.get_call_logs(obs_provider)

    assert logs == []
    mock_get.assert_not_called()
    mock_post.assert_not_called()
