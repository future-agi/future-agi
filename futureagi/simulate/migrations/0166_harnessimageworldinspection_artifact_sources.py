# Generated manually; verified with manage.py makemigrations --check

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0165_alter_harnessimageworldinspection_runtime"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnessimageworldinspection",
            name="artifact_sources",
            field=models.JSONField(default=dict),
        ),
    ]
