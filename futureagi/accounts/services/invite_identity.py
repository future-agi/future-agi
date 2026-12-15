"""Resolve an invite address before evaluating the recipient's account state."""

import structlog
from django.db.models.functions import Collate, Lower

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.user import User
from tfc.utils.error_codes import get_error_message

logger = structlog.get_logger(__name__)


class InviteAddressRefused(ValueError):
    code = "CANNOT_INVITE_ADDRESS"

    def __init__(self) -> None:
        super().__init__(get_error_message(self.code))


def resolve_invite_account(
    email: str,
    *,
    allow_new: bool = False,
    for_update: bool = False,
    repeat_in: Organization | None = None,
) -> User | None:
    """Prefer the exact address, including the submitted spelling on a repeat."""
    accounts = User.objects.using("default")
    if for_update:
        accounts = accounts.select_for_update(no_key=True).order_by("pk")
    if not email.isascii():
        account = accounts.filter(email=email).first()
        if account is not None:
            return account
        canonical = accounts.filter(email=email.lower()).first()
        if (
            canonical is not None
            and repeat_in is not None
            and (canonical.config or {}).get("original_invite_address") == email
            and OrganizationInvite.objects.using("default")
            .filter(
                organization=repeat_in,
                status=InviteStatus.PENDING,
                target_email=canonical.email,
                accepted_by=canonical,
            )
            .exists()
        ):
            return canonical
        if (
            allow_new
            and canonical is None
            and not accounts.filter(email__iexact=email).exists()
        ):
            return None
        logger.info("invite_address_requires_exact_match", user_id=None)
        raise InviteAddressRefused

    # C folds ASCII letters only. Read the exact and fallback candidates in
    # one snapshot, keyed by account pk rather than by mailbox spelling.
    matches = (
        accounts.alias(mailbox=Lower(Collate("email", "C")))
        .filter(mailbox=email.lower())
        .in_bulk()
    )
    for account in matches.values():
        if account.email == email:
            return account
    if len(matches) > 1:
        logger.info("invite_address_ambiguous", user_ids=sorted(map(str, matches)))
        raise InviteAddressRefused
    return next(iter(matches.values()), None)


def resolve_account_by_email(email: str) -> User:
    """Resolve an account for sign-in or password recovery.

    Matches the submitted spelling first, then the lowercased spelling, and
    finally falls back to a sole ASCII case-fold match so a legacy mixed-case
    account can sign in and reset its password in any letter case without
    guessing between ambiguous case-variant siblings.
    """
    qs = User.objects.select_related("organization")
    exact = qs.filter(email=email).first()
    if exact is not None:
        return exact
    lowered = email.lower()
    if lowered != email:
        lower_match = qs.filter(email=lowered).first()
        if lower_match is not None:
            return lower_match
    if not email.isascii():
        raise User.DoesNotExist
    matches = list(
        qs.alias(mailbox=Lower(Collate("email", "C"))).filter(mailbox=lowered)[:2]
    )
    if len(matches) == 1:
        return matches[0]
    raise User.DoesNotExist
