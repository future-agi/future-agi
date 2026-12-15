from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0040_organization_retention_policy"),
    ]

    operations = [
        migrations.AlterField(
            model_name="organizationbillingcontract",
            name="allow_plan_change",
            field=models.BooleanField(
                default=False,
                help_text="Allow customer to upgrade or switch plans self-serve.",
            ),
        ),
        migrations.AlterField(
            model_name="organizationbillingcontract",
            name="allow_self_serve_addons",
            field=models.BooleanField(
                default=False,
                help_text="Allow customer to purchase self-serve add-ons (retention, burst packs, GPUs, security pack, credits).",
            ),
        ),
    ]
