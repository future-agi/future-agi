# Merge migration for the round-2 integration: joins the two accounts 0045 leaves.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0045_merge_0044_interactive_auth_at_and_0044_launch_waitlist"),
        ("accounts", "0045_merge_0044_launch_waitlist_and_orgapikey_seal"),
    ]

    operations = []
