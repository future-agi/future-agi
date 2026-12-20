"""Operator command: fail-closed hard erasure of an organization and its credentials."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError

from accounts.models.organization import Organization
from accounts.services.hard_erase import HardEraseRefused
from accounts.services.offboarding import hard_erase_organization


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
        "Fail-closed hard erasure of an organization and all of its scoped credentials."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--organization-id",
            required=True,
            metavar="UUID",
            help="Hard-erase the organization with this UUID.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate organization resolution without erasing any rows.",
        )

    def handle(self, *args, **options):
        org_id = _parse_uuid(options["organization_id"], "--organization-id")
        org = Organization._base_manager.filter(pk=org_id).first()
        if org is None:
            raise CommandError(f"Organization not found: {org_id}", returncode=1)

        if options["dry_run"]:
            self.stdout.write(
                json.dumps(
                    {
                        "dry_run": True,
                        "erased": False,
                        "organization_id": str(org.pk),
                    },
                    sort_keys=True,
                )
            )
            return

        target_id = str(org.pk)
        try:
            hard_erase_organization(org)
        except HardEraseRefused as exc:
            raise CommandError(str(exc), returncode=1) from None

        self.stdout.write(
            json.dumps(
                {
                    "dry_run": False,
                    "erased": True,
                    "organization_id": target_id,
                },
                sort_keys=True,
            )
        )
