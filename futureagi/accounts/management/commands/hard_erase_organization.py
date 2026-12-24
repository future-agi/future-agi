"""Operator command: fail-closed hard erasure of an organization and its credentials."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import Error, connection, transaction

from accounts.models.organization import Organization
from accounts.services.gateway_content import (
    remove_gateway_content,
    resume_gateway_content,
)
from accounts.services.hard_erase import HardEraseRefused
from accounts.services.offboarding import hard_erase_organization
from tfc.routers import force_primary


def _parse_uuid(raw: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        raise CommandError(
            f"The {label} value is not a valid UUID.",
            returncode=2,
        ) from None


def _is_there(organization_id: str) -> bool | None:
    """Whether the organization still exists, or None when the database does not say."""
    for _ in range(2):
        try:
            with force_primary():
                return Organization._base_manager.filter(pk=organization_id).exists()
        except Error:
            # What failed before can have cost the connection: try a new one.
            connection.close_if_unusable_or_obsolete()
    return None


class Command(BaseCommand):
    help = (
        "Fail-closed hard erasure of an organization, all of its scoped credentials, "
        "and its uploaded files and stored responses in the LLM gateway."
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
        parser.add_argument(
            "--skip-gateway",
            action="store_true",
            help=(
                "Erase without the LLM gateway, for an install that has none. "
                "Files and responses in a gateway's state folder stay there."
            ),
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
        gateway: dict | str = "skipped"
        try:
            with transaction.atomic():
                hard_erase_organization(org)
                if not options["skip_gateway"]:
                    gateway = remove_gateway_content(target_id)
        except HardEraseRefused as exc:
            raise CommandError(str(exc), returncode=1) from None
        except BaseException as exc:
            self._explain(exc, target_id, gateway)
            raise

        damaged = gateway.get("damaged_left") if isinstance(gateway, dict) else 0
        if damaged:
            self.stderr.write(
                f"{damaged} damaged records in the gateway's state "
                "folder do not say whose they are, and stay. The gateway's README "
                "(State without Redis) says where they are."
            )
        self.stdout.write(
            json.dumps(
                {
                    "dry_run": False,
                    "erased": True,
                    "gateway": gateway,
                    "organization_id": target_id,
                },
                sort_keys=True,
            )
        )

    def _explain(self, exc: BaseException, target_id: str, gateway: dict | str) -> None:
        """Raise a CommandError that says what is left after ``exc``, or return
        when ``exc`` says enough. What runs after the commit fails here too, so
        the row decides."""
        there = _is_there(target_id)
        if there is False and isinstance(exc, Exception):
            raise CommandError(
                "The organization is erased"
                + ("" if gateway == "skipped" else ", with its content in the gateway")
                + ". A step after that failed, and running this again does not "
                f"repeat it: {type(exc).__name__}: {exc}",
                returncode=1,
            ) from exc
        if gateway == "skipped":
            return
        # The gateway confirmed, and the commit failed.
        if there:
            resume_gateway_content(target_id)
        if not isinstance(exc, Error):
            return
        if there:
            raise CommandError(
                "The database did not take the erase, so the organization is still "
                "there, but its files and responses in the gateway are gone. "
                f"Run this again to finish. {exc}",
                returncode=1,
            ) from exc
        raise CommandError(
            "The files and responses in the gateway are gone, but the database does "
            "not answer, so it is not known whether it took the erase. Run this again "
            "when it answers: that finishes the erase, or says that the organization "
            f"is not found. {exc}",
            returncode=1,
        ) from exc
