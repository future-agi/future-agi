# The budget.exceeded keys each gateway webhook already received, so a burst of
# refused requests sends one event per budget level and period instead of one
# per request. An empty object means no key was received yet, so existing rows
# behave as before. The column gets a database default, so adding it does not
# rewrite the table or break a running older release that inserts without it.
# Reversible: the reverse drops the column (the received keys are forgotten,
# so at most one repeat event per budget period follows).

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0057_agentccapikey_version_guard"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccwebhook",
            name="budget_event_keys",
            field=models.JSONField(blank=True, db_default={}, default=dict),
        ),
    ]
