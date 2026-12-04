from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0146_rl_session_ready_release"),
    ]

    operations = [
        migrations.AddField(
            model_name="rlsession",
            name="sandbox_delete_tried_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
