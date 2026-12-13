# Database defaults for the Error Feed alert rule's email and Slack switches,
# so rows written by code that does not know these columns (an older release
# during a rolling deploy, or after a rollback) still get their defaults.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0156_eval_logger_pending_due_index"),
    ]

    operations = [
        migrations.AlterField(
            model_name="errorfeedalertrule",
            name="slack_enabled",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AlterField(
            model_name="errorfeedalertrule",
            name="email_enabled",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AlterField(
            model_name="errorfeedalertrule",
            name="email_recipients",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
    ]
