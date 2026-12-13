"""Regression tests for SSRF/egress validation on MCP and A2A upstream URLs."""

import socket
from unittest.mock import patch

import pytest
from rest_framework import serializers

from agentcc.serializers.org_config import AgentccOrgConfigWriteSerializer
from agentcc.services.outbound_settings import a2a_settings_error, mcp_settings_error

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
