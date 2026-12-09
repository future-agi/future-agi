from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0152_trace_overlay"),
    ]

    operations = [
        migrations.AlterField(
            model_name="sharedlink",
            name="resource_type",
            field=models.CharField(
                choices=[
                    ("trace", "Trace"),
                    ("dashboard", "Dashboard"),
                    ("eval_run", "Eval Run"),
                    ("dataset", "Dataset"),
                    ("project", "Project"),
                    ("call_execution", "Call Execution"),
                    ("error_feed_issue", "Error Feed Issue"),
                    ("session", "Session"),
                ],
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="sharedlink",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("resource_type", "session"), _negated=True),
                    models.Q(("token__isnull", True), ("token_hash__isnull", False)),
                    _connector="OR",
                ),
                name="session_share_hash_only",
            ),
        ),
    ]
