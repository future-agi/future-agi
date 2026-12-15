# Database default for HarnessImageWorldInspection.artifact_sources, so rows
# written by code that does not know the column (an older release during a
# rolling deploy, or after a rollback) still get {}.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0181_hostedharnessscenario_surface_kind_db_default"),
    ]

    operations = [
        migrations.AlterField(
            model_name="harnessimageworldinspection",
            name="artifact_sources",
            field=models.JSONField(db_default={}, default=dict),
        ),
    ]
