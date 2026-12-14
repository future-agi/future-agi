"""Cloud's per-plan cap on concurrent hosted sandbox jobs.

The value is the ``max_hosted_sandbox_jobs`` plan entitlement: an organization's
``PlanEntitlement`` row, else its plan's default row, else billing.yaml. All
three are cached and invalidated by ``Entitlements``.
"""

from __future__ import annotations

from uuid import UUID

from ee.usage.services.entitlements import Entitlements
from simulate.services.sandbox_limits import register_org_job_limit_resolver

FEATURE = "max_hosted_sandbox_jobs"


class EntitlementJobLimitResolver:
    def get_org_hosted_job_limit(self, organization_id: UUID) -> int | None:
        # Not get_limit(): it answers 0 for "not configured", which disables.
        value = Entitlements.get_entitlement(str(organization_id), FEATURE)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value


def register_sandbox_job_limit_resolver() -> None:
    register_org_job_limit_resolver(EntitlementJobLimitResolver())
