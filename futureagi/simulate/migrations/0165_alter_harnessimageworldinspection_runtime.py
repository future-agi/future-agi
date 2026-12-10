# Generated manually; verified with manage.py makemigrations --check

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0164_harness_image_world_design_build"),
    ]

    operations = [
        migrations.AlterField(
            model_name="harnessimageworldinspection",
            name="runtime",
            field=models.CharField(
                choices=[
                    ("postgres_rest", "Postgres + REST"),
                    ("postgres_mcp", "Postgres + MCP"),
                    ("mysql_rest", "MySQL + REST"),
                    ("mysql_mcp", "MySQL + MCP"),
                    ("sqlite_rest", "SQLite + REST"),
                    ("sqlite_mcp", "SQLite + MCP"),
                ],
                max_length=32,
            ),
        ),
    ]
