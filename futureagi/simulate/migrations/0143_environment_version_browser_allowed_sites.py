from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0142_agent_fix_lifecycle_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnessenvironmentversion",
            name="browser_allowed_sites",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
    ]
