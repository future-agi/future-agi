"""Tests for trusted-proxy X-Forwarded-Proto scheme handling in tfc.asgi."""

from __future__ import annotations

import io
import runpy
from pathlib import Path

import pytest
from django.core.handlers.asgi import ASGIRequest

from tfc import asgi_startup

pytestmark = pytest.mark.unit


@pytest.fixture
def asgi_module(monkeypatch):
    """Load tfc/asgi.py with telemetry, URL warm-up, and Django app stubbed."""
    seen_scopes: list[dict] = []

    async def django_app(scope, receive, send):
        seen_scopes.append(scope)

    monkeypatch.setattr("tfc.telemetry.init_telemetry", lambda *, component: None)
    monkeypatch.setattr("django.core.asgi.get_asgi_application", lambda: django_app)
    monkeypatch.setattr(asgi_startup, "warm_http_urlconf", lambda: 0)
    monkeypatch.setattr(asgi_startup, "warm_migration_modules", lambda: 0)
    module = runpy.run_path(str(Path(__file__).parents[1] / "asgi.py"))
    namespace = module["http_router"].__globals__
    namespace["seen_scopes"] = seen_scopes
    return namespace


async def _dispatch(asgi_module, scope):
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        pass

    await asgi_module["http_router"](scope, receive, send)
    return asgi_module["seen_scopes"][-1]


def _http_scope(*, client, headers, scheme="http", path="/falcon-ai/test/"):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": client,
        "server": ("api.example.test", 80),
    }


async def test_trusted_proxy_x_forwarded_proto_https_upgrades_build_absolute_uri(
    asgi_module, settings
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/8"
    scope = _http_scope(
        client=("10.20.0.5", 44321),
        headers=[
            (b"host", b"api.example.test"),
            (b"x-forwarded-proto", b"https"),
        ],
    )

    forwarded_scope = await _dispatch(asgi_module, scope)

    assert forwarded_scope["scheme"] == "https"
    request = ASGIRequest(forwarded_scope, io.BytesIO(b""))
    assert request.is_secure() is True
    assert (
        request.build_absolute_uri("/falcon-ai/mcp-connectors/abc/oauth/callback/")
        == "https://api.example.test/falcon-ai/mcp-connectors/abc/oauth/callback/"
    )


async def test_untrusted_peer_cannot_upgrade_scheme_via_x_forwarded_proto(
    asgi_module, settings
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/8"
    scope = _http_scope(
        client=("203.0.113.10", 54321),
        headers=[
            (b"host", b"api.example.test"),
            (b"x-forwarded-proto", b"https"),
        ],
    )

    forwarded_scope = await _dispatch(asgi_module, scope)

    assert forwarded_scope["scheme"] == "http"
    request = ASGIRequest(forwarded_scope, io.BytesIO(b""))
    assert request.is_secure() is False
    assert request.build_absolute_uri("/callback/").startswith("http://")


async def test_unset_trusted_proxies_ignores_x_forwarded_proto(asgi_module, settings):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    scope = _http_scope(
        client=("10.20.0.5", 44321),
        headers=[
            (b"host", b"api.example.test"),
            (b"x-forwarded-proto", b"https"),
        ],
    )

    forwarded_scope = await _dispatch(asgi_module, scope)

    assert forwarded_scope["scheme"] == "http"


async def test_rightmost_x_forwarded_proto_wins_for_trusted_proxy_chain(
    asgi_module, settings
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/8"
    scope = _http_scope(
        client=("10.20.0.5", 44321),
        headers=[
            (b"host", b"api.example.test"),
            (b"x-forwarded-proto", b"https, http"),
        ],
    )

    forwarded_scope = await _dispatch(asgi_module, scope)

    assert forwarded_scope["scheme"] == "http"


async def test_ipv4_mapped_ipv6_trusted_proxy_peer_upgrades_scheme(
    asgi_module, settings
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/8"
    scope = _http_scope(
        client=("::ffff:10.20.0.5", 44321),
        headers=[
            (b"host", b"api.example.test"),
            (b"x-forwarded-proto", b"https"),
        ],
    )

    forwarded_scope = await _dispatch(asgi_module, scope)

    assert forwarded_scope["scheme"] == "https"
