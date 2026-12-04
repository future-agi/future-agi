import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0123_skills_hub"),
        ("simulate", "0144_hosted_harness_scenario_batch_index"),
    ]

    operations = [
        migrations.AlterField(
            model_name="harnessagentversionruntime",
            name="trigger",
            field=models.CharField(
                choices=[
                    ("creation", "Creation"),
                    ("push", "Push"),
                    ("upload", "Upload"),
                    ("prompt", "Prompt"),
                    ("agent_payload", "Agent payload"),
                    ("credentials", "Credentials"),
                    ("provider_sync", "Provider sync"),
                    ("backfill", "Backfill"),
                    ("connect", "Connect"),
                    ("sync", "Sync"),
                    ("fix", "Fix my agent"),
                    ("skills", "Skills"),
                ],
                max_length=24,
            ),
        ),
        migrations.CreateModel(
            name="AgentVersionSkill",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "selector",
                    models.JSONField(
                        default=dict,
                        help_text='Either {"label": "<label_name>"} or {"version_id": "<uuid>"}.',
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "agent_version",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="library_skill_bindings",
                        to="simulate.agentversion",
                    ),
                ),
                (
                    "skill",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="agent_version_bindings",
                        to="model_hub.hubskill",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_agent_version_skill",
                "indexes": [
                    models.Index(
                        fields=["skill", "agent_version"],
                        name="sim_agent_ver_skill_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("agent_version", "skill"),
                        name="uniq_simulate_agent_version_skill",
                    ),
                ],
            },
        ),
    ]
