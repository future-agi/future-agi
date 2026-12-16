from django.db import migrations, models


class Migration(migrations.Migration):
    """Record the whole principal of an approval on its audit row.

    Rows projected before this keep empty principal fields (the database
    default, also for a row written by a process not yet upgraded): the
    decision view refuses to approve them until a refresh records the
    principal once.
    """

    dependencies = [
        ("prism", "0108_mcp_upstream_client_per_app"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccmcpapproval",
            name="principal_kind",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=16
            ),
        ),
        migrations.AddField(
            model_name="agentccmcpapproval",
            name="user_id",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=255
            ),
        ),
        migrations.AddField(
            model_name="agentccmcpapproval",
            name="client_id",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=2048
            ),
        ),
    ]
