from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0189_merge_0188_rl_metering_and_0188_sdk_prompt_lineage"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="agentdefinition",
            index=models.Index(
                condition=models.Q(("deleted", False)),
                fields=["organization", "-updated_at", "-created_at", "-id"],
                name="idx_agent_def_org_updated",
            ),
        ),
    ]
