from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the ``reopened`` choice to ``TraceErrorGroup.status`` (choices-only)."""

    dependencies = [
        ("tracer", "0149_alert_when_db_default"),
    ]

    operations = [
        migrations.AlterField(
            model_name="traceerrorgroup",
            name="status",
            field=models.CharField(
                choices=[
                    ("escalating", "Escalating"),
                    ("for_review", "For Review"),
                    ("reopened", "Reopened"),
                    ("acknowledged", "Acknowledged"),
                    ("resolved", "Resolved"),
                ],
                default="for_review",
                max_length=20,
            ),
        ),
    ]
