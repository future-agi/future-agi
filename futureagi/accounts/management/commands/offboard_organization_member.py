"""Operator command: atomically offboard a member from an organization."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.services.hard_erase import HardEraseRefused
from accounts.services.offboarding import offboard_organization_member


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
        "Atomically revoke a member's organization membership, workspace grants, "
        "and tenant-scoped credentials (personal keys, gateway keys of the "
        "member's agents and deployment grants, MCP grants, service grants, "
        "pending invites, and active sessions). Other gateway keys the member "
        "created stay active for the organization's applications; an Owner or "
        "Admin can rotate or revoke them."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--organization-id",
            required=True,
            metavar="UUID",
            help="Organization UUID to offboard the member from.",
        )
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument(
            "--user-id",
            metavar="UUID",
            help="Offboard the user with this UUID.",
        )
        target.add_argument(
            "--email",
            metavar="EMAIL",
            help="Offboard the user with this email address.",
        )
        parser.add_argument(
            "--actor-id",
            metavar="UUID",
            help="Optional actor user UUID performing the offboarding.",
        )
        parser.add_argument(
            "--mark-removed",
            action="store_true",
            help="Mark the membership as explicitly removed for retained-list visibility.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate and run inside a rolled-back transaction without persisting changes.",
        )

    def handle(self, *args, **options):
        org_id = _parse_uuid(options["organization_id"], "--organization-id")
        org = Organization._base_manager.filter(pk=org_id).first()
        if org is None:
            raise CommandError(f"Organization not found: {org_id}", returncode=1)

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

        actor = None
        if options["actor_id"] is not None:
            actor_id = _parse_uuid(options["actor_id"], "--actor-id")
            actor = User._base_manager.filter(pk=actor_id).first()
            if actor is None:
                raise CommandError(f"Actor user not found: {actor_id}", returncode=1)

        dry_run = bool(options["dry_run"])
        try:
            with transaction.atomic():
                offboard_organization_member(
                    user,
                    org,
                    actor=actor,
                    mark_removed=bool(options["mark_removed"]),
                )
                if dry_run:
                    transaction.set_rollback(True)
        except (ValueError, PermissionError, HardEraseRefused) as exc:
            raise CommandError(str(exc), returncode=1) from None

        self.stdout.write(
            json.dumps(
                {
                    "dry_run": dry_run,
                    "offboarded": not dry_run,
                    "organization_id": str(org.pk),
                    "user_id": str(user.pk),
                    "mark_removed": bool(options["mark_removed"]),
                },
                sort_keys=True,
            )
        )
