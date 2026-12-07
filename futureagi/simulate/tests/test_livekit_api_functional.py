"""Functional tests for LiveKit listener-token and validate-credentials endpoints.

The listener token patches the LiveKit SDK; the credential check patches the
network at the host lookup and at safe_fetch."""

import json
import logging
import socket
import threading
import time
from unittest.mock import MagicMock, patch

import jwt
import pytest
from django.test import override_settings
from model_hub.models.choices import StatusType

from simulate.models import AgentDefinition, RunTest, Scenarios
from simulate.models.test_execution import (
    CallExecution,
    TestExecution as SimulationTestExecution,
)
from simulate.views.livekit_api import (
    LIVEKIT_LOOKUP_TIMEOUT_ERROR,
    LIVEKIT_URL_ADDRESS_ERROR,
    LIVEKIT_URL_FORMAT_ERROR,
    LIVEKIT_URL_NOT_FOUND_ERROR,
    LIVEKIT_URL_PORT_ERROR,
    LIVEKIT_URL_PORT_REFUSED_ERROR,
    LIVEKIT_URL_PUBLIC_ERROR,
    LIVEKIT_URL_SECURE_ERROR,
    LIVEKIT_URL_USERINFO_ERROR,
)
from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, SsrfResponse
from tracer.models.observability_provider import ProviderChoices

VIEW = "simulate.views.livekit_api"
SAFE_FETCH = f"{VIEW}.safe_fetch"
LOOKUP = f"{VIEW}._lookup"
PRIVATE_URLS_ALLOWED = f"{VIEW}.private_provider_urls_allowed"
PUBLIC_ADDRESS = "93.184.216.34"
PRIVATE_ADDRESS = "10.20.30.40"
API_KEY = "APIcustomer-key"
API_SECRET = "customer-plaintext-secret-32chars"
TWIRP = "https://customer.example.livekit.cloud/twirp/livekit."


def _addresses(*addresses):
    """What getaddrinfo returns for a host with these addresses."""
    return [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
        for address in addresses
    ]


def _real_lookup(host):
    """The system resolver, as the view's own lookup calls it."""
    return socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)


def _created_room(sent_body):
    """A LiveKit CreateRoom answer: the room ``sent_body`` asked for."""
    name = json.loads(sent_body)["name"]
    return json.dumps({"sid": "RM_checked", "name": name}).encode()


def _answers(*statuses, create_reply=None):
    """A safe_fetch stand-in answering each call with the next status; the last
    one repeats. A 3xx carries a Location header. A 2xx CreateRoom answer is
    ``create_reply`` when given, else the room that was asked for."""
    pending = list(statuses)

    def answer(url, **kwargs):
        status_code = pending.pop(0) if len(pending) > 1 else pending[0]
        headers = (
            {"Location": "http://169.254.169.254/latest/meta-data/"}
            if 300 <= status_code < 400
            else {}
        )
        content = b"{}"
        if url.endswith("/CreateRoom") and 200 <= status_code < 300:
            content = (
                _created_room(kwargs["body"]) if create_reply is None else create_reply
            )
        return SsrfResponse(status_code, headers, content, url)

    return answer


def _claims(fetch_call, secret):
    """The JWT claims of the Authorization header one safe_fetch call sent."""
    token = fetch_call.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
    return jwt.decode(token, secret, algorithms=["HS256"])


def _urls(fetch):
    return [call.args[0] for call in fetch.call_args_list]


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


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestValidateCredentials:
    URL = "/simulate/api/livekit/validate-credentials/"

    def _payload(self, **overrides):
        base = {
            "livekit_url": "wss://customer.example.livekit.cloud",
            "api_key": API_KEY,
            "api_secret": API_SECRET,
        }
        base.update(overrides)
        return base

    def _post(
        self,
        auth_client,
        *,
        private_allowed=False,
        addresses=(PUBLIC_ADDRESS,),
        statuses=(200,),
        lookup=None,
        create_reply=None,
        fetch_error=None,
        **payload,
    ):
        resolver = (
            patch(LOOKUP, side_effect=lookup)
            if lookup is not None
            else patch(LOOKUP, return_value=_addresses(*addresses))
        )
        fetcher = (
            patch(SAFE_FETCH, side_effect=fetch_error)
            if fetch_error is not None
            else patch(
                SAFE_FETCH,
                side_effect=_answers(*statuses, create_reply=create_reply),
            )
        )
        with (
            patch(PRIVATE_URLS_ALLOWED, return_value=private_allowed),
            resolver as resolved,
            fetcher as fetch,
        ):
            response = auth_client.post(
                self.URL, self._payload(**payload), format="json"
            )
        return response, fetch, resolved

    def test_a_public_wss_server_gets_three_posts_to_its_checked_address(
        self, auth_client
    ):
        response, fetch, resolved = self._post(auth_client, agent_name="support")

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["status"] is True
        assert body["result"] == {"valid": True}
        resolved.assert_called_once_with("customer.example.livekit.cloud")
        assert _urls(fetch) == [
            f"{TWIRP}RoomService/CreateRoom",
            f"{TWIRP}AgentDispatchService/CreateDispatch",
            f"{TWIRP}RoomService/DeleteRoom",
        ]
        bodies = [json.loads(call.kwargs["body"]) for call in fetch.call_args_list]
        room = bodies[0]["name"]
        assert room.startswith("_validate_creds_")
        # The temporary room is the one dispatched to and then deleted.
        assert bodies == [
            {"name": room, "empty_timeout": 5},
            {"agent_name": "support", "room": room},
            {"room": room},
        ]
        for call in fetch.call_args_list:
            assert call.kwargs["method"] == "POST"
            assert call.kwargs["follow_redirects"] is False
            assert call.kwargs["allow_private"] is False
            assert call.kwargs["timeout"] > 0
            assert call.kwargs["deadline"] > time.monotonic() - 60
            assert call.kwargs["headers"]["Content-Type"] == "application/json"
            claims = _claims(call, API_SECRET)
            assert claims["iss"] == API_KEY
            assert claims["video"]["roomCreate"] is True
            assert claims["video"]["roomAdmin"] is True
            assert claims["video"]["room"] == room

    def test_without_an_agent_name_the_room_is_created_and_deleted(self, auth_client):
        response, fetch, _ = self._post(auth_client)

        assert response.status_code == 200, response.content
        assert response.json()["result"] == {"valid": True}
        assert _urls(fetch) == [
            f"{TWIRP}RoomService/CreateRoom",
            f"{TWIRP}RoomService/DeleteRoom",
        ]

    def test_only_the_scheme_host_and_port_of_the_url_are_called(self, auth_client):
        response, fetch, _ = self._post(
            auth_client,
            livekit_url="wss://customer.example.livekit.cloud:7443/rtc?region=eu",
        )

        assert response.status_code == 200, response.content
        assert _urls(fetch) == [
            "https://customer.example.livekit.cloud:7443/twirp/livekit.RoomService/CreateRoom",
            "https://customer.example.livekit.cloud:7443/twirp/livekit.RoomService/DeleteRoom",
        ]

    @pytest.mark.parametrize("private_allowed", [False, True])
    @pytest.mark.parametrize(
        "livekit_url",
        [
            "ws://customer.example.livekit.cloud",
            "http://customer.example.livekit.cloud",
        ],
    )
    def test_a_plain_url_to_a_public_host_is_refused_with_the_re_save_message(
        self, auth_client, livekit_url, private_allowed
    ):
        response, fetch, _ = self._post(
            auth_client, livekit_url=livekit_url, private_allowed=private_allowed
        )

        assert response.status_code == 400, response.content
        assert LIVEKIT_URL_SECURE_ERROR in str(response.data)
        assert "wss://" in LIVEKIT_URL_SECURE_ERROR
        fetch.assert_not_called()

    @pytest.mark.parametrize(
        ("livekit_url", "private_allowed", "called_base", "refusal"),
        [
            (
                "ws://livekit.internal:7880",
                True,
                f"http://{PRIVATE_ADDRESS}:7880",
                None,
            ),
            ("wss://livekit.internal", True, "https://livekit.internal", None),
            (
                f"ws://{PRIVATE_ADDRESS}:7880",
                True,
                f"http://{PRIVATE_ADDRESS}:7880",
                None,
            ),
            ("ws://livekit.internal:7880", False, None, LIVEKIT_URL_SECURE_ERROR),
            ("wss://livekit.internal", False, None, LIVEKIT_URL_PUBLIC_ERROR),
            (f"wss://{PRIVATE_ADDRESS}", False, None, LIVEKIT_URL_PUBLIC_ERROR),
        ],
    )
    def test_a_private_host_is_checked_only_where_private_provider_urls_are_allowed(
        self, auth_client, livekit_url, private_allowed, called_base, refusal
    ):
        response, fetch, _ = self._post(
            auth_client,
            livekit_url=livekit_url,
            private_allowed=private_allowed,
            addresses=(PRIVATE_ADDRESS,),
        )

        if refusal is None:
            assert response.status_code == 200, response.content
            assert response.json()["result"] == {"valid": True}
            assert _urls(fetch) == [
                f"{called_base}/twirp/livekit.RoomService/CreateRoom",
                f"{called_base}/twirp/livekit.RoomService/DeleteRoom",
            ]
            for call in fetch.call_args_list:
                assert call.kwargs["allow_private"] is True
                assert call.kwargs["follow_redirects"] is False
                if called_base.startswith("https://"):
                    # Over TLS the host name itself is called.
                    assert "Host" not in call.kwargs["headers"]
        else:
            assert response.status_code == 400, response.content
            assert refusal in str(response.data)
            fetch.assert_not_called()

    @pytest.mark.parametrize(
        ("livekit_url", "addresses", "called_base", "host_header"),
        [
            (
                "ws://livekit.internal:7880",
                (PRIVATE_ADDRESS, "10.20.30.41"),
                f"http://{PRIVATE_ADDRESS}:7880",
                "livekit.internal:7880",
            ),
            (
                "http://livekit.internal",
                (PRIVATE_ADDRESS,),
                f"http://{PRIVATE_ADDRESS}:80",
                "livekit.internal",
            ),
            (
                "ws://livekit.internal:7880",
                ("fd12:3456::7",),
                "http://[fd12:3456::7]:7880",
                "livekit.internal:7880",
            ),
            (
                f"ws://{PRIVATE_ADDRESS}:7880",
                (),
                f"http://{PRIVATE_ADDRESS}:7880",
                f"{PRIVATE_ADDRESS}:7880",
            ),
        ],
    )
    def test_a_plain_private_url_is_called_at_its_checked_address_with_its_host(
        self, auth_client, livekit_url, addresses, called_base, host_header
    ):
        response, fetch, resolved = self._post(
            auth_client,
            livekit_url=livekit_url,
            private_allowed=True,
            addresses=addresses,
            agent_name="support",
        )

        assert response.status_code == 200, response.content
        assert response.json()["result"] == {"valid": True}
        # The host is looked up once, by the check; every call then goes to
        # the address it checked.
        assert resolved.call_count == (1 if addresses else 0)
        assert _urls(fetch) == [
            f"{called_base}/twirp/livekit.RoomService/CreateRoom",
            f"{called_base}/twirp/livekit.AgentDispatchService/CreateDispatch",
            f"{called_base}/twirp/livekit.RoomService/DeleteRoom",
        ]
        for call in fetch.call_args_list:
            assert call.kwargs["headers"]["Host"] == host_header
            assert call.kwargs["headers"]["Content-Type"] == "application/json"
            assert _claims(call, API_SECRET)["iss"] == API_KEY
            assert call.kwargs["allow_private"] is True
            assert call.kwargs["follow_redirects"] is False

    def test_a_plain_url_whose_host_is_partly_public_is_refused(self, auth_client):
        response, fetch, _ = self._post(
            auth_client,
            livekit_url="ws://livekit.internal:7880",
            private_allowed=True,
            addresses=(PRIVATE_ADDRESS, PUBLIC_ADDRESS),
        )

        assert response.status_code == 400, response.content
        assert LIVEKIT_URL_SECURE_ERROR in str(response.data)
        fetch.assert_not_called()

    @pytest.mark.parametrize("private_allowed", [False, True])
    @pytest.mark.parametrize(
        ("livekit_url", "addresses"),
        [
            ("wss://127.0.0.1:7880", ()),
            ("ws://127.0.0.1:7880", ()),
            ("wss://[::1]:7880", ()),
            ("https://169.254.169.254", ()),
            ("ws://169.254.169.254", ()),
            ("wss://metadata.google.internal", ()),
            ("wss://loopback.customer.example", ("127.0.0.1",)),
            ("wss://metadata.customer.example", ("169.254.169.254",)),
            ("wss://mixed.customer.example", (PUBLIC_ADDRESS, "127.0.0.1")),
        ],
    )
    def test_loopback_link_local_and_metadata_addresses_are_refused_in_every_mode(
        self, auth_client, livekit_url, addresses, private_allowed
    ):
        response, fetch, _ = self._post(
            auth_client,
            livekit_url=livekit_url,
            private_allowed=private_allowed,
            addresses=addresses,
        )

        assert response.status_code == 400, response.content
        assert LIVEKIT_URL_ADDRESS_ERROR in str(response.data)
        fetch.assert_not_called()

    @pytest.mark.parametrize("private_allowed", [False, True])
    @pytest.mark.parametrize(
        "livekit_url",
        [
            "wss://[::ffff:127.0.0.1]",
            "wss://[::ffff:169.254.169.254]",
            "wss://[fe80::1%25eth0]",
            "wss://[fe80::1%25eth0]:7880",
        ],
    )
    def test_ipv6_forms_of_loopback_and_link_local_addresses_are_refused(
        self, auth_client, livekit_url, private_allowed
    ):
        response, fetch, resolved = self._post(
            auth_client, livekit_url=livekit_url, private_allowed=private_allowed
        )

        assert response.status_code == 400, response.content
        assert LIVEKIT_URL_ADDRESS_ERROR in str(response.data)
        resolved.assert_not_called()
        fetch.assert_not_called()

    # These use the real resolver: the C library reads numeric host forms
    # itself, without any lookup, and they all mean 127.0.0.1.
    @pytest.mark.parametrize("private_allowed", [False, True])
    @pytest.mark.parametrize(
        "livekit_url",
        [
            "wss://2130706433",
            "wss://0177.0.0.1",
            "wss://0x7f000001",
            "wss://127.1",
        ],
    )
    def test_decimal_octal_and_hex_ipv4_forms_are_refused(
        self, auth_client, livekit_url, private_allowed
    ):
        response, fetch, _ = self._post(
            auth_client,
            livekit_url=livekit_url,
            private_allowed=private_allowed,
            lookup=_real_lookup,
        )

        assert response.status_code == 400, response.content
        assert LIVEKIT_URL_ADDRESS_ERROR in str(response.data)
        fetch.assert_not_called()

    @pytest.mark.parametrize(
        ("livekit_url", "message"),
        [
            (
                "wss://user:pass@customer.example.livekit.cloud",
                LIVEKIT_URL_USERINFO_ERROR,
            ),
            ("wss://user@customer.example.livekit.cloud", LIVEKIT_URL_USERINFO_ERROR),
            ("wss://customer.example.livekit.cloud:notaport", LIVEKIT_URL_PORT_ERROR),
            ("wss://customer.example.livekit.cloud:99999", LIVEKIT_URL_PORT_ERROR),
            ("wss://customer.example.livekit.cloud:0", LIVEKIT_URL_PORT_ERROR),
            (
                "wss://customer.example.livekit.cloud:6379",
                LIVEKIT_URL_PORT_REFUSED_ERROR,
            ),
            ("redis://customer.example.livekit.cloud:6379", LIVEKIT_URL_FORMAT_ERROR),
            ("ftp://customer.example.livekit.cloud", LIVEKIT_URL_FORMAT_ERROR),
            ("customer.example.livekit.cloud", LIVEKIT_URL_FORMAT_ERROR),
            ("wss://", LIVEKIT_URL_FORMAT_ERROR),
        ],
    )
    def test_a_malformed_url_is_refused_before_any_lookup(
        self, auth_client, livekit_url, message
    ):
        response, fetch, resolved = self._post(auth_client, livekit_url=livekit_url)

        assert response.status_code == 400, response.content
        assert message in str(response.data)
        resolved.assert_not_called()
        fetch.assert_not_called()

    def test_a_host_that_cannot_be_found_gets_its_own_message(self, auth_client):
        def not_found(host):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        response, fetch, _ = self._post(auth_client, lookup=not_found)

        assert response.status_code == 400, response.content
        assert LIVEKIT_URL_NOT_FOUND_ERROR in str(response.data)
        assert LIVEKIT_URL_PUBLIC_ERROR not in str(response.data)
        assert LIVEKIT_URL_ADDRESS_ERROR not in str(response.data)
        fetch.assert_not_called()

    @pytest.mark.parametrize(
        ("private_allowed", "message"),
        [(False, LIVEKIT_URL_PUBLIC_ERROR), (True, LIVEKIT_URL_ADDRESS_ERROR)],
    )
    def test_an_address_the_fetch_refuses_gets_the_address_message(
        self, auth_client, private_allowed, message
    ):
        refusal = SsrfBlocked(
            "URL host 'customer.example.livekit.cloud' resolves to a "
            "private/internal address."
        )

        response, fetch, _ = self._post(
            auth_client, private_allowed=private_allowed, fetch_error=refusal
        )

        assert response.status_code == 400, response.content
        assert message in str(response.data)
        assert "customer.example.livekit.cloud" not in str(response.data)
        assert "/twirp/" not in str(response.data)
        assert "resolves to" not in str(response.data)
        assert fetch.call_count == 2  # the create, then the cleanup

    @pytest.mark.parametrize("private_allowed", [False, True])
    def test_a_host_the_fetch_cannot_find_gets_the_not_found_message(
        self, auth_client, private_allowed
    ):
        not_found = HostNotResolved(
            "Cannot resolve URL host 'customer.example.livekit.cloud'."
        )

        response, fetch, _ = self._post(
            auth_client, private_allowed=private_allowed, fetch_error=not_found
        )

        assert response.status_code == 400, response.content
        assert LIVEKIT_URL_NOT_FOUND_ERROR in str(response.data)
        assert LIVEKIT_URL_PUBLIC_ERROR not in str(response.data)
        assert LIVEKIT_URL_ADDRESS_ERROR not in str(response.data)
        assert "customer.example.livekit.cloud" not in str(response.data)
        assert fetch.call_count == 2  # the create, then the cleanup

    def test_the_host_lookup_stops_at_its_deadline(self, auth_client):
        release = threading.Event()

        def slow_lookup(host):
            release.wait(10)
            return _addresses(PUBLIC_ADDRESS)

        started = time.monotonic()
        try:
            with patch(f"{VIEW}._LIVEKIT_DNS_SECONDS", 0.2):
                response, fetch, _ = self._post(auth_client, lookup=slow_lookup)
        finally:
            release.set()

        assert time.monotonic() - started < 5
        assert response.status_code == 200, response.content
        assert response.json()["result"] == {
            "valid": False,
            "error": LIVEKIT_LOOKUP_TIMEOUT_ERROR,
        }
        fetch.assert_not_called()

    def test_a_redirect_answer_fails_the_check_and_is_not_followed(self, auth_client):
        response, fetch, _ = self._post(auth_client, statuses=(302,))

        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert result["valid"] is False
        assert "redirect" in result["error"]
        # Every call went to the checked server; the Location was never fetched.
        assert all(url.startswith(TWIRP) for url in _urls(fetch))
        assert all(
            call.kwargs["follow_redirects"] is False for call in fetch.call_args_list
        )

    @pytest.mark.parametrize(
        "create_reply",
        [
            b"<html>",
            b"",
            b"{}",
            b"[]",
            b'"_validate_creds_"',
            b'{"name": "another-room"}',
        ],
    )
    def test_a_create_answer_that_is_not_the_room_fails_the_check(
        self, auth_client, create_reply
    ):
        response, fetch, _ = self._post(
            auth_client, agent_name="support", create_reply=create_reply
        )

        expected = (
            "The server at wss://customer.example.livekit.cloud did not answer "
            "as a LiveKit server."
        )
        assert response.status_code == 200, response.content
        assert response.json()["result"] == {"valid": False, "error": expected}
        # No dispatch is tried, and the room cleanup still runs.
        assert _urls(fetch) == [
            f"{TWIRP}RoomService/CreateRoom",
            f"{TWIRP}RoomService/DeleteRoom",
        ]

    def test_a_plain_url_check_names_the_url_host_when_the_answer_is_not_the_room(
        self, auth_client
    ):
        response, fetch, _ = self._post(
            auth_client,
            livekit_url="ws://livekit.internal:7880",
            private_allowed=True,
            addresses=(PRIVATE_ADDRESS,),
            create_reply=b"<html>",
        )

        expected = (
            "The server at ws://livekit.internal:7880 did not answer as a "
            "LiveKit server."
        )
        assert response.status_code == 200, response.content
        assert response.json()["result"] == {"valid": False, "error": expected}
        assert _urls(fetch)[-1] == (
            f"http://{PRIVATE_ADDRESS}:7880/twirp/livekit.RoomService/DeleteRoom"
        )

    def test_rejected_credentials_are_reported_and_the_room_cleanup_still_runs(
        self, auth_client
    ):
        response, fetch, _ = self._post(auth_client, statuses=(401,))

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["status"] is True
        assert body["result"]["valid"] is False
        assert "HTTP 401" in body["result"]["error"]
        assert _urls(fetch) == [
            f"{TWIRP}RoomService/CreateRoom",
            f"{TWIRP}RoomService/DeleteRoom",
        ]

    def test_an_agent_name_with_no_worker_is_reported(self, auth_client):
        response, fetch, _ = self._post(
            auth_client, agent_name="support", statuses=(200, 404, 200)
        )

        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert result["valid"] is False
        assert result["error"].startswith(
            "agent_not_found:No agent worker with name 'support'"
        )
        assert _urls(fetch)[-1] == f"{TWIRP}RoomService/DeleteRoom"

    def test_another_dispatch_error_leaves_the_credentials_valid(self, auth_client):
        response, fetch, _ = self._post(
            auth_client, agent_name="support", statuses=(200, 500, 200)
        )

        assert response.status_code == 200, response.content
        assert response.json()["result"] == {"valid": True}
        assert _urls(fetch)[-1] == f"{TWIRP}RoomService/DeleteRoom"

    def test_an_unreachable_server_is_reported(self, auth_client):
        with (
            patch(PRIVATE_URLS_ALLOWED, return_value=False),
            patch(LOOKUP, return_value=_addresses(PUBLIC_ADDRESS)),
            patch(
                SAFE_FETCH, side_effect=ValueError("Cannot access URL: refused")
            ) as fetch,
        ):
            response = auth_client.post(self.URL, self._payload(), format="json")

        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert result["valid"] is False
        assert "refused" not in result["error"]
        assert fetch.call_count == 2  # the create, then the cleanup

    def test_failure_logs_name_the_host_and_never_the_url(self, auth_client, caplog):
        url = "wss://customer.example.livekit.cloud/rtc?access_token=query-secret-123"

        with caplog.at_level(logging.WARNING, logger=VIEW):
            response, fetch, _ = self._post(
                auth_client, livekit_url=url, statuses=(401,)
            )

        assert response.status_code == 200, response.content
        assert response.json()["result"]["valid"] is False
        assert "livekit_validate_credentials_failed" in caplog.text
        assert "customer.example.livekit.cloud" in caplog.text
        assert "query-secret-123" not in caplog.text
        assert not any("query-secret-123" in sent for sent in _urls(fetch))
