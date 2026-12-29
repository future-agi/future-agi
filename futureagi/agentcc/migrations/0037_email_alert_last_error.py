# The last delivery error of a gateway email alert, so a send that could not be
# queued or that the provider refused shows on the alert (TH-15427). Both
# columns are nullable with no default: adding them is metadata-only.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0036_account_pool_model_store_db_defaults"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccemailalert",
            name="last_error",
            field=models.TextField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccemailalert",
            name="last_error_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
