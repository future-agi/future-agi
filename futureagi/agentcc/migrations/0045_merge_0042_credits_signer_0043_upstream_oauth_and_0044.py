# Merge migration joining 0042 signer/credits/api-key defaults, 0043 upstream OAuth, and 0044.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0042_agentcc_console_run_signer_key"),
        ("prism", "0042_agentcc_managed_credits_auto_reload"),
        ("prism", "0042_api_key_metadata_enforcement_db_default"),
        ("prism", "0043_agentcc_mcp_upstream_oauth"),
        ("prism", "0044_merge_0042_cap_policy_mcp_credential_and_mcp_tool_revision"),
    ]

    operations = []
