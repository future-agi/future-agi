import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """PagerDuty as an alert delivery target for monitors and Error Feed rules.

    Every change is additive for a build that predates it: new NOT NULL
    columns carry a database default, the new foreign keys are nullable, and
    the Slack fields of a rule only stop being required (a PagerDuty rule has
    no Slack connection or channel).
    """

    dependencies = [
        ("integrations", "0005_slack_integration"),
        ("tracer", "0149_alert_when_db_default"),
    ]

    operations = [
        migrations.AddField(
            model_name="errorfeedalertrule",
            name="channel",
            field=models.CharField(
                choices=[("slack", "Slack"), ("pagerduty", "PagerDuty")],
                db_default="slack",
                default="slack",
                max_length=16,
            ),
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
        migrations.AlterField(
            model_name="errorfeedalertrule",
            name="slack_channel_id",
            field=models.CharField(blank=True, max_length=80),
        ),
        migrations.AlterField(
            model_name="errorfeedalertrule",
            name="slack_channel_name",
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name="errorfeedalertrule",
            name="pagerduty_connection",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="integrations.integrationconnection",
            ),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="pagerduty_connection",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="integrations.integrationconnection",
            ),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="pagerduty_incident_open",
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
    ]
