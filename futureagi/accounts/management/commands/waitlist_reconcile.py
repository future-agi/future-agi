"""Deploy-time reconcile of the launch waitlist env switch.

Runs right after ``migrate`` in the entrypoint and ``bootstrap_install``. Optional:
the minute ``waitlist-sweep`` does the same env-off release. Bare command, no options.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from accounts.waitlist.services import reconcile_env_switch


class Command(BaseCommand):
    help = "Release the launch waitlist when the env switch went off (Cloud only)."

    def handle(self, *args, **options) -> None:
        released = reconcile_env_switch()
        self.stdout.write(f"released: {released}")
