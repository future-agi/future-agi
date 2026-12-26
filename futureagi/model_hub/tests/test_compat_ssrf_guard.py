"""Unit tests for model_hub._compat.ssrf_guard (private/loopback/redirect/deadline/TLS)."""

from __future__ import annotations

import ipaddress
import os
import socket
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.test import override_settings

from model_hub._compat import ssrf_guard


class TestClassifyIpAndUrlValidation:
    @pytest.mark.parametrize(
        ("raw_ip", "expected"),
        [
            ("93.184.216.34", ssrf_guard.IPClass.PUBLIC),
            ("2606:2800:220:1:248:1893:25c8:1946", ssrf_guard.IPClass.PUBLIC),
            ("127.0.0.1", ssrf_guard.IPClass.NEVER),
            ("::1", ssrf_guard.IPClass.NEVER),
            ("10.0.0.1", ssrf_guard.IPClass.PRIVATE),
            ("172.16.4.5", ssrf_guard.IPClass.PRIVATE),
            ("192.168.1.25", ssrf_guard.IPClass.PRIVATE),
            ("169.254.169.254", ssrf_guard.IPClass.NEVER),
            ("fd00:ec2::254", ssrf_guard.IPClass.NEVER),
            ("fe80::1", ssrf_guard.IPClass.NEVER),
            ("100.64.0.1", ssrf_guard.IPClass.PRIVATE),
            ("0.0.0.0", ssrf_guard.IPClass.NEVER),
            ("::", ssrf_guard.IPClass.NEVER),
            ("::ffff:127.0.0.1", ssrf_guard.IPClass.NEVER),
            ("::ffff:169.254.169.254", ssrf_guard.IPClass.NEVER),
            ("::ffff:10.1.2.3", ssrf_guard.IPClass.PRIVATE),
        ],
    )
    def test_classify_ip_categories(self, raw_ip, expected):
        assert ssrf_guard.classify_ip(ipaddress.ip_address(raw_ip)) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "ftp://example.com/data.csv",
            "gopher://127.0.0.1:6379/_INFO",
            "javascript:alert(1)",
            "",
        ],
    )
    def test_assert_url_host_public_rejects_disallowed_schemes(self, url):
        assert ssrf_guard.is_valid_url(url) is False
        with pytest.raises(ssrf_guard.SsrfBlocked):
            ssrf_guard.assert_url_host_public(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://127.0.0.1/secret",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.5/internal",
            "https://[::1]/loopback",
            "https://[::ffff:127.0.0.1]/mapped",
            "https://[::ffff:169.254.169.254]/mapped-meta",
        ],
    )
    def test_assert_url_host_public_refuses_private_loopback_and_metadata(self, url):
        with pytest.raises(ssrf_guard.SsrfBlocked):
            ssrf_guard.assert_url_host_public(url)

    def test_assert_url_host_public_raises_host_not_resolved_on_dns_error(self):
        with (
            patch.object(
                socket,
                "getaddrinfo",
                side_effect=socket.gaierror(socket.EAI_NONAME, "not found"),
            ),
            pytest.raises(ssrf_guard.HostNotResolved),
        ):
            ssrf_guard.assert_url_host_public("https://nonexistent.invalid/path")

    def test_assert_url_host_public_accepts_public_dns_resolution(self):
        fake_addr = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ]
        with patch.object(socket, "getaddrinfo", return_value=fake_addr):
            ssrf_guard.assert_url_host_public("https://example.com/resource")


class TestSafeFetchRedirectsAndTransport:
    def test_hosted_deployment_refuses_cleartext_http(self):
        with (
            override_settings(CLOUD_DEPLOYMENT="us"),
            pytest.raises(ssrf_guard.HttpsRequired) as exc_info,
        ):
            ssrf_guard.safe_fetch("http://example.com/data.json", method="GET")
        assert ssrf_guard.HOSTED_HTTPS_REQUIRED_MESSAGE in str(exc_info.value)

    def test_redirect_to_loopback_ip_is_refused(self):
        def fake_getaddrinfo(host, port, *args, **kwargs):
            ip = (
                "127.0.0.1"
                if host in ("127.0.0.1", "internal.example")
                else "93.184.216.34"
            )
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443))]

        redirect_resp = MagicMock()
        redirect_resp.status = 302
        redirect_resp.headers = {"Location": "https://internal.example/admin"}
        redirect_resp.release_conn = MagicMock()

        pool = MagicMock()
        pool.request.return_value = redirect_resp
        pool.close = MagicMock()

        with (
            patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo),
            patch.object(ssrf_guard, "_open_pinned_pool", return_value=pool),
            pytest.raises(ssrf_guard.SsrfBlocked),
        ):
            ssrf_guard.safe_fetch("https://example.com/start", method="GET")
        redirect_resp.release_conn.assert_called()

    def test_https_to_http_redirect_downgrade_is_refused(self):
        fake_public = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ]
        redirect_resp = MagicMock()
        redirect_resp.status = 302
        redirect_resp.headers = {"Location": "http://example.com/downgraded"}
        redirect_resp.release_conn = MagicMock()

        pool = MagicMock()
        pool.request.return_value = redirect_resp
        pool.close = MagicMock()

        with (
            patch.object(socket, "getaddrinfo", return_value=fake_public),
            patch.object(ssrf_guard, "_open_pinned_pool", return_value=pool),
            pytest.raises(ssrf_guard.HttpsRequired) as exc_info,
        ):
            ssrf_guard.safe_fetch("https://example.com/start", method="GET")
        assert ssrf_guard.HTTPS_DOWNGRADE_MESSAGE in str(exc_info.value)

    def test_redirect_strips_sensitive_headers_and_preserves_forwardable_headers(self):
        fake_public = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ]
        seen_headers: list[dict[str, str]] = []

        redirect_resp = MagicMock()
        redirect_resp.status = 302
        redirect_resp.headers = {"Location": "https://example.com/final"}
        redirect_resp.release_conn = MagicMock()

        ok_resp = MagicMock()
        ok_resp.status = 200
        ok_resp.headers = {"Content-Type": "text/plain"}
        ok_resp.stream.return_value = iter([b"hello"])
        ok_resp.release_conn = MagicMock()

        responses = [redirect_resp, ok_resp]

        def fake_request(method, target, **kwargs):
            seen_headers.append(dict(kwargs.get("headers") or {}))
            return responses.pop(0)

        pool = MagicMock()
        pool.request.side_effect = fake_request
        pool.close = MagicMock()

        with (
            patch.object(socket, "getaddrinfo", return_value=fake_public),
            patch.object(ssrf_guard, "_open_pinned_pool", return_value=pool),
        ):
            result = ssrf_guard.safe_fetch(
                "https://example.com/start",
                method="GET",
                headers={
                    "Authorization": "Bearer top-secret",
                    "X-Api-Key": "secret-key",
                    "Cookie": "session=abc",
                    "Accept": "application/json",
                    "User-Agent": "unit-test",
                },
            )

        assert result.status_code == 200
        assert result.content == b"hello"
        assert len(seen_headers) == 2
        first_hop = {k.lower(): v for k, v in seen_headers[0].items()}
        second_hop = {k.lower(): v for k, v in seen_headers[1].items()}
        assert first_hop["authorization"] == "Bearer top-secret"
        assert "authorization" not in second_hop
        assert "x-api-key" not in second_hop
        assert "cookie" not in second_hop
        assert second_hop["accept"] == "application/json"
        assert second_hop["user-agent"] == "unit-test"

    def test_safe_fetch_enforces_max_bytes(self):
        fake_public = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ]
        big_resp = MagicMock()
        big_resp.status = 200
        big_resp.headers = {"Content-Length": "1024"}
        big_resp.stream.return_value = iter([b"x" * 1024])
        big_resp.release_conn = MagicMock()

        pool = MagicMock()
        pool.request.return_value = big_resp
        pool.close = MagicMock()

        with (
            patch.object(socket, "getaddrinfo", return_value=fake_public),
            patch.object(ssrf_guard, "_open_pinned_pool", return_value=pool),
            pytest.raises(ssrf_guard.BodyTooLarge),
        ):
            ssrf_guard.safe_fetch("https://example.com/big", method="GET", max_bytes=64)

    def test_run_before_deadline_raises_timeout(self):
        with pytest.raises(TimeoutError):
            ssrf_guard.run_before_deadline(time.sleep, (0.25,), time.monotonic() + 0.02)


class TestEndpointPolicyAndGuardedHttpxClient:
    def test_model_endpoint_policy_hosted_and_env_deny_private(self):
        with override_settings(CLOUD_DEPLOYMENT="us"):
            assert (
                ssrf_guard.model_endpoint_policy()
                == ssrf_guard.EndpointPolicy.PUBLIC_ONLY
            )

        with (
            override_settings(CLOUD_DEPLOYMENT=None),
            patch.dict(
                os.environ,
                {"CUSTOM_MODEL_DENY_PRIVATE_ENDPOINTS": "true"},
                clear=False,
            ),
        ):
            assert (
                ssrf_guard.model_endpoint_policy()
                == ssrf_guard.EndpointPolicy.PUBLIC_ONLY
            )

        policy = ssrf_guard.EndpointPolicy.PUBLIC_ONLY
        with pytest.raises(ssrf_guard.EndpointBlocked):
            ssrf_guard.check_endpoint_url(
                "https://169.254.169.254/latest/meta-data/", policy=policy
            )
        with pytest.raises(ssrf_guard.EndpointBlocked):
            ssrf_guard.check_endpoint_url(
                "https://127.0.0.1:8080/v1/chat", policy=policy
            )
        with pytest.raises(ssrf_guard.EndpointBlocked):
            ssrf_guard.check_endpoint_url(
                "https://10.0.0.10:8080/v1/chat", policy=policy
            )

    def test_metadata_and_forwarding_headers_are_classified_for_stripping(self):
        assert ssrf_guard.is_metadata_or_forwarding_header("X-Forwarded-For") is True
        assert ssrf_guard.is_metadata_or_forwarding_header("Metadata-Flavor") is True
        assert (
            ssrf_guard.is_metadata_or_forwarding_header("X-Aws-Ec2-Metadata-Token")
            is True
        )
        assert ssrf_guard.is_stripped_endpoint_header("Host") is True
        assert ssrf_guard.is_stripped_endpoint_header("Content-Type") is False

    def test_guarded_httpx_client_refuses_loopback_endpoint_under_public_only(self):
        client = ssrf_guard.guarded_httpx_client(
            policy=ssrf_guard.EndpointPolicy.PUBLIC_ONLY, timeout=2.0
        )
        try:
            with pytest.raises(ssrf_guard.EndpointBlocked):
                client.post("https://127.0.0.1:9999/v1/completions", json={"x": 1})
        finally:
            client.close()
        assert isinstance(client._transport, ssrf_guard.GuardedHTTPTransport)
        assert isinstance(client, httpx.Client)
