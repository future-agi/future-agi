# Merge migration for the round-13 integration: joins the Omega host events
# chain (#12614) with the round-8 accounts merge.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0048_merge_r8_accounts"),
        ("accounts", "0049_omega_host_events_capture_triggers"),
    ]

    operations = []
