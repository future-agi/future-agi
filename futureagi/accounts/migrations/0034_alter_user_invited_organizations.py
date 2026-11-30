from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0033_merge_workspace_admins_and_api_key_expiry"),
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
