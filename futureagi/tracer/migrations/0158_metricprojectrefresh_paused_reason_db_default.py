# Database default for MetricProjectRefresh.paused_reason (added in 0140) so
# inserts from older workers during a rolling deploy or after rollback succeed.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0157_errorfeedalertrule_db_defaults"),
    ]

    operations = [
        migrations.AlterField(
            model_name="metricprojectrefresh",
            name="paused_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("", "Not paused"),
                    ("too_large", "Too large"),
                    ("too_busy", "Too busy"),
                ],
                db_default="",
                default="",
                max_length=16,
            ),
        ),
    ]
