# Generated for RlEvaluation workspace-scoped idempotency constraint.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0219_earlier_harness_releases_organization_wide"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="rlevaluation",
            name="uq_rleval_idempotency",
        ),
        migrations.AddConstraint(
            model_name="rlevaluation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("idempotency_key", ""), _negated=True),
                fields=("organization", "workspace", "idempotency_key"),
                name="uq_rleval_idempotency",
                nulls_distinct=False,
            ),
        ),
    ]
