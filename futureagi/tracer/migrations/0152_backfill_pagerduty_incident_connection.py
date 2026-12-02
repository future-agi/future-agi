from django.db import migrations


class Migration(migrations.Migration):
    """Attribute incidents opened before 0151 to the connection set today.

    Before 0151 an incident was always triggered on the connection the monitor
    or rule pointed at, so that connection is the best record of where it is
    open; leaving it empty would make those incidents unresolvable. Unsent
    PagerDuty deliveries get the rule's connection for the same reason. Kept
    apart from 0151 so the schema change and these updates run in separate
    transactions. The reverse is a no-op: 0151's reverse drops the columns.
    """

    dependencies = [("tracer", "0151_pagerduty_incident_connection")]

    operations = [
        migrations.RunSQL(
            sql=[
                """
                UPDATE tracer_useralertmonitor
                SET pagerduty_incident_connection_id = pagerduty_connection_id
                WHERE pagerduty_incident_open
                  AND pagerduty_incident_connection_id IS NULL
                  AND pagerduty_connection_id IS NOT NULL
                """,
                """
                UPDATE tracer_error_feed_alert_issue_state AS s
                SET pagerduty_connection_id = r.pagerduty_connection_id
                FROM tracer_error_feed_alert_rule AS r
                WHERE s.rule_id = r.id
                  AND r.channel = 'pagerduty'
                  AND r.pagerduty_connection_id IS NOT NULL
                  AND s.last_queued_at IS NOT NULL
                  AND s.pagerduty_connection_id IS NULL
                """,
                """
                UPDATE tracer_error_feed_alert_delivery AS d
                SET pagerduty_connection_id = r.pagerduty_connection_id
                FROM tracer_error_feed_alert_rule AS r
                WHERE d.rule_id = r.id
                  AND d.channel_id = 'pagerduty'
                  AND d.status IN ('pending', 'retry', 'sending')
                  AND d.pagerduty_connection_id IS NULL
                """,
            ],
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
