"""Launch waitlist runtime switch and manual release (operator use).

``manage.py waitlist status``
``manage.py waitlist {on|off|release} --actor <staff email>``
"""

from __future__ import annotations

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction

from accounts.models.user import User
from accounts.models.waitlist import WaitlistEntry, WaitlistSettings, WaitlistStatus
from accounts.waitlist import services
from accounts.waitlist.gate import waitlist_env_enabled


class Command(BaseCommand):
    help = "Show, turn on or off, or release the launch waitlist."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("action", choices=["status", "on", "off", "release"])
        parser.add_argument(
            "--actor", help="Email of the staff user making the change."
        )

    def handle(self, *args, **options) -> None:
        action = options["action"]
        if action == "status":
            self._status()
            return
        actor = self._actor(options.get("actor"))
        with transaction.atomic():
            if action == "release":
                released = services.release_all_waiting(actor=actor, source="command")
                message = f"Released everyone waiting ({released}) by command."
            else:
                enabled = action == "on"
                released = services.set_waitlist_enabled(
                    enabled, actor, source="command"
                )
                message = (
                    "Turned the waitlist on (new signups only) by command."
                    if enabled
                    else f"Turned the waitlist off by command; released {released}."
                )
            _log_change(actor, message)
        self.stdout.write(f"released: {released}")

    def _actor(self, email: str | None) -> User:
        if not email:
            raise CommandError("--actor <staff email> is required for this action.")
        actor = User.objects.filter(
            email__iexact=email.strip(), is_staff=True, is_active=True
        ).first()
        if actor is None:
            raise CommandError("--actor must be an active staff user's email.")
        return actor

    def _status(self) -> None:
        row = WaitlistSettings.objects.filter(pk=1).first()
        self.stdout.write(f"env_enabled: {waitlist_env_enabled()}")
        self.stdout.write(f"runtime_enabled: {row.enabled if row else True}")
        self.stdout.write(f"env_seen_on: {row.env_seen_on if row else False}")
        for status in WaitlistStatus:
            count = WaitlistEntry.objects.filter(status=status).count()
            self.stdout.write(f"{status.value}: {count}")


def _log_change(actor: User, message: str) -> None:
    """The same admin history row the admin actions write on the settings row."""
    row, _ = WaitlistSettings.objects.get_or_create(pk=1)
    LogEntry.objects.create(
        user=actor,
        content_type=ContentType.objects.get_for_model(WaitlistSettings),
        object_id=str(row.pk),
        object_repr=str(row)[:200],
        action_flag=CHANGE,
        change_message=message,
    )
