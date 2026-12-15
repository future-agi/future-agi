"""Regression tests for OME-1867 and OME-1881 on #8894 (webhooks)."""

from __future__ import annotations

import ipaddress
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from webhooks import api_endpoint_ops, api_offboarding, api_test, api_validation
from webhooks.api_errors import WebhookApiError
from webhooks.core.addresses import display_url, origin_only_url
from webhooks.core.ipclass import NEVER, classify
from webhooks.core.signing import custom_header_problems


@pytest.mark.unit
def test_ome1867_required_release_imports_and_workspace_helpers_resolve():
    from accounts.models.workspace import (
        WorkspaceMembership,
        effective_seat_level,
        seat_admits_workspace_admin,
    )
    from accounts.tests import hard_erase_fixture, personal_keys
    from tfc.utils import ssrf_post

    assert hasattr(ssrf_post, "safe_post")
    assert callable(effective_seat_level)
    assert callable(seat_admits_workspace_admin)
    assert hasattr(WorkspaceMembership, "effective_level")
    assert hard_erase_fixture is not None
    assert personal_keys is not None


@pytest.mark.unit
def test_ome1881_offboarding_fails_closed_when_permission_check_raises():
    ep = SimpleNamespace(id="ep-1")
    with (
        patch.object(
            api_offboarding.Endpoint.objects,
            "filter",
            return_value=MagicMock(order_by=MagicMock(return_value=[ep])),
        ),
        patch.object(
            api_offboarding,
            "may_still_manage",
            side_effect=RuntimeError("db lookup boom"),
        ),
        patch.object(api_offboarding, "_org", return_value=SimpleNamespace(id="org-1")),
        patch.object(api_offboarding, "_turn_off", return_value=True) as mock_turn_off,
    ):
        turned_off = api_offboarding.reconcile_owner("org-1", "user-1")

    assert turned_off == ["ep-1"]
    mock_turn_off.assert_called_once()


@pytest.mark.unit
def test_ome1881_display_url_masks_capability_paths_and_origin_only_strips_path():
    # Single short path segment keeps readability (existing contract), query value masked.
    assert (
        display_url("https://hooks.acme.ai/omega?token=secret123")
        == "https://hooks.acme.ai/omega?token=…"
    )
    # Multi-segment capability URLs mask trailing secret segments.
    masked = display_url("https://hooks.slack.com/services/T0000/B0000/supersecretkey")
    assert "supersecretkey" not in masked
    assert masked == "https://hooks.slack.com/services/…"
    # Deleted endpoints retain scheme + host only.
    assert (
        origin_only_url("https://hooks.slack.com/services/T0000/B0000/secret?k=v")
        == "https://hooks.slack.com"
    )


@pytest.mark.unit
def test_ome1881_gce_ipv6_metadata_is_never_and_metadata_headers_are_reserved():
    assert classify(ipaddress.ip_address("fd20:ce::254")) == NEVER
    problems = custom_header_problems(
        {
            "Metadata-Flavor": "Google",
            "X-Aws-Ec2-Metadata-Token": "tok",
            "X-Custom-Ok": "1",
        }
    )
    bad_names = {p.name for p in problems}
    assert "Metadata-Flavor" in bad_names
    assert "X-Aws-Ec2-Metadata-Token" in bad_names
    assert "X-Custom-Ok" not in bad_names


@pytest.mark.unit
def test_ome1881_member_cannot_rotate_or_revoke_secret_of_admin_body_endpoint():
    caller = MagicMock()

    def _require(perm, ws):
        if perm == api_endpoint_ops.ADMIN:
            raise WebhookApiError("WEBHOOK_FORBIDDEN", "admin required")

    caller.require.side_effect = _require
    ep = SimpleNamespace(id="ep-1", workspace_id="ws-1")

    with patch("webhooks.api_endpoints._carries_admin_bodies", return_value=True):
        with pytest.raises(WebhookApiError) as exc_rot:
            api_endpoint_ops.rotate_secret(caller, ep, None, None)
        assert exc_rot.value.code == "WEBHOOK_FORBIDDEN"

        with pytest.raises(WebhookApiError) as exc_rev:
            api_endpoint_ops.revoke_previous(caller, ep)
        assert exc_rev.value.code == "WEBHOOK_FORBIDDEN"


@pytest.mark.unit
def test_ome1881_per_host_endpoint_cap_and_bounded_test_wait():
    assert api_test.TEST_WAIT_S <= 5.0
    fake_qs = MagicMock()
    fake_qs.exclude.return_value = fake_qs
    fake_qs.count.return_value = 5
    fake_qs.filter.return_value.count.return_value = (
        api_validation.MAX_ENDPOINTS_PER_HOST
    )

    with patch.object(api_validation.Endpoint.objects, "filter", return_value=fake_qs):
        with pytest.raises(WebhookApiError) as exc:
            api_validation.check_endpoint_limits(
                "org-1", None, host="hooks.target.example"
            )
    assert exc.value.code == "WEBHOOK_ENDPOINT_LIMIT"
