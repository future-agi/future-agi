"""Which host URLs integration connections accept, and how requests reach them.

Nothing here touches the network: lookups are answered by a stub (or by the
resolver for IP literals, which needs no network), and both the pinned
connection pool and plain ``requests`` sessions are replaced by mocks, so a
test can tell whether any request would have left.
"""

import json
import socket
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
import urllib3
from rest_framework import status as http_status

from integrations.models import IntegrationConnection
from integrations.services import outbound
from integrations.services.langfuse_service import LangfuseService
from integrations.services.posthog_service import PostHogService
from tfc.utils import ssrf_guard
from tfc.utils.ssrf_guard import SsrfBlocked

HOST = "https://langfuse.example.com"
CREDS = {"public_key": "pk-lf-test", "secret_key": "sk-lf-test"}
# A documentation address. Tests that need a public answer patch the
# resolver to return it, since address classification counts this range as
# reserved.
PUBLIC_IP = "203.0.113.10"
PRIVATE_NAME = "langfuse-internal.example.com"

REFUSED_HOST_URLS = [
    pytest.param("http://127.0.0.1:3000", id="loopback"),
    pytest.param("http://localhost:3000", id="localhost_name"),
    pytest.param("http://169.254.169.254/latest/meta-data/", id="link_local"),
    pytest.param("http://10.0.0.5", id="private_range"),
    pytest.param(f"https://{PRIVATE_NAME}", id="name_resolving_to_private"),
]


def _upstream(status, body=None, headers=None):
    """A urllib3-like response from the pinned connection pool."""
    response = Mock()
    response.status = status
    response.headers = urllib3.HTTPHeaderDict(
        {"Content-Type": "application/json", **(headers or {})}
    )
    payload = json.dumps(body).encode() if body is not None else b""
    response.stream.return_value = iter([payload] if payload else [])
    return response


@pytest.fixture(autouse=True)
def _private_hosts_not_allowed(monkeypatch):
    monkeypatch.delenv(outbound.ALLOW_PRIVATE_ENV, raising=False)


CA_ENVS = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR")


@pytest.fixture(autouse=True)
def _no_ca_environment(monkeypatch):
    for name in CA_ENVS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    """Answer lookups for the names in the returned dict; pass the rest on."""
    real_getaddrinfo = socket.getaddrinfo
    answers = {PRIVATE_NAME: ["10.0.0.5"]}

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in answers:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
                for ip in answers[host]
            ]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return answers


@pytest.fixture
def wire():
    """Every way a request could leave: the pinned pool and plain requests."""
    with (
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as pinned_pool,
        patch("requests.sessions.Session.request") as plain,
    ):
        yield SimpleNamespace(pinned_pool=pinned_pool, plain=plain)


@pytest.fixture
def public_answer():
    """Resolve every name to PUBLIC_IP, at save time and at connect time."""
    with (
        patch("tfc.utils.ssrf_httpx._resolve_pinned_ip", return_value=PUBLIC_IP),
        patch("tfc.utils.ssrf_guard._resolve_pinned_ip", return_value=PUBLIC_IP),
    ):
        yield


def _assert_nothing_sent(wire):
    wire.pinned_pool.assert_not_called()
    wire.plain.assert_not_called()


def _validate_payload(platform, host_url):
    if platform == "posthog":
        return {
            "platform": "posthog",
            "host_url": host_url,
            "credentials": {"api_key": "phc_test"},
        }
    return {
        "platform": "langfuse",
        "host_url": host_url,
        "public_key": "pk-lf-test",
        "secret_key": "sk-lf-test",
    }


# ---------------------------------------------------------------------------
# API: validate, create, update
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestValidateHostUrl:
    URL = "/integrations/connections/validate/"

    @pytest.mark.parametrize("platform", ["langfuse", "posthog"])
    @pytest.mark.parametrize("host_url", REFUSED_HOST_URLS)
    def test_refused_with_400_and_no_request(
        self, auth_client, wire, platform, host_url
    ):
        resp = auth_client.post(
            self.URL,
            data=json.dumps(_validate_payload(platform, host_url)),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        _assert_nothing_sent(wire)

    def test_public_host_reaches_the_checked_address(
        self, auth_client, wire, public_answer
    ):
        pool = wire.pinned_pool.return_value
        pool.request.side_effect = [
            _upstream(200, {"data": [{"id": "p1", "name": "proj-1"}]}),
            _upstream(200, {"meta": {"totalItems": 3}}),
        ]

        resp = auth_client.post(
            self.URL,
            data=json.dumps(_validate_payload("langfuse", HOST)),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_200_OK
        result = resp.json()["result"]
        assert result["valid"] is True
        assert result["projects"] == [{"id": "p1", "name": "proj-1"}]
        assert result["total_traces"] == 3
        wire.plain.assert_not_called()
        assert wire.pinned_pool.call_args_list[0].args == (
            "https",
            PUBLIC_IP,
            "langfuse.example.com",
            443,
            LangfuseService.TIMEOUT,
        )
        first, second = pool.request.call_args_list
        assert first.args == ("GET", "/api/public/projects")
        assert first.kwargs["headers"]["Host"] == "langfuse.example.com"
        assert first.kwargs["headers"]["Authorization"].startswith("Basic ")
        assert second.args == ("GET", "/api/public/traces?limit=1")


@pytest.mark.django_db
@pytest.mark.api
class TestCreateHostUrl:
    URL = "/integrations/connections/"

    @pytest.mark.parametrize("host_url", REFUSED_HOST_URLS)
    def test_refused_with_400_and_no_request(self, auth_client, wire, host_url):
        payload = {
            **_validate_payload("langfuse", host_url),
            "external_project_name": "my-lf-project",
            "backfill_option": "new_only",
        }

        resp = auth_client.post(
            self.URL, data=json.dumps(payload), content_type="application/json"
        )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        _assert_nothing_sent(wire)
        assert not IntegrationConnection.no_workspace_objects.filter(
            host_url=host_url
        ).exists()


@pytest.mark.django_db
@pytest.mark.api
class TestUpdateHostUrl:
    def _url(self, connection):
        return f"/integrations/connections/{connection.id}/"

    @pytest.mark.parametrize("host_url", REFUSED_HOST_URLS)
    def test_host_url_alone_is_refused_and_not_saved(
        self, auth_client, wire, integration_connection, host_url
    ):
        resp = auth_client.patch(
            self._url(integration_connection),
            data=json.dumps({"host_url": host_url}),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        _assert_nothing_sent(wire)
        integration_connection.refresh_from_db()
        assert integration_connection.host_url == HOST

    @pytest.mark.parametrize("host_url", REFUSED_HOST_URLS)
    def test_host_url_with_new_keys_is_refused_before_revalidation(
        self, auth_client, wire, integration_connection, host_url
    ):
        resp = auth_client.patch(
            self._url(integration_connection),
            data=json.dumps({"public_key": "pk-lf-new", "host_url": host_url}),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        _assert_nothing_sent(wire)
        integration_connection.refresh_from_db()
        assert integration_connection.host_url == HOST


# ---------------------------------------------------------------------------
# Services: every request goes through the pinned path
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestLangfuseRequests:
    def test_connect_time_lookup_is_checked_again(self, dns, wire):
        # Accepted when saved, because the name then answered publicly ...
        with patch("tfc.utils.ssrf_httpx._resolve_pinned_ip", return_value=PUBLIC_IP):
            outbound.check_host_url(HOST)
        # ... and refused when the name answers privately at connect time.
        dns["langfuse.example.com"] = ["10.0.0.5"]

        result = LangfuseService().validate_credentials(HOST, CREDS)

        assert result == {"valid": False, "error": outbound.HOST_URL_NOT_ALLOWED}
        _assert_nothing_sent(wire)

    def test_redirect_to_link_local_is_not_followed(self, wire):
        real_resolve = ssrf_guard._resolve_pinned_ip

        def resolve(host, *args):
            if host == "langfuse.example.com":
                return PUBLIC_IP
            return real_resolve(host, *args)

        wire.pinned_pool.return_value.request.return_value = _upstream(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )

        with patch("tfc.utils.ssrf_guard._resolve_pinned_ip", side_effect=resolve):
            result = LangfuseService().validate_credentials(HOST, CREDS)

        assert result == {"valid": False, "error": outbound.HOST_URL_NOT_ALLOWED}
        wire.pinned_pool.assert_called_once()
        wire.plain.assert_not_called()

    def test_sync_fetch_refuses_a_stored_private_host(self, wire):
        with pytest.raises(SsrfBlocked):
            LangfuseService().fetch_traces("http://10.0.0.5", CREDS)

        _assert_nothing_sent(wire)

    def test_error_status_raises_requests_http_error(self, wire, public_answer):
        wire.pinned_pool.return_value.request.return_value = _upstream(429)

        with pytest.raises(requests.exceptions.HTTPError) as raised:
            LangfuseService().fetch_traces(HOST, CREDS)

        assert raised.value.response.status_code == 429
        wire.plain.assert_not_called()

    def test_timeout_is_reported_as_timeout(self, wire, public_answer):
        wire.pinned_pool.return_value.request.side_effect = (
            urllib3.exceptions.ReadTimeoutError(None, "/", "read timed out")
        )

        result = LangfuseService().validate_credentials(HOST, CREDS)

        assert result["valid"] is False
        assert "timed out" in result["error"]

    def test_custom_ca_bundle_reaches_the_pool(self, wire, public_answer):
        wire.pinned_pool.return_value.request.side_effect = [
            _upstream(200, {"data": []}),
            _upstream(200, {"meta": {"totalItems": 0}}),
        ]
        pem = "-----BEGIN CERTIFICATE-----\nsynthetic\n-----END CERTIFICATE-----\n"

        result = LangfuseService().validate_credentials(HOST, CREDS, pem)

        assert result["valid"] is True
        for call in wire.pinned_pool.call_args_list:
            assert call.kwargs == {"ca_cert_data": pem}


# Synthetic PEM blocks: never parsed, since every pool here is a mock.
CONNECTION_PEM = (
    "-----BEGIN CERTIFICATE-----\nY29ubmVjdGlvbg==\n-----END CERTIFICATE-----\n"
)
DEPLOYMENT_PEM = (
    "-----BEGIN CERTIFICATE-----\nZGVwbG95bWVudA==\n-----END CERTIFICATE-----\n"
)


@pytest.fixture
def deployment_bundle(tmp_path):
    """A bundle file as a chart-mounted CA file might look."""
    path = tmp_path / "ca-bundle.pem"
    path.write_text(DEPLOYMENT_PEM, encoding="utf-8")
    return path


def _fetched():
    return SimpleNamespace(status_code=200, headers={}, final_url=HOST, content=b"{}")


@pytest.mark.unit
class TestTrustStore:
    """Only a connection's own CA is passed on; otherwise the pinned pool
    trusts ssrf_guard.configured_ca_locations()."""

    def _validate(self, wire, ca_certificate=None):
        wire.pinned_pool.return_value.request.side_effect = [
            _upstream(200, {"data": []}),
            _upstream(200, {"meta": {"totalItems": 0}}),
        ]
        return LangfuseService().validate_credentials(HOST, CREDS, ca_certificate)

    @pytest.mark.parametrize("ca_certificate", [None, "", "  \n"])
    def test_without_connection_ca_safe_fetch_gets_no_ca(
        self, public_answer, ca_certificate
    ):
        with patch.object(outbound, "safe_fetch", return_value=_fetched()) as fetch:
            outbound.request("GET", HOST, timeout=5, ca_certificate=ca_certificate)

        fetch.assert_called_once()
        assert "ca_cert_data" not in fetch.call_args.kwargs

    def test_connection_ca_is_passed_to_safe_fetch(self, public_answer):
        with patch.object(outbound, "safe_fetch", return_value=_fetched()) as fetch:
            outbound.request("GET", HOST, timeout=5, ca_certificate=CONNECTION_PEM)

        assert fetch.call_args.kwargs["ca_cert_data"] == CONNECTION_PEM

    @pytest.mark.parametrize("variable", CA_ENVS)
    def test_ca_environment_is_not_read_here(
        self, monkeypatch, wire, public_answer, deployment_bundle, variable
    ):
        monkeypatch.setenv(variable, str(deployment_bundle))

        result = self._validate(wire)

        assert result["valid"] is True
        assert wire.pinned_pool.call_args_list
        for call in wire.pinned_pool.call_args_list:
            assert call.kwargs == {}

    def test_connection_ca_reaches_the_pool(
        self, monkeypatch, wire, public_answer, deployment_bundle
    ):
        monkeypatch.setenv("SSL_CERT_FILE", str(deployment_bundle))

        result = self._validate(wire, CONNECTION_PEM)

        assert result["valid"] is True
        assert wire.pinned_pool.call_args_list
        for call in wire.pinned_pool.call_args_list:
            assert call.kwargs == {"ca_cert_data": CONNECTION_PEM}


@pytest.mark.unit
class TestPinnedPoolTrust:
    """The real _open_pinned_pool, with only the urllib3 pool class mocked."""

    def _validate(self, ca_certificate=None):
        with (
            patch("tfc.utils.ssrf_guard.urllib3.HTTPSConnectionPool") as pool_cls,
            patch("requests.sessions.Session.request") as plain,
        ):
            pool_cls.return_value.request.side_effect = [
                _upstream(200, {"data": []}),
                _upstream(200, {"meta": {"totalItems": 0}}),
            ]
            result = LangfuseService().validate_credentials(
                HOST, CREDS, ca_certificate
            )
        plain.assert_not_called()
        assert result["valid"] is True
        assert pool_cls.call_args_list
        return pool_cls.call_args_list

    def test_deployment_bundle_comes_from_configured_ca_locations(
        self, monkeypatch, public_answer, deployment_bundle
    ):
        monkeypatch.setenv("SSL_CERT_FILE", str(deployment_bundle))
        assert ssrf_guard.configured_ca_locations() == (str(deployment_bundle), None)

        for call in self._validate():
            assert call.kwargs["ca_certs"] == str(deployment_bundle)
            assert call.kwargs["ca_cert_dir"] is None
            assert "ca_cert_data" not in call.kwargs

    def test_connection_ca_replaces_the_configured_trust_store(
        self, monkeypatch, public_answer, deployment_bundle
    ):
        monkeypatch.setenv("SSL_CERT_FILE", str(deployment_bundle))

        for call in self._validate(CONNECTION_PEM):
            assert call.kwargs["ca_cert_data"] == CONNECTION_PEM
            assert "ca_certs" not in call.kwargs


@pytest.mark.unit
class TestPostHogRequests:
    def test_export_refuses_a_private_host(self, wire):
        with pytest.raises(SsrfBlocked):
            PostHogService().export_events(
                "http://192.168.0.10", {"api_key": "phc_test"}, [{"event": "e"}]
            )

        _assert_nothing_sent(wire)

    def test_export_posts_json_to_the_checked_address(self, wire, public_answer):
        pool = wire.pinned_pool.return_value
        pool.request.return_value = _upstream(200, {"status": 1})

        result = PostHogService().export_events(
            "https://posthog.example.com",
            {"api_key": "phc_test"},
            [{"event": "e", "distinct_id": "d"}],
        )

        assert result == {"sent": 1}
        wire.plain.assert_not_called()
        call = pool.request.call_args
        assert call.args == ("POST", "/batch/")
        assert call.kwargs["headers"]["Content-Type"] == "application/json"
        assert json.loads(call.kwargs["body"])["batch"][0]["event"] == "e"

    def test_export_answered_with_a_redirect_raises_http_error(
        self, wire, public_answer
    ):
        pool = wire.pinned_pool.return_value
        pool.request.return_value = _upstream(
            308, headers={"Location": "https://posthog.example.com/batch/"}
        )

        with pytest.raises(requests.exceptions.HTTPError) as raised:
            PostHogService().export_events(
                "http://posthog.example.com",
                {"api_key": "phc_test"},
                [{"event": "e", "distinct_id": "d"}],
            )

        assert raised.value.response.status_code == 308
        pool.request.assert_called_once()
        wire.plain.assert_not_called()


@pytest.mark.unit
class TestPrivateOptIn:
    def test_private_range_accepted_only_when_opted_in(self, monkeypatch):
        with pytest.raises(ValueError):
            outbound.check_host_url("http://10.0.0.5")

        monkeypatch.setenv(outbound.ALLOW_PRIVATE_ENV, "true")

        outbound.check_host_url("http://10.0.0.5")

    @pytest.mark.parametrize(
        "host_url", ["http://127.0.0.1:3000", "http://169.254.169.254/"]
    )
    def test_opt_in_keeps_loopback_and_link_local_refused(self, monkeypatch, host_url):
        monkeypatch.setenv(outbound.ALLOW_PRIVATE_ENV, "true")

        with pytest.raises(ValueError):
            outbound.check_host_url(host_url)
