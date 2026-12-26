"""
A disconnected account keeps no stored sign-in, also one from before that rule.

Connected accounts are not touched. Only the rows that change are locked, and
nobody reads those.
"""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:agentcc_account_pool_record"],
    "mitigation": (
        "One UPDATE of the rows that are already marked deleted (one row per "
        "account that was ever connected). Connected rows are neither changed "
        "nor locked. It can run again and then finds nothing to do, and it "
        "rolls back as a whole. Tried on PostgreSQL 16 with 133,334 rows, "
        "100,001 of them to change, also ended in the middle and run again."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/16736#discussion_r5058406559",
    "large_volume_rehearsal": True,
}


def empty_sign_ins(apps, schema_editor):
    records = apps.get_model("prism", "AgentccAccountPoolRecord")
    # The model's usual manager leaves disconnected rows out.
    records._base_manager.using(schema_editor.connection.alias).filter(
        deleted=True
    ).exclude(encrypted_credentials=b"").update(encrypted_credentials=b"")


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0064_agentcc_counted_request"),
    ]

    operations = [
        # What was emptied cannot come back, and an older version does not need it.
        migrations.RunPython(empty_sign_ins, migrations.RunPython.noop),
    ]
