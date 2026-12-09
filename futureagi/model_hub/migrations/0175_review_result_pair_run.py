from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0174_automation_rule_webhook_tags_actions")]

    operations = [
        migrations.AddField(
            model_name="reviewresultitem",
            name="pair_run",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=models.CASCADE,
                related_name="review_pair_items",
                to="model_hub.experimentrun",
            ),
        ),
    ]
