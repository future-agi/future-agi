from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tracer", "0152_changemarker"),
    ]

    operations = [
        migrations.AlterField(
            model_name="changemarker",
            name="kind",
            field=models.CharField(
                choices=[("release", "Release"), ("expected", "Expected")],
                default="release",
                max_length=16,
            ),
        ),
    ]
