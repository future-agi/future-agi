"""Tokens for invitation links."""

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

    def check_token(self, user, token):
        # Django 5.1's check_token, with the invite window in place of
        # settings.PASSWORD_RESET_TIMEOUT.
        if not (user and token):
            return False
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
