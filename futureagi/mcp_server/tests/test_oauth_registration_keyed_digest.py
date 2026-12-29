"""MCP OAuth client registration derives source cache keys and log tags with a
keyed HMAC bound to ``settings.SECRET_KEY``.
"""

import hashlib
import hmac

import httpx
import pytest
from django.core.cache import cache
from structlog.testing import capture_logs

from mcp_server import oauth_registration_limit
from mcp_server.oauth_provider import CLIENT_META_PREFIX

REGISTRATION = {
    "redirect_uris": ["https://client.example.com/callback"],
    "token_endpoint_auth_method": "client_secret_post",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "client_name": "Synthetic MCP client",
}

_PROXY = ("10.0.0.1", 50000)


def _app(monkeypatch):
    from mcp_server import mcp_app

    monkeypatch.setattr(mcp_app, "_oauth_app", None)
    return mcp_app.get_mcp_oauth_app()


def _proxied_transport(monkeypatch):
    return httpx.ASGITransport(app=_app(monkeypatch), client=_PROXY)


async def _register(http, source):
    return await http.post(
        "/register", json=REGISTRATION, headers={"X-Forwarded-For": source}
    )


def _registered_meta(response: httpx.Response) -> dict[str, object]:
    client_id = response.json()["client_id"]
    return cache.get(f"{CLIENT_META_PREFIX}{client_id}")


def _registered_sources(logs):
    return [e["source"] for e in logs if e["event"] == "oauth_client_registered"]


def _limited_events(logs):
    return [
        (e["limit"], e["log_level"], e["source"])
        for e in logs
        if e["event"] == "mcp_oauth_registration_limited"
    ]


def _expected_source_digest(secret: str | bytes, address: str) -> str:
    key = secret if isinstance(secret, bytes) else secret.encode()
    message = f"mcp_oauth_register_source:{address}".encode()
    return hmac.digest(key, message, hashlib.sha256).hex()[:16]


def _bare_sha256_prefix(address: str) -> str:
    return hashlib.sha256(address.encode()).hexdigest()[:16]


class TestRegistrationKeyedDigest:
    @pytest.fixture(autouse=True)
    def _listed_proxy(self, settings, monkeypatch):
        monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
        settings.AUTH_TRUSTED_PROXY_CIDRS = f"{_PROXY[0]}/32"

    async def test_same_address_yields_distinct_key_metadata_and_logs_per_secret(
        self, monkeypatch, settings
    ):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
        address = "203.0.113.42"
        bare = _bare_sha256_prefix(address)
        source_prefix = oauth_registration_limit._SOURCE_KEY
        transport = _proxied_transport(monkeypatch)

        settings.SECRET_KEY = "registration-key-alpha"
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            with capture_logs() as logs_alpha:
                ok_alpha = await _register(http, address)
                limited_alpha = await _register(http, address)

            assert (ok_alpha.status_code, limited_alpha.status_code) == (201, 429)
            meta_alpha = _registered_meta(ok_alpha)
            source_alpha = meta_alpha["source"]
            expected_alpha = _expected_source_digest("registration-key-alpha", address)

            assert source_alpha == expected_alpha
            assert len(str(source_alpha)) == 16
            assert source_alpha != bare
            assert address not in str(meta_alpha)
            assert cache.get(f"{source_prefix}{source_alpha}") == 2
            assert cache.get(f"{source_prefix}{bare}") is None
            assert _registered_sources(logs_alpha) == [source_alpha]
            assert _limited_events(logs_alpha) == [("source", "warning", source_alpha)]

            # Rotating SECRET_KEY without clearing cache moves the same address
            # to a distinct keyed rate-limit bucket, metadata tag, and log tag.
            settings.SECRET_KEY = "registration-key-beta"
            with capture_logs() as logs_beta:
                ok_beta = await _register(http, address)
                limited_beta = await _register(http, address)

        assert (ok_beta.status_code, limited_beta.status_code) == (201, 429)
        meta_beta = _registered_meta(ok_beta)
        source_beta = meta_beta["source"]
        expected_beta = _expected_source_digest("registration-key-beta", address)

        assert source_beta == expected_beta
        assert source_beta != bare
        assert source_beta != source_alpha
        assert cache.get(f"{source_prefix}{source_beta}") == 2
        assert cache.get(f"{source_prefix}{bare}") is None
        assert _registered_sources(logs_beta) == [source_beta]
        assert _limited_events(logs_beta) == [("source", "warning", source_beta)]

    async def test_bytes_secret_key_matches_utf8_str_and_supports_binary_bytes(
        self, monkeypatch, settings
    ):
        address = "198.51.100.77"
        bare = _bare_sha256_prefix(address)
        transport = _proxied_transport(monkeypatch)

        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            settings.SECRET_KEY = "registration-key-alpha"
            from_str = await _register(http, address)

            settings.SECRET_KEY = b"registration-key-alpha"
            from_utf8_bytes = await _register(http, address)

            raw_bytes_key = b"\x80\xffregistration-binary-key"
            settings.SECRET_KEY = raw_bytes_key
            from_binary_bytes = await _register(http, address)

        assert from_str.status_code == 201
        assert from_utf8_bytes.status_code == 201
        assert from_binary_bytes.status_code == 201

        str_source = _registered_meta(from_str)["source"]
        utf8_source = _registered_meta(from_utf8_bytes)["source"]
        binary_source = _registered_meta(from_binary_bytes)["source"]

        assert str_source == utf8_source
        assert str_source != bare
        assert binary_source == _expected_source_digest(raw_bytes_key, address)
        assert binary_source != bare
        assert binary_source != str_source

    async def test_total_limit_error_log_uses_keyed_source_digest(
        self, monkeypatch, settings
    ):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 5)
        monkeypatch.setattr(oauth_registration_limit, "TOTAL_LIMIT", 1)
        second_address = "198.51.100.20"
        bare = _bare_sha256_prefix(second_address)
        transport = _proxied_transport(monkeypatch)

        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            settings.SECRET_KEY = "total-limit-key-one"
            with capture_logs() as logs_one:
                first_one = await _register(http, "203.0.113.10")
                limited_one = await _register(http, second_address)

            cache.clear()
            settings.SECRET_KEY = "total-limit-key-two"
            with capture_logs() as logs_two:
                first_two = await _register(http, "203.0.113.10")
                limited_two = await _register(http, second_address)

        assert (first_one.status_code, limited_one.status_code) == (201, 429)
        assert (first_two.status_code, limited_two.status_code) == (201, 429)

        expected_one = _expected_source_digest("total-limit-key-one", second_address)
        expected_two = _expected_source_digest("total-limit-key-two", second_address)

        assert _limited_events(logs_one) == [("total", "error", expected_one)]
        assert _limited_events(logs_two) == [("total", "error", expected_two)]
        assert expected_one != bare
        assert expected_two != bare
        assert expected_one != expected_two

    async def test_direct_ipv6_and_ipv4_mapped_addresses_use_keyed_digest(
        self, monkeypatch, settings
    ):
        settings.AUTH_TRUSTED_PROXY_CIDRS = ""
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
        ipv6_addr = "2001:db8::1"
        ipv6_bare = _bare_sha256_prefix(ipv6_addr)
        app = _app(monkeypatch)

        transport_v6 = httpx.ASGITransport(app=app, client=(ipv6_addr, 50001))
        async with httpx.AsyncClient(
            transport=transport_v6, base_url="http://testserver"
        ) as http:
            settings.SECRET_KEY = "ipv6-key-one"
            resp_one = await _register(http, "198.51.100.99")
            settings.SECRET_KEY = "ipv6-key-two"
            resp_two = await _register(http, "198.51.100.99")

        assert (resp_one.status_code, resp_two.status_code) == (201, 201)
        src_one = _registered_meta(resp_one)["source"]
        src_two = _registered_meta(resp_two)["source"]
        assert src_one == _expected_source_digest("ipv6-key-one", ipv6_addr)
        assert src_two == _expected_source_digest("ipv6-key-two", ipv6_addr)
        assert src_one != ipv6_bare
        assert src_two != ipv6_bare
        assert src_one != src_two

        # IPv4-mapped IPv6 normalizes to canonical IPv4 and shares the same
        # keyed rate-limit bucket under the active SECRET_KEY.
        settings.SECRET_KEY = "ipv4-mapped-key"
        ipv4_addr = "203.0.113.55"
        ipv4_bare = _bare_sha256_prefix(ipv4_addr)
        expected_v4 = _expected_source_digest("ipv4-mapped-key", ipv4_addr)
        source_prefix = oauth_registration_limit._SOURCE_KEY

        transport_v4 = httpx.ASGITransport(app=app, client=(ipv4_addr, 50002))
        mapped_client = (f"::ffff:{ipv4_addr}", 50003)
        transport_mapped = httpx.ASGITransport(app=app, client=mapped_client)
        async with httpx.AsyncClient(
            transport=transport_v4, base_url="http://testserver"
        ) as http_v4:
            first_v4 = await http_v4.post("/register", json=REGISTRATION)
        async with httpx.AsyncClient(
            transport=transport_mapped, base_url="http://testserver"
        ) as http_mapped:
            second_mapped = await http_mapped.post("/register", json=REGISTRATION)

        assert (first_v4.status_code, second_mapped.status_code) == (201, 429)
        assert cache.get(f"{source_prefix}{expected_v4}") == 2
        assert cache.get(f"{source_prefix}{ipv4_bare}") is None

    async def test_same_key_keeps_distinct_addresses_isolated_and_repeatable(
        self, monkeypatch, settings
    ):
        settings.SECRET_KEY = "stable-window-key"
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 2)
        source_prefix = oauth_registration_limit._SOURCE_KEY
        addr_a = "203.0.113.7"
        addr_b = "198.51.100.4"
        expected_a = _expected_source_digest("stable-window-key", addr_a)
        expected_b = _expected_source_digest("stable-window-key", addr_b)
        transport = _proxied_transport(monkeypatch)

        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            first_a = await _register(http, addr_a)
            second_a = await _register(http, addr_a)
            third_a = await _register(http, addr_a)
            first_b = await _register(http, addr_b)

        statuses = [first_a.status_code, second_a.status_code, third_a.status_code]
        assert statuses == [201, 201, 429]
        assert first_b.status_code == 201

        src_a1 = _registered_meta(first_a)["source"]
        src_a2 = _registered_meta(second_a)["source"]
        src_b1 = _registered_meta(first_b)["source"]
        assert src_a1 == src_a2 == expected_a
        assert src_b1 == expected_b
        assert expected_a != expected_b
        assert expected_a != _bare_sha256_prefix(addr_a)
        assert expected_b != _bare_sha256_prefix(addr_b)
        assert cache.get(f"{source_prefix}{expected_a}") == 3
        assert cache.get(f"{source_prefix}{expected_b}") == 1

    def test_keyed_digest_domain_separates_purposes_and_depends_on_secret(
        self, settings
    ):
        value = "203.0.113.7"
        settings.SECRET_KEY = "domain-key-one"
        source_one = oauth_registration_limit._keyed_digest(
            "mcp_oauth_register_source", value
        )
        network_one = oauth_registration_limit._keyed_digest(
            "mcp_oauth_register_network", value
        )

        settings.SECRET_KEY = "domain-key-two"
        source_two = oauth_registration_limit._keyed_digest(
            "mcp_oauth_register_source", value
        )
        network_two = oauth_registration_limit._keyed_digest(
            "mcp_oauth_register_network", value
        )

        assert len(source_one) == 16
        assert len(network_one) == 16
        assert source_one != network_one
        assert source_one != source_two
        assert network_one != network_two
        assert source_one != _bare_sha256_prefix(value)
        assert network_one != _bare_sha256_prefix(value)
