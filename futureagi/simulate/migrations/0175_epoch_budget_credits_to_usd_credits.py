"""Stored Epoch budgets move from $0.01 credits to $1.00 credits.

``AgentEpochConstraint.constraints`` and ``AgentFixIssueJob.launch`` hold a
``budget_credits`` written when 1 credit was $0.01 (default 1500 = $15). The
launch API now reads credits as dollars, so a stored 300 ($3) would start an
Epoch with a $300 budget and a stored 1500 would fail the new 500 maximum.

Each stored dict without ``budget_credit_unit: "usd_1"`` has its
``budget_credits`` divided by 100, rounded down with a minimum of 1 credit, and
is tagged. Tagged dicts are skipped, so re-running changes nothing. Reversing
multiplies tagged values by 100 and removes the tag (a value that was rounded
down comes back rounded).
"""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:simulate_agent_epoch_constraint",
        "postgres:simulate_agent_fix_issue_job",
    ],
    "mitigation": (
        "Walks rows whose JSON has budget_credits in primary-key pages of 500 and "
        "bulk-updates only untagged dicts: budget divided by 100 (minimum 1) and "
        "tagged budget_credit_unit=usd_1. Tagged rows are skipped, so a rerun writes "
        "nothing, and readers convert untagged dicts written by older pods during a "
        "rolling deploy. Reverse multiplies tagged budgets by 100 and drops the tag. "
        "Rehearsed with 25,000 rows in each table: 21.8 s, 25 MB WAL; rerun 0 WAL."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/10222#discussion_r4913063104",
    "large_volume_rehearsal": True,
}

UNIT_KEY = "budget_credit_unit"
UNIT_USD = "usd_1"
BATCH = 500


def _to_usd_credits(value):
    cents = int(value)
    if cents <= 0:
        return cents
    return max(1, cents // 100)


def _convert(raw):
    if not isinstance(raw, dict) or raw.get(UNIT_KEY) == UNIT_USD:
        return None
    if raw.get("budget_credits") is None:
        return None
    updated = dict(raw)
    updated["budget_credits"] = _to_usd_credits(raw["budget_credits"])
    updated[UNIT_KEY] = UNIT_USD
    return updated


def _revert(raw):
    if not isinstance(raw, dict) or raw.get(UNIT_KEY) != UNIT_USD:
        return None
    updated = dict(raw)
    updated.pop(UNIT_KEY, None)
    if updated.get("budget_credits") is not None:
        updated["budget_credits"] = int(updated["budget_credits"]) * 100
    return updated


def _rewrite(model, field, pk_field, change):
    last = None
    while True:
        qs = model.objects.filter(**{f"{field}__has_key": "budget_credits"}).order_by(
            pk_field
        )
        if last is not None:
            qs = qs.filter(**{f"{pk_field}__gt": last})
        batch = list(qs.only(pk_field, field)[:BATCH])
        if not batch:
            return
        last = getattr(batch[-1], pk_field)
        changed = []
        for row in batch:
            updated = change(getattr(row, field))
            if updated is not None:
                setattr(row, field, updated)
                changed.append(row)
        if changed:
            model.objects.bulk_update(changed, [field])


def forwards(apps, schema_editor):
    _rewrite(
        apps.get_model("simulate", "AgentEpochConstraint"),
        "constraints",
        "agent_definition_id",
        _convert,
    )
    _rewrite(apps.get_model("simulate", "AgentFixIssueJob"), "launch", "id", _convert)


def backwards(apps, schema_editor):
    _rewrite(
        apps.get_model("simulate", "AgentEpochConstraint"),
        "constraints",
        "agent_definition_id",
        _revert,
    )
    _rewrite(apps.get_model("simulate", "AgentFixIssueJob"), "launch", "id", _revert)


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0174_decimal_simulate_credit_caps"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
