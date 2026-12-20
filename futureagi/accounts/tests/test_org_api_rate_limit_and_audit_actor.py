"""Regression tests for post-auth per-org API rate limiting and audit actor resolution."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import RequestFactory
from rest_framework.exceptions import Throttled

from accounts.authentication import APIKeyAuthentication
from ee.usage.middleware.rate_limit import (
    RateLimitMiddleware,
    check_org_api_rate_limit,
)
from ee.usage.services.rate_limiter import RateLimitResult
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.audit import get_current_actor


def test_bind_request_scope_enforces_org_rate_limit_and_avoids_double_count():
    rf = RequestFactory()
    org = SimpleNamespace(id="org-rl-1")

    # Over-limit request raises DRF Throttled (429) for JWT/API-key callers.
    req = rf.get("/model-hub/datasets/")
    denied = RateLimitResult(
        allowed=False,
        reason="API rate limit exceeded",
        current=61,
        limit=60,
        retry_after=45,
    )
    with patch("ee.usage.services.rate_limiter.RateLimiter.check", return_value=denied):
        with pytest.raises(Throttled) as exc_info:
            APIKeyAuthentication._bind_request_scope(
                req, organization=org, workspace=None
            )
        assert exc_info.value.wait == 45

    # Allowed request checked once by middleware is not double-counted in DRF auth.
    req2 = rf.get("/model-hub/datasets/")
    req2.user = SimpleNamespace(is_authenticated=True, organization=org)
    allowed = RateLimitResult(allowed=True, current=1, limit=60, retry_after=0)
    with patch(
        "ee.usage.services.rate_limiter.RateLimiter.check", return_value=allowed
    ) as mock_check:
        mw = RateLimitMiddleware(lambda r: SimpleNamespace(status_code=200))
        mw(req2)
        APIKeyAuthentication._bind_request_scope(req2, organization=org, workspace=None)
        assert mock_check.call_count == 1


def test_check_org_api_rate_limit_skips_health_and_options():
    rf = RequestFactory()
    org = SimpleNamespace(id="org-rl-2")
    with patch("ee.usage.services.rate_limiter.RateLimiter.check") as mock_check:
        assert check_org_api_rate_limit(rf.get("/health"), org) is None
        assert check_org_api_rate_limit(rf.options("/model-hub/datasets/"), org) is None
        mock_check.assert_not_called()


def test_bearer_auth_propagates_org_rate_limit_throttled():
    rf = RequestFactory()
    req = rf.get("/model-hub/datasets/", HTTP_AUTHORIZATION="Bearer dummy-jwt-token")
    org = SimpleNamespace(id="org-rl-bearer")
    user = SimpleNamespace(id="user-rl-bearer", is_active=True, organization=org)
    denied = RateLimitResult(
        allowed=False,
        reason="API rate limit exceeded",
        current=61,
        limit=60,
        retry_after=45,
    )
    auth = APIKeyAuthentication()
    with (
        patch(
            "accounts.authentication.decode_token",
            return_value=(user, "dummy-jwt-token", None),
        ),
        patch.object(auth, "_bind_user_context"),
        patch.object(
            auth,
            "_set_workspace_context",
            side_effect=lambda r, u: APIKeyAuthentication._bind_request_scope(
                r, organization=org, workspace=None
            ),
        ),
        patch("ee.usage.services.rate_limiter.RateLimiter.check", return_value=denied),
    ):
        with pytest.raises(Throttled) as exc_info:
            auth.authenticate(req)
        assert exc_info.value.wait == 45


def test_audit_actor_resolves_drf_authenticated_user_from_workspace_context():
    clear_workspace_context()
    admin_user = SimpleNamespace(id="admin-1", is_authenticated=True)
    try:
        set_workspace_context(workspace=None, organization=None, user=admin_user)
        assert get_current_actor() is admin_user
    finally:
        clear_workspace_context()
