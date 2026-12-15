"""Tokens for invitation links."""

import json

from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.crypto import constant_time_compare
from django.utils.http import base36_to_int

from tfc.constants.levels import INVITE_VALIDITY_DAYS

INVITE_TOKEN_TIMEOUT_SECONDS = INVITE_VALIDITY_DAYS * 24 * 60 * 60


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

    def check_token(self, user, token, *, offer=None):
        if not (user and token):
            return False
        if token.startswith(("offer-", "mail-")):
            from accounts.models.organization_invite import OrganizationInvite

            if offer is None:
                offer = (
                    OrganizationInvite.pending_for(user)
                    .filter(
                        organization_id=user.organization_id,
                        target_email=user.email,
                    )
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


invite_token_generator = InviteTokenGenerator()


class _OfferJoinTokens(InviteTokenGenerator):
    """Join tokens for one offer, built only by InviteJoinTokenGenerator."""

    def __init__(self, key_salt):
        super().__init__()
        self.key_salt = key_salt

    def _make_hash_value(self, user, timestamp):
        email = getattr(user, user.get_email_field_name(), "") or ""
        return f"{user.pk}{timestamp}{email}"


class InviteJoinTokenGenerator(InviteTokenGenerator):
    """The link an existing account follows to join an organization.

    The invite email to an account that already exists carries this token, so
    following it shows the person controls the address the invite went to. It
    is bound to one offer and to the account's id and email. It is not bound
    to the password or the last sign-in, so signing in to follow the link
    keeps it valid; changing the account's email makes it invalid. It lasts
    INVITE_VALIDITY_DAYS, and the offer stops being pending once accepted.

    Only make_join_token and check_join_token make and check these tokens;
    each binds the token to the offer it names. make_token and check_token,
    which name no offer, raise NotImplementedError.
    """

    key_salt = InviteTokenGenerator.key_salt + "/invite-join"

    def make_token(self, user):
        raise NotImplementedError("Join tokens name an offer: use make_join_token.")

    def check_token(self, user, token, *, offer=None):
        raise NotImplementedError("Join tokens name an offer: use check_join_token.")

    def _for(self, offer):
        grant = [str(offer.pk), str(offer.organization_id)]
        return _OfferJoinTokens(self.key_salt + json.dumps(grant))

    def make_join_token(self, offer, user):
        return self._for(offer).make_token(user)

    def check_join_token(self, offer, user, token):
        if not (offer and user and token):
            return False
        return self._for(offer)._check_token(user, token)


invite_join_token_generator = InviteJoinTokenGenerator()
