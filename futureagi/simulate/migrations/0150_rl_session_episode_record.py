from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0149_harness_rl_session"),
    ]

    operations = [
        migrations.AddField(
            model_name="rlsession",
            name="task",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="split",
            field=models.CharField(blank=True, default="train", max_length=16),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="release",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="finished_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="reward",
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="grading",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="moves",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="cancel_reason",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
    ]
