"""Global usage seed entries must ignore ambient workspace/organization context."""

import pytest

from accounts.models import Organization
from ee.usage.models.usage import Pricing, RateLimit, ResourceLimits
from ee.usage.utils.usage_entries import create_usage_entries
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    set_workspace_context,
)


@pytest.mark.django_db
def test_create_usage_entries_ignores_stale_deleted_organization_context():
    stale_org = Organization.objects.create(name="Deleted Context Org")
    Organization.objects.filter(id=stale_org.id).delete()
    Pricing.objects.filter(organization=None).delete()
    RateLimit.objects.filter(organization=None).delete()
    ResourceLimits.objects.filter(organization=None).delete()

    try:
        set_workspace_context(organization=stale_org)
        create_usage_entries()

        assert Pricing.objects.filter(
            api_call_type__name="turing_large_evaluator", organization=None
        ).exists()
        assert RateLimit.objects.filter(organization=None).exists()
        assert ResourceLimits.objects.filter(organization=None).exists()
        assert get_current_organization() == stale_org
    finally:
        clear_workspace_context()
