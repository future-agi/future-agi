"""Recount the Topics hour counts now, and check them
(``tracer.services.topics.hour_counts``).

Nothing needs this command: the ``roll-topic-hour-counts`` schedule counts
the hours that held units before migration 0175, newest first, and recounts
every hour a write changes, and a Topics read is exact meanwhile (an hour
not counted yet is read from its units). It does the same work at once,
after an upgrade with a lot of history or while the schedule is off:

    python manage.py backfill_topic_hour_counts
    python manage.py backfill_topic_hour_counts --project <uuid>

``--check`` then sets every lens's UTC day against a recount of its units.
A day that differs is reported, its hours are read from their units from
then on, and they are recounted; the command ends with an error, so that a
script notices.

    python manage.py backfill_topic_hour_counts --check

Each step is a transaction of at most a day of one lens. A run that is
stopped loses only its last step.
"""

import time

from django.core.management.base import BaseCommand, CommandError

from tracer.models.topics import TopicHourCountState
from tracer.services.topics import hour_counts

# A pass of the schedule over one project takes a minute at most.
BUSY_TRIES = 60
BUSY_WAIT_S = 2


class Command(BaseCommand):
    help = (
        "Count the Topics hours still waiting for it in every project (or the "
        "given ones), and with --check set the counts against their units."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--project",
            action="append",
            default=[],
            help="Only this project (repeatable).",
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help="Also set the counts against a recount of the units.",
        )
        parser.add_argument(
            "--quiet",
            action="store_true",
            help="Print one line a project instead of one a step.",
        )

    def handle(self, *args, **options):
        note = None if options["quiet"] else self._note
        off = hour_counts.halted()
        if off:
            raise CommandError(
                "Nothing is counted while a change could go unnoticed: these "
                "triggers are missing or switched off. Switch them on, or "
                "reverse the migration that makes them (topic_hour_counts) and "
                "run it again: " + ", ".join(off)
            )
        projects = options["project"] or hour_counts.waiting_projects()
        unfinished = []
        for project_id in projects:
            hours, left = self._count(project_id, note)
            self.stdout.write(
                f"{project_id}: {hours} hour(s) counted"
                + (f", stopped ({left})" if left else "")
            )
            if left:
                unfinished.append(str(project_id))
        if not projects:
            self.stdout.write("No project waits for its hour counts.")
        differing = self._check(options, note) if options["check"] else []
        if unfinished:
            raise CommandError(
                "Another recount, a long write or an error (see the log) held "
                "these projects back; the schedule goes on with them: "
                + ", ".join(unfinished)
            )
        if differing:
            raise CommandError(
                f"{len(differing)} lens-day(s) differed from their units and "
                "were counted again."
            )

    def _count(self, project_id, note) -> tuple[int, str | None]:
        """``roll_up`` to the end, letting the schedule's own pass over the
        project finish first when one is under way."""
        hours = 0
        for _ in range(BUSY_TRIES):
            found = hour_counts.roll_up(project_id, note=note)
            hours += found["hours"]
            if found["left"] != "busy":
                break
            time.sleep(BUSY_WAIT_S)
        return hours, found["left"]

    def _note(self, line: str) -> None:
        self.stdout.write(f"  {line}")

    def _check(self, options, note) -> list[tuple]:
        projects = options["project"] or list(
            TopicHourCountState.objects.values_list("project_id", flat=True)
        )
        differing = []
        for project_id in projects:
            wrong = hour_counts.check(project_id, note=note)
            differing += wrong
            for lens, day, hours in wrong:
                self.stdout.write(
                    f"{project_id}: {lens or 'every unit'} on {day.isoformat()} "
                    f"differs in {hours} hour(s)"
                )
            if wrong:
                self._count(project_id, note)
            else:
                self.stdout.write(f"{project_id}: the counts are their units'")
        return differing
