"""Join the change explainer migrations (saved explanations, markers and
re-scores) with Ask's split by prompt version."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0151_instantevalrow_prompt_version"),
        ("tracer", "0153_alter_changemarker_kind"),
        ("tracer", "0153_whyrescore"),
    ]

    operations = []
