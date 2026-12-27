from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0049_mark_organizations_from_before_pricing_v2"),
    ]

    operations = [
        migrations.AddField(
            model_name="organizationretentionpolicy",
            name="days_saved_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text=(
                    "When somebody last saved the days. Empty: before the nightly jobs "
                    "of Cloud went by them. Such days are not in force there until they "
                    "are saved again."
                ),
                null=True,
            ),
        ),
    ]
