"""Script scenario URLs: the create-time check and the guarded script fetch.

The real ``safe_fetch`` guard runs; only DNS and the HTTP pool's request are
stubbed, as in ``ee/falcon_ai/tests/test_url_fetcher.py``. All hosts and
addresses are synthetic.
"""

import io
import ipaddress
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import urllib3
from structlog.testing import capture_logs

from simulate.utils import script_url as script_url_module
from simulate.utils.script_url import (
    SCRIPT_MAX_BYTES,
    SCRIPT_UNAVAILABLE,
    SCRIPT_URL_NOT_ALLOWED,
    fetch_script,
    script_info,
    script_url_error,
)

PUBLIC_IP = "93.184.216.34"
SCRIPT_TEXT = "Agent: Hello, how can I help?\nUser: I want to book a visit."


@pytest.fixture
def script_network(monkeypatch):
    network = SimpleNamespace(
        requests=[],
        lookups=[],
        addresses={},
        error=None,
        routes={
            "/script.txt": (
                200,
                {"Content-Type": "text/plain; charset=utf-8"},
                SCRIPT_TEXT.encode(),
            ),
            "/missing.txt": (404, {"Content-Type": "text/plain"}, b"Not found"),
            "/empty.txt": (200, {"Content-Type": "text/plain"}, b""),
        },
    )

    def resolve(host, port, *args, **kwargs):
        network.lookups.append(host)
        try:
            default_ip = str(ipaddress.ip_address(host))
        except ValueError:
            default_ip = PUBLIC_IP
        return [
            (None, None, None, None, (ip, 0))
            for ip in network.addresses.get(host, [default_ip])
        ]

    def pool_request(pool, method, path, *, headers, redirect, preload_content):
        assert method == "GET"
        assert redirect is False
        assert preload_content is False
        network.requests.append(path)
        if network.error is not None:
            raise network.error
        status, response_headers, body = network.routes[path.split("?")[0]]
        return urllib3.HTTPResponse(
            status=status,
            headers=response_headers,
            body=io.BytesIO(body),
            preload_content=False,
        )

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", resolve)
    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", pool_request)
    return network


def _failure_events(events):
    return [e for e in events if e["event"] == "scenario_script_not_loaded"]


def test_size_cap_is_one_mebibyte():
    assert SCRIPT_MAX_BYTES == 1024 * 1024


def test_public_https_url_loads_the_script(script_network):
    url = "https://scripts.example.com/script.txt"

    assert fetch_script(url) == SCRIPT_TEXT
    assert script_network.requests == ["/script.txt"]
    assert script_info(url, SCRIPT_TEXT) == {"has_script": True, "status": "loaded"}


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/script.txt",
        "http://127.0.0.1/script.txt",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/script.txt",
        "http://[::ffff:10.0.0.5]/script.txt",
        "http://localhost/script.txt",
        "http://metadata.google.internal/script.txt",
        "http://redis/script.txt",
    ],
)
def test_private_literal_or_internal_name_is_refused_without_a_request(
    script_network, url
):
    assert fetch_script(url) is None
    assert script_network.requests == []


@pytest.mark.parametrize("addresses", [["10.0.0.5"], [PUBLIC_IP, "169.254.169.254"]])
def test_public_name_resolving_to_private_address_is_refused(script_network, addresses):
    script_network.addresses["scripts.example.com"] = addresses

    assert fetch_script("https://scripts.example.com/script.txt") is None
    assert script_network.requests == []


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/script.txt",
        "https://inner.example.com/script.txt",
        "file:///etc/passwd",
    ],
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_to_private_address_is_refused(script_network, target, status):
    script_network.addresses["inner.example.com"] = ["10.0.0.5"]
    script_network.routes["/start"] = (status, {"Location": target}, b"")

    assert fetch_script("https://scripts.example.com/start") is None
    assert script_network.requests == ["/start"]


def test_oversize_body_is_refused(script_network):
    script_network.routes["/big.txt"] = (
        200,
        {"Content-Type": "text/plain"},
        b"a" * (SCRIPT_MAX_BYTES + 1),
    )

    assert fetch_script("https://scripts.example.com/big.txt") is None
    assert script_network.requests == ["/big.txt"]


def test_body_at_the_cap_still_loads(script_network):
    script_network.routes["/full.txt"] = (
        200,
        {"Content-Type": "text/plain"},
        b"a" * SCRIPT_MAX_BYTES,
    )

    assert fetch_script("https://scripts.example.com/full.txt") == (
        "a" * SCRIPT_MAX_BYTES
    )


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("URL fetch deadline exceeded."),
        urllib3.exceptions.ReadTimeoutError(None, "/script.txt", "Read timed out."),
    ],
)
def test_timeout_gives_no_script(script_network, error):
    script_network.error = error

    assert fetch_script("https://scripts.example.com/script.txt") is None


@pytest.mark.parametrize("path", ["/missing.txt", "/empty.txt"])
def test_non_2xx_or_empty_body_gives_no_script(script_network, path):
    assert fetch_script(f"https://scripts.example.com{path}") is None


def test_unresolvable_name_gives_no_script(script_network, monkeypatch):
    import socket

    def fail(host, port, *args, **kwargs):
        raise socket.gaierror("synthetic lookup failure")

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fail)

    assert fetch_script("https://scripts.example.com/script.txt") is None
    assert script_network.requests == []


def test_every_failure_records_the_same_generic_state():
    url = "https://scripts.example.com/script.txt"

    assert script_info(url, None) == {
        "has_script": False,
        "status": SCRIPT_UNAVAILABLE,
    }
    assert script_info(url, "") == script_info(url, None)
    assert script_info(None, None) == {"has_script": False}


def test_failure_is_logged_without_query_string(script_network):
    url = "https://scripts.example.com/missing.txt?token=synthetic-secret"

    with capture_logs() as events:
        assert fetch_script(url) is None

    [event] = _failure_events(events)
    assert event["url"] == "https://scripts.example.com/missing.txt"
    assert event["reason"] == "status"
    assert event["status_code"] == 404
    assert "synthetic-secret" not in str(events)


@pytest.mark.parametrize(
    ("setup", "url", "reason"),
    [
        (None, "http://10.0.0.5/script.txt", "refused"),
        ("private_dns", "https://scripts.example.com/script.txt", "refused"),
        ("timeout", "https://scripts.example.com/script.txt", "timeout"),
        ("big", "https://scripts.example.com/big.txt", "too_large"),
    ],
)
def test_reason_is_logged_server_side(script_network, setup, url, reason):
    if setup == "private_dns":
        script_network.addresses["scripts.example.com"] = ["10.0.0.5"]
    elif setup == "timeout":
        script_network.error = TimeoutError("URL fetch deadline exceeded.")
    elif setup == "big":
        script_network.routes["/big.txt"] = (
            200,
            {"Content-Type": "text/plain"},
            b"a" * (SCRIPT_MAX_BYTES + 1),
        )

    with capture_logs() as events:
        assert fetch_script(url) is None

    [event] = _failure_events(events)
    assert event["reason"] == reason


def test_fetch_uses_the_cap_and_a_total_timeout(monkeypatch):
    seen = {}

    def fake_safe_fetch(url, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "text/plain"},
            content=SCRIPT_TEXT.encode(),
        )

    monkeypatch.setattr(script_url_module, "safe_fetch", fake_safe_fetch)

    assert fetch_script("https://scripts.example.com/script.txt") == SCRIPT_TEXT
    assert seen["method"] == "GET"
    assert seen["max_bytes"] == SCRIPT_MAX_BYTES
    assert seen["total_timeout"] == script_url_module.SCRIPT_FETCH_TIMEOUT_SECONDS
    assert set(seen["allowed_schemes"]) == {"http", "https"}


# ============================================================================
# Create-time check
# ============================================================================


@pytest.mark.parametrize(
    "url",
    [
        "https://scripts.example.com/script.txt",
        "http://scripts.example.com/script.txt",
        "https://93.184.216.34/script.txt",
        "https://scripts.example.com/download?id=42",
    ],
)
def test_create_time_check_accepts_public_http_urls(url):
    assert script_url_error(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "ftp://scripts.example.com/script.txt",
        "data:text/plain,hello",
        "https://user:pass@scripts.example.com/script.txt",
        "https://user@scripts.example.com/script.txt",
        "http://127.0.0.1/script.txt",
        "http://10.0.0.5/script.txt",
        "http://192.168.1.10/script.txt",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/script.txt",
        "http://[fd00::1]/script.txt",
        "http://localhost/script.txt",
        "http://metadata.google.internal/script.txt",
        "http://backend.default.svc.cluster.local/script.txt",
        "http://redis/script.txt",
        "https:///script.txt",
        "https://scripts.example.com:99999/script.txt",
        "",
        None,
    ],
)
def test_create_time_check_refuses(url):
    assert script_url_error(url) == SCRIPT_URL_NOT_ALLOWED


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://user:pass@scripts.example.com/script.txt",
        "http://169.254.169.254/latest/meta-data/",
    ],
)
def test_service_refuses_bad_script_url_before_writing(monkeypatch, url):
    from simulate.models import AgentDefinition, Scenarios, SimulatorAgent
    from simulate.services.scenario_service import ServiceError, create_scenario

    managers = {}
    for model in (AgentDefinition, Scenarios, SimulatorAgent):
        managers[model] = MagicMock()
        monkeypatch.setattr(model, "objects", managers[model])

    result = create_scenario(
        name="Script scenario",
        description="",
        scenario_type="script",
        source_type="agent_definition",
        agent_definition_id="00000000-0000-0000-0000-000000000001",
        organization=None,
        workspace=None,
        user=None,
        script_url=url,
    )

    assert isinstance(result, ServiceError)
    assert result.code == "VALIDATION_ERROR"
    assert result.message == SCRIPT_URL_NOT_ALLOWED
    for manager in managers.values():
        assert manager.mock_calls == []
