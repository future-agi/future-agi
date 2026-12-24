"""Launch waitlist runtime switch, manual release, and single-email access.

``manage.py waitlist status``
``manage.py waitlist lookup --email <user email>``
``manage.py waitlist grant --email <user email> --actor <staff email> [--reason <reason>] [--dry-run]``
``manage.py waitlist {on|off|release} --actor <staff email>``
"""

from __future__ import annotations

import json

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction

from accounts.models.user import User
from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistGrantReason,
    WaitlistSettings,
    WaitlistStatus,
)
from accounts.waitlist import services
from accounts.waitlist.gate import waitlist_env_enabled


class Command(BaseCommand):
    help = "Show, look up, grant, turn on or off, or release the launch waitlist."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "action", choices=["status", "lookup", "grant", "on", "off", "release"]
        )
        parser.add_argument(
            "--actor", help="Email of the staff user making the change."
        )
        parser.add_argument("--email", help="Email of the user to look up or grant.")
        parser.add_argument(
            "--reason",
            choices=WaitlistGrantReason.values,
            default=WaitlistGrantReason.ADMIN,
            help=(
                "Reason recorded on the grant. Only these values are allowed; "
                "they are the reasons the waitlist entry model stores."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report the grant outcome without writing changes.",
        )

    def handle(self, *args, **options) -> None:
        action = options["action"]
        if action == "status":
            self._status()
            return
        if action == "lookup":
            self._lookup(options.get("email"))
            return
        if action == "grant":
            self._grant(
                actor_email=options.get("actor"),
                email=options.get("email"),
                reason=options["reason"],
                dry_run=bool(options["dry_run"]),
            )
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

    def _lookup_user_and_entry(
        self, email: str | None
    ) -> tuple[str, User | None, WaitlistEntry | None]:
        if not (email or "").strip():
            raise CommandError("--email <user email> is required for this action.")
        try:
            normalized_email = User.objects.normalize_email(email)
        except ValueError as exc:
            raise CommandError(f"--email {email!r} is not valid: {exc}.") from exc
        matched_users = list(User.objects.filter(email__iexact=normalized_email)[:2])
        if len(matched_users) > 1:
            raise CommandError(f"Multiple users match --email {normalized_email!r}.")
        if not matched_users:
            return normalized_email, None, None
        user = matched_users[0]
        entry = (
            WaitlistEntry.objects.select_related("organization")
            .filter(user=user)
            .first()
        )
        return normalized_email, user, entry

    def _status(self) -> None:
        row = WaitlistSettings.objects.filter(pk=1).first()
        self.stdout.write(f"env_enabled: {waitlist_env_enabled()}")
        self.stdout.write(f"runtime_enabled: {row.enabled if row else False}")
        for status in WaitlistStatus:
            count = WaitlistEntry.objects.filter(status=status).count()
            self.stdout.write(f"{status.value}: {count}")

    def _lookup(self, email: str | None) -> None:
        normalized_email, user, entry = self._lookup_user_and_entry(email)
        organization = entry.organization if entry is not None else None
        payload = {
            "email": normalized_email,
            "user_exists": user is not None,
            "entry_status": entry.status if entry is not None else None,
            "granted_at": (
                entry.granted_at.isoformat()
                if entry is not None and entry.granted_at is not None
                else None
            ),
            "org_gated": (
                organization.waitlist_gated if organization is not None else None
            ),
        }
        self.stdout.write(json.dumps(payload))

    def _grant(
        self,
        *,
        actor_email: str | None,
        email: str | None,
        reason: str,
        dry_run: bool,
    ) -> None:
        actor = self._actor(actor_email)
        if not actor.has_perm("accounts.manage_waitlist"):
            raise CommandError(
                "--actor must have the accounts.manage_waitlist permission."
            )
        if reason not in WaitlistGrantReason.values:
            raise CommandError(
                f"--reason must be one of: {', '.join(WaitlistGrantReason.values)}."
            )
        normalized_email, user, entry = self._lookup_user_and_entry(email)
        if user is None:
            result = "not_signed_up"
        elif entry is None:
            result = "no_entry"
        elif dry_run:
            result = (
                "already_granted"
                if entry.status == WaitlistStatus.GRANTED
                else "granted"
            )
        else:
            granted = services.grant_entry(
                entry, actor=actor, reason=reason, source="cli"
            )
            result = "granted" if granted else "already_granted"
        self.stdout.write(
            json.dumps(
                {
                    "email": normalized_email,
                    "result": result,
                    "dry_run": dry_run,
                }
            )
        )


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
