"""Preview or requeue failed severity assessment jobs for a project."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError

from tracer.models.trace_grouping import TraceGroupingScope
from tracer.services.grouping.control import GroupingControlError
from tracer.services.grouping.severity import requeue_failed_severity


class Command(BaseCommand):
    help = (
        "Preview failed severity assessment jobs and failure-rate metrics. "
        "Pass --apply to requeue eligible jobs without redoing investigation."
    )

    def add_arguments(self, parser):
        parser.add_argument("--project-id", type=uuid.UUID, required=True)
        parser.add_argument("--job-id", type=uuid.UUID, action="append")
        parser.add_argument("--limit", type=int, default=50)
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        try:
            result = requeue_failed_severity(
                project_id=options["project_id"],
                apply=options["apply"],
                job_ids=options["job_id"],
                limit=options["limit"],
            )
        except (
            ValueError,
            GroupingControlError,
            TraceGroupingScope.DoesNotExist,
        ) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(json.dumps(result, sort_keys=True))
