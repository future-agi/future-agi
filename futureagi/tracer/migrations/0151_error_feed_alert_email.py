# Generated manually for Error Feed email + optional Slack alerts.

import django.db.models.deletion
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:tracer_error_feed_alert_rule"],
    "mitigation": (
        "Adds three NOT NULL columns with constant defaults, which PostgreSQL 11+ "
        "stores in the catalog without rewriting rows. Relaxing slack_connection "
        "re-creates its foreign key, which validates existing rows; the table holds "
        "alert rules people configure, not telemetry. Django drops the column "
        "defaults, so an insert from v1.67.0 code fails until 0157, later in the "
        "same release, sets permanent database defaults. After 0157, older code can "
        "insert again, including after a rollback."
    ),
    "reviewer": "KarthikAvinashFI",
    "review": "https://github.com/future-agi/future-agi/pull/11451#discussion_r4937500768",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0001_initial"),
        ("tracer", "0150_feed_issue_status_reopened"),
    ]

    operations = [
        migrations.AddField(
            model_name="errorfeedalertrule",
            name="email_enabled",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="errorfeedalertrule",
            name="email_recipients",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="errorfeedalertrule",
            name="slack_enabled",
            field=models.BooleanField(default=True),
        ),
        migrations.AlterField(
            model_name="errorfeedalertrule",
            name="slack_channel_id",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
        migrations.AlterField(
            model_name="errorfeedalertrule",
            name="slack_channel_name",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AlterField(
            model_name="errorfeedalertrule",
            name="slack_connection",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="integrations.integrationconnection",
            ),
        ),
    ]
