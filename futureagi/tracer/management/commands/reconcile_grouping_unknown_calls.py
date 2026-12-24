"""Preview and explicitly reconcile unknown-cost grouping call reservations."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError

from tracer.services.grouping.accounting import reconcile_unknown_call
from tracer.services.grouping.control import GroupingControlError


class Command(BaseCommand):
    help = (
        "Preview or apply audited reconciliation for an unknown-cost grouping call "
        "reservation using its verified actual cost."
    )

    def add_arguments(self, parser):
        parser.add_argument("--call-id", type=uuid.UUID, required=True)
        parser.add_argument("--cost-usd", required=True)
        parser.add_argument("--gateway-request-id", default=None)
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        try:
            result = reconcile_unknown_call(
                call_id=options["call_id"],
                cost_usd=options["cost_usd"],
                gateway_request_id=options["gateway_request_id"],
                apply=options["apply"],
            )
        except (GroupingControlError, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, sort_keys=True))
