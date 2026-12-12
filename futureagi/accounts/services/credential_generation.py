"""Credential generations: open sockets end with the sessions they belong to.

``JWTAuthMiddleware`` records the user's generation in the socket's scope
during the handshake, and the socket guard reads it again for every inbound
frame and, at most a few seconds apart, for pushes. Every event that ends all
of a user's sessions for HTTP advances the generation, so the user's open
sockets close with those sessions. An event that ends some of a user's
sign-ins leaves the generation as it is: a socket opened with an ended
sign-in closes at its own row check, and the user's other sockets stay open,
as their HTTP sessions do. Signing out and revoking SAML credentials also call
``recheck_open_sockets``, so that check runs at once, even with no traffic.

An ordinary sign-in also lapses as HTTP lets it lapse: an access row unused for
``AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES`` is refused (see
``ordinary_sign_in_state``). Socket traffic never extends it.
"""

import enum
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import BigIntegerField, F, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    PASSWORD_RESET_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.models.credential_generation import CredentialGeneration

# The scope key under which a socket carries its user's generation.
CREDENTIAL_GENERATION_SCOPE_KEY = "credential_generation"


class SignInState(enum.Enum):
    """What one read of an ordinary socket's sign-in found."""

    CURRENT = "current"
    # The row still stands but has gone unused for longer than HTTP allows;
    # HTTP refuses it as well, so the client takes a new access credential.
    IDLE = "idle"
    # The row was retired, the account turned off or the generation advanced.
    ENDED = "ended"


def credential_generation(user_id) -> int:
    """The user's current credential generation; 0 before any advance."""

    stored = (
        CredentialGeneration.objects.filter(user_id=user_id)
        .values_list("generation", flat=True)
        .first()
    )
    return stored or 0


def generation_is_current(user_id, generation: int) -> bool:
    """Whether the user's credential generation still equals ``generation``."""

    return credential_generation(user_id) == generation


def ordinary_sign_in_is_current(token_id, user_id, generation) -> bool:
    """Whether an ordinary socket's sign-in still stands, in one query.

    See ``ordinary_sign_in_state``; a lapsed sign-in does not stand either.
    """

    state = ordinary_sign_in_state(token_id, user_id, generation)
    return state is SignInState.CURRENT


def ordinary_sign_in_state(token_id, user_id, generation) -> SignInState:
    """Read an ordinary socket's sign-in, in one query.

    The access row must be active and belong to this user, who must be
    active, and the user's generation must still equal ``generation``. A SAML
    row or a password reset link's row never matches. A matching row whose
    ``last_used_at`` is missing or older than
    ``AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES`` has lapsed, by the rule HTTP
    applies (``accounts.authentication.decode_token``). The query writes
    nothing, so socket traffic never extends the sign-in.
    """

    if token_id is None:
        return SignInState.ENDED
    stored = CredentialGeneration.objects.filter(user_id=OuterRef("user_id"))
    current = Coalesce(
        Subquery(stored.values("generation")[:1]),
        Value(0),
        output_field=BigIntegerField(),
    )
    row = (
        AuthToken.objects.filter(
            id=token_id,
            user_id=user_id,
            user__is_active=True,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        )
        .exclude(auth_origin=AuthTokenOrigin.SAML)
        .exclude(auth_origin=PASSWORD_RESET_ORIGIN)
        .annotate(current_generation=current)
        .filter(current_generation=generation)
        .values("last_used_at")
        .first()
    )
    if row is None:
        return SignInState.ENDED
    last_used_at = row["last_used_at"]
    idle_after = timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES)
    if last_used_at is None or last_used_at < timezone.now() - idle_after:
        return SignInState.IDLE
    return SignInState.CURRENT


def advance_credential_generation(user_id) -> None:
    """Advance the user's generation; their open sockets close with 4001.

    Call it in the transaction that ends every session of the user, so the
    new generation commits with that change. After commit, every socket of
    the user is asked to check its sign-in at once, even with no traffic.
    """

    if user_id is None:
        return
    rows = CredentialGeneration.objects.filter(user_id=user_id)
    if not rows.update(generation=F("generation") + 1):
        try:
            with transaction.atomic():
                CredentialGeneration.objects.create(user_id=user_id, generation=1)
        except IntegrityError:
            # A concurrent first advance created the row; advance it again.
            rows.update(generation=F("generation") + 1)
    recheck_open_sockets(user_id)


def recheck_open_sockets(user_id) -> None:
    """After commit, ask the user's open sockets to check their sign-in now.

    A socket whose own sign-in still stands stays open.
    """

    from sockets.membership import recheck_sign_ins

    recheck_sign_ins(user_id)
