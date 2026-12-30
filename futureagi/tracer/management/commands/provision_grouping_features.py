"""Explicit feature-store provisioning; never run on API requests."""

from django.core.management.base import BaseCommand

from tracer.services.grouping.feature_store import grouping_feature_ddl
from tracer.services.trajectdb.client import get_trajectdb_client


class Command(BaseCommand):
    help = (
        "Print F6 TrajectDB table DDL. --apply explicitly creates missing tables "
        "in the configured database, with the admin credential when there is one."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Execute the reviewed DDL; default is print-only.",
        )

    def handle(self, *args, **options):
        statements = grouping_feature_ddl()
        if not options["apply"]:
            for statement in statements:
                self.stdout.write(statement + ";")
            return
        client = get_trajectdb_client("admin")
        for statement in statements:
            client.command(statement)
        self.stdout.write(
            self.style.SUCCESS(
                "Grouping tables provisioned; rollout remains unchanged."
            )
        )
