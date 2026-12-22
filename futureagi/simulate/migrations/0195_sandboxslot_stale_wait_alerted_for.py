from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0194_merge_r14_simulate"),
    ]

    operations = [
        migrations.AddField(
            model_name="sandboxslot",
            name="stale_wait_alerted_for",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
