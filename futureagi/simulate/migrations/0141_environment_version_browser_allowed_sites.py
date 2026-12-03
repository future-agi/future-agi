from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0140_simulate_ask_and_eval_result"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnessenvironmentversion",
            name="browser_allowed_sites",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
    ]
