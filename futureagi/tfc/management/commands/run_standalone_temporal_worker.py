"""Run the standalone multi-queue Temporal worker as its own process."""

from django.core.management.base import BaseCommand

from tfc.temporal.embedded import run_standalone_worker


class Command(BaseCommand):
    help = "Run the standalone multi-queue Temporal worker in a dedicated process."

    def handle(self, *args, **options) -> None:
        run_standalone_worker()
