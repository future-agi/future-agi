from django.core.validators import RegexValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    # 0153_dataset_list_saved_view is an independent branch, not a prerequisite.
    dependencies = [("model_hub", "0170_queueitem_telemetry_identity")]

    operations = [
        migrations.AddField(
            model_name="customaimodel",
            name="match_pattern",
            field=models.CharField(
                max_length=200, blank=True, default="",
                validators=[RegexValidator(r"^[^\s?\[\]]*\Z", "Use only * as a wildcard; no whitespace, ? or brackets.")],
            ),
        ),
        migrations.AddField(
            model_name="customaimodel",
            name="match_priority",
            field=models.IntegerField(default=0),
        ),
    ]
