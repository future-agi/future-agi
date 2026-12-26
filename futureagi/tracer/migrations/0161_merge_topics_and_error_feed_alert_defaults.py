"""Join the Topics and change-recovery migrations with the monitor webhook
encryption, Observe parity, eval logger index and error feed alert default
migrations that landed in parallel."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0157_errorfeedalertrule_db_defaults"),
        ("tracer", "0160_why_recovery_evidence"),
    ]

    operations = []
