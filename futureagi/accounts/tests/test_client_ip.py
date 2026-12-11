"""
Tests for accounts.authentication.get_client_ip with no proxy listed.

With AUTH_TRUSTED_PROXY_CIDRS empty, X-Forwarded-For never changes the
address: every request is keyed on its connection (REMOTE_ADDR), and the
private IPv4 ranges stay non-routable. Malformed values never raise.
"""

import json
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory

from accounts.authentication import (
    MAX_LOGIN_ATTEMPTS_PER_HOUR,
    AuthMonitoringMiddleware,
    get_client_ip,
)

REMOTE = "203.0.113.7"


@pytest.fixture(autouse=True)
def no_listed_proxy(settings, monkeypatch):
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""


def _request(
    forwarded_for=None,
    remote_addr=REMOTE,
    path="/api/health/",
    method="get",
):
    req = getattr(RequestFactory(), method)(path)
    if forwarded_for is not None:
        req.META["HTTP_X_FORWARDED_FOR"] = forwarded_for
    if remote_addr is None:
        req.META.pop("REMOTE_ADDR", None)
    else:
        req.META["REMOTE_ADDR"] = remote_addr
    return req


@pytest.mark.unit
class TestForwardedForIsIgnored:
    """Without a listed proxy the header never picks the address."""

    @pytest.mark.parametrize(
        "forwarded_for",
        [
            "1.2.3.4",
            "1.2.3.4, 10.0.0.1",
            "  8.8.8.8  ,  10.0.0.1",
            "10.1.2.3, 8.8.8.8",
            "2001:db8::1",
            "fd00::1, 1.2.3.4",
            "1.2.3.4:5555",
            "[2001:db8::1]:8080",
            "::ffff:1.2.3.4",
            "a.b.c.d, 8.8.4.4",
            "",
        ],
    )
    def test_connection_address_is_used(self, forwarded_for):
        assert get_client_ip(_request(forwarded_for)) == (REMOTE, True)

    def test_no_forwarded_for_uses_remote_addr(self):
        assert get_client_ip(_request()) == (REMOTE, True)

    def test_varying_the_header_keeps_one_address(self):
        headers = [f"198.51.100.{i}, 10.0.0.2" for i in range(1, 6)]
        addresses = {get_client_ip(_request(h))[0] for h in headers}
        assert addresses == {REMOTE}

    @pytest.mark.parametrize(
        "remote_addr, expected",
        [
            ("10.0.0.0", ("10.0.0.0", False)),
            ("10.255.255.255", ("10.255.255.255", False)),
            ("11.0.0.0", ("11.0.0.0", True)),
            ("172.15.255.255", ("172.15.255.255", True)),
            ("172.16.0.0", ("172.16.0.0", False)),
            ("172.31.255.255", ("172.31.255.255", False)),
            ("172.32.0.0", ("172.32.0.0", True)),
            ("192.168.0.0", ("192.168.0.0", False)),
            ("192.168.255.255", ("192.168.255.255", False)),
            ("192.169.0.0", ("192.169.0.0", True)),
            ("127.0.0.1", ("127.0.0.1", True)),
            ("2001:db8::1", ("2001:db8::1", True)),
            ("::ffff:10.0.0.1", ("10.0.0.1", False)),
        ],
    )
    def test_routability_of_the_connection_address(self, remote_addr, expected):
        request = _request("1.2.3.4", remote_addr=remote_addr)
        assert get_client_ip(request) == expected


@pytest.mark.unit
class TestMalformedValuesDoNotRaise:
    """Malformed values are handled without raising."""

    @pytest.mark.parametrize(
        "forwarded_for",
        [
            "a.b.c.d",
            "1.2.3.",
            "1.2.3.4.5",
            "999.1.1.1",
            "garbage",
            ",",
            " , , ",
            "[::1",
            "1.2.3.4:5:6",
            "\x00",
        ],
    )
    def test_malformed_header_keeps_remote_addr(self, forwarded_for):
        assert get_client_ip(_request(forwarded_for)) == (REMOTE, True)

    @pytest.mark.parametrize("remote_addr", [None, "", "garbage", "fe80::1%eth0"])
    def test_unreadable_remote_addr(self, remote_addr):
        request = _request("1.2.3.4", remote_addr=remote_addr)
        assert get_client_ip(request) == ("unknown", False)


@pytest.mark.unit
class TestMiddlewareKeysOnTheConnection:
    """AuthMonitoringMiddleware counts and blocks the connection's address."""

    @pytest.fixture(autouse=True)
    def _non_oss(self):
        with patch("accounts.authentication.is_oss", return_value=False):
            yield

    @pytest.fixture(autouse=True)
    def _clear_cache(self):
        cache.clear()
        yield
        cache.clear()

    def _middleware(self, status=200):
        return AuthMonitoringMiddleware(lambda r: HttpResponse("OK", status=status))

    @pytest.mark.parametrize(
        "forwarded_for", ["1.2.3.4:5555", "::ffff:1.2.3.4", "a.b.c.d", "1.2.3."]
    )
    def test_request_is_served(self, forwarded_for):
        resp = self._middleware()(_request(forwarded_for))
        assert resp.status_code == 200

    @pytest.mark.parametrize("forwarded_for", [None, "198.51.100.9", "1.2.3.4:5555"])
    def test_block_on_the_connection_applies_whatever_the_header(self, forwarded_for):
        cache.set(f"blocked_ip_{REMOTE}", True, 3600)
        req = _request(forwarded_for, path="/admin/login/")
        resp = self._middleware()(req)
        assert resp.status_code == 403
        assert json.loads(resp.content)["result"]["error_code"] == "LOGIN_IP_BLOCKED"

    def test_block_on_a_forwarded_address_does_not_apply(self):
        cache.set("blocked_ip_198.51.100.9", True, 3600)
        req = _request("198.51.100.9", path="/admin/login/")
        assert self._middleware()(req).status_code == 200

    def test_failed_sign_ins_share_one_budget_whatever_the_header(self):
        middleware = self._middleware(status=400)
        statuses = []
        for i in range(MAX_LOGIN_ATTEMPTS_PER_HOUR + 1):
            req = _request(f"198.51.100.{i + 1}", path="/admin/login/", method="post")
            statuses.append(middleware(req).status_code)
        assert statuses[-1] == 403
        assert 403 not in statuses[:-1]

    def test_block_applies_to_address_without_port(self, settings):
        settings.AUTH_TRUSTED_PROXY_CIDRS = REMOTE + "/32"
        settings.AUTH_SECURITY_IP_LIMIT = 1
        middleware = self._middleware()
        for port, expected in [(5555, 200), (6666, 429)]:
            req = RequestFactory().post(
                "/api/accounts/signup/",
                REMOTE_ADDR=REMOTE,
                HTTP_X_FORWARDED_FOR=f"198.51.100.9:{port}",
            )
            resp = middleware(req)
            assert resp.status_code == expected
        assert json.loads(resp.content)["result"]["error_code"] == "AUTH_RATE_LIMITED"
