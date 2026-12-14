"""Deploy-time reconcile of the launch waitlist env switch.

Runs right after ``migrate`` in the deploy's migration step only (entrypoint and
``bootstrap_install``). Bare command, no options.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from accounts.waitlist.services import reconcile_env_switch


class Command(BaseCommand):
    help = "Release the launch waitlist when the env switch went off (Cloud only)."

    def handle(self, *args, **options) -> None:
        released = reconcile_env_switch()
        self.stdout.write(f"released: {released}")
