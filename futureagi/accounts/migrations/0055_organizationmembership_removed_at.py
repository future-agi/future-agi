from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0054_step_up_audit_reason_and_interactive_amr"),
    ]

    operations = [
        migrations.AddField(
            model_name="organizationmembership",
            name="removed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
