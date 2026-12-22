from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0053_blockedemaildomain"),
    ]

    operations = [
        migrations.AddField(
            model_name="organizationmembership",
            name="removed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
