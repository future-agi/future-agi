from django.db import migrations, models


class Migration(migrations.Migration):
    """A nullable column on the Instant eval row table: no default, no
    backfill, so adding it touches no existing row."""

    dependencies = [("tracer", "0150_feed_issue_status_reopened")]

    operations = [
        migrations.AddField(
            model_name="instantevalrow",
            name="prompt_version",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
    ]
