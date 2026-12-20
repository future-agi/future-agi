"""Idempotent grandfathering for organizations with existing SAML IdP configs.

Organizations that already configured an active SAML 2.0 Identity Provider
(``SAMLMetadataModel(deleted=False)``) before SAML SSO was gated under the
Enterprise Security Pack receive a per-organization ``has_saml_sso=True``
``PlanEntitlement`` override during deployment/migration so existing logins
never break on upgrade. The row uses plan ``grandfathered``, the same marker
as usage migration 0044, which the Cloud entitlement sync keeps and which an
explicit per-organization row overrides.
"""

from __future__ import annotations

import structlog

logger = structlog.get_logger(__name__)

SAML_SSO_FEATURE_KEY = "has_saml_sso"


def grandfather_saml_sso_organizations(*, dry_run: bool = False) -> dict[str, int]:
    """Ensure every org with an active SAML IdP has a ``has_saml_sso`` entitlement.

    Never overwrites an existing per-org override (whether ``True`` or ``False``),
    ignores soft-deleted SAML IdP records, and is safe to run repeatedly during
    deploys (``manage.py migrate`` / ``manage.py sync_billing_config``).
    """
    from django.db import connection

    from ee.usage.models.usage import OrganizationSubscription, PlanEntitlement
    from ee.usage.services.entitlements import GRANDFATHERED_PLAN
    from saml2_auth.models import SAMLMetadataModel

    existing_tables = set(connection.introspection.table_names())
    required_tables = {
        SAMLMetadataModel._meta.db_table,
        PlanEntitlement._meta.db_table,
        OrganizationSubscription._meta.db_table,
    }
    if not required_tables.issubset(existing_tables):
        return {"grandfathered": 0, "skipped_existing": 0}

    active_org_ids = list(
        SAMLMetadataModel.no_workspace_objects.filter(
            deleted=False,
            organization_id__isnull=False,
        )
        .values_list("organization_id", flat=True)
        .distinct()
    )
    if not active_org_ids:
        return {"grandfathered": 0, "skipped_existing": 0}

    # Any per-org row, live or soft-deleted, is a decision already made: a
    # revoked grandfather row must not come back on the next deploy.
    existing_override_org_ids = set(
        PlanEntitlement.all_objects.filter(
            feature=SAML_SSO_FEATURE_KEY,
            organization_id__in=active_org_ids,
        ).values_list("organization_id", flat=True)
    )

    grandfathered = 0
    skipped_existing = 0

    for org_id in active_org_ids:
        if org_id in existing_override_org_ids:
            skipped_existing += 1
            continue

        if not dry_run:
            PlanEntitlement.objects.create(
                feature=SAML_SSO_FEATURE_KEY,
                plan=GRANDFATHERED_PLAN,
                organization_id=org_id,
                value_bool=True,
                value_int=None,
            )
        grandfathered += 1

    if grandfathered:
        logger.info(
            "saml_sso_organizations_grandfathered",
            grandfathered=grandfathered,
            skipped_existing=skipped_existing,
            dry_run=dry_run,
        )

    return {
        "grandfathered": grandfathered,
        "skipped_existing": skipped_existing,
    }
