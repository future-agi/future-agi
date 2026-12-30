"""Builder (non-viewer seat) plan-limit enforcement for Cloud Pricing V2.

Mirrors ``accounts.views.workspace.enforce_workspace_plan_limit``:
- Self-hosted / OSS deployments are uncapped (``DeploymentMode.is_cloud()`` is False).
- On Cloud, reads authoritative Pricing V2 limits
  (``ee.cloud.billing.entitlements_v2.check_v2_limit``) with fallback to
  ``ee.usage.services.entitlements.Entitlements.get_entitlement``.
- Locks the organization row with ``select_for_update(no_key=True)`` inside a
  transaction so concurrent invites, acceptances, promotions, or reactivations
  cannot bypass the cap.
- A builder is any user with an active organization membership above Viewer
  (``level > Level.VIEWER``) OR an active workspace seat above Viewer
  (``level > Level.WORKSPACE_VIEWER``) in an active workspace of the org.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

import structlog
from django.db import transaction

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.ee_gating import FeatureUnavailable

logger = structlog.get_logger(__name__)

BUILDERS_LIMIT_RESOURCE = "builders_limit"
PLANS_UPGRADE_URL = "/dashboard/settings/pricing"


def is_builder_level(level: int | None) -> bool:
    """True when ``level`` is a builder role (any role above read-only Viewer)."""
    return (
        level is not None and not isinstance(level, bool) and int(level) > Level.VIEWER
    )


def is_builder_role_string(role: str | None) -> bool:
    """True when a legacy org or workspace role string grants a builder seat."""
    if not role:
        return False
    org_level = Level.ORG_STRING_TO_LEVEL.get(role)
    if org_level is None:
        return False
    return is_builder_level(org_level)


def workspace_access_grants_builder(
    workspace_access: Iterable[Mapping[str, Any]] | None,
) -> bool:
    """True when any workspace access entry grants a level above Viewer."""
    if not workspace_access:
        return False
    for entry in workspace_access:
        if not isinstance(entry, Mapping):
            continue
        if is_builder_level(entry.get("level")) or is_builder_level(
            entry.get("ws_level")
        ):
            return True
        if is_builder_role_string(entry.get("role")):
            return True
    return False


def invite_grants_builder(
    org_level: int | None,
    workspace_access: Iterable[Mapping[str, Any]] | None = None,
) -> bool:
    """True when an invite grants a builder seat at org or workspace scope."""
    return is_builder_level(org_level) or workspace_access_grants_builder(
        workspace_access
    )


def count_active_builders(organization) -> int:
    """Count distinct users holding an active org or workspace builder seat."""
    org_ids = set(
        OrganizationMembership.no_workspace_objects.filter(
            organization=organization,
            is_active=True,
            deleted=False,
            level__gt=Level.VIEWER,
        ).values_list("user_id", flat=True)
    )
    ws_ids = set(
        WorkspaceMembership.no_workspace_objects.filter(
            workspace__organization=organization,
            workspace__is_active=True,
            is_active=True,
            deleted=False,
            level__gt=Level.WORKSPACE_VIEWER,
        ).values_list("user_id", flat=True)
    )
    return len(org_ids | ws_ids)


def active_builder_user_ids(organization, user_ids: Iterable[UUID]) -> set[UUID]:
    """Subset of ``user_ids`` who already hold an active org or workspace builder seat."""
    ids = [uid for uid in user_ids if uid is not None]
    if not ids:
        return set()
    org_ids = set(
        OrganizationMembership.no_workspace_objects.filter(
            organization=organization,
            user_id__in=ids,
            is_active=True,
            deleted=False,
            level__gt=Level.VIEWER,
        ).values_list("user_id", flat=True)
    )
    ws_ids = set(
        WorkspaceMembership.no_workspace_objects.filter(
            workspace__organization=organization,
            workspace__is_active=True,
            user_id__in=ids,
            is_active=True,
            deleted=False,
            level__gt=Level.WORKSPACE_VIEWER,
        ).values_list("user_id", flat=True)
    )
    return org_ids | ws_ids


def _builders_plan_limit(
    organization, current_count: int, *, increment: int = 1
) -> tuple[int | None, bool]:
    """Return ``(limit, refused)`` for adding ``increment`` builder seats.

    ``limit`` is the effective builders limit, or None when uncapped.
    ``refused`` is True when the Pricing V2 reader refused outright; the limit
    it reported is returned as-is so the refusal names the real contract limit.
    """
    try:
        from ee.cloud.billing import entitlements_v2 as ev2
    except ImportError:
        ev2 = None
    if ev2 is not None:
        try:
            result = ev2.check_v2_limit(
                organization,
                BUILDERS_LIMIT_RESOURCE,
                current_or_requested=current_count,
                increment=increment,
            )
        except Exception:
            logger.warning(
                "builders_v2_limit_check_failed",
                org_id=str(organization.id),
                exc_info=True,
            )
        else:
            if isinstance(result, dict):
                limit = result.get("limit")
                if result.get("allowed") is True:
                    return None, False
                if isinstance(limit, int) and not isinstance(limit, bool):
                    return limit, True
                return current_count, True

    from ee.usage.services.entitlements import Entitlements

    limit = Entitlements.get_entitlement(
        str(organization.id), BUILDERS_LIMIT_RESOURCE, use_cache=False
    )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        return None, False
    return limit, False


def enforce_builders_plan_limit(organization, *, increment: int = 1) -> None:
    """Refuse adding ``increment`` builder seat(s) once the org would exceed its plan limit.

    Builder counts are a cloud-plan concept, so OSS and self-hosted deployments
    are uncapped. Locks the organization row with ``select_for_update(no_key=True)``
    so concurrent invites, acceptances, promotions, or reactivations cannot race
    past the cap.
    """
    if increment <= 0:
        return
    try:
        from ee.usage.deployment import DeploymentMode
    except ImportError:
        return
    if not DeploymentMode.is_cloud():
        return

    with transaction.atomic():
        Organization.objects.select_for_update(no_key=True).filter(
            pk=organization.pk
        ).first()
        current_count = count_active_builders(organization)
        try:
            limit, refused = _builders_plan_limit(
                organization, current_count, increment=increment
            )
        except Exception:
            logger.exception("builders_limit_check_failed", org_id=str(organization.id))
            raise FeatureUnavailable(
                BUILDERS_LIMIT_RESOURCE,
                detail="Feature entitlement service is unavailable.",
                metadata={"resource": BUILDERS_LIMIT_RESOURCE},
            ) from None
        if not refused and (limit is None or current_count + increment <= limit):
            return

    noun = "builder" if limit == 1 else "builders"
    raise FeatureUnavailable(
        BUILDERS_LIMIT_RESOURCE,
        detail=(
            f"Your plan allows {limit} {noun} and this organization has "
            f"{current_count}. Upgrade your plan to add more builders."
        ),
        code="ENTITLEMENT_LIMIT",
        upgrade_cta={"text": "View plans", "url": PLANS_UPGRADE_URL},
        metadata={
            "resource": BUILDERS_LIMIT_RESOURCE,
            "current_usage": current_count,
            "limit": limit,
            "upgrade_url": PLANS_UPGRADE_URL,
        },
    )
