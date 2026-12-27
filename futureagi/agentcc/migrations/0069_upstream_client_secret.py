"""A registered client may come with a secret.

Three columns on ``agentcc_mcp_upstream_client``: the secret, encrypted; how it is
presented; and when it ends. Rows that are there already are clients without a
secret, which the defaults say of them. No row is read or changed, and the version
before this one goes on writing its rows.

Reversible: the reverse drops the three columns. A client that has a secret is then
taken for one without, and its vendor asks for a new sign-in.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0068_agentcc_held_request_tags"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccmcpupstreamclient",
            name="encrypted_secret",
            field=models.TextField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccmcpupstreamclient",
            name="client_auth",
            field=models.CharField(
                choices=[
                    ("none", "None"),
                    ("client_secret_basic", "Basic"),
                    ("client_secret_post", "Post"),
                ],
                db_default="none",
                default="none",
                max_length=24,
            ),
        ),
        migrations.AddField(
            model_name="agentccmcpupstreamclient",
            name="secret_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
