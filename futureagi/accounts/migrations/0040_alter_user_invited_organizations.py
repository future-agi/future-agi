from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0039_workspace_allow_production_scenarios"),
    ]

    operations = [
        migrations.AlterField(
            model_name="user",
            name="invited_organizations",
            field=models.ManyToManyField(
                blank=True,
                related_name="invited_members",
                through="accounts.OrganizationMembership",
                through_fields=("user", "organization"),
                to="accounts.organization",
            ),
        ),
    ]
