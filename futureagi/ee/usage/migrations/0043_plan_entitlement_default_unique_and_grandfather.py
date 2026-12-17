from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0042_custom_billing_contract_status_default"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="planentitlement",
            constraint=models.UniqueConstraint(
                condition=Q(deleted=False, organization__isnull=True),
                fields=("feature", "plan"),
                name="uq_entitlement_feature_plan_default_null_org",
            ),
        ),
    ]
