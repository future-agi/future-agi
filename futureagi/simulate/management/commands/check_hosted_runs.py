"""Check hosted-run settings and print every configuration problem."""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from simulate.services.hosted_sandbox.factory import hosted_run_problems

_RUNNER_SERVICE_REMINDER = (
    "Reminder: worker-simulation-runner is a separate service and must be "
    "started for hosted runs."
)


class Command(BaseCommand):
    help = (
        "Check hosted-run configuration and report every problem by variable name. "
        "Exits 1 when problems exist."
    )

    def handle(self, *args, **options) -> None:
        problems = hosted_run_problems()
        if problems:
            for problem in problems:
                self.stdout.write(f"- {problem}")
            self.stdout.write(_RUNNER_SERVICE_REMINDER)
            raise CommandError(
                f"Hosted-run configuration check found {len(problems)} problem(s)."
            )
        self.stdout.write("Hosted-run settings OK.")
        self.stdout.write(_RUNNER_SERVICE_REMINDER)
