"""Regression tests for blocked-port and non-HTTP scheme URL safety checks."""

import pytest

from agentcc.services.url_safety import BLOCKED_PORTS, ensure_public_http_url

PUBLIC_IP = "93.184.216.34"

EXPECTED_BLOCKED_PORTS = {
    22,
    25,
    2375,
    2376,
    2379,
    3306,
    5432,
    6379,
    9000,
    9200,
    11211,
    27017,
}


def test_blocked_ports_includes_all_protected_service_ports():
    assert EXPECTED_BLOCKED_PORTS.issubset(BLOCKED_PORTS)


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "file://localhost/etc/passwd",
        *(f"https://example.com:{port}/v1" for port in sorted(EXPECTED_BLOCKED_PORTS)),
        *(f"http://example.com:{port}/v1" for port in (22, 25, 2375, 2376, 9000)),
    ],
)
def test_ensure_public_http_url_rejects_file_scheme_and_blocked_ports(
    monkeypatch, bad_url
):
    monkeypatch.setattr(
        "agentcc.services.url_safety.socket.getaddrinfo",
        lambda host, *args, **kwargs: [(2, 1, 6, "", (PUBLIC_IP, 0))],
    )
    with pytest.raises(ValueError, match="blocked"):
        ensure_public_http_url(bad_url, "blocked")
    with pytest.raises(ValueError, match="blocked"):
        ensure_public_http_url(bad_url, "blocked", allow_private=True)


def test_ensure_public_http_url_allows_public_https_port(monkeypatch):
    monkeypatch.setattr(
        "agentcc.services.url_safety.socket.getaddrinfo",
        lambda host, *args, **kwargs: [(2, 1, 6, "", (PUBLIC_IP, 0))],
    )
    ensure_public_http_url("https://example.com:443/v1", "blocked")
    ensure_public_http_url("https://example.com:8443/v1", "blocked")
