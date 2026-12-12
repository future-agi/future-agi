"""Self-hosted private-address opt-in for API dataset columns and shared policy."""

import socket
from unittest.mock import Mock, patch

import pytest
import urllib3

from model_hub.utils import api_column_request
from model_hub.utils.api_column_request import (
    ADDRESS_REFUSED_MESSAGE,
    REQUEST_TIMEOUT_SECONDS,
    ApiColumnError,
    api_url_error,
    check_client_address,
    send_api_request,
    url_address_error,
)
from tfc.utils import api_call_policy
from tfc.utils.api_call_policy import (
    ALLOW_PRIVATE_API_CALL_URLS_ENV,
    is_always_refused_hostname,
    private_api_call_urls_allowed,
)
from tfc.utils.ssrf_guard import SsrfResponse


def _upstream(status_code, body=b"", headers=None):
    response = Mock()
    response.status = status_code
    response.headers = urllib3.HTTPHeaderDict(headers or {})
    response.stream.return_value = iter([body] if body else [])
    return response


def _fake_getaddrinfo(answers):
    def resolve(host, *args, **kwargs):
        ips = answers.get(host, [host])
        if isinstance(ips, str):
            ips = [ips]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]

    return resolve


@pytest.fixture
def self_hosted(monkeypatch, settings):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    monkeypatch.delenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, raising=False)
    settings.CLOUD_DEPLOYMENT = ""
    try:
        from ee.usage.deployment import _detect_mode
    except ImportError:
        _detect_mode = None
    if _detect_mode is not None:
        _detect_mode.cache_clear()
    yield settings
    if _detect_mode is not None:
        _detect_mode.cache_clear()


# =============================================================================
# Shared policy helper
# =============================================================================


@pytest.mark.parametrize("raw_value", [None, "", "false", "0", "no", "off"])
def test_policy_defaults_off_for_unset_or_falsy_values(
    self_hosted, monkeypatch, raw_value
):
    if raw_value is None:
        monkeypatch.delenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, raising=False)
    else:
        monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, raw_value)

    assert private_api_call_urls_allowed() is False


@pytest.mark.parametrize("raw_value", ["1", "t", "true", " TRUE ", "T"])
def test_policy_enables_on_self_hosted_for_truthy_values(
    self_hosted, monkeypatch, raw_value
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, raw_value)

    assert private_api_call_urls_allowed() is True


def test_policy_works_in_oss_mode_without_ee(self_hosted, monkeypatch):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")
    monkeypatch.setattr(api_call_policy, "has_ee", lambda module: False)

    assert private_api_call_urls_allowed() is True


@pytest.mark.parametrize("deployment", ["US", "EU", "DEV", " us "])
def test_policy_ignored_when_cloud_deployment_env_is_set(
    self_hosted, monkeypatch, deployment
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")
    monkeypatch.setenv("CLOUD_DEPLOYMENT", deployment)

    assert private_api_call_urls_allowed() is False


@pytest.mark.parametrize("deployment", ["US", "EU", "DEV", " eu "])
def test_policy_ignored_when_cloud_deployment_setting_is_set(
    self_hosted, monkeypatch, deployment
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")
    self_hosted.CLOUD_DEPLOYMENT = deployment

    assert private_api_call_urls_allowed() is False


def test_policy_ignored_when_deployment_mode_reports_cloud(self_hosted, monkeypatch):
    deployment_mod = pytest.importorskip("ee.usage.deployment")
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")
    monkeypatch.setattr(
        deployment_mod.DeploymentMode, "is_cloud", staticmethod(lambda: True)
    )

    assert private_api_call_urls_allowed() is False


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", True),
        ("LOCALHOST.", True),
        ("api.localhost", True),
        ("metadata", True),
        ("metadata.google.internal", True),
        ("METADATA.GOOGLE.INTERNAL.", True),
        ("metadata.goog", True),
        ("instance-data", True),
        ("instance-data.ec2.internal", True),
        ("\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54", True),
        ("10.0.0.5", False),
        ("api.example.com", False),
        ("scorer.internal", False),
        ("ollama", False),
        ("localhost.example.com", False),
        ("", False),
    ],
)
def test_is_always_refused_hostname(host, expected):
    assert is_always_refused_hostname(host) is expected


# =============================================================================
# API dataset columns: default-off, opt-in, cloud override, always-refused
# =============================================================================


PRIVATE_URLS = [
    ("http://10.0.0.5:8080/v1/items", "10.0.0.5", 8080),
    ("http://172.16.0.10/v1/items", "172.16.0.10", 80),
    ("http://192.168.1.20/v1/items", "192.168.1.20", 80),
    ("http://100.64.0.1/v1/items", "100.64.0.1", 80),
    ("http://[fd12:3456:789a::1]:9000/v1/items", "fd12:3456:789a::1", 9000),
]


@pytest.mark.parametrize(("url", "ip", "_port"), PRIVATE_URLS)
def test_api_column_refuses_private_addresses_by_default(self_hosted, url, ip, _port):
    assert api_url_error(url) == ADDRESS_REFUSED_MESSAGE

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo({ip: ip}),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        with pytest.raises(ApiColumnError) as exc_info:
            send_api_request(method="GET", url=url)

    assert str(exc_info.value) == ADDRESS_REFUSED_MESSAGE
    open_pool.assert_not_called()


def test_send_api_request_omits_allow_private_by_default(self_hosted):
    with patch.object(
        api_column_request,
        "safe_fetch",
        return_value=SsrfResponse(200, {}, b"ok", "https://api.example.com/items"),
    ) as fetch:
        send_api_request(method="GET", url="https://api.example.com/items")

    assert "allow_private" not in fetch.call_args.kwargs


@pytest.mark.parametrize(("url", "ip", "port"), PRIVATE_URLS)
def test_api_column_allows_private_addresses_when_self_hosted_opted_in(
    self_hosted, monkeypatch, url, ip, port
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")

    assert api_url_error(url) is None

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo({ip: ip}),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        open_pool.return_value.request.return_value = _upstream(200, b'{"ok": true}')
        response = send_api_request(method="GET", url=url)

    assert response.status_code == 200
    assert response.content == b'{"ok": true}'
    open_pool.assert_called_once_with("http", ip, ip, port, REQUEST_TIMEOUT_SECONDS)


def test_api_column_allows_templated_and_lan_host_when_opted_in(
    self_hosted, monkeypatch
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")

    assert api_url_error("http://10.0.0.5/{{row_id}}") is None

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo({"lan-api.internal": "192.168.1.20"}),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        open_pool.return_value.request.return_value = _upstream(200, b"lan-ok")
        response = send_api_request(
            method="GET", url="http://lan-api.internal/v1/items"
        )

    assert response.status_code == 200
    assert response.content == b"lan-ok"
    open_pool.assert_called_once_with(
        "http", "192.168.1.20", "lan-api.internal", 80, REQUEST_TIMEOUT_SECONDS
    )


@pytest.mark.parametrize("deployment", ["US", "EU", "DEV"])
def test_api_column_cloud_override_refuses_private_address(
    self_hosted, monkeypatch, deployment
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")
    self_hosted.CLOUD_DEPLOYMENT = deployment

    assert api_url_error("http://10.0.0.5:8080/v1/items") == ADDRESS_REFUSED_MESSAGE

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo({"10.0.0.5": "10.0.0.5"}),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        with pytest.raises(ApiColumnError) as exc_info:
            send_api_request(method="GET", url="http://10.0.0.5:8080/v1/items")

    assert str(exc_info.value) == ADDRESS_REFUSED_MESSAGE
    open_pool.assert_not_called()


def test_api_column_deployment_mode_cloud_override_refuses_private_address(
    self_hosted, monkeypatch
):
    deployment_mod = pytest.importorskip("ee.usage.deployment")
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")
    monkeypatch.setattr(
        deployment_mod.DeploymentMode, "is_cloud", staticmethod(lambda: True)
    )

    assert api_url_error("http://10.0.0.5:8080/v1/items") == ADDRESS_REFUSED_MESSAGE
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo({"10.0.0.5": "10.0.0.5"}),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        with pytest.raises(ApiColumnError) as exc_info:
            send_api_request(method="GET", url="http://10.0.0.5:8080/v1/items")

    assert str(exc_info.value) == ADDRESS_REFUSED_MESSAGE
    open_pool.assert_not_called()


ALWAYS_REFUSED_TARGETS = [
    ("http://127.0.0.1:8000/", {"127.0.0.1": "127.0.0.1"}, True),
    ("http://127.1:8000/", {"127.1": "127.0.0.1"}, True),
    ("http://[::1]:8000/", {"::1": "::1"}, True),
    (
        "http://169.254.169.254/latest/meta-data/",
        {"169.254.169.254": "169.254.169.254"},
        True,
    ),
    ("http://[fe80::1]/", {"fe80::1": "fe80::1"}, True),
    (
        "http://100.100.100.200/latest/meta-data/",
        {"100.100.100.200": "100.100.100.200"},
        True,
    ),
    (
        "http://[fd00:ec2::254]/latest/meta-data/",
        {"fd00:ec2::254": "fd00:ec2::254"},
        True,
    ),
    ("http://168.63.129.16/machine/", {"168.63.129.16": "168.63.129.16"}, True),
    ("http://0.0.0.0/", {"0.0.0.0": "0.0.0.0"}, True),
    ("http://[::]/", {"::": "::"}, True),
    ("http://255.255.255.255/", {"255.255.255.255": "255.255.255.255"}, True),
    ("http://224.0.0.1/", {"224.0.0.1": "224.0.0.1"}, True),
    ("http://[ff02::1]/", {"ff02::1": "ff02::1"}, True),
    ("http://localhost:8000/", {"localhost": "10.0.0.5"}, True),
    ("http://sub.localhost:8000/", {"sub.localhost": "10.0.0.5"}, True),
    (
        "http://metadata.google.internal/computeMetadata/v1/",
        {"metadata.google.internal": "10.0.0.5"},
        True,
    ),
    ("http://metadata.goog/", {"metadata.goog": "10.0.0.5"}, True),
    (
        "http://instance-data.ec2.internal/latest/meta-data/",
        {"instance-data.ec2.internal": "10.0.0.5"},
        True,
    ),
    (
        "http://dual.internal/items",
        {"dual.internal": ["10.0.0.5", "169.254.169.254"]},
        False,
    ),
]


@pytest.mark.parametrize(("url", "answers", "refused_at_save"), ALWAYS_REFUSED_TARGETS)
def test_api_column_always_refused_targets_stay_blocked_with_opt_in(
    self_hosted, monkeypatch, url, answers, refused_at_save
):
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")

    if refused_at_save:
        assert api_url_error(url) == ADDRESS_REFUSED_MESSAGE

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_fake_getaddrinfo(answers),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        with pytest.raises(ApiColumnError) as exc_info:
            send_api_request(method="GET", url=url)

    assert str(exc_info.value) == ADDRESS_REFUSED_MESSAGE
    open_pool.assert_not_called()


def test_vector_db_checks_remain_public_only_even_with_opt_in(self_hosted, monkeypatch):
    """Vector-DB clients re-resolve hosts after checking, so opt-in never applies."""
    monkeypatch.setenv(ALLOW_PRIVATE_API_CALL_URLS_ENV, "true")

    assert url_address_error("http://10.0.0.5:6333") == ADDRESS_REFUSED_MESSAGE

    with pytest.raises(ApiColumnError) as exc_info:
        check_client_address("http://10.0.0.5:6333")
    assert str(exc_info.value) == ADDRESS_REFUSED_MESSAGE

    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        side_effect=_fake_getaddrinfo({"lan-qdrant.example.com": "10.0.0.5"}),
    ):
        with pytest.raises(ApiColumnError) as exc_info:
            check_client_address("https://lan-qdrant.example.com:6333")
    assert str(exc_info.value) == ADDRESS_REFUSED_MESSAGE
