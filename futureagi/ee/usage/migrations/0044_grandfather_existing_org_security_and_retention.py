"""Organizations that exist before this release keep what they have today.

Until now every plan had SAML SSO, SCIM, audit logs, custom roles and data
masking (0023), and free organizations kept data for 30 days. The new
pricing moves those features into the paid Security Pack and gives new free
organizations 14 days. This migration writes per-organization
``PlanEntitlement`` rows so only organizations created after it are affected:

- each security feature without a per-organization row gets a ``True`` row
  (0023 turned them on for every plan; plan defaults are not read, because the
  new billing.yaml sync may already have turned them off);
- each free organization (or one with no subscription) gets 30-day rows for
  the four retention streams.

Every row uses plan ``grandfathered``, the marker the Cloud entitlement sync
keeps. An existing per-organization row is never changed, so an explicit
choice (on or off) stays. The migration is idempotent (conflicts are
skipped) and reversible: reversing deletes exactly the ``grandfathered`` rows
of these features.
"""

from django.db import migrations

GRANDFATHERED_PLAN = "grandfathered"
SECURITY_FEATURES = (
    "has_saml_sso",
    "has_scim",
    "has_audit_logs",
    "has_custom_roles",
    "has_data_masking",
)
RETENTION_FEATURES = (
    "retention_traces_days",
    "retention_gateway_logs_days",
    "retention_eval_results_days",
    "retention_sim_recordings_days",
)
FREE_RETENTION_DAYS = 30
FREE_PLANS = ("free",)
ORG_CHUNK = 2000


def _bust_redis_cache(features):
    try:
        from ee.usage.services.emitter import get_redis

        r = get_redis()
        for feature in features:
            try:
                for key in r.scan_iter(match=f"ent:*:{feature}"):
                    r.delete(key)
            except Exception:
                continue
    except Exception:
        pass


def grandfather_existing_orgs(apps, schema_editor):
    Organization = apps.get_model("accounts", "Organization")
    OrganizationSubscription = apps.get_model("usage", "OrganizationSubscription")
    PlanEntitlement = apps.get_model("usage", "PlanEntitlement")

    org_ids = list(Organization.objects.order_by("id").values_list("id", flat=True))
    for start in range(0, len(org_ids), ORG_CHUNK):
        chunk = org_ids[start : start + ORG_CHUNK]
        plan_by_org = dict(
            OrganizationSubscription.objects.filter(
                organization_id__in=chunk, deleted=False
            ).values_list("organization_id", "plan")
        )
        has_row = set(
            PlanEntitlement.objects.filter(
                organization_id__in=chunk,
                feature__in=SECURITY_FEATURES + RETENTION_FEATURES,
                deleted=False,
            ).values_list("organization_id", "feature")
        )
        rows = []
        for org_id in chunk:
            plan = plan_by_org.get(org_id) or "free"
            for feature in SECURITY_FEATURES:
                if (org_id, feature) in has_row:
                    continue
                rows.append(
                    PlanEntitlement(
                        organization_id=org_id,
                        feature=feature,
                        plan=GRANDFATHERED_PLAN,
                        value_bool=True,
                        value_int=None,
                    )
                )
            if plan not in FREE_PLANS:
                continue
            for feature in RETENTION_FEATURES:
                if (org_id, feature) in has_row:
                    continue
                rows.append(
                    PlanEntitlement(
                        organization_id=org_id,
                        feature=feature,
                        plan=GRANDFATHERED_PLAN,
                        value_bool=None,
                        value_int=FREE_RETENTION_DAYS,
                    )
                )
        if rows:
            PlanEntitlement.objects.bulk_create(
                rows, batch_size=1000, ignore_conflicts=True
            )

    _bust_redis_cache(SECURITY_FEATURES + RETENTION_FEATURES)


def remove_grandfather_rows(apps, schema_editor):
    PlanEntitlement = apps.get_model("usage", "PlanEntitlement")
    PlanEntitlement.objects.filter(
        organization__isnull=False,
        plan=GRANDFATHERED_PLAN,
        feature__in=SECURITY_FEATURES + RETENTION_FEATURES,
    ).delete()
    _bust_redis_cache(SECURITY_FEATURES + RETENTION_FEATURES)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        ("usage", "0043_plan_entitlement_default_unique_and_grandfather"),
    ]

    operations = [
        migrations.RunPython(grandfather_existing_orgs, remove_grandfather_rows),
    ]
