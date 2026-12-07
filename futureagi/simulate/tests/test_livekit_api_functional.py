"""Functional tests for LiveKit listener-token and validate-credentials endpoints (SDK patched)."""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, RunTest, Scenarios
from simulate.models.simulation_phone_number import SimulationPhoneNumber
from simulate.models.test_execution import (
    CallExecution,
    TestExecution as SimulationTestExecution,
)
from simulate.repositories import CallExecutionRepository, PhoneNumberRepository
from simulate.services.voice_call_tokens import mint_call_token, verify_call_token
from tracer.models.observability_provider import ProviderChoices


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="LiveKit Listener Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1231112222",
        inbound=True,
        description="Agent for LiveKit listener functional tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def scenario(db, organization, workspace, agent_definition):
    return Scenarios.objects.create(
        name="LiveKit Listener Test Scenario",
        description="Scenario for LiveKit listener functional tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario):
    rt = RunTest.objects.create(
        name="LiveKit Listener Run Test",
        description="Run for LiveKit listener functional tests",
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def test_execution(db, run_test, agent_definition):
    return SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.RUNNING,
        total_scenarios=1,
        total_calls=1,
        completed_calls=0,
        failed_calls=0,
        agent_definition=agent_definition,
    )


MISSING_CALL_ID = "00000000-0000-4000-8000-0000deadbeef"
SEEDED_CALL_ID = uuid.UUID("00000000-0000-4000-8000-00000000c0de")
SEEDED_ROOM = f"call_{SEEDED_CALL_ID}"


@pytest.fixture
def ongoing_call(db, test_execution, scenario):
    return CallExecution.objects.create(
        id=SEEDED_CALL_ID,
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15550009999",
        status=CallExecution.CallStatus.ONGOING,
        provider_call_data={
            ProviderChoices.LIVEKIT: {"room_name": SEEDED_ROOM},
        },
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestListenerTokenHappyPath:
    URL_TEMPLATE = "/simulate/api/livekit/listener-token/{}/"

    @override_settings(
        LIVEKIT_API_KEY="test-livekit-key",
        LIVEKIT_API_SECRET="test-livekit-secret",
        LIVEKIT_URL="wss://test-livekit.example.com",
    )
    def test_listener_token_happy_path_returns_signed_token(
        self, auth_client, user, ongoing_call
    ):
        expected_jwt = "signed-listener-jwt-value"

        fake_token_instance = MagicMock()
        fake_token_instance.with_identity.return_value = fake_token_instance
        fake_token_instance.with_name.return_value = fake_token_instance
        fake_token_instance.with_grants.return_value = fake_token_instance
        fake_token_instance.to_jwt.return_value = expected_jwt

        access_token_cls = MagicMock(return_value=fake_token_instance)
        video_grants_cls = MagicMock()

        with (
            patch("livekit.api.AccessToken", access_token_cls),
            patch("livekit.api.VideoGrants", video_grants_cls),
        ):
            response = auth_client.get(self.URL_TEMPLATE.format(ongoing_call.id))

        assert response.status_code == 200
        body = response.json()
        assert body["status"] is True
        result = body["result"]
        assert result["token"] == expected_jwt
        assert result["room_name"] == SEEDED_ROOM
        assert result["url"] == "wss://test-livekit.example.com"

        # SDK constructed with configured server credentials.
        access_token_cls.assert_called_once_with(
            "test-livekit-key", "test-livekit-secret"
        )
        # Grants bound to the seeded room, listener-only permissions.
        video_grants_cls.assert_called_once()
        grant_kwargs = video_grants_cls.call_args.kwargs
        assert grant_kwargs["room"] == SEEDED_ROOM
        assert grant_kwargs["room_join"] is True
        assert grant_kwargs["can_subscribe"] is True
        assert grant_kwargs["can_publish"] is False
        assert grant_kwargs["can_publish_data"] is False
        # Identity encodes the requesting user id so LiveKit can distinguish
        # concurrent listeners.
        identity_arg = fake_token_instance.with_identity.call_args.args[0]
        assert str(user.id) in identity_arg

    @override_settings(
        LIVEKIT_API_KEY="test-livekit-key",
        LIVEKIT_API_SECRET="test-livekit-secret",
        LIVEKIT_URL="wss://test-livekit.example.com",
    )
    @pytest.mark.parametrize(
        ("stored_room", "provider_call_id"),
        [
            ("call_another_room", None),
            # A SIP room the call is not bound to as its provider call id.
            ("sip__+15550009999_a1b2", "sip__+15550009999_other"),
            ("sip__+15550009999_a1b2", None),
        ],
    )
    def test_listener_token_refuses_a_room_other_than_the_calls_own(
        self, auth_client, ongoing_call, stored_room, provider_call_id
    ):
        ongoing_call.provider_call_data = {
            ProviderChoices.LIVEKIT: {"room_name": stored_room},
        }
        ongoing_call.service_provider_call_id = provider_call_id
        ongoing_call.save(
            update_fields=["provider_call_data", "service_provider_call_id"]
        )
        access_token_cls = MagicMock()

        with patch("livekit.api.AccessToken", access_token_cls):
            response = auth_client.get(self.URL_TEMPLATE.format(ongoing_call.id))

        # Refused for its room, not for anything else about the call.
        message = response.json()["message"]
        assert response.status_code == 400
        assert message == "Live listening is not available for this call"
        access_token_cls.assert_not_called()

    @override_settings(
        LIVEKIT_API_KEY="test-livekit-key",
        LIVEKIT_API_SECRET="test-livekit-secret",
        LIVEKIT_URL="wss://test-livekit.example.com",
    )
    def test_listener_token_follows_the_sip_room_the_call_is_bound_to(
        self, auth_client, ongoing_call
    ):
        sip_room = "sip__+15550009999_a1b2"
        ongoing_call.provider_call_data = {
            ProviderChoices.LIVEKIT: {"room_name": sip_room},
        }
        ongoing_call.service_provider_call_id = sip_room
        ongoing_call.save(
            update_fields=["provider_call_data", "service_provider_call_id"]
        )
        access_token_cls = MagicMock()
        access_token_cls.return_value.to_jwt.return_value = "signed-listener-jwt"
        video_grants_cls = MagicMock()

        with (
            patch("livekit.api.AccessToken", access_token_cls),
            patch("livekit.api.VideoGrants", video_grants_cls),
        ):
            response = auth_client.get(self.URL_TEMPLATE.format(ongoing_call.id))

        assert response.status_code == 200
        assert response.json()["result"]["room_name"] == sip_room
        video_grants_cls.assert_called_once()
        assert video_grants_cls.call_args.kwargs["room"] == sip_room

    @override_settings(
        LIVEKIT_API_KEY="test-livekit-key",
        LIVEKIT_API_SECRET="test-livekit-secret",
        LIVEKIT_URL="wss://test-livekit.example.com",
    )
    def test_listener_token_missing_call_returns_404(self, auth_client):
        """Unknown call_id returns 404 with the platform error envelope."""
        unknown_call_id = "00000000-0000-4000-8000-0000deadbeef"

        response = auth_client.get(self.URL_TEMPLATE.format(unknown_call_id))

        assert response.status_code == 404
        body = response.json()
        assert body["status"] is False
        assert "not found" in body["message"].lower()

    def _hidden(self, auth_client, call_id):
        """The answer for a call, and for one that does not exist."""
        access_token_cls = MagicMock()
        with patch("livekit.api.AccessToken", access_token_cls):
            response = auth_client.get(self.URL_TEMPLATE.format(call_id))
            missing = auth_client.get(self.URL_TEMPLATE.format(MISSING_CALL_ID))
        access_token_cls.assert_not_called()
        return response, missing

    @override_settings(
        LIVEKIT_API_KEY="test-livekit-key",
        LIVEKIT_API_SECRET="test-livekit-secret",
        LIVEKIT_URL="wss://test-livekit.example.com",
    )
    def test_listener_token_hides_a_call_in_another_workspace(
        self, auth_client, user, organization, ongoing_call
    ):
        other = Workspace.objects.create(
            name="Other", organization=organization, created_by=user
        )
        auth_client.set_workspace(other)

        response, missing = self._hidden(auth_client, ongoing_call.id)

        assert response.status_code == 404
        assert response.json() == missing.json()

    @override_settings(
        LIVEKIT_API_KEY="test-livekit-key",
        LIVEKIT_API_SECRET="test-livekit-secret",
        LIVEKIT_URL="wss://test-livekit.example.com",
    )
    def test_listener_token_hides_a_call_of_another_organization(
        self, auth_client, run_test, ongoing_call
    ):
        run_test.organization = Organization.objects.create(name="Other Org")
        run_test.save(update_fields=["organization"])

        response, missing = self._hidden(auth_client, ongoing_call.id)

        assert response.status_code == 404
        assert response.json() == missing.json()


@pytest.mark.integration
@pytest.mark.django_db
class TestCallTokenAgainstTheDatabase:
    """The call binding join and a call token on a real call row."""

    PATH = "/simulate/api/livekit/call-execution/{}/"

    def test_the_binding_reads_the_owner_and_what_dispatch_stored(
        self, ongoing_call, organization
    ):
        ongoing_call.service_provider_call_id = SEEDED_ROOM
        ongoing_call.provider_call_data = {
            ProviderChoices.LIVEKIT: {"room_name": SEEDED_ROOM, "workflow_id": "wf-1"},
        }
        ongoing_call.save(
            update_fields=["service_provider_call_id", "provider_call_data"]
        )

        binding = async_to_sync(CallExecutionRepository.get_call_binding)(
            ongoing_call.id
        )

        assert binding.organization_id == str(organization.id)
        assert binding.workflow_id == "wf-1"
        assert binding.provider_call_data["livekit"]["room_name"] == SEEDED_ROOM
        assert binding.service_provider_call_id == SEEDED_ROOM

    def test_a_room_is_bound_elsewhere_when_another_call_holds_it(
        self, ongoing_call, test_execution, scenario
    ):
        holder = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+15550008888",
            status=CallExecution.CallStatus.ONGOING,
            service_provider_call_id="sip__held_by_id",
            provider_call_data={
                ProviderChoices.LIVEKIT: {"room_name": "sip__held_by_room"},
            },
        )
        bound = async_to_sync(CallExecutionRepository.room_bound_to_another_call)

        assert bound(str(ongoing_call.id), "sip__held_by_id") is True
        assert bound(str(ongoing_call.id), "sip__held_by_room") is True
        assert bound(str(holder.id), "sip__held_by_id") is False
        assert bound(str(ongoing_call.id), "sip__free") is False

    @override_settings(
        VOICE_CALL_TOKEN_KEY="test-voice-call-token-key",
        VOICE_INTERNAL_LEGACY_SECRET=False,
    )
    def test_a_call_token_does_not_overwrite_a_bound_provider_call_id(
        self, client, ongoing_call, organization
    ):
        ongoing_call.service_provider_call_id = "sip__bound_first"
        ongoing_call.save(update_fields=["service_provider_call_id"])
        token = mint_call_token(ongoing_call.id, organization.id, 600)

        response = client.patch(
            self.PATH.format(ongoing_call.id),
            data=json.dumps({"service_provider_call_id": SEEDED_ROOM}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == 403
        ongoing_call.refresh_from_db()
        assert ongoing_call.service_provider_call_id == "sip__bound_first"

    @pytest.mark.parametrize(
        "call_id", ["00000000-0000-4000-8000-0000deadbeef", "not-a-uuid"]
    )
    def test_the_binding_is_none_for_an_unknown_call(self, db, call_id):
        get_binding = async_to_sync(CallExecutionRepository.get_call_binding)

        assert get_binding(call_id) is None

    @override_settings(
        VOICE_CALL_TOKEN_KEY="test-voice-call-token-key",
        VOICE_INTERNAL_LEGACY_SECRET=False,
    )
    def test_a_call_token_updates_its_own_call(
        self, client, ongoing_call, organization
    ):
        token = mint_call_token(ongoing_call.id, organization.id, 600)

        response = client.patch(
            self.PATH.format(ongoing_call.id),
            data=json.dumps({"ended_reason": "call_completed"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == 200
        ongoing_call.refresh_from_db()
        assert ongoing_call.ended_reason == "call_completed"

    @override_settings(
        VOICE_CALL_TOKEN_KEY="test-voice-call-token-key",
        VOICE_INTERNAL_LEGACY_SECRET=False,
    )
    def test_a_call_token_from_another_organization_is_refused(
        self, client, ongoing_call
    ):
        token = mint_call_token(ongoing_call.id, uuid.uuid4(), 600)

        response = client.patch(
            self.PATH.format(ongoing_call.id),
            data=json.dumps({"ended_reason": "call_completed"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == 403
        ongoing_call.refresh_from_db()
        assert ongoing_call.ended_reason != "call_completed"


RESOLUTION_SECRET = "test-internal-secret"


@pytest.mark.integration
@pytest.mark.django_db
class TestPhoneResolutionAgainstTheDatabase:
    """Phone resolution on real number and call rows. The legacy setting is
    off: it governs the call routes only."""

    NUMBER = "+15550001111"
    OTHER_NUMBER = "+15550003333"
    PATH = "/simulate/api/livekit/phone-resolution/{}/"

    @pytest.fixture(autouse=True)
    def _worker_settings(self, settings):
        settings.INTERNAL_API_SECRET = RESOLUTION_SECRET
        settings.VOICE_CALL_TOKEN_KEY = "test-voice-call-token-key"
        settings.VOICE_INTERNAL_LEGACY_SECRET = False

    def _number(self, status, call=None, number=NUMBER):
        return SimulationPhoneNumber.objects.create(
            phone_number=number,
            provider_phone_id=f"phone-resolution-{number}",
            status=status,
            current_call_execution=call,
        )

    def _resolve(self, client, number=NUMBER):
        return client.get(
            self.PATH.format(number),
            HTTP_AUTHORIZATION=f"Bearer {RESOLUTION_SECRET}",
        )

    @pytest.fixture
    def other_call(self, test_execution, scenario):
        return CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number=self.OTHER_NUMBER,
            status=CallExecution.CallStatus.ONGOING,
            provider_call_data={
                ProviderChoices.LIVEKIT: {"workflow_id": "wf-other-call"},
            },
        )

    @pytest.mark.parametrize("requested", ["seeded", "other"])
    def test_each_in_use_number_answers_with_its_own_calls_token(
        self, client, ongoing_call, other_call, organization, requested
    ):
        self._number(SimulationPhoneNumber.PhoneStatus.IN_USE, ongoing_call)
        self._number(
            SimulationPhoneNumber.PhoneStatus.IN_USE,
            other_call,
            number=self.OTHER_NUMBER,
        )
        number, call, workflow = {
            # The seeded call stores no workflow, so its token names none.
            "seeded": (self.NUMBER, ongoing_call, ""),
            "other": (self.OTHER_NUMBER, other_call, "wf-other-call"),
        }[requested]

        response = self._resolve(client, number)

        assert response.status_code == 200
        body = response.json()
        assert body["call_id"] == str(call.id)
        assert verify_call_token(body["call_token"]) == (
            str(call.id),
            str(organization.id),
            workflow,
        )

    def test_a_number_not_in_use_answers_404_without_a_token(
        self, client, ongoing_call
    ):
        self._number(SimulationPhoneNumber.PhoneStatus.IDLE, ongoing_call)

        response = self._resolve(client)

        assert response.status_code == 404
        assert "call_token" not in response.json()

    def test_the_numbers_a_call_holds_are_its_in_use_numbers(self, ongoing_call):
        self._number(SimulationPhoneNumber.PhoneStatus.IN_USE, ongoing_call)
        SimulationPhoneNumber.objects.create(
            phone_number="+15550002222",
            provider_phone_id="phone-resolution-idle",
            status=SimulationPhoneNumber.PhoneStatus.IDLE,
            current_call_execution=ongoing_call,
        )
        numbers_in_use_by = async_to_sync(PhoneNumberRepository.numbers_in_use_by)

        assert numbers_in_use_by(str(ongoing_call.id)) == [self.NUMBER]
        assert numbers_in_use_by(str(uuid.uuid4())) == []
        assert numbers_in_use_by("not-a-uuid") == []

    def test_an_in_use_number_without_a_call_answers_404_without_a_token(self, client):
        self._number(SimulationPhoneNumber.PhoneStatus.IN_USE)

        response = self._resolve(client)

        assert response.status_code == 404
        assert "call_token" not in response.json()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestValidateCredentials:
    URL = "/simulate/api/livekit/validate-credentials/"

    def _payload(self, **overrides):
        base = {
            "livekit_url": "wss://customer.example.livekit.cloud",
            "api_key": "APIcustomer-key",
            "api_secret": "customer-plaintext-secret-32chars",
        }
        base.update(overrides)
        return base

    def test_validate_credentials_valid_returns_ok(self, auth_client):
        create_room = AsyncMock()
        delete_room = AsyncMock()
        aclose = AsyncMock()

        fake_lk_api = MagicMock()
        fake_lk_api.room.create_room = create_room
        fake_lk_api.room.delete_room = delete_room
        fake_lk_api.aclose = aclose

        livekit_api_cls = MagicMock(return_value=fake_lk_api)

        with patch("livekit.api.LiveKitAPI", livekit_api_cls):
            response = auth_client.post(self.URL, self._payload(), format="json")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] is True
        assert body["result"] == {"valid": True}

        # SDK constructed with the wss->https rewrite and the customer creds
        # verbatim.
        init_kwargs = livekit_api_cls.call_args.kwargs
        assert init_kwargs["url"].startswith("https://")
        assert init_kwargs["api_key"] == "APIcustomer-key"
        assert init_kwargs["api_secret"] == "customer-plaintext-secret-32chars"

        create_room.assert_awaited_once()
        create_req = create_room.await_args.args[0]
        probe_room_name = create_req.name
        assert probe_room_name.startswith("_validate_creds_")

        delete_room.assert_awaited_once()
        delete_req = delete_room.await_args.args[0]
        # The same temp room the probe created must be torn down so no live
        # session is left behind on the customer's LiveKit server.
        assert delete_req.room == probe_room_name

        aclose.assert_awaited_once()

    def test_validate_credentials_invalid_returns_error(self, auth_client):
        create_room = AsyncMock(side_effect=RuntimeError("401 unauthorized"))
        delete_room = AsyncMock()
        aclose = AsyncMock()

        fake_lk_api = MagicMock()
        fake_lk_api.room.create_room = create_room
        fake_lk_api.room.delete_room = delete_room
        fake_lk_api.aclose = aclose

        livekit_api_cls = MagicMock(return_value=fake_lk_api)

        with patch("livekit.api.LiveKitAPI", livekit_api_cls):
            response = auth_client.post(self.URL, self._payload(), format="json")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] is True
        result = body["result"]
        assert result["valid"] is False
        assert "401 unauthorized" in result["error"]

        # Even on failure the view still calls aclose so the SDK does not
        # leak a client session.
        aclose.assert_awaited_once()
