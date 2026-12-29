"""``epoch_monthly_spend_credits`` moves from $0.01 credits to $1.00 credits.

Simulate now counts Epoch spend in $1.00 credits, and billing.yaml states the
monthly caps in them (free 15 = $15, where it was 1500). Stored
``PlanEntitlement`` rows of this feature were written in $0.01 credits: plan
defaults by the old billing.yaml sync, per-organization overrides by staff.
Left alone, a stored 25000 ($250) would read as $25,000.

The unit marker is a row on ``epoch_monthly_spend_usd`` with the same plan and
organization. That key only ever holds dollars: the dollar billing.yaml sync
writes both keys, and Simulate's cap resolver prefers it at each level. So:

- a row whose ``epoch_monthly_spend_usd`` sibling exists is already in dollars
  and is left alone (written by the dollar sync, or converted by an earlier run
  of this migration), so a re-run never divides it again;
- every other row is divided by 100, rounded down with a minimum of 1 for a
  positive cap (-1 unlimited and 0 are unchanged), and gets that sibling with
  the same dollar value.

A value stored on the older key alone cannot say which unit it is in; one
staff entered in dollars there without the newer key is still divided.
Reversing multiplies by 100 each row that has a sibling and deletes the
sibling, so forward, reverse, forward converts once each way.
"""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:usage_planentitlement"],
    "mitigation": (
        "Touches only epoch_monthly_spend_credits and epoch_monthly_spend_usd rows "
        "(one per plan and per overriding org), updated and inserted in batches of "
        "1000. A row whose epoch_monthly_spend_usd sibling exists is already in "
        "dollars and is skipped, so a rerun or a dollar sync that ran first is never "
        "divided again; a cap staff entered in dollars on the older key alone cannot "
        "be told apart and is divided. Reverse multiplies marked rows by 100 and "
        "deletes their markers. Redis cache clear is best effort. Rehearsed: 16.6 s, "
        "2.6 MB WAL."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/10222#discussion_r4913063104",
    "large_volume_rehearsal": True,
}

FEATURE = "epoch_monthly_spend_credits"
USD_FEATURE = "epoch_monthly_spend_usd"
BATCH = 1000


def _to_usd_credits(cents):
    if cents <= 0:
        return cents
    return max(1, cents // 100)


def _level(row):
    return (row.organization_id, row.plan)


def _usd_siblings(manager, *, live_only):
    rows = manager.filter(feature=USD_FEATURE)
    if live_only:
        rows = rows.filter(deleted=False)
    return {_level(row): row for row in rows}


def forwards(apps, schema_editor):
    PlanEntitlement = apps.get_model("usage", "PlanEntitlement")
    manager = PlanEntitlement._base_manager
    # Soft-deleted siblings are read too: an org's (feature, plan, org) is
    # unique even when deleted, so one is revived instead of inserted.
    siblings = _usd_siblings(manager, live_only=False)
    converted, created, revived = [], [], []
    for row in manager.filter(
        feature=FEATURE, deleted=False, value_int__isnull=False
    ).order_by("pk"):
        sibling = siblings.get(_level(row))
        if sibling is not None and not sibling.deleted:
            continue  # already in dollars
        row.value_int = _to_usd_credits(row.value_int)
        converted.append(row)
        if sibling is None:
            created.append(
                PlanEntitlement(
                    feature=USD_FEATURE,
                    plan=row.plan,
                    organization_id=row.organization_id,
                    value_int=row.value_int,
                    value_bool=None,
                )
            )
        else:
            sibling.deleted = False
            sibling.deleted_at = None
            sibling.value_int = row.value_int
            sibling.value_bool = None
            revived.append(sibling)
    manager.bulk_update(converted, ["value_int"], batch_size=BATCH)
    manager.bulk_update(
        revived, ["deleted", "deleted_at", "value_int", "value_bool"], batch_size=BATCH
    )
    manager.bulk_create(created, batch_size=BATCH)
    _bust_redis_cache()


def backwards(apps, schema_editor):
    PlanEntitlement = apps.get_model("usage", "PlanEntitlement")
    manager = PlanEntitlement._base_manager
    siblings = _usd_siblings(manager, live_only=True)
    reverted, sibling_ids = [], []
    for row in manager.filter(
        feature=FEATURE, deleted=False, value_int__isnull=False
    ).order_by("pk"):
        sibling = siblings.get(_level(row))
        if sibling is None:
            continue  # never marked as dollars, so still in $0.01 credits
        if row.value_int > 0:
            row.value_int = row.value_int * 100
            reverted.append(row)
        sibling_ids.append(sibling.pk)
    manager.bulk_update(reverted, ["value_int"], batch_size=BATCH)
    for start in range(0, len(sibling_ids), BATCH):
        manager.filter(pk__in=sibling_ids[start : start + BATCH]).delete()
    _bust_redis_cache()


def _bust_redis_cache():
    try:
        from ee.usage.services.emitter import get_redis

        r = get_redis()
        for feature in (FEATURE, USD_FEATURE):
            for key in r.scan_iter(match=f"ent:*:{feature}"):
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
