from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0189_merge_0188_rl_metering_and_0188_sdk_prompt_lineage"),
    ]

    operations = [
        migrations.AddField(
            model_name="sandboxslot",
            name="stale_wait_alerted_for",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
