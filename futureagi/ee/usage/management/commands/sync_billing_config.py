"""
Sync billing.yaml entitlement defaults to PostgreSQL PlanEntitlement table.

Only touches default entitlements (organization=NULL). Never touches per-org overrides (organization IS NOT NULL).

Every database job runs this. A stored limit that staff raised above billing.yaml
stays (KEEP), so no deploy lowers what customers have. Any other stored value
follows billing.yaml, and the output names the old one (UPDATE).

Usage:
    python manage.py sync_billing_config
    python manage.py sync_billing_config --dry-run
"""

from django.core.management.base import BaseCommand, CommandError

from ee.usage.models.usage import PlanChoices, PlanEntitlement
from ee.usage.services.config import BillingConfig

# Limits that billing.yaml lowers on purpose, for Free and Startup. Free organizations
# from before Pricing V2 keep this much without the plan default: billing.yaml
# existing_free_allowances and usage migration 0044. Startup has soft caps, so its
# free_* rows refuse nothing. Add a limit here only when existing customers keep it.
KEPT_BY_EXISTING_ORGS = {
    "free_storage_gb": 50,
    "free_ai_credits": 2000,
    "free_gateway_requests": 100000,
    "free_gateway_cache_hits": 100000,
    "free_text_sim_tokens": 1000000,
    "free_voice_sim_minutes": 60,
    "free_tracing_events": 50000,
    "retention_traces_days": 30,
    "retention_gateway_logs_days": 30,
    "retention_eval_results_days": 30,
    "retention_sim_recordings_days": 30,
}


_LOWERED_PLANS = {
    feature: (
        (PlanChoices.FREE.value,)
        if feature.startswith("retention_")
        else (PlanChoices.FREE.value, PlanChoices.STARTUP.value)
    )
    for feature in KEPT_BY_EXISTING_ORGS
}


def _lowers_a_limit(
    feature: str, plan_key: str, stored: int | bool | None, value: int | bool
) -> bool:
    """Would customers lose some of a number that staff raised? -1 is unlimited.

    Flags follow the file: it turns off only the security features, and migration
    0044 keeps those for existing organizations. Free amounts are lowered on purpose
    only for Free and Startup, and retention windows only for Free.
    """
    if stored is None or isinstance(stored, bool) or isinstance(value, bool):
        return False
    if value == -1:
        return False
    protected = (
        KEPT_BY_EXISTING_ORGS[feature]
        if plan_key in _LOWERED_PLANS.get(feature, ())
        else value
    )
    return stored == -1 or stored > max(value, protected)


def _value(row: PlanEntitlement) -> int | bool | None:
    return row.value_int if row.value_int is not None else row.value_bool


def _resolve_default_entitlement(feature: str, plan_key: str):
    """Prefer an active default row; fall back to the newest soft-deleted twin."""
    filters = {"feature": feature, "plan": plan_key, "organization__isnull": True}
    active = (
        PlanEntitlement.objects.filter(**filters, deleted=False)
        .order_by("-updated_at", "-pk")
        .first()
    )
    if active is not None:
        return active
    return (
        PlanEntitlement._base_manager.filter(**filters, deleted=True)
        .order_by("-updated_at", "-pk")
        .first()
    )


class Command(BaseCommand):
    help = "Sync billing.yaml entitlements to PlanEntitlement table (defaults only, no org overrides)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would change without writing to DB.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        config = BillingConfig.reload()  # Force reload to pick up latest YAML

        created = 0
        updated = 0
        unchanged = 0
        kept = 0
        errors = 0

        valid_plans = {c.value for c in PlanChoices}

        for feature, plan_map in config._schema.entitlements.items():
            for plan_key, value in plan_map.items():
                if plan_key not in valid_plans:
                    self.stderr.write(
                        self.style.WARNING(
                            f"  SKIP: {feature}/{plan_key} — invalid plan key"
                        )
                    )
                    errors += 1
                    continue

                # Determine if int or bool
                if isinstance(value, bool):
                    defaults = {"value_int": None, "value_bool": value}
                elif isinstance(value, int):
                    defaults = {"value_int": value, "value_bool": None}
                else:
                    self.stderr.write(
                        self.style.WARNING(
                            f"  SKIP: {feature}/{plan_key} — unsupported value type: {type(value)}"
                        )
                    )
                    errors += 1
                    continue

                existing = _resolve_default_entitlement(feature, plan_key)

                # The row customers on this plan read today. Without a live one it
                # is billing.yaml, and for Startup the Pay-as-you-go row.
                in_use = existing
                if plan_key == PlanChoices.STARTUP and (
                    existing is None or existing.deleted
                ):
                    in_use = _resolve_default_entitlement(feature, PlanChoices.PAYG)
                if (
                    in_use is not None
                    and not in_use.deleted
                    and _lowers_a_limit(feature, plan_key, _value(in_use), value)
                ):
                    self.stdout.write(
                        f"  KEEP: {feature}/{plan_key}: {_value(in_use)} "
                        f"(billing.yaml: {value})"
                    )
                    kept += 1
                    continue

                if existing is None:
                    if dry_run:
                        self.stdout.write(f"  CREATE: {feature}/{plan_key} = {value}")
                    else:
                        PlanEntitlement.objects.create(
                            feature=feature,
                            plan=plan_key,
                            organization=None,
                            **defaults,
                        )
                    created += 1
                elif (
                    existing.deleted
                    or existing.value_int != defaults["value_int"]
                    or existing.value_bool != defaults["value_bool"]
                ):
                    was_deleted = " (deleted)" if existing.deleted else ""
                    self.stdout.write(
                        f"  UPDATE: {feature}/{plan_key}: "
                        f"{_value(existing)}{was_deleted} → {value}"
                    )
                    if not dry_run:
                        existing.value_int = defaults["value_int"]
                        existing.value_bool = defaults["value_bool"]
                        existing.deleted = False
                        existing.deleted_at = None
                        existing.save(
                            update_fields=[
                                "value_int",
                                "value_bool",
                                "deleted",
                                "deleted_at",
                                "updated_at",
                            ]
                        )
                    updated += 1
                else:
                    unchanged += 1

        # Summary
        action = "Would sync" if dry_run else "Synced"
        self.stdout.write(
            self.style.SUCCESS(
                f"\n{action}: {created} created, {updated} updated, "
                f"{unchanged} unchanged, {kept} kept, {errors} errors"
            )
        )

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN — no changes written"))

        # Count org overrides (informational)
        override_count = PlanEntitlement.objects.filter(
            organization__isnull=False, deleted=False
        ).count()
        if override_count > 0:
            self.stdout.write(
                f"  ({override_count} per-org overrides exist — NOT touched)"
            )

        from ee.usage.services.saml_grandfather import (
            grandfather_saml_sso_organizations,
        )

        saml_summary = grandfather_saml_sso_organizations(dry_run=dry_run)
        if saml_summary["grandfathered"] or saml_summary["skipped_existing"]:
            verb = "Would grandfather" if dry_run else "Grandfathered"
            self.stdout.write(
                f"  SAML SSO: {verb} {saml_summary['grandfathered']} org(s) "
                f"({saml_summary['skipped_existing']} already had explicit overrides)"
            )

        if errors > 0:
            raise CommandError(
                f"sync_billing_config failed with {errors} invalid billing.yaml entry error(s)."
            )
