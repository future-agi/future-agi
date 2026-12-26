# Merge migration for the round-8 integration: joins the auth scope revision
# leaf (round 7) with the SSO step-up state (#11155).

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0047_auth_scope_revision"),
        ("accounts", "0047_ssostepupstate"),
    ]

    operations = []
