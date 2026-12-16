"""A connect in progress names the organization's own or the platform's OAuth
client it signs in as, and how that client authenticates. Columns only; no
data moves (a connect lives 10 minutes, and every existing row keeps its
public client)."""

from django.db import migrations, models


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:agentcc_mcp_connect_state"],
    "mitigation": (
        "Adds NOT NULL columns with Python defaults to agentcc_mcp_connect_state, which "
        "0058 creates earlier in this release, so the table is empty when this runs on "
        "an upgrade and no row is rewritten. A connect row lives 10 minutes. Run with "
        "the release's other agentcc migrations; recovery restores the sealed source "
        "snapshot rather than reversing migrations."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):

    dependencies = [
        ('prism', '0058_mcp_upstream_oauth'),
    ]

    operations = [
        migrations.AlterField(
            model_name='agentccmcpconnectstate',
            name='client_kind',
            field=models.CharField(choices=[('cimd', 'Cimd'), ('dcr', 'Dcr'), ('org', 'Org'), ('platform', 'Platform')], max_length=8),
        ),
        migrations.AddField(
            model_name='agentccmcpconnectstate',
            name='client_auth',
            field=models.CharField(choices=[('none', 'None'), ('client_secret_basic', 'Basic'), ('client_secret_post', 'Post')], default='none', max_length=24),
        ),
    ]
