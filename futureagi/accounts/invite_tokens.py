"""Tokens for invitation links."""

import json
import uuid

from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core import signing
from django.core.cache import cache
from django.utils.crypto import constant_time_compare
from django.utils.http import base36_to_int

from tfc.constants.levels import INVITE_VALIDITY_DAYS

INVITE_TOKEN_TIMEOUT_SECONDS = INVITE_VALIDITY_DAYS * 24 * 60 * 60
FROM_ELSEWHERE = "elsewhere-"


class InviteTokenGenerator(PasswordResetTokenGenerator):
    """An invite link lasts INVITE_VALIDITY_DAYS, as the invite email says.

    Same key_salt and hash value as Django's default generator, so a link sent
    before this class existed still checks. Password-reset and activation
    tokens keep settings.PASSWORD_RESET_TIMEOUT.
    """

    key_salt = PasswordResetTokenGenerator.key_salt

    def for_offer(self, offer, *, mailbox_only=False):
        """Bind to the offer; manually shareable links also bind its terms."""
        generator = InviteTokenGenerator()
        grant = [str(offer.pk), str(offer.organization_id)]
        if not mailbox_only:
            grant.extend(
                [
                    str(offer.invited_by_id),
                    offer.target_email,
                    offer.level,
                    offer.workspace_access,
                ]
            )
        generator.key_salt = self.key_salt + json.dumps(grant, sort_keys=True)
        return generator

    def make_token_from_elsewhere(self, user, offer):
        """The token that an organization other than the account's home mails.

        It names its own offer and lasts as long as that is pending. What the
        home organization does to end its own links leaves it alone.
        """
        generator = _ElsewhereTokenGenerator(self.key_salt, offer)
        return f"{FROM_ELSEWHERE}{offer.pk.hex}-{generator.make_token(user)}"

    def offer_from_elsewhere(self, user, token):
        """The pending offer that such a token names, or None.

        It does not check the token: ``check_token`` does.
        """
        from accounts.models.organization_invite import OrganizationInvite

        if not token.startswith(FROM_ELSEWHERE):
            return None
        named = token.removeprefix(FROM_ELSEWHERE).partition("-")[0]
        try:
            offer_id = uuid.UUID(hex=named)
        except ValueError:
            return None
        return (
            OrganizationInvite.pending_for(user)
            .filter(pk=offer_id)
            .exclude(organization_id=user.organization_id)
            .first()
        )

    def _check_token_from_elsewhere(self, user, token):
        offer = self.offer_from_elsewhere(user, token)
        if offer is None:
            return False
        raw_token = token.removeprefix(FROM_ELSEWHERE).partition("-")[2]
        return _ElsewhereTokenGenerator(self.key_salt, offer)._check_token(
            user, raw_token
        )

    def check_token(self, user, token, *, offer=None):
        if not (user and token):
            return False
        if token.startswith(FROM_ELSEWHERE):
            return self._check_token_from_elsewhere(user, token)
        if token.startswith(("offer-", "mail-")):
            from accounts.models.organization_invite import OrganizationInvite

            if offer is None:
                offer = (
                    OrganizationInvite.pending_for(user)
                    .filter(organization_id=user.organization_id)
                    .first()
                )
            if offer is None:
                return False
            kind, raw_token = token.split("-", 1)
            return self.for_offer(offer, mailbox_only=kind == "mail")._check_token(
                user, raw_token
            )
        return self._check_token(user, token)

    def _check_token(self, user, token):
        # Django 5.1's check_token, with the invite window in place of
        # settings.PASSWORD_RESET_TIMEOUT.
        try:
            ts_b36, _ = token.split("-")
        except ValueError:
            return False

        try:
            ts = base36_to_int(ts_b36)
        except ValueError:
            return False

        for secret in [self.secret, *self.secret_fallbacks]:
            if constant_time_compare(
                self._make_token_with_timestamp(user, ts, secret),
                token,
            ):
                break
        else:
            return False

        if (self._num_seconds(self._now()) - ts) > INVITE_TOKEN_TIMEOUT_SECONDS:
            return False

        return True


class _ElsewhereTokenGenerator(InviteTokenGenerator):
    """Leaves out the random value that stands in for a password until the
    account is used: the home organization replaces it to end its own links."""

    def __init__(self, key_salt, offer):
        super().__init__()
        self.key_salt = key_salt + json.dumps(
            [FROM_ELSEWHERE, str(offer.pk), str(offer.organization_id)]
        )

    def _make_hash_value(self, user, timestamp):
        return f"{user.pk}{user.last_login}{timestamp}{user.email}"


invite_token_generator = InviteTokenGenerator()


EXISTING_USER_INVITE_TOKEN_SALT = "accounts.existing-user-invite-accept"


def make_existing_user_invite_token(user, offer) -> str:
    """Sign an invite-accept token for an existing active user.

    Unlike PasswordResetTokenGenerator, this token does not depend on
    ``user.last_login``, so an invited user who clicks the email link while
    signed out can sign in and still accept the pending invite.
    """
    payload = {
        "i": str(offer.pk),
        "o": str(offer.organization_id),
        "u": str(user.pk),
    }
    return signing.dumps(payload, salt=EXISTING_USER_INVITE_TOKEN_SALT, compress=True)


def _accept_link_sent_key(offer) -> str:
    return f"existing_user_invite_link_sent:{offer.pk}"


def record_accept_link_sent(offer) -> None:
    """Remember, for as long as the link lasts, that its email has gone out."""
    cache.set(_accept_link_sent_key(offer), True, INVITE_TOKEN_TIMEOUT_SECONDS)


def accept_link_was_sent(offer) -> bool:
    return bool(cache.get(_accept_link_sent_key(offer)))


def parse_existing_user_invite_token(token: str) -> dict[str, str] | None:
    """Verify and decode an existing-user invite-accept token."""
    if not isinstance(token, str) or not token:
        return None
    try:
        payload = signing.loads(
            token,
            salt=EXISTING_USER_INVITE_TOKEN_SALT,
            max_age=INVITE_TOKEN_TIMEOUT_SECONDS,
        )
    except signing.BadSignature:
        return None
    if not isinstance(payload, dict):
        return None
    invite_id = payload.get("i")
    organization_id = payload.get("o")
    user_id = payload.get("u")
    if not (
        isinstance(invite_id, str)
        and invite_id
        and isinstance(organization_id, str)
        and organization_id
        and isinstance(user_id, str)
        and user_id
    ):
        return None
    return {
        "invite_id": invite_id,
        "organization_id": organization_id,
        "user_id": user_id,
    }
