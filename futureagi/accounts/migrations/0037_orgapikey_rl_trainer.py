from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0036_merge_platform_emit_and_invite_accepted_by"),
    ]

    operations = [
        migrations.AlterField(
            model_name="orgapikey",
            name="type",
            field=models.CharField(
                choices=[
                    ("system", "System"),
                    ("user", "User"),
                    ("mcp", "MCP"),
                    ("ingest", "Ingest"),
                    ("coding_agent", "Coding agent"),
                    ("platform_emit", "Platform emit"),
                    ("rl_trainer", "RL trainer"),
                ],
                default="system",
                max_length=50,
            ),
        ),
        migrations.AddConstraint(
            model_name="orgapikey",
            constraint=models.CheckConstraint(
                condition=~models.Q(type="rl_trainer")
                | models.Q(user__isnull=True, minted_by__isnull=False),
                name="rl_trainer_api_key_names_its_minter",
                violation_error_message=(
                    "An RL trainer key must name its minter, and no user."
                ),
            ),
        ),
    ]
