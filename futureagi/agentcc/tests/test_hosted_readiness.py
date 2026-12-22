import json
from unittest.mock import patch

import pytest
from django.test import RequestFactory

from agentcc.readiness import readiness


@pytest.mark.parametrize(
    "database,shared,expected,reason",
    [
        (False, True, 503, "database_or_schema"),
        (True, False, 503, "shared_state"),
        (True, True, 200, None),
    ],
)
def test_hosted_readiness_dependencies(database, shared, expected, reason):
    with (
        patch("agentcc.readiness.deployment_profile", return_value="hosted"),
        patch("agentcc.readiness.validate_hosted_configuration"),
        patch(
            "agentcc.readiness.hosted_gateway_public_url_missing", return_value=False
        ),
        patch("agentcc.readiness.database_ready", return_value=database),
        patch("agentcc.readiness.shared_state_ready", return_value=shared),
    ):
        response = readiness(RequestFactory().get("/readyz/"))
    assert response.status_code == expected
    assert json.loads(response.content).get("reason") == reason
    assert response["Cache-Control"] == "no-store"


def test_readiness_does_not_expose_dependency_exception():
    with (
        patch("agentcc.readiness.deployment_profile", return_value="hosted"),
        patch("agentcc.readiness.validate_hosted_configuration"),
        patch(
            "agentcc.readiness.hosted_gateway_public_url_missing", return_value=False
        ),
        patch(
            "agentcc.readiness.database_ready",
            side_effect=RuntimeError("sensitive-dsn"),
        ),
    ):
        response = readiness(RequestFactory().get("/readyz/"))
    assert response.status_code == 503
    assert b"sensitive-dsn" not in response.content


def test_readiness_reports_missing_hosted_gateway_public_url():
    with (
        patch("agentcc.readiness.deployment_profile", return_value="hosted"),
        patch("agentcc.readiness.validate_hosted_configuration"),
        patch("agentcc.readiness.hosted_gateway_public_url_missing", return_value=True),
    ):
        response = readiness(RequestFactory().get("/readyz/"))
    assert response.status_code == 503
    assert json.loads(response.content) == {
        "status": "not_ready",
        "reason": "gateway_public_url",
    }
    assert response["Cache-Control"] == "no-store"


def test_gateway_configuration_and_hosted_profile_helpers(monkeypatch):
    from django.core.exceptions import ImproperlyConfigured

    from agentcc.gateway_configuration import (
        _is_nonlocal_https_url,
        hosted_gateway_public_url_missing,
        is_hosted_gateway,
        validate_hosted_gateway_public_url,
    )
    from agentcc.hosted import deployment_profile

    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    monkeypatch.delenv("AGENTCC_GATEWAY_PUBLIC_URL", raising=False)
    assert deployment_profile() == "hosted"
    assert is_hosted_gateway() is True
    assert hosted_gateway_public_url_missing() is True

    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://gateway.futureagi.com")
    assert hosted_gateway_public_url_missing() is False
    validate_hosted_gateway_public_url()

    assert _is_nonlocal_https_url("https://gateway.futureagi.com") is True
    assert _is_nonlocal_https_url("http://gateway.futureagi.com") is False
    assert _is_nonlocal_https_url("https://localhost:8443") is False
    assert _is_nonlocal_https_url("https://127.0.0.1") is False
    assert _is_nonlocal_https_url("https://0x7f.1") is False

    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "http://localhost:8080")
    with pytest.raises(ImproperlyConfigured, match="AGENTCC_GATEWAY_PUBLIC_URL"):
        validate_hosted_gateway_public_url()

    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "bogus")
    with pytest.raises(ImproperlyConfigured, match="AGENTCC_DEPLOYMENT_PROFILE"):
        deployment_profile()


def test_is_org_gateway_admin_role_delegates_to_is_gateway_admin():
    from types import SimpleNamespace
    from typing import Any

    from agentcc.permissions import IsOrgGatewayAdminRole

    perm = IsOrgGatewayAdminRole()
    req: Any = SimpleNamespace()
    with patch("agentcc.permissions.is_gateway_admin", return_value=True):
        assert perm.has_permission(req, None) is True
    with patch("agentcc.permissions.is_gateway_admin", return_value=False):
        assert perm.has_permission(req, None) is False


def test_mcp_admin_disabled_and_unscoped_status_handling():
    from types import SimpleNamespace
    from typing import Any

    from agentcc.services import mcp_admin
    from agentcc.services.gateway_client import GatewayClientError

    assert mcp_admin.org_status(None)["enabled"] is False
    assert mcp_admin.org_tools(None) == []

    org: Any = SimpleNamespace(id="org-123")
    with (
        patch.object(mcp_admin, "org_server_ids", return_value=frozenset({"srv-1"})),
        patch.object(
            mcp_admin.gateway_mcp,
            "get_status",
            side_effect=GatewayClientError("not found", 404, "not_found"),
        ),
    ):
        status = mcp_admin.org_status(org)
    assert status["enabled"] is False
    assert status["reason"] == mcp_admin.GATEWAY_MCP_DISABLED

    with (
        patch.object(mcp_admin, "org_server_ids", return_value=frozenset({"srv-1"})),
        patch.object(
            mcp_admin.gateway_mcp,
            "get_status",
            return_value={"enabled": True, "servers": []},
        ),
    ):
        status = mcp_admin.org_status(org)
    assert status["enabled"] is False
    assert status["reason"] == mcp_admin.GATEWAY_NOT_ORG_SCOPED


def test_readiness_uses_isolated_bounded_database_connection():
    from agentcc.readiness import database_ready

    with (
        patch("agentcc.readiness.connections") as connections,
        patch(
            "agentcc.readiness.required_migrations",
            return_value=({("prism", "0051")}, {}),
        ),
    ):
        clone = connections.__getitem__.return_value.copy.return_value
        clone.vendor = "postgresql"
        clone.settings_dict = {"OPTIONS": {"connect_timeout": 60}}
        cursor = clone.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = []
        assert not database_ready()
        cursor.fetchall.return_value = [("prism", "0051")]
        assert database_ready()
        assert clone.settings_dict["OPTIONS"]["connect_timeout"] == 2
        assert "statement_timeout=1000" in clone.settings_dict["OPTIONS"]["options"]
        assert clone.close.call_count == 2


def test_readiness_deadline_does_not_queue_or_reuse_late_success():
    import threading
    import time

    import agentcc.readiness as probe

    release = threading.Event()

    def stalled():
        release.wait(2)
        return None

    try:
        with (
            patch.object(probe, "PROBE_DEADLINE_SECONDS", 0.02),
            patch.object(probe, "_check_dependencies", side_effect=stalled) as checks,
        ):
            started = time.monotonic()
            first = readiness(RequestFactory().get("/readyz/"))
            second = readiness(RequestFactory().get("/readyz/"))
            assert first.status_code == second.status_code == 503
            assert time.monotonic() - started < 0.5
            assert checks.call_count == 1
            release.set()
            assert probe._probe_state.pending is not None
            probe._probe_state.pending.result(timeout=1)
        with patch.object(probe, "_check_dependencies", return_value="shared_state"):
            # A late success from the old probe must not make this one green.
            assert readiness(RequestFactory().get("/readyz/")).status_code == 503
    finally:
        release.set()
