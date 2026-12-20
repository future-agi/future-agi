from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0172_agent_fix_eval_top_up"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedharnessattempt",
            name="uploaded_artifact_bytes",
            field=models.BigIntegerField(db_default=0, default=0),
        ),
    ]
