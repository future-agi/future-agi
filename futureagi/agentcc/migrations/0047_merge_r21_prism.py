# Merge migration for the round-21 integration: joins the platform API key
# leaf (#12856) with the round-14 merge.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0045_agentcc_api_key_platform_key"),
        ("prism", "0046_merge_r14_prism"),
    ]

    operations = []
