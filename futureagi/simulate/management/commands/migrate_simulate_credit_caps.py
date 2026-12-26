from django.core.management.base import BaseCommand

from simulate.services.credit_cap_migration import migrate_stored_simulate_credit_caps


class Command(BaseCommand):
    help = "Idempotently rescale legacy $0.01 Simulate credit caps to $1.00 dollar-credit units (OME-1975)."

    def handle(self, *args, **options):
        stats = migrate_stored_simulate_credit_caps()
        self.stdout.write(
            self.style.SUCCESS(
                f"Migrated simulate credit caps: policies={stats['policies']} "
                f"jobs={stats['jobs']} executions={stats['executions']}"
            )
        )
