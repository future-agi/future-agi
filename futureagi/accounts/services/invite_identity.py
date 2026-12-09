"""Resolve an invite address before evaluating the recipient's account state."""

import structlog
from django.db.models.functions import Collate, Lower

from accounts.models.user import User
from tfc.utils.error_codes import get_error_message

logger = structlog.get_logger(__name__)


class InviteAddressRefused(ValueError):
    code = "CANNOT_INVITE_ADDRESS"

    def __init__(self) -> None:
        super().__init__(get_error_message(self.code))


def resolve_invite_account(email: str, *, allow_new: bool = False) -> User | None:
    """Prefer the stored spelling; only a unique ASCII mailbox allows fallback."""
    accounts = User.objects.using("default")
    if not email.isascii():
        account = accounts.filter(email=email).first()
        if account is None:
            if allow_new and not accounts.filter(email__iexact=email).exists():
                return None
            logger.info("invite_address_requires_exact_match", user_id=None)
            raise InviteAddressRefused
        return account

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
