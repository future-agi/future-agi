"""Functional tests for LiveKit listener-token and validate-credentials endpoints (SDK patched)."""

import io
import json
import socket
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import jwt
import pytest
import urllib3
from asgiref.sync import async_to_sync
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, RunTest, Scenarios
from simulate.models.simulation_phone_number import SimulationPhoneNumber
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimulationTestExecution
from simulate.repositories import CallExecutionRepository, PhoneNumberRepository
from simulate.services.harness_credential_probes import (
    LIVEKIT_CHECK_FAILED_MESSAGE,
    LIVEKIT_MAX_RESPONSE_BYTES,
    LIVEKIT_URL_REFUSED_MESSAGE,
)
from simulate.services.voice_call_tokens import mint_call_token, verify_call_token
from simulate.views.livekit_api import (
    LIVEKIT_CLEANUP_RESERVE_SECONDS,
    LIVEKIT_VALIDATION_SECONDS,
)
from tfc.utils import ssrf_guard
from tracer.models.observability_provider import ProviderChoices

_real_getaddrinfo = socket.getaddrinfo
_FAKE_ADDRESSES = {
    "customer.example.livekit.cloud": "93.184.215.14",
    "rebind.example.com": "10.0.0.5",
    "metadata.google.internal.": "93.184.215.14",
    "localhost": "127.0.0.1",
}


def _resolve(host, *args, **kwargs):
    if host == "missing.example.invalid":
        raise socket.gaierror(socket.EAI_NONAME, "no such host")
    address = _FAKE_ADDRESSES.get(host)
    if address is None:
        return _real_getaddrinfo(host, *args, **kwargs)
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]


@pytest.fixture
def fake_dns():
    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", _resolve):
        yield


@pytest.fixture
def livekit_server(fake_dns):
    """A LiveKit server faked under the pinned fetch's connection pool.

    The real lookup, address check and pinned pool run; only the pool's
    request is faked, so nothing goes on the wire. Every request is recorded
    in ``sent`` with the address its pool connects to, its URL as the
    ``Host`` header names it, the pool and the deadline its connections
    carry. ``on_send`` is called with each Twirp method before it answers.
    A Twirp method answers 200 with ``{}`` unless ``answers`` names a status
    and headers for it, or ``bodies`` a body; redirect handling and body
    reads stay with the pinned fetch itself.
    """
    server = SimpleNamespace(sent=[], answers={}, bodies={}, on_send=Mock())

    def request(
        pool: urllib3.HTTPConnectionPool, method: str, path: str, **kwargs: Any
    ) -> urllib3.HTTPResponse:
        assert method == "POST"
        headers = kwargs["headers"]
        server.sent.append(
            SimpleNamespace(
                address=(pool.host, pool.port),
                url=f"{pool.scheme}://{headers['Host']}{path}",
                headers=headers,
                pool=pool,
                body=kwargs.get("body"),
                deadline=pool.conn_kw.get("deadline"),
            )
        )
        twirp_method = path.rsplit("/", 1)[-1]
        server.on_send(twirp_method)
        status, answer_headers = server.answers.get(
            twirp_method, (200, {"Content-Type": "application/json"})
        )
        return urllib3.HTTPResponse(
            status=status,
            headers=answer_headers,
            body=server.bodies.get(twirp_method) or io.BytesIO(b"{}"),
            preload_content=False,
        )

    with patch.object(urllib3.HTTPConnectionPool, "request", request):
        yield server


def _sent_methods(server):
    return [request.url.rsplit("/", 1)[-1] for request in server.sent]


class _CountingBody(io.BytesIO):
    """A body that records how many of its bytes were read."""

    def __init__(self, content):
        super().__init__(content)
        self.consumed = 0

    def read(self, *args):
        data = super().read(*args)
        self.consumed += len(data)
        return data

    def read1(self, *args):
        data = super().read1(*args)
        self.consumed += len(data)
        return data


class _DroppedBody(io.BytesIO):
    """A body whose connection drops before any of it arrives."""

    def read(self, *args):
        raise ConnectionResetError("connection dropped")

    read1 = read


class _StalledBody(io.BytesIO):
    """A body that does not arrive before the read timeout."""

    def read(self, *args):
        raise TimeoutError("timed out")

    read1 = read


# A 200 answer whose body cannot be read, as (headers, body factory).
_UNREADABLE_ANSWERS = {
    "dropped": ({}, _DroppedBody),
    "stalled": ({}, _StalledBody),
    "undecodable": (
        {"Content-Encoding": "gzip"},
        lambda: io.BytesIO(b"not gzip data"),
    ),
}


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


@pytest.fixture
def other_workspace_client(db, organization, user):
    """A member of a second workspace in the same organisation, signed in there."""
    import uuid

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from conftest import WorkspaceAwareAPIClient
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    other_workspace = Workspace.objects.create(
        name="Other listener workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    member = User.objects.create_user(
        email=f"listener-other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other workspace member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=other_workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(other_workspace)
    yield client
    client.stop_workspace_injection()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestListenerTokenWorkspaceScope:
    URL_TEMPLATE = "/simulate/api/livekit/listener-token/{}/"

    @override_settings(
        LIVEKIT_API_KEY="test-livekit-key",
        LIVEKIT_API_SECRET="test-livekit-secret",
        LIVEKIT_URL="wss://test-livekit.example.com",
    )
    def test_listener_token_for_call_in_another_workspace_returns_404(
        self, other_workspace_client, ongoing_call
    ):
        """An ongoing call whose run is in another workspace of the same
        organisation is not found, and no token is issued."""
        access_token_cls = MagicMock()
        video_grants_cls = MagicMock()

        # The client clears the thread-local workspace before the request and
        # sets the other workspace while it runs. CallExecution has no
        # workspace field, so its manager does not hide the row: a 404 here
        # comes from the view's own workspace filter.
        with (
            patch("livekit.api.AccessToken", access_token_cls),
            patch("livekit.api.VideoGrants", video_grants_cls),
        ):
            response = other_workspace_client.get(
                self.URL_TEMPLATE.format(ongoing_call.id)
            )

        assert response.status_code == 404
        body = response.json()
        assert body["status"] is False
        assert "not found" in body["message"].lower()
        assert "token" not in body
        assert "token" not in (body.get("result") or {})
        access_token_cls.assert_not_called()
        video_grants_cls.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestValidateCredentials:
    URL = "/simulate/api/livekit/validate-credentials/"
    CHECKED_BASE = "https://customer.example.livekit.cloud"
    CHECKED_ADDRESS = (_FAKE_ADDRESSES["customer.example.livekit.cloud"], 443)

    def _payload(self, **overrides):
        base = {
            "livekit_url": "wss://customer.example.livekit.cloud",
            "api_key": "APIcustomer-key",
            "api_secret": "customer-plaintext-secret-32chars",
        }
        base.update(overrides)
        return base

    def _result(self, response):
        assert response.status_code == 200
        body = response.json()
        assert body["status"] is True
        return body["result"]

    def test_validate_credentials_valid_returns_ok(
        self, auth_client, fake_dns, livekit_server
    ):
        response = auth_client.post(self.URL, self._payload(), format="json")

        assert self._result(response) == {"valid": True}
        assert _sent_methods(livekit_server) == ["CreateRoom", "DeleteRoom"]
        create, delete = livekit_server.sent
        # The wss URL is called over https at the same host, and the connection
        # goes to the address checked for that host.
        create_url = f"{self.CHECKED_BASE}/twirp/livekit.RoomService/CreateRoom"
        assert create.url == create_url
        assert create.address == self.CHECKED_ADDRESS
        # The token carries the customer's key and is signed with their secret.
        token = create.headers["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(
            token, "customer-plaintext-secret-32chars", algorithms=["HS256"]
        )
        assert claims["iss"] == "APIcustomer-key"
        room_name = json.loads(create.body)["name"]
        assert room_name.startswith("_validate_creds_")
        # The same temporary room is deleted so no session is left behind.
        assert json.loads(delete.body) == {"room": room_name}

    @pytest.mark.parametrize("suffix", ["", "."])
    def test_international_hostname_has_one_identity_on_the_direct_route(
        self, auth_client, livekit_server, monkeypatch, tmp_path, suffix
    ):
        tls_name = "xn--bcher-kva.example.invalid"
        name = tls_name + suffix
        address = "1.1.1.1"
        # The check connects straight to the checked address and trusts the
        # configured CA store, as the preflight probes do, whatever the
        # environment's proxy setting is.
        deployment_bundle = str(tmp_path / "deployment.pem")
        monkeypatch.setenv("SSL_CERT_FILE", deployment_bundle)
        monkeypatch.setenv("https_proxy", "http://proxy.example.invalid:3128")
        monkeypatch.setenv("no_proxy", "other.example.invalid")
        answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]
        with patch.object(socket, "getaddrinfo", return_value=answers) as lookup:
            response = auth_client.post(
                self.URL,
                self._payload(livekit_url=f"wss://bücher.example.invalid{suffix}"),
                format="json",
            )

        assert self._result(response) == {"valid": True}
        assert _sent_methods(livekit_server) == ["CreateRoom", "DeleteRoom"]
        assert [call.args for call in lookup.call_args_list] == [(name, None)] * 2
        for request in livekit_server.sent:
            pool = request.pool
            assert (pool.host, pool.port) == (address, 443)
            assert request.headers["Host"] == name
            assert pool.conn_kw["server_hostname"] == pool.assert_hostname == tls_name
            assert pool.cert_reqs == "CERT_REQUIRED"
            assert pool.ca_certs == deployment_bundle
            assert pool.proxy is None

    @pytest.mark.parametrize("status", [401, 403, 429, 502])
    def test_validate_credentials_invalid_returns_error(
        self, auth_client, fake_dns, livekit_server, status
    ):
        livekit_server.answers["CreateRoom"] = (status, {})

        response = auth_client.post(self.URL, self._payload(), format="json")

        result = self._result(response)
        assert result["valid"] is False
        # The client gets fixed text, not the text of the raised error.
        assert result["error"] == LIVEKIT_CHECK_FAILED_MESSAGE
        assert _sent_methods(livekit_server) == ["CreateRoom"]

    @pytest.mark.parametrize(
        "error",
        [TimeoutError(), urllib3.exceptions.ProtocolError("connection refused")],
    )
    def test_validate_credentials_network_failure(
        self, auth_client, fake_dns, livekit_server, error
    ):
        livekit_server.on_send.side_effect = error

        response = auth_client.post(self.URL, self._payload(), format="json")

        assert self._result(response) == {
            "valid": False,
            "error": LIVEKIT_CHECK_FAILED_MESSAGE,
        }
        assert _sent_methods(livekit_server) == ["CreateRoom"]

    @pytest.mark.parametrize("past_deadline", [False, True])
    def test_room_cleanup_uses_only_the_remaining_budget(
        self, auth_client, fake_dns, livekit_server, past_deadline
    ):
        clock = Mock(return_value=100.0)
        end = clock.return_value + LIVEKIT_VALIDATION_SECONDS
        work_end = end - LIVEKIT_CLEANUP_RESERVE_SECONDS
        assert clock.return_value < work_end < end <= clock.return_value + 12

        def spend_budget(method: str) -> None:
            if method == "CreateDispatch":
                clock.return_value = end if past_deadline else work_end

        livekit_server.on_send.side_effect = spend_budget
        with (
            patch.object(
                ssrf_guard,
                "_resolve_before_deadline",
                wraps=ssrf_guard._resolve_before_deadline,
            ) as lookup,
            patch("simulate.views.livekit_api.time", monotonic=clock),
            patch("tfc.utils.ssrf_guard._monotonic", clock),
        ):
            response = auth_client.post(
                self.URL, self._payload(agent_name="support-agent"), format="json"
            )

        result = self._result(response)
        assert result["valid"] is False
        assert result["error"].startswith("dispatch_timeout:")
        methods = ["CreateRoom", "CreateDispatch"]
        deadlines = [work_end, work_end]
        if not past_deadline:
            methods.append("DeleteRoom")
            deadlines.append(end)
        assert _sent_methods(livekit_server) == methods
        assert [request.deadline for request in livekit_server.sent] == deadlines
        assert [call.args[1] for call in lookup.call_args_list] == deadlines

    @pytest.mark.parametrize(
        ("status", "location"),
        [
            (301, "http://10.0.0.5:8080/any/path"),
            (302, "http://127.0.0.1:6379/"),
            (307, "http://10.0.0.5:8080/any/path"),
            (308, "https://customer.example.livekit.cloud/elsewhere"),
        ],
    )
    def test_validate_credentials_does_not_follow_a_redirect(
        self, auth_client, fake_dns, livekit_server, status, location
    ):
        livekit_server.answers["CreateRoom"] = (status, {"Location": location})

        response = auth_client.post(self.URL, self._payload(), format="json")

        assert self._result(response) == {
            "valid": False,
            "error": LIVEKIT_CHECK_FAILED_MESSAGE,
        }
        # One request, to the checked host; the redirect target is never called.
        assert [request.url for request in livekit_server.sent] == [
            f"{self.CHECKED_BASE}/twirp/livekit.RoomService/CreateRoom"
        ]

    def test_validate_credentials_fails_when_the_dispatch_redirects(
        self, auth_client, fake_dns, livekit_server
    ):
        livekit_server.answers["CreateDispatch"] = (
            307,
            {"Location": "http://10.0.0.5:8080/any/path"},
        )

        response = auth_client.post(
            self.URL, self._payload(agent_name="support-agent"), format="json"
        )

        assert self._result(response) == {
            "valid": False,
            "error": LIVEKIT_CHECK_FAILED_MESSAGE,
        }
        assert _sent_methods(livekit_server) == [
            "CreateRoom",
            "CreateDispatch",
            "DeleteRoom",
        ]
        # The room is still deleted on the checked host; nothing goes elsewhere.
        assert all(
            request.url.startswith(f"{self.CHECKED_BASE}/twirp/")
            for request in livekit_server.sent
        )

    def test_validate_credentials_reports_an_agent_the_server_does_not_know(
        self, auth_client, fake_dns, livekit_server
    ):
        livekit_server.answers["CreateDispatch"] = (404, {})

        response = auth_client.post(
            self.URL, self._payload(agent_name="support-agent"), format="json"
        )

        result = self._result(response)
        assert result["valid"] is False
        assert result["error"].startswith("agent_not_found:")
        assert "support-agent" in result["error"]
        assert _sent_methods(livekit_server) == [
            "CreateRoom",
            "CreateDispatch",
            "DeleteRoom",
        ]

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_validate_credentials_fails_when_dispatch_permission_is_denied(
        self, auth_client, fake_dns, livekit_server, status_code
    ):
        livekit_server.answers["CreateDispatch"] = (status_code, {})

        response = auth_client.post(
            self.URL, self._payload(agent_name="support-agent"), format="json"
        )

        result = self._result(response)
        assert result["valid"] is False
        assert result["error"].startswith("dispatch_permission_denied:")
        assert "support-agent" in result["error"]
        assert _sent_methods(livekit_server) == [
            "CreateRoom",
            "CreateDispatch",
            "DeleteRoom",
        ]

    @pytest.mark.parametrize("status_code", [408, 504])
    def test_validate_credentials_fails_when_dispatch_times_out_http(
        self, auth_client, fake_dns, livekit_server, status_code
    ):
        livekit_server.answers["CreateDispatch"] = (status_code, {})

        response = auth_client.post(
            self.URL, self._payload(agent_name="support-agent"), format="json"
        )

        result = self._result(response)
        assert result["valid"] is False
        assert result["error"].startswith("dispatch_timeout:")
        assert "support-agent" in result["error"]
        assert _sent_methods(livekit_server) == [
            "CreateRoom",
            "CreateDispatch",
            "DeleteRoom",
        ]

    def test_validate_credentials_fails_when_dispatch_returns_server_error(
        self, auth_client, fake_dns, livekit_server
    ):
        livekit_server.answers["CreateDispatch"] = (500, {})

        response = auth_client.post(
            self.URL, self._payload(agent_name="support-agent"), format="json"
        )

        result = self._result(response)
        assert result["valid"] is False
        assert result["error"].startswith("dispatch_failed:")
        assert "support-agent" in result["error"]
        assert _sent_methods(livekit_server) == [
            "CreateRoom",
            "CreateDispatch",
            "DeleteRoom",
        ]

    @pytest.mark.parametrize(
        "livekit_url",
        [
            "http://127.0.0.1:6379",
            "ws://10.0.0.5:8080",
            "https://169.254.169.254",
            "wss://localhost",
            "https://user:pw@customer.example.livekit.cloud",
            "wss://rebind.example.com",
            "wss://missing.example.invalid",
            "wss://metadata.google.internal.",
        ],
    )
    def test_validate_credentials_refuses_url_without_contacting_it(
        self, auth_client, fake_dns, livekit_server, livekit_url
    ):
        response = auth_client.post(
            self.URL, self._payload(livekit_url=livekit_url), format="json"
        )

        assert self._result(response) == {
            "valid": False,
            "error": LIVEKIT_URL_REFUSED_MESSAGE,
        }
        assert livekit_server.sent == []

    @pytest.mark.parametrize(
        "url",
        [
            "\twss://voice.example.invalid",
            "wss://voice.example.invalid\n",
            "wss://\N{SNOWMAN}.example.invalid",
            "wss://\N{FULLWIDTH LATIN SMALL LETTER M}etadata.",
        ],
    )
    def test_url_refused_before_lookup(self, auth_client, livekit_server, url):
        with patch.object(socket, "getaddrinfo") as lookup:
            response = auth_client.post(
                self.URL, self._payload(livekit_url=url), format="json"
            )

        assert self._result(response) == {
            "valid": False,
            "error": LIVEKIT_URL_REFUSED_MESSAGE,
        }
        lookup.assert_not_called()
        assert livekit_server.sent == []

    def test_dns_encoding_error_is_a_url_refusal(self, auth_client, livekit_server):
        with patch.object(socket, "getaddrinfo", side_effect=UnicodeError) as lookup:
            response = auth_client.post(
                self.URL,
                self._payload(livekit_url="wss://voice.example.invalid"),
                format="json",
            )

        assert self._result(response) == {
            "valid": False,
            "error": LIVEKIT_URL_REFUSED_MESSAGE,
        }
        lookup.assert_called_once_with("voice.example.invalid", None)
        assert livekit_server.sent == []

    @pytest.mark.parametrize("status", [302, 307])
    def test_validate_credentials_does_not_read_a_redirect_body(
        self, auth_client, fake_dns, livekit_server, status
    ):
        body = _CountingBody(b"x" * (LIVEKIT_MAX_RESPONSE_BYTES + 1))
        livekit_server.answers["CreateRoom"] = (
            status,
            {"Location": "http://10.0.0.5:8080/any/path"},
        )
        livekit_server.bodies["CreateRoom"] = body

        response = auth_client.post(self.URL, self._payload(), format="json")

        assert self._result(response) == {
            "valid": False,
            "error": LIVEKIT_CHECK_FAILED_MESSAGE,
        }
        assert _sent_methods(livekit_server) == ["CreateRoom"]
        assert body.consumed == 0

    @pytest.mark.parametrize("failure", sorted(_UNREADABLE_ANSWERS))
    def test_validate_credentials_stay_valid_when_the_cleanup_answer_is_unreadable(
        self, auth_client, fake_dns, livekit_server, failure
    ):
        headers, body = _UNREADABLE_ANSWERS[failure]
        livekit_server.answers["DeleteRoom"] = (200, headers)
        livekit_server.bodies["DeleteRoom"] = body()

        response = auth_client.post(self.URL, self._payload(), format="json")

        assert self._result(response) == {"valid": True}
        assert _sent_methods(livekit_server) == ["CreateRoom", "DeleteRoom"]

    @pytest.mark.parametrize("failure", sorted(_UNREADABLE_ANSWERS))
    def test_validate_credentials_stay_valid_when_the_dispatch_answer_is_unreadable(
        self, auth_client, fake_dns, livekit_server, failure
    ):
        headers, body = _UNREADABLE_ANSWERS[failure]
        livekit_server.answers["CreateDispatch"] = (200, headers)
        livekit_server.bodies["CreateDispatch"] = body()

        response = auth_client.post(
            self.URL, self._payload(agent_name="support-agent"), format="json"
        )

        assert self._result(response) == {"valid": True}
        assert _sent_methods(livekit_server) == [
            "CreateRoom",
            "CreateDispatch",
            "DeleteRoom",
        ]

    def test_validate_credentials_keep_a_missing_agent_when_cleanup_is_unreadable(
        self, auth_client, fake_dns, livekit_server
    ):
        livekit_server.answers["CreateDispatch"] = (404, {})
        livekit_server.bodies["DeleteRoom"] = _DroppedBody()

        response = auth_client.post(
            self.URL, self._payload(agent_name="support-agent"), format="json"
        )

        result = self._result(response)
        assert result["valid"] is False
        assert result["error"].startswith("agent_not_found:")
