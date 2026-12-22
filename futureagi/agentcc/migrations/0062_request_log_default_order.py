"""Order request logs by start time, which the organization index covers.

State only: the default order is not stored in the database, so this runs no SQL.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0061_request_attempt"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="agentccrequestlog",
            options={"ordering": ["-started_at", "-id"]},
        ),
    ]
