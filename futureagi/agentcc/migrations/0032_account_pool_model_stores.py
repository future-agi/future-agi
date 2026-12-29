# Generated cleanly for OAuth Connected Accounts separate model stores.

from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:agentcc_account_pool_record"],
    "mitigation": "Adds three NOT NULL columns with constant defaults ([] and "
    "False). PostgreSQL 11+ stores such a default in the catalog, so existing "
    "rows are not rewritten; ADD COLUMN takes a brief ACCESS EXCLUSIVE lock. "
    "0031 creates this table and no stable release up to v1.67.0 ships it, so "
    "a stable upgrade applies both migrations together on an empty table.",
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/11366#discussion_r4936720720",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0031_account_pool_persistence"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccaccountpoolrecord",
            name="discovered_models",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="agentccaccountpoolrecord",
            name="models_verified",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="agentccaccountpoolrecord",
            name="user_models",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
