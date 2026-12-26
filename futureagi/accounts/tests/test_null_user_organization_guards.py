"""Regression tests for accounts whose legacy User.organization FK is NULL."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.http import JsonResponse
from django.test import RequestFactory

from accounts.models.organization import Organization
from accounts.models.organization_membership import Level, OrganizationMembership
from accounts.models.user import User
from ee.usage.middleware.rate_limit import RateLimitMiddleware
from tfc.middleware.workspace_context import workspace_context


@pytest.mark.django_db
class TestNullUserOrganizationGuards:
    def test_signals_do_not_copy_context_organization_onto_user(self):
        context_org = Organization.objects.create(name="Context Org")
        with workspace_context(None, organization=context_org):
            user = User.objects.create_user(
                email="null-org-signal@futureagi.com",
                password="testpassword123",
                is_active=False,
                organization=None,
            )
            user.refresh_from_db()
            assert user.organization_id is None

            # Subsequent saves without update_fields must also leave organization NULL.
            user.name = "Updated Name"
            user.save()
            user.refresh_from_db()
            assert user.organization_id is None

    def test_rate_limit_middleware_resolves_active_membership_when_user_org_is_none(
        self,
    ):
        active_org = Organization.objects.create(name="Active Membership Org")
        user = User.objects.create_user(
            email="null-org-ratelimit@futureagi.com",
            password="testpassword123",
            is_active=True,
            organization=None,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=active_org,
            level=Level.MEMBER,
            is_active=True,
        )

        request = RequestFactory().get("/model-hub/evals/")
        request.user = user
        denied = SimpleNamespace(
            allowed=False,
            reason="Rate limit exceeded",
            limit=10,
            remaining=0,
            reset_at=1700000000,
            retry_after=30,
        )

        middleware = RateLimitMiddleware(lambda _req: JsonResponse({"ok": True}))
        with patch(
            "ee.usage.services.rate_limiter.RateLimiter.check",
            return_value=denied,
        ) as mock_check:
            response = middleware(request)

        assert response.status_code == 429
        mock_check.assert_called_once_with(str(active_org.id), "api")
