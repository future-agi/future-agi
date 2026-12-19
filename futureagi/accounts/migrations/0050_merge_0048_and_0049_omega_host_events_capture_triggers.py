# Merge migration joining the 0048 accounts merge and omega host events capture triggers.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0048_merge_0047_auth_scope_revision_and_0047_ssostepupstate"),
        ("accounts", "0049_omega_host_events_capture_triggers"),
    ]

    operations = []
