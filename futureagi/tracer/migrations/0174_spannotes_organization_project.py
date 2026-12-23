import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0048_merge_r8_accounts"),
        ("tracer", "0173_merge_insights_hub_tracer"),
    ]

    operations = [
        migrations.AddField(
            model_name="spannotes",
            name="organization",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="span_notes",
                to="accounts.organization",
            ),
        ),
        migrations.AddField(
            model_name="spannotes",
            name="project",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="span_notes",
                to="tracer.project",
            ),
        ),
    ]
