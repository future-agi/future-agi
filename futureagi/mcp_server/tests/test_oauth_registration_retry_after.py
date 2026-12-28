"""A refused MCP OAuth client registration says how long to wait.

Retry-After counts down to the end of the window that refused the request,
rounded up to whole seconds. When the source's own window and the total
window are both used up it names the later end, and a request refused for
its source is not counted against the total. Once the window ends, the same
registration succeeds.
"""

import httpx
import pytest
from django.core.cache import cache

from mcp_server import oauth_registration_limit

START = 1_000_000.0
WINDOW = oauth_registration_limit.WINDOW_SECONDS

REGISTRATION = {
    "redirect_uris": ["https://client.example.com/callback"],
    "token_endpoint_auth_method": "client_secret_post",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "client_name": "Synthetic MCP client",
}


class _Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(oauth_registration_limit, "_clock", clock)
    return clock


# The requests connect from this proxy, listed in AUTH_TRUSTED_PROXY_CIDRS, so
# X-Forwarded-For names each source.
_PROXY = ("10.0.0.1", 50000)


@pytest.fixture
def register(monkeypatch, settings):
    from mcp_server import mcp_app

    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
    settings.AUTH_TRUSTED_PROXY_CIDRS = f"{_PROXY[0]}/32"
    monkeypatch.setattr(mcp_app, "_oauth_app", None)
    transport = httpx.ASGITransport(app=mcp_app.get_mcp_oauth_app(), client=_PROXY)

    async def _register(source):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            return await http.post(
                "/register", json=REGISTRATION, headers={"X-Forwarded-For": source}
            )

    return _register


def _total_count():
    return cache.get("mcp_oauth_register_total")


async def test_source_limit_retry_after_counts_down_to_its_window_end(
    monkeypatch, clock, register
):
    monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
    assert (await register("203.0.113.7")).status_code == 201

    clock.now = START + WINDOW - 1
    refused = await register("203.0.113.7")
    assert refused.status_code == 429
    assert refused.json()["error"] == "too_many_requests"
    assert refused.headers["retry-after"] == "1"

    clock.now = START + WINDOW
    assert (await register("203.0.113.7")).status_code == 201


async def test_total_limit_retry_after_counts_down_to_its_window_end(
    monkeypatch, clock, register
):
    monkeypatch.setattr(oauth_registration_limit, "TOTAL_LIMIT", 1)
    assert (await register("203.0.113.7")).status_code == 201

    clock.now = START + WINDOW - 1
    refused = await register("198.51.100.4")
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "1"

    clock.now = START + WINDOW
    assert (await register("198.51.100.4")).status_code == 201


async def test_retry_after_rounds_a_part_second_up(monkeypatch, clock, register):
    monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
    assert (await register("203.0.113.7")).status_code == 201

    clock.now = START + WINDOW - 1.25
    refused = await register("203.0.113.7")

    assert refused.headers["retry-after"] == "2"


async def test_both_limits_used_up_name_the_later_end_and_spare_the_total(
    monkeypatch, clock, register
):
    monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
    monkeypatch.setattr(oauth_registration_limit, "TOTAL_LIMIT", 2)
    # The total window starts first; this source's window starts later.
    assert (await register("198.51.100.4")).status_code == 201
    clock.now = START + 1000
    assert (await register("203.0.113.7")).status_code == 201
    assert _total_count() == 2

    clock.now = START + 2000
    refused = await register("203.0.113.7")

    assert refused.status_code == 429
    # The source window ends at START + 1000 + WINDOW, after the total's.
    assert refused.headers["retry-after"] == str(WINDOW - 1000)
    assert _total_count() == 2


async def test_only_the_used_up_limit_sets_the_wait(monkeypatch, clock, register):
    monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
    # The total window started long before this source's first request.
    assert (await register("198.51.100.4")).status_code == 201
    clock.now = START + 3000
    assert (await register("203.0.113.7")).status_code == 201

    clock.now = START + 3100
    refused = await register("203.0.113.7")

    # Only the source limit is used up: its window ends at START + 3000 + WINDOW.
    assert refused.headers["retry-after"] == str(WINDOW - 100)
