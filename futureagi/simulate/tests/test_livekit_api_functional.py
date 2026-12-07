"""Functional tests for LiveKit listener-token and validate-credentials endpoints (SDK patched)."""

import io
import json
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jwt
import pytest
import urllib3
from django.test import override_settings

from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, RunTest, Scenarios
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimulationTestExecution
from simulate.services.harness_credential_probes import LIVEKIT_MAX_RESPONSE_BYTES
from simulate.views.livekit_api import (
    LIVEKIT_CHECK_FAILED_MESSAGE,
    LIVEKIT_URL_REFUSED_MESSAGE,
)
from tracer.models.observability_provider import ProviderChoices

_real_getaddrinfo = socket.getaddrinfo
_FAKE_ADDRESSES = {
    "customer.example.livekit.cloud": "93.184.215.14",
    "rebind.example.com": "10.0.0.5",
    "localhost": "127.0.0.1",
}


def _resolve(host, *args, **kwargs):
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
    in ``sent`` with the address its pool connects to and its URL as the
    ``Host`` header names it. A Twirp method answers 200 with ``{}`` unless
    ``answers`` names a status and headers for it, or ``bodies`` a body;
    redirect handling and body reads stay with the pinned fetch itself.
    """
    server = SimpleNamespace(sent=[], answers={}, bodies={})

    def request(pool, method, path, **kwargs):
        headers = kwargs["headers"]
        server.sent.append(
            SimpleNamespace(
                address=(pool.host, pool.port),
                url=f"{pool.scheme}://{headers['Host']}{path}",
                headers=headers,
                body=kwargs.get("body"),
            )
        )
        twirp_method = path.rsplit("/", 1)[-1]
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


@pytest.fixture
def ongoing_call(db, test_execution, scenario):
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15550009999",
        status=CallExecution.CallStatus.ONGOING,
        provider_call_data={
            ProviderChoices.LIVEKIT: {"room_name": "call_seeded_room_xyz"},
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
        assert result["room_name"] == "call_seeded_room_xyz"
        assert result["url"] == "wss://test-livekit.example.com"

        # SDK constructed with configured server credentials.
        access_token_cls.assert_called_once_with(
            "test-livekit-key", "test-livekit-secret"
        )
        # Grants bound to the seeded room, listener-only permissions.
        video_grants_cls.assert_called_once()
        grant_kwargs = video_grants_cls.call_args.kwargs
        assert grant_kwargs["room"] == "call_seeded_room_xyz"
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
    def test_listener_token_missing_call_returns_404(self, auth_client):
        """Unknown call_id returns 404 with the platform error envelope."""
        unknown_call_id = "00000000-0000-4000-8000-0000deadbeef"

        response = auth_client.get(self.URL_TEMPLATE.format(unknown_call_id))

        assert response.status_code == 404
        body = response.json()
        assert body["status"] is False
        assert "not found" in body["message"].lower()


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

    def test_validate_credentials_invalid_returns_error(
        self, auth_client, fake_dns, livekit_server
    ):
        livekit_server.answers["CreateRoom"] = (401, {})

        response = auth_client.post(self.URL, self._payload(), format="json")

        result = self._result(response)
        assert result["valid"] is False
        # The client gets fixed text, not the text of the raised error.
        assert result["error"] == LIVEKIT_CHECK_FAILED_MESSAGE
        assert _sent_methods(livekit_server) == ["CreateRoom"]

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

    @pytest.mark.parametrize(
        "livekit_url",
        [
            "http://127.0.0.1:6379",
            "ws://10.0.0.5:8080",
            "https://169.254.169.254",
            "wss://localhost",
            "https://user:pw@customer.example.livekit.cloud",
            "wss://rebind.example.com",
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
