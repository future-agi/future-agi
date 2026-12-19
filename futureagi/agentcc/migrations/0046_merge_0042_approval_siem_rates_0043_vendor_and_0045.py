# Merge migration joining 0042 approval/siem/price-rate, 0043 vendor, and 0045.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0042_agentcc_mcp_approval"),
        ("prism", "0042_agentcc_siem"),
        ("prism", "0042_managed_tool_price_rate"),
        ("prism", "0043_agentcc_mcp_vendor"),
        ("prism", "0045_merge_0042_credits_signer_0043_upstream_oauth_and_0044"),
    ]

    operations = []
