# Merge migration for the round-14 integration: joins the round-13 simulate
# leaf with the #10262 upgrade-safety leaf landed from #12696.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0193_merge_0189_upgrade_safety_and_0192"),
        ("simulate", "0193_merge_r13_simulate"),
    ]

    operations = []
