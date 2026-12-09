"""Observe link uniqueness per organization instead of global.

Only relaxes the two live-link constraints from global (EE id alone) to per organization
(organization and EE id): every set of rows the old constraints allowed, the new ones allow,
so no existing row can violate them. No data is read or changed.

Reversing it re-adds the global constraints, which fails with ``IntegrityError`` once two
organizations hold a live link for the same EE id.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0156_monitor_annotation_score_metric"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="omegadeploymentobservelink",
            name="unique_live_omega_deployment_observe_link",
        ),
        migrations.RemoveConstraint(
            model_name="omegadeploymentobservelink",
            name="unique_live_omega_agent_observe_link",
        ),
        migrations.AddConstraint(
            model_name="omegadeploymentobservelink",
            constraint=models.UniqueConstraint(
                condition=models.Q(("deleted", False)),
                fields=("organization", "ee_deployment_id"),
                name="unique_live_org_omega_deployment_observe_link",
            ),
        ),
        migrations.AddConstraint(
            model_name="omegadeploymentobservelink",
            constraint=models.UniqueConstraint(
                condition=models.Q(("deleted", False)),
                fields=("organization", "ee_agent_id"),
                name="unique_live_org_omega_agent_observe_link",
            ),
        ),
    ]
