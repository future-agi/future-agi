import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("model_hub", "0137_row_source_trace_id_row_source_span_id"),
    ]

    operations = [
        migrations.AddField(
            model_name="promptevalconfig",
            name="pinned_version",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="pinned_prompt_eval_configs",
                to="model_hub.evaltemplateversion",
            ),
        ),
    ]
