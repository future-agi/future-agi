# Merge migration joining the release line with public v1.59.1

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0135_eval_put_back"),
        ("tracer", "0157_link_uniqueness_per_organization"),
    ]

    operations = []
