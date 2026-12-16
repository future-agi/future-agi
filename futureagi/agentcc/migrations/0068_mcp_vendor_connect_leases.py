"""Fence connect workers and retain uncertain cleanup after lease expiry."""

from django.db import migrations, models


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:prism_agentccmcpvendorcleanup"],
    "mitigation": (
        "Adds NOT NULL in_flight and version columns with Python defaults to the MCP "
        "vendor cleanup table, which 0066 creates earlier in this release, so it is "
        "empty when this runs on an upgrade and no row is rewritten. "
        "Recovery restores the sealed source snapshot rather than reversing migrations."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [("prism", "0067_mcp_vendor_retained_receipts")]
    operations = [
        migrations.AddField(
            model_name="agentccmcpvendorconnection",
            name="connect_lease_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccmcpvendorconnection",
            name="connect_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccmcpvendorcleanup",
            name="in_flight",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="agentccmcpvendorcleanup",
            name="version",
            field=models.PositiveIntegerField(default=1),
        ),
    ]
