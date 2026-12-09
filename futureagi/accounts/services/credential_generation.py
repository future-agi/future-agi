"""Credential generations: open sockets end with the sessions they belong to.

``JWTAuthMiddleware`` records the user's generation in the socket's scope
during the handshake, and the socket guard reads it again for every inbound
frame and every push. Every event that ends all of a user's sessions for HTTP
advances the generation, so the user's open sockets close with those
sessions. An event that ends some of a user's sign-ins leaves the generation
as it is: a socket opened with an ended sign-in closes at its own row check,
and the user's other sockets stay open, as their HTTP sessions do. Signing out
and revoking SAML credentials also call ``recheck_open_sockets``, so that
check runs at once, even with no traffic.
"""

from django.db import IntegrityError, transaction
from django.db.models import BigIntegerField, F, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce

from accounts.models.auth_token import (
    PASSWORD_RESET_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.models.credential_generation import CredentialGeneration

# The scope key under which a socket carries its user's generation.
CREDENTIAL_GENERATION_SCOPE_KEY = "credential_generation"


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

    The access row must be active and belong to this user, who must be
    active, and the user's generation must still equal ``generation``. A SAML
    row or a password reset link's row never matches. The query writes
    nothing, so socket traffic never extends the sign-in.
    """

    if token_id is None:
        return False
    stored = CredentialGeneration.objects.filter(user_id=OuterRef("user_id"))
    current = Coalesce(
        Subquery(stored.values("generation")[:1]),
        Value(0),
        output_field=BigIntegerField(),
    )
    return (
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
        .exists()
    )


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
