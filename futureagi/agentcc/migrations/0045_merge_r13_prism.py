# Merge migration for the round-13 integration: joins the MCP OAuth
# authorization server (#12544) and upstream OAuth connect (#12581) chain, the
# managed-credits auto-reload (#12556), the console-run signer key (#12577) and
# the API key metadata db_default (#12626) leaves with the round-12 merge.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0042_agentcc_console_run_signer_key"),
        ("prism", "0042_agentcc_managed_credits_auto_reload"),
        ("prism", "0042_api_key_metadata_enforcement_db_default"),
        ("prism", "0043_agentcc_mcp_upstream_oauth"),
        ("prism", "0044_merge_r12_prism"),
    ]

    operations = []
