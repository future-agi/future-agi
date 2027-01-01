"""Operator command: fail-closed hard erasure of an organization and its credentials."""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import Error, connection, transaction

from accounts.models.organization import Organization
from accounts.services.gateway_content import (
    remove_gateway_content,
    require_commit_possible,
    resume_gateway_content,
    still_refused,
)
from accounts.services.hard_erase import HardEraseRefused
from accounts.services.hard_erase_stripe import (
    cancel_checked_subscriptions,
    check_stripe_before_erase,
    stripe_check_completed,
)
from accounts.services.offboarding import hard_erase_organization
from tfc.routers import force_primary

# How long _is_there waits for a transaction that holds the row.
_LOCK_TIMEOUT = "5s"


def _parse_uuid(raw: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        raise CommandError(
            f"The {label} value is not a valid UUID.",
            returncode=2,
        ) from None


def _is_there(organization_id: str) -> bool | None:
    """Whether the organization still exists, or None when the database does not
    say. When the connection was lost at the commit, the database can still be at
    work on it: it holds the row until it is done."""
    for _ in range(2):
        try:
            with force_primary(), transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
                rows = Organization._base_manager.select_for_update()
                return bool(rows.filter(pk=organization_id).values_list("pk"))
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
        stripe_group = parser.add_mutually_exclusive_group()
        stripe_group.add_argument(
            "--cancel-stripe-subscriptions",
            action="store_true",
            help=(
                "Cancel any non-ended live or test Stripe subscriptions for this "
                "organization as the last step of the erase. Nothing is cancelled "
                "when the erase is refused."
            ),
        )
        stripe_group.add_argument(
            "--skip-stripe-check",
            action="store_true",
            help=(
                "Emergency override: skip checking Stripe for active subscriptions "
                "before erasing the organization."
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
        will_cancel = bool(options["cancel_stripe_subscriptions"])
        stripe_result: dict = {}
        try:
            stripe_check = check_stripe_before_erase(
                [org.pk],
                will_cancel=will_cancel,
                skip_stripe_check=bool(options["skip_stripe_check"]),
            )
            stripe_result = stripe_check.result()
            with stripe_check_completed([org.pk]):
                with transaction.atomic():
                    hard_erase_organization(org)
                    if not options["skip_gateway"]:
                        gateway = remove_gateway_content(target_id)
                    if will_cancel:
                        # Last: everything before this can still refuse, and a
                        # cancelled subscription does not come back.
                        require_commit_possible()
                        stripe_result = cancel_checked_subscriptions(stripe_check)
        except HardEraseRefused as exc:
            self._explain(exc, target_id, gateway, stripe_result)
            raise CommandError(str(exc), returncode=1) from None
        except BaseException as exc:
            self._explain(exc, target_id, gateway, stripe_result)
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
                    "stripe": stripe_result,
                },
                sort_keys=True,
            )
        )

    def _explain(
        self,
        exc: BaseException,
        target_id: str,
        gateway: dict | str,
        stripe_result: dict,
    ) -> None:
        """Raise a CommandError that says what is left after ``exc``, or return
        when ``exc`` says enough. What runs after the commit fails here too, so
        the row decides."""
        cancelled = ", ".join(
            item["subscription_id"]
            for item in stripe_result.get("cancelled_subscriptions", ())
        )
        if isinstance(exc, HardEraseRefused) and gateway == "skipped":
            return
        there = _is_there(target_id)
        if there is False and isinstance(exc, Exception):
            raise CommandError(
                "The organization is erased"
                + ("" if gateway == "skipped" else ", with its content in the gateway")
                + ". A step after that failed, and running this again does not "
                f"repeat it: {type(exc).__name__}: {exc}",
                returncode=1,
            ) from exc
        if there is False or (gateway == "skipped" and not cancelled):
            return
        # A step that cannot be undone is done, and the commit failed or was cut off.
        if gateway == "skipped":
            text = (
                "The database did not take the erase, so the organization is still "
                "there. Run this again to finish"
                if there
                else "It is not known whether the database took the erase. Run this "
                "again in a few minutes: that finishes the erase, or says that the "
                "organization is not found"
            )
        elif there:
            text = (
                "The database did not take the erase, so the organization is still "
                "there, but its files and responses in the gateway are gone. "
                "Run this again to finish"
            )
            if not resume_gateway_content(target_id):
                text += f". {still_refused(target_id)}"
        else:
            text = (
                "The files and responses in the gateway are gone, but it is not known "
                "whether the database took the erase: it does not answer, or it is "
                "still at work on it. Run this again in a few minutes: that finishes "
                "the erase, or says that the organization is not found. If it is "
                f"still there: {still_refused(target_id)}"
            )
        if cancelled:
            text += f". These Stripe subscriptions are already cancelled: {cancelled}"
        if isinstance(exc, Exception):
            raise CommandError(f"{text}. {exc}", returncode=1) from exc
        self.stderr.write(text)
