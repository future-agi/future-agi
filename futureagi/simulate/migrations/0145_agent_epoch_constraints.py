import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0144_hosted_harness_scenario_batch_index"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentEpochConstraint",
            fields=[
                (
                    "agent_definition",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="epoch_constraints_record",
                        serialize=False,
                        to="simulate.agentdefinition",
                    ),
                ),
                ("constraints", models.JSONField(blank=True, default=dict)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "Agent Epoch Constraint",
                "verbose_name_plural": "Agent Epoch Constraints",
                "db_table": "simulate_agent_epoch_constraint",
            },
        ),
    ]
