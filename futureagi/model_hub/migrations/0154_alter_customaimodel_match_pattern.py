import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0153_queueitem_telemetry_identity"),
    ]

    operations = [
        migrations.AlterField(
            model_name="customaimodel",
            name="match_pattern",
            field=models.CharField(
                blank=True,
                db_default="",
                default="",
                max_length=200,
                validators=[
                    django.core.validators.RegexValidator(
                        "^(?:[^\\s?\\[\\]*][^\\s?\\[\\]]*)?\\Z",
                        "Start with a literal prefix and use only * as a wildcard; "
                        "no whitespace, ? or brackets.",
                    )
                ],
            ),
        ),
    ]
