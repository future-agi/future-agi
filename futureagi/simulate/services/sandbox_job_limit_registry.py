"""Where a deployment registers its per-plan cap on hosted sandbox jobs.

``AppConfig.ready()`` imports this during ``django.setup()``, so it imports
nothing from the application. Anything loaded that early can log before a worker
has configured its logging, and keeps the earlier format.
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID


class OrgJobLimitResolver(Protocol):
    def get_org_hosted_job_limit(self, organization_id: UUID) -> int | None:
        """Concurrent-job cap for the org's plan.

        ``None`` means none is configured, ``-1`` unlimited and ``0`` disabled.
        """
        ...


class NullOrgJobLimitResolver:
    def get_org_hosted_job_limit(self, organization_id: UUID) -> int | None:
        del organization_id
        return None


_RESOLVER_STATE: dict[str, OrgJobLimitResolver] = {
    "resolver": NullOrgJobLimitResolver()
}


def register_org_job_limit_resolver(resolver: OrgJobLimitResolver) -> None:
    _RESOLVER_STATE["resolver"] = resolver


def get_org_job_limit_resolver() -> OrgJobLimitResolver:
    return _RESOLVER_STATE["resolver"]
