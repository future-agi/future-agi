"""Defense-in-depth tests: observability pollers never send another provider's key."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest

from simulate.models import AgentDefinition, ProviderCredentials
from simulate.services.agent_definition import VapiConfigurationError
from simulate.services.voice_binding import MARKER
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.services.observability_providers import (
    ObservabilityService,
    RetellConfigurationError,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(autouse=True)
def reentry_off(settings):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False


def _attach_agent(
    observe_project,
    *,
    obs_provider_choice: str,
    agent_provider: str,
    api_key: str = "AC1234:foreign-secret-key",
    assistant_id: str = "asst-1",
):
    obs_provider = ObservabilityProvider.objects.create(
        project=observe_project,
        provider=obs_provider_choice,
        enabled=True,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
    )
    agent = AgentDefinition.objects.create(
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        observability_provider=obs_provider,
        agent_name=f"Agent {agent_provider}",
        agent_type="voice",
        inbound=True,
        description="Poller test agent",
        provider=agent_provider,
        api_key=api_key,
        assistant_id=assistant_id,
    )
    return obs_provider, agent


@pytest.mark.parametrize(
    ("obs_choice", "agent_provider"),
    [
        (ProviderChoices.ELEVEN_LABS, "vapi"),
        (ProviderChoices.ELEVEN_LABS, "bland"),
        (ProviderChoices.ELEVEN_LABS, "retell"),
        (ProviderChoices.ELEVEN_LABS, "livekit"),
        (ProviderChoices.ELEVEN_LABS, "livekit_bridge"),
        (ProviderChoices.TWILIO, "vapi"),
        (ProviderChoices.TWILIO, "bland"),
        (ProviderChoices.TWILIO, "retell"),
        (ProviderChoices.TWILIO, "livekit"),
        (ProviderChoices.BLAND, "vapi"),
        (ProviderChoices.BLAND, "retell"),
        (ProviderChoices.BLAND, "livekit"),
        (ProviderChoices.BLAND, "eleven_labs"),
    ],
)
def test_pull_poller_refuses_key_belonging_to_another_provider(
    observe_project, obs_choice, agent_provider
):
    obs_provider, _agent = _attach_agent(
        observe_project,
        obs_provider_choice=obs_choice,
        agent_provider=agent_provider,
    )

    with (
        patch("tracer.services.observability_providers.requests.get") as mock_get,
        patch("tracer.services.observability_providers.requests.post") as mock_post,
    ):
        assert ObservabilityService.get_call_logs(obs_provider) == []
        if obs_choice == ProviderChoices.ELEVEN_LABS:
            details = ObservabilityService._fetch_eleven_labs_conversation_details(
                obs_provider, "conv-1"
            )
            assert details is None

    mock_get.assert_not_called()
    mock_post.assert_not_called()


@pytest.mark.parametrize(
    "corruption",
    [
        "snapshot_mismatch",
        "binding_mismatch",
        "foreign_retell_row",
        "foreign_livekit_row",
        "legacy_retell_row",
    ],
)
def test_poller_refuses_stale_snapshot_binding_or_foreign_credentials(
    observe_project, corruption
):
    obs_provider, agent = _attach_agent(
        observe_project,
        obs_provider_choice=ProviderChoices.ELEVEN_LABS,
        agent_provider="eleven_labs",
        api_key="AC1234:leftover-secret-key",
    )
    version = agent.create_version("Initial", "v1", status="active")
    if corruption == "snapshot_mismatch":
        version.configuration_snapshot["provider"] = "vapi"
        version.save(update_fields=["configuration_snapshot"])
    elif corruption == "binding_mismatch":
        version.configuration_snapshot[MARKER] = {"format": 1, "provider": "bland"}
        version.save(update_fields=["configuration_snapshot"])
    elif corruption == "foreign_retell_row":
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type="retell",
            api_key="retell-secret",
            assistant_id="retell-asst",
        )
    elif corruption == "foreign_livekit_row":
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type="livekit",
            api_key="lk-key",
            api_secret="lk-secret",
        )
    elif corruption == "legacy_retell_row":
        ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type="retell",
            api_key="retell-legacy-secret",
        )

    with patch("tracer.services.observability_providers.requests.get") as mock_get:
        assert ObservabilityService.get_call_logs(obs_provider) == []

    mock_get.assert_not_called()


@pytest.mark.parametrize(
    "agent_provider", ["bland", "retell", "livekit", "eleven_labs"]
)
def test_vapi_poller_refuses_foreign_provider_agent(observe_project, agent_provider):
    obs_provider, _agent = _attach_agent(
        observe_project,
        obs_provider_choice=ProviderChoices.VAPI,
        agent_provider=agent_provider,
    )

    with (
        patch("tracer.services.observability_providers.requests.get") as mock_get,
        pytest.raises(VapiConfigurationError),
    ):
        ObservabilityService.get_call_logs(obs_provider)

    mock_get.assert_not_called()


@pytest.mark.parametrize("agent_provider", ["vapi", "bland", "livekit", "eleven_labs"])
def test_retell_poller_refuses_foreign_provider_agent(observe_project, agent_provider):
    obs_provider, _agent = _attach_agent(
        observe_project,
        obs_provider_choice=ProviderChoices.RETELL,
        agent_provider=agent_provider,
    )
    end = datetime(2026, 9, 3, 12, 0, 0, tzinfo=UTC)

    with (
        patch("tracer.services.observability_providers.requests.post") as mock_post,
        pytest.raises(RetellConfigurationError),
    ):
        ObservabilityService.fetch_retell_page(obs_provider, None, end)

    mock_post.assert_not_called()


@pytest.mark.parametrize(
    ("obs_choice", "api_key", "payload", "expected_auth"),
    [
        (
            ProviderChoices.ELEVEN_LABS,
            "el-valid-key",
            {"conversations": []},
            {"headers": {"xi-api-key": "el-valid-key"}},
        ),
        (
            ProviderChoices.BLAND,
            "bland-valid-key",
            {"calls": []},
            {"headers": {"authorization": "bland-valid-key"}},
        ),
        (
            ProviderChoices.TWILIO,
            "AC999:twilio-token",
            {"calls": []},
            {"auth": ("AC999", "twilio-token")},
        ),
    ],
)
def test_matching_provider_pollers_still_send_their_own_key(
    observe_project, obs_choice, api_key, payload, expected_auth
):
    obs_provider, agent = _attach_agent(
        observe_project,
        obs_provider_choice=obs_choice,
        agent_provider=obs_choice.value,
        api_key=api_key,
    )
    version = agent.create_version("Initial", "v1", status="active")
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        api_key=api_key,
        assistant_id="asst-1",
    )
    mock_resp = Mock()
    mock_resp.json.return_value = payload
    mock_resp.raise_for_status = Mock()

    with patch(
        "tracer.services.observability_providers.requests.get",
        return_value=mock_resp,
    ) as mock_get:
        assert ObservabilityService.get_call_logs(obs_provider) == []

    mock_get.assert_called_once()
    for kwarg, expected in expected_auth.items():
        assert mock_get.call_args.kwargs[kwarg] == expected
