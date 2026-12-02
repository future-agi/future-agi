import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Record the PagerDuty connection an open incident was triggered on.

    A resolve goes to that connection even after the monitor or rule is
    pointed elsewhere, muted, disabled or deleted. Every column is a nullable
    foreign key, so a build that predates it keeps writing rows unchanged.
    """

    dependencies = [
        ("integrations", "0005_slack_integration"),
        ("tracer", "0150_pagerduty_alert_delivery"),
    ]

    operations = [
        migrations.AddField(
            model_name="useralertmonitor",
            name="pagerduty_incident_connection",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="integrations.integrationconnection",
            ),
        ),
        migrations.AddField(
            model_name="errorfeedalertissuestate",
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
            model_name="errorfeedalertdelivery",
            name="pagerduty_connection",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="integrations.integrationconnection",
            ),
        ),
    ]
