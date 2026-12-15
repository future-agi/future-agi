"""Regression tests for client_ip trusted proxy parsing, IPv6 /64 peers, and deleted org role clearing."""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory, override_settings

from accounts.authentication import APIKeyAuthentication
from tfc.utils import client_ip


def test_unparseable_trusted_proxy_cidrs_logs_once_and_counts_as_unset():
    client_ip._UNPARSEABLE_LOGGED.clear()
    client_ip._trusted_networks.cache_clear()

    with (
        override_settings(AUTH_TRUSTED_PROXY_CIDRS="not-a-cidr,also-invalid"),
        patch.object(client_ip, "_logger") as mock_logger,
    ):
        assert client_ip.trusted_proxies_configured() is False
        assert client_ip.trusted_proxies_configured() is False
        assert mock_logger.warning.call_count == 1
        assert (
            mock_logger.warning.call_args.args[0]
            == "trusted_proxy_setting_unparseable_ignored"
        )


def test_get_auth_peer_aggregates_ipv6_to_slash_64():
    rf = RequestFactory()
    with override_settings(AUTH_TRUSTED_PROXY_CIDRS=""):
        req1 = rf.post("/accounts/token/", REMOTE_ADDR="2001:db8:abcd:1234::1")
        req2 = rf.post("/accounts/token/", REMOTE_ADDR="2001:db8:abcd:1234::ffff")
        assert client_ip.get_auth_peer(req1) == "2001:db8:abcd:1234::/64"
        assert client_ip.get_auth_peer(req2) == "2001:db8:abcd:1234::/64"

        req_v4 = rf.post("/accounts/token/", REMOTE_ADDR="203.0.113.10")
        assert client_ip.get_auth_peer(req_v4) == "203.0.113.10"


def test_no_organization_path_clears_cached_legacy_role():
    rf = RequestFactory()
    request = rf.get("/accounts/user/me/")
    user = SimpleNamespace(
        id="u-1", organization=None, organization_id=None, role="admin"
    )

    auth = APIKeyAuthentication()
    with (
        patch.object(auth, "_resolve_organization", return_value=None),
        patch.object(auth, "_refuse_selection_without_organization"),
        patch.object(auth, "_bind_request_scope"),
    ):
        auth._set_workspace_context(request, user)

    assert user.role is None
