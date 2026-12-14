"""Regression tests for SSRF/egress validation on MCP and A2A upstream URLs."""

import socket
from unittest.mock import patch

import pytest
from rest_framework import serializers

from agentcc.serializers.org_config import AgentccOrgConfigWriteSerializer
from agentcc.services.outbound_settings import a2a_settings_error, mcp_settings_error


@pytest.fixture(autouse=True)
def _no_operator_private_allow(monkeypatch):
    """Each test starts with no operator list; tests that need one set it."""
    monkeypatch.delenv("AGENTCC_MCP_EGRESS_PRIVATE_ALLOW", raising=False)


BLOCKED_URLS = [
    "http://169.254.169.254/latest/meta-data/",
    "https://169.254.169.254/latest/meta-data/",
    "https://[::ffff:169.254.169.254]/meta",
    "https://[::ffff:a9fe:a9fe]/meta",
    "http://2852039166/latest/meta-data/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "https://10.0.0.1/mcp",
    "https://172.16.0.1/mcp",
    "https://192.168.1.1/mcp",
    "https://127.0.0.1/mcp",
    "https://localhost/mcp",
    "https://sub.localhost/mcp",
    "https://[::1]/mcp",
    "https://[fc00::1]/mcp",
    "https://[fe80::1]/mcp",
    "ftp://example.com/mcp",
]


@pytest.mark.parametrize("bad_url", BLOCKED_URLS)
def test_mcp_settings_error_blocks_private_loopback_linklocal_metadata(bad_url):
    reason = mcp_settings_error({"servers": {"bad": {"url": bad_url}}})
    assert reason is not None, f"expected {bad_url} to be blocked"


@pytest.mark.parametrize("bad_url", BLOCKED_URLS)
def test_a2a_settings_error_blocks_private_loopback_linklocal_metadata(bad_url):
    reason = a2a_settings_error({"agents": {"bad": {"url": bad_url}}})
    assert reason is not None, f"expected {bad_url} to be blocked"


def test_dual_a_record_and_dns_rebinding_blocked_for_mcp_and_a2a():
    dual_answers = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
    ]
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo", return_value=dual_answers
    ):
        assert (
            mcp_settings_error(
                {"servers": {"rebind": {"url": "https://rebind.example.com/mcp"}}}
            )
            is not None
        )
        assert (
            a2a_settings_error(
                {"agents": {"rebind": {"url": "https://rebind.example.com/agent"}}}
            )
            is not None
        )


def test_public_ip_resolution_allowed_for_mcp_and_a2a():
    public_answers = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
    ]
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo", return_value=public_answers
    ):
        assert (
            mcp_settings_error(
                {"servers": {"ok": {"url": "https://mcp.example.com/mcp"}}}
            )
            is None
        )
        assert (
            a2a_settings_error(
                {"agents": {"ok": {"url": "https://a2a.example.com/agent"}}}
            )
            is None
        )


def test_org_config_serializer_rejects_blocked_mcp_and_a2a_urls():
    ser = AgentccOrgConfigWriteSerializer()
    with pytest.raises(serializers.ValidationError):
        ser.validate_mcp({"servers": {"s1": {"url": "http://169.254.169.254/latest"}}})
    with pytest.raises(serializers.ValidationError):
        ser.validate_a2a({"agents": {"a1": {"url": "https://10.0.0.5/agent"}}})


# The operator's mcp.egress.private_allow, as the backend reads it.
PRIVATE_ALLOW_ENV = "AGENTCC_MCP_EGRESS_PRIVATE_ALLOW"


def _answers(*addresses):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]


@pytest.mark.parametrize(
    "allow, url",
    [
        ("10.0.0.0/8", "http://10.0.0.5:8080/mcp"),
        ("192.168.1.20", "https://192.168.1.20/mcp"),
        ("127.0.0.1:8765", "http://127.0.0.1:8765/mcp"),
        ("[::1]:8765", "http://[::1]:8765/mcp"),
        ("10.0.0.0/8, 172.16.0.0/12", "http://172.20.0.4/mcp"),
    ],
)
def test_a_private_address_the_operator_lists_can_be_saved(monkeypatch, allow, url):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, allow)

    assert mcp_settings_error({"servers": {"lan": {"url": url}}}) is None
    assert a2a_settings_error({"agents": {"lan": {"url": url}}}) is None


def test_a_listed_host_name_resolving_to_a_private_address_can_be_saved(
    monkeypatch,
):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "mcp.lan:8080")

    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo",
        return_value=_answers("192.168.1.30"),
    ):
        listed = mcp_settings_error(
            {"servers": {"lan": {"url": "http://mcp.lan:8080/mcp"}}}
        )
        other_port = mcp_settings_error(
            {"servers": {"lan": {"url": "http://mcp.lan:9090/mcp"}}}
        )

    assert listed is None
    assert other_port is not None


def test_localhost_resolving_to_a_listed_loopback_address_can_be_saved(
    monkeypatch,
):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "127.0.0.1")

    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo",
        return_value=_answers("127.0.0.1"),
    ):
        reason = mcp_settings_error(
            {"servers": {"local": {"url": "http://localhost/mcp"}}}
        )

    assert reason is None


@pytest.mark.parametrize(
    "allow, url",
    [
        ("10.0.0.0/8", "https://192.168.1.1/mcp"),
        ("192.168.1.20", "https://192.168.1.21/mcp"),
        ("127.0.0.1:8765", "http://127.0.0.1:8766/mcp"),
        # A blocked service port stays closed even when the address is listed.
        ("127.0.0.1", "http://127.0.0.1:6379/mcp"),
        ("169.254.0.0/16", "http://169.254.169.254/latest/meta-data/"),
        ("0.0.0.0/0", "http://169.254.169.254/latest/meta-data/"),
        ("fe80::/10", "https://[fe80::1]/mcp"),
        ("0.0.0.0/0", "http://metadata.google.internal/computeMetadata/v1/"),
        # Metadata services inside ranges an operator can list (netguard.go).
        ("fc00::/7", "http://[fd00:ec2::254]/latest/meta-data/"),
        ("fc00::/7", "http://[fd00:ec2::1]/mcp"),
        ("fc00::/7", "http://[fd00:c1::a9fe:a9fe]/mcp"),
        ("::/0", "http://[fd00:c1::a9fe:a9fe]/mcp"),
        ("100.64.0.0/10", "http://100.100.100.200/latest/meta-data/"),
        ("0.0.0.0/0", "http://240.0.0.1/mcp"),
        ("::/0", "http://[100::1]/mcp"),
        ("::/0", "http://[64:ff9b:1::a9fe:a9fe]/mcp"),
        # SIIT-translated 169.254.169.254.
        ("::/0", "http://[::ffff:0:a9fe:a9fe]/mcp"),
    ],
)
def test_an_address_the_list_does_not_open_is_still_rejected(monkeypatch, allow, url):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, allow)

    assert mcp_settings_error({"servers": {"s": {"url": url}}}) is not None
    assert a2a_settings_error({"agents": {"a": {"url": url}}}) is not None


def test_one_unlisted_address_among_listed_ones_is_rejected(monkeypatch):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "10.0.0.0/8")

    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo",
        return_value=_answers("10.0.0.7", "192.168.1.7"),
    ):
        reason = mcp_settings_error(
            {"servers": {"lan": {"url": "https://mcp.lan/mcp"}}}
        )

    assert reason is not None


def test_a_listed_name_resolving_to_a_metadata_address_is_rejected(monkeypatch):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "mcp.lan")

    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo",
        return_value=_answers("169.254.169.254"),
    ):
        reason = mcp_settings_error({"servers": {"lan": {"url": "http://mcp.lan/mcp"}}})

    assert reason is not None


def test_a_listed_unique_local_address_can_be_saved(monkeypatch):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "fc00::/7")

    reason = mcp_settings_error({"servers": {"lan": {"url": "http://[fd12::5]/mcp"}}})

    assert reason is None


def test_ipv6_answers_with_a_zone_are_checked_by_their_address(monkeypatch):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "fc00::/7")
    answers = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd12::5%eth0", 0, 0, 2)),
    ]

    with patch("agentcc.services.url_safety.socket.getaddrinfo", return_value=answers):
        listed = mcp_settings_error(
            {"servers": {"lan": {"url": "http://mcp6.lan/mcp"}}}
        )
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "10.0.0.0/8")
    with patch("agentcc.services.url_safety.socket.getaddrinfo", return_value=answers):
        unlisted = mcp_settings_error(
            {"servers": {"lan": {"url": "http://mcp6.lan/mcp"}}}
        )

    assert listed is None
    assert unlisted is not None


def test_org_config_serializer_saves_a_listed_lan_mcp_server(monkeypatch):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "10.0.0.0/8")
    ser = AgentccOrgConfigWriteSerializer()

    value = {"servers": {"lan": {"url": "http://10.1.2.3:8080/mcp"}}}

    assert ser.validate_mcp(value) == value
