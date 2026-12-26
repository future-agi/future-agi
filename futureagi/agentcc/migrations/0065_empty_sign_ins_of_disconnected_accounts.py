"""
A disconnected account keeps no stored sign-in, also one from before that rule.

Connected accounts are not touched. Only the rows that change are locked, and
nobody reads those.
"""

from django.db import migrations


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
