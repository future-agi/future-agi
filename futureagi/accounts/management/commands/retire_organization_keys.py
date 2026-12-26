"""Operator command: retire legacy org-level API keys and publish revocations."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.api_key_policy import RETIREMENT_REASON, retire_organization_keys
from accounts.models.organization import Organization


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
        "Retire legacy organization-level API keys for one organization or all "
        "organizations, publishing revocations on commit. Use --dry-run to preview "
        "counts without persisting changes."
    )

    def add_arguments(self, parser):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument(
            "--organization-id",
            metavar="UUID",
            help="Retire legacy org-level keys for this organization ID.",
        )
        target.add_argument(
            "--all-organizations",
            action="store_true",
            help="Retire legacy org-level keys across all organizations.",
        )
        parser.add_argument(
            "--reason",
            default=RETIREMENT_REASON,
            help=f"Retirement reason code to record (default: {RETIREMENT_REASON}).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview how many keys would be retired without changing the database.",
        )

    def handle(self, *args, **options):
        reason = (options["reason"] or RETIREMENT_REASON).strip()
        if not reason:
            raise CommandError("The --reason value must not be empty.", returncode=2)

        if options["organization_id"] is not None:
            org_id = _parse_uuid(options["organization_id"], "--organization-id")
            org = Organization._base_manager.filter(pk=org_id).first()
            if org is None:
                raise CommandError(
                    f"Organization not found: {org_id}",
                    returncode=1,
                )
            organizations = [org]
        else:
            organizations = list(Organization._base_manager.order_by("id"))

        dry_run = bool(options["dry_run"])
        total_retired = 0
        orgs_affected = 0
        with transaction.atomic():
            for org in organizations:
                count = retire_organization_keys(org, reason=reason)
                total_retired += count
                if count:
                    orgs_affected += 1
            if dry_run:
                transaction.set_rollback(True)

        self.stdout.write(
            json.dumps(
                {
                    "dry_run": dry_run,
                    "organizations_checked": len(organizations),
                    "organizations_affected": orgs_affected,
                    "retired_count": total_retired,
                    "reason": reason,
                },
                sort_keys=True,
            )
        )
