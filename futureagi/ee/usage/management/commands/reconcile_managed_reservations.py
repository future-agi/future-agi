"""Recover managed dispatches from durable receipts, never by assuming no charge."""

from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from ee.usage.services.gateway_metered_ledger import reconcile_managed_reservations


class Command(BaseCommand):
    help = (
        "Reconcile gateway-metered reservations. Optionally retry one dead letter "
        "with --retry-dead-letter-org and --retry-dead-letter-id through the existing drain."
    )

    def add_arguments(self, parser):
        parser.add_argument("--retry-dead-letter-org")
        parser.add_argument("--retry-dead-letter-id")

    def handle(self, *args, **options):
        org_id = options.get("retry_dead_letter_org")
        entry_id = options.get("retry_dead_letter_id")
        if bool(org_id) != bool(entry_id):
            raise CommandError(
                "Both dead-letter organization and stream id are required"
            )
        if org_id and entry_id:
            from ee.usage.services.managed_settlement import retry_managed_dead_letter

            try:
                org_id = str(UUID(org_id))
            except ValueError as exc:
                raise CommandError("Invalid organization id") from exc
            if not retry_managed_dead_letter(org_id, entry_id):
                raise CommandError(
                    "Dead letter remains unresolved; inspect the drain alert"
                )
            self.stdout.write("dead_letter_retried=1")
        counts = reconcile_managed_reservations()
        self.stdout.write(" ".join(f"{name}={value}" for name, value in counts.items()))
