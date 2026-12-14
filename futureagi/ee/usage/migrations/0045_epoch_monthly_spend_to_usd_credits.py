"""``epoch_monthly_spend_credits`` moves from $0.01 credits to $1.00 credits.

Simulate now counts Epoch spend in $1.00 credits, and billing.yaml states the
monthly caps in them (free 15 = $15, where it was 1500). Stored
``PlanEntitlement`` rows of this feature were written in $0.01 credits: plan
defaults by the old billing.yaml sync, per-organization overrides by staff.
Left alone, a stored 25000 ($250) would read as $25,000. Each row is divided
by 100, rounded down with a minimum of 1 for a positive cap; -1 (unlimited)
and 0 are unchanged. The next billing.yaml sync rewrites plan defaults with
the same values. Reversing multiplies by 100.
"""

from django.db import migrations

FEATURE = "epoch_monthly_spend_credits"


def _to_usd_credits(cents):
    if cents <= 0:
        return cents
    return max(1, cents // 100)


def forwards(apps, schema_editor):
    PlanEntitlement = apps.get_model("usage", "PlanEntitlement")
    rows = list(
        PlanEntitlement.objects.filter(feature=FEATURE, value_int__isnull=False)
    )
    for row in rows:
        row.value_int = _to_usd_credits(row.value_int)
    PlanEntitlement.objects.bulk_update(rows, ["value_int"], batch_size=1000)
    _bust_redis_cache()


def backwards(apps, schema_editor):
    PlanEntitlement = apps.get_model("usage", "PlanEntitlement")
    rows = list(PlanEntitlement.objects.filter(feature=FEATURE, value_int__gt=0))
    for row in rows:
        row.value_int = row.value_int * 100
    PlanEntitlement.objects.bulk_update(rows, ["value_int"], batch_size=1000)
    _bust_redis_cache()


def _bust_redis_cache():
    try:
        from ee.usage.services.emitter import get_redis

        r = get_redis()
        for key in r.scan_iter(match=f"ent:*:{FEATURE}"):
            r.delete(key)
    except Exception:
        pass


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0044_grandfather_existing_org_security_and_retention"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
