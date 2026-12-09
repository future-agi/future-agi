from django.db import migrations, models
from django.core.validators import MinValueValidator


class Migration(migrations.Migration):
    dependencies = [("tracer", "0145_shared_link_trace_project_revision")]
    operations = [
        migrations.AddField(
            model_name="evaltask",
            name="run_condition",
            field=models.JSONField(default=None, blank=True, null=True),
        ),
        migrations.AddField(
            model_name="evaltask",
            name="weekly_spend_limit_usd",
            field=models.DecimalField(
                max_digits=18,
                decimal_places=6,
                null=True,
                blank=True,
                validators=[MinValueValidator(0)],
            ),
        ),
    ]
