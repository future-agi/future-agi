from django.db import migrations, models
from django.db.models import Q

# The index allows one live plan default per (feature, plan). Databases from
# earlier releases can hold several: the usage app's pre_migrate receiver
# (ee/usage/migration_preconditions.py) soft-deletes all but the newest first.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["constraint", "data_migration"],
    "tables": ["postgres:usage_planentitlement"],
    "mitigation": (
        "Builds the partial unique index uq_entitlement_feature_plan_default_null_org "
        "on usage_planentitlement, a small table (one row per plan default and per "
        "org override), under a SHARE lock bounded by the per-migration lock_timeout "
        "(PG_MIGRATION_LOCK_TIMEOUT_MS), so a blocked build fails fast and is rerun. "
        "Duplicate live plan defaults from earlier releases are soft-deleted before "
        "it by the usage pre_migrate receiver: newest created_at then id kept, one "
        "UPDATE, a rerun changes nothing. Rehearsed from v1.68.0 through PgBouncer "
        "with 52,099 rows (15 MB) and 5 duplicate groups: 9 rows soft-deleted, "
        "0043 applied, rerun unchanged."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/13277#discussion_r4990165061",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0042_custom_billing_contract_status_default"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="planentitlement",
            constraint=models.UniqueConstraint(
                condition=Q(deleted=False, organization__isnull=True),
                fields=("feature", "plan"),
                name="uq_entitlement_feature_plan_default_null_org",
            ),
        ),
    ]
