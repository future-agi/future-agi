import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):
    """Track every open PagerDuty incident of a monitor and back off its sweep.

    A monitor pointed at another connection keeps the incident still open on
    the old one until its resolve is accepted, a resolve does not clear an
    incident triggered while it was being sent, and the stranded-incident
    sweep retries each monitor on a capped backoff. Every column is nullable
    or has a database default, so a build that predates it can still insert
    monitors during a rolling deploy.
    """

    dependencies = [("tracer", "0152_backfill_pagerduty_incident_connection")]

    operations = [
        migrations.AddField(
            model_name="useralertmonitor",
            name="pagerduty_incident_triggered_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="pagerduty_stale_incident_connections",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.UUIDField(),
                blank=True,
                editable=False,
                null=True,
                size=None,
            ),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="pagerduty_resolve_attempts",
            field=models.PositiveIntegerField(
                db_default=0, default=0, editable=False
            ),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="pagerduty_resolve_next_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
    ]
