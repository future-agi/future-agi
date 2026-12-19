"""Make one Topics read fail for a while, on the E2E stack only, to record
its error, notice and Retry states.

    manage.py topics_fault overview --seconds 90 --project <uuid>
    manage.py topics_fault changes --seconds 120 --project <uuid>
    manage.py topics_fault explore --view spend --seconds 120 --project <uuid>
    manage.py topics_fault --clear [overview|changes|explore]
    manage.py topics_fault --status

On the E2E stack the startup guard lets only ``shell`` run in the backend
container, so call it from ``manage.py shell`` with
``NO_STARTUP_DB_MUTATIONS=false``, via ``call_command("topics_fault", ...)``
(e2e/demo/insights/README.md).

Prints one JSON line. Refused while any lock of
``tracer.services.topics.faults`` is shut, and refused on a cache local to
this process, which the API workers would never see.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from django.conf import settings
from django.core.cache import caches
from django.core.cache.backends.locmem import LocMemCache
from django.core.management.base import BaseCommand, CommandError, CommandParser

from tracer.services.topics import faults

LOCAL_CACHE = (
    "The default cache is local to this process (LocMemCache), so the API "
    "workers would never see the fault. Run the stack with the shared Redis "
    "cache."
)
NO_READ = "Name the read to fail: overview, changes or explore."
VIEW_NEEDS_EXPLORE = "--view goes with the explore read only."
BAD_PROJECT = "--project takes a project id (a UUID)."


class Command(BaseCommand):
    help = (
        "Make the Topics overview, changes or an Explore view fail for up to "
        "10 minutes, on the E2E stack only, to record their error states."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "read",
            nargs="?",
            choices=faults.READS,
            help="The read to fail; with --clear, the one to clear.",
        )
        parser.add_argument(
            "--seconds",
            type=int,
            default=120,
            help=f"How long it fails, 1 to {faults.MAX_SECONDS} seconds.",
        )
        parser.add_argument("--project", default=None, help="Only this project.")
        parser.add_argument(
            "--view", default=None, help="Only this Explore view (explore only)."
        )
        parser.add_argument(
            "--clear", action="store_true", help="Clear the read, or every read."
        )
        parser.add_argument(
            "--status", action="store_true", help="Show the reads armed now."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not faults.allowed():
            raise CommandError(faults.LOCKED)
        if isinstance(caches["default"], LocMemCache) and not getattr(
            settings, "TESTING", False
        ):
            raise CommandError(LOCAL_CACHE)
        read: str | None = options.get("read")
        out: dict[str, Any]
        if options.get("status"):
            out = {"status": faults.status()}
        elif options.get("clear"):
            out = {"cleared": faults.disarm(read)}
        else:
            out = self._arm(read, options)
        self.stdout.write(json.dumps(out, sort_keys=True))

    def _arm(self, read: str | None, options: dict[str, Any]) -> dict[str, Any]:
        if read is None:
            raise CommandError(NO_READ)
        view: str | None = options.get("view") or None
        if view is not None:
            if read != faults.EXPLORE:
                raise CommandError(VIEW_NEEDS_EXPLORE)
            from tracer.services.topics.explore import VIEWS

            if view not in VIEWS:
                raise CommandError(
                    f"Unknown Explore view “{view}”. Choose one of {', '.join(VIEWS)}."
                )
        project: str | None = options.get("project") or None
        if project is not None:
            try:
                project = str(uuid.UUID(project))
            except ValueError:
                raise CommandError(BAD_PROJECT) from None
        try:
            arming = faults.arm(
                read, seconds=options["seconds"], project_id=project, view=view
            )
        except (PermissionError, ValueError) as exc:
            raise CommandError(str(exc)) from None
        return {"armed": read, **arming}
