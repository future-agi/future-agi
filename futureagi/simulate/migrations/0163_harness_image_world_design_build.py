# Generated manually; verified with manage.py makemigrations --check

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0162_alter_harnessagentversionruntime_source_kind"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnessimageworldinspection",
            name="alk_inspection",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="harnessimageworldinspection",
            name="design_job",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="image_world_inspections",
                to="simulate.hostedharnessjob",
            ),
        ),
        migrations.AlterField(
            model_name="harnessimageworldinspection",
            name="status",
            field=models.CharField(
                choices=[
                    ("inspected", "Inspected"),
                    ("building", "Building"),
                    ("proved", "Proved"),
                    ("published", "Published"),
                ],
                default="inspected",
                max_length=24,
            ),
        ),
    ]
