"""Operator command: fail-closed hard erasure of a member account and credentials."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError

from accounts.models.user import User
from accounts.services.hard_erase import HardEraseRefused
from accounts.services.offboarding import hard_erase_member


def _parse_uuid(raw: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        raise CommandError(
            f"The {label} value is not a valid UUID.",
            returncode=2,
        ) from None


class Command(BaseCommand):
    help = (
        "Fail-closed hard erasure of a member account, memberships, and credentials. "
        "Refuses if the user is the last active Owner of any organization unless "
        "--allow-last-owner is passed."
    )

    def add_arguments(self, parser):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument(
            "--user-id",
            metavar="UUID",
            help="Hard-erase the user with this UUID.",
        )
        target.add_argument(
            "--email",
            metavar="EMAIL",
            help="Hard-erase the user with this email address.",
        )
        parser.add_argument(
            "--organization-id",
            action="append",
            dest="organization_ids",
            metavar="UUID",
            help="Optional organization UUID(s) to include in the erasure scope.",
        )
        parser.add_argument(
            "--allow-last-owner",
            action="store_true",
            help="Allow erasing the last active Owner of an organization.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate target resolution without erasing any rows.",
        )

    def handle(self, *args, **options):
        if options["user_id"] is not None:
            user_id = _parse_uuid(options["user_id"], "--user-id")
            user = User._base_manager.filter(pk=user_id).first()
            if user is None:
                raise CommandError(f"User not found: {user_id}", returncode=1)
        else:
            email = str(options["email"]).strip()
            user = User._base_manager.filter(email__iexact=email).first()
            if user is None:
                raise CommandError("User not found for given email.", returncode=1)

        org_ids = None
        if options["organization_ids"]:
            org_ids = [
                _parse_uuid(raw, "--organization-id")
                for raw in options["organization_ids"]
            ]

        dry_run = bool(options["dry_run"])
        if dry_run:
            self.stdout.write(
                json.dumps(
                    {
                        "dry_run": True,
                        "erased": False,
                        "user_id": str(user.pk),
                        "allow_last_owner": bool(options["allow_last_owner"]),
                    },
                    sort_keys=True,
                )
            )
            return

        target_id = str(user.pk)
        try:
            hard_erase_member(
                user,
                organization_ids=org_ids,
                allow_last_owner=bool(options["allow_last_owner"]),
            )
        except HardEraseRefused as exc:
            raise CommandError(str(exc), returncode=1) from None

        self.stdout.write(
            json.dumps(
                {
                    "dry_run": False,
                    "erased": True,
                    "user_id": target_id,
                },
                sort_keys=True,
            )
        )
