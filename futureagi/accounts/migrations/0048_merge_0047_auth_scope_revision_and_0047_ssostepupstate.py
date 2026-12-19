# Merge migration joining auth_scope_revision and ssostepupstate.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0047_auth_scope_revision"),
        ("accounts", "0047_ssostepupstate"),
    ]

    operations = []
