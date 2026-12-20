# Kept as a no-op so the migration graph stays the same for databases that
# already applied it. It used to force every ChatGPT/Codex Connected Account
# to personal scope; shared (workspace) Codex accounts are supported again, so
# it no longer changes any rows.

from django.db import migrations



class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0052_notification_filters"),
    ]

    operations = []
