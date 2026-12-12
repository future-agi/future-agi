from django.db import migrations

from tfc.utils.email_fields import AccountEmailField


UPDATE_SCOPE = (
    "postgres:model_hub_evaluation",
    "postgres:model_hub_history",
    "postgres:model_hub_queueitem",
    "postgres:model_hub_queueitemassignment",
    "postgres:model_hub_score",
    "postgres:trace_annotation",
    "postgres:tracer_trace_error_group",
    "postgres:usage_apicalllog",
)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0040_alter_user_invited_organizations")]

    operations = [
        migrations.AlterField(
            model_name="user",
            name="email",
            field=AccountEmailField(max_length=254, unique=True),
        ),
    ]
