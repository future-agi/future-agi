# Filters on gateway webhooks and email alerts: which requests' events they
# hear about, by API key, request metadata and status class. An
# empty object matches every request, so existing rows keep their behaviour.
# Both columns get a database default, so adding them does not rewrite the
# table or break a running older release that inserts without them.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0051_agentcc_api_key_platform_key"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccwebhook",
            name="filters",
            field=models.JSONField(blank=True, db_default={}, default=dict),
        ),
        migrations.AddField(
            model_name="agentccemailalert",
            name="filters",
            field=models.JSONField(blank=True, db_default={}, default=dict),
        ),
    ]
