"""Verifies the FA host assertion of EE's signed-in person (T9 repair).

EE forwards, on a write that needs a person, the short-lived assertion FA's own
``HostAssertionSigner`` (``accounts/omega_session.py``) minted for that
person's browser session. FA holds the signing key, so it verifies with that
key's public half: the signature, the issuer, the audience, the lifetime, that
it names a browser session (never an API key), that it is for this org, and
that it was minted for this verb (the ``purpose`` claim), and that its ``jti`` is not used twice (a
database row, so every replica agrees). The person must then still be signed in
(the session's access token is live) and a live Owner or Admin of the org:
the claims are evidence of who asked, never of what they may do.

Nothing here logs or stores the assertion.
"""

import base64
import binascii
import json
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import User
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    AuthToken,
    AuthTokenType,
)

try:
    from accounts.omega_session import (
        ASSERTION_PREFIX,
        AUDIENCE,
        HUMAN_ONLY_PURPOSES,
        LIFETIME_SECONDS,
        MAX_ASSERTION_LENGTH,
        PURPOSE_MANAGED_TOOLS_WRITE,
        DelegationUnavailable,
        HostAssertionSigner,
    )
except ImportError:
    from agentcc._compat.external import (
        ASSERTION_PREFIX,
        AUDIENCE,
        HUMAN_ONLY_PURPOSES,
        LIFETIME_SECONDS,
        MAX_ASSERTION_LENGTH,
        PURPOSE_MANAGED_TOOLS_WRITE,
        DelegationUnavailable,
        HostAssertionSigner,
    )
from agentcc.models.used_assertion import AgentccUsedAssertion
from agentcc.permissions import may_change_gateway

HEADER = "X-Host-Assertion"
# A minting host a few seconds ahead of this clock is not refused.
CLOCK_SKEW_SECONDS = 5
# Used-jti rows are kept this long past the assertion's own expiry before they are purged.
REPLAY_RETENTION_SECONDS = 60


class AssertionRefused(Exception):
    """``status`` 401 for an assertion that is not one, 403 for a person who
    may not act."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def load_signer() -> HostAssertionSigner:
    return HostAssertionSigner.from_environment()


@dataclass(frozen=True)
class Attested:
    user: User
    # Set when the jti was not spent by ``verify`` (``consume=False``): the caller spends
    # it with ``consume`` inside the transaction of the action it authorizes.
    jti: str = ""
    exp: int = 0


def _invalid(why: str = "") -> AssertionRefused:
    return AssertionRefused(
        401, "invalid_assertion", "The host assertion is not valid."
    )


def _segment(value: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        decoded = json.loads(raw)
    except (ValueError, binascii.Error, UnicodeError):
        raise _invalid() from None
    if not isinstance(decoded, dict):
        raise _invalid()
    return decoded


def _claims(token: str, signer: HostAssertionSigner) -> dict:
    if (
        not isinstance(token, str)
        or len(token) > MAX_ASSERTION_LENGTH
        or not token.startswith(ASSERTION_PREFIX)
    ):
        raise _invalid()
    parts = token[len(ASSERTION_PREFIX) :].split(".")
    if len(parts) != 3:
        raise _invalid()
    header = _segment(parts[0])
    if (
        header.get("alg") != "RS256"
        or header.get("typ") != "JWT"
        or header.get("kid") != signer.key_id
    ):
        raise _invalid()
    try:
        signature = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4))
        signer.private_key.public_key().verify(
            signature,
            (parts[0] + "." + parts[1]).encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except (InvalidSignature, ValueError, binascii.Error, UnicodeError):
        raise _invalid() from None
    return _segment(parts[1])


def verify(
    token: str,
    organization,
    purpose: str = PURPOSE_MANAGED_TOOLS_WRITE,
    workspace=None,
    consume: bool = True,
) -> Attested:
    """The live Owner or Admin ``token`` names, for ``organization``, issued for ``purpose``.

    Raises ``AssertionRefused``: 401 for anything that is not a fresh,
    unused, genuine session assertion for this org of a still-signed-in
    person, 403 for a person who is not a live Owner or Admin of it."""
    try:
        signer = load_signer()
    except DelegationUnavailable:
        raise AssertionRefused(
            503, "assertion_unavailable", "Host assertions are not available."
        ) from None
    claims = _claims(token, signer)
    now = int(time.time())
    iat, exp = claims.get("iat"), claims.get("exp")
    if (
        claims.get("iss") != signer.issuer
        or claims.get("aud") != AUDIENCE
        or type(iat) is not int
        or type(exp) is not int
        or exp <= now
        or iat > now + CLOCK_SKEW_SECONDS
        or exp - iat > LIFETIME_SECONDS
        or claims.get("org_id") != str(organization.pk)
        or (workspace is not None and claims.get("workspace_id") != str(workspace.pk))
    ):
        raise _invalid()
    if claims.get("auth_method") != "session":
        if purpose in HUMAN_ONLY_PURPOSES and claims.get("auth_method") == "api_key":
            raise AssertionRefused(
                403,
                "assertion_session_required",
                "This action needs a signed-in person, not an API key.",
            )
        raise _invalid()
    if claims.get("purpose") != purpose:
        # Genuine, but minted for something else (or for nothing in particular).
        raise AssertionRefused(
            403,
            "assertion_purpose_mismatch",
            "The host assertion was not issued for this action.",
        )
    sid, subject, jti = claims.get("sid"), claims.get("sub"), claims.get("jti")
    if not all(isinstance(v, str) and v for v in (sid, subject, jti)):
        raise _invalid()
    try:
        user_id, session_id = uuid.UUID(subject), uuid.UUID(sid)
    except ValueError:
        raise _invalid() from None
    user = User.objects.filter(pk=user_id, is_active=True).first()
    session = AuthToken.objects.filter(
        pk=session_id,
        user_id=user_id,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        # The same lifetime the browser boundary applies (omega_session_authentication).
        last_used_at__gte=timezone.now()
        - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES),
    ).first()
    if user is None or session is None:
        raise _invalid()
    if not may_change_gateway(user, organization):
        raise AssertionRefused(
            403,
            "permission_denied",
            "Only a live organization Owner or Admin may change this.",
        )
    # Used once: the first request to insert the jti wins. The row lives in the request's
    # transaction and its unique constraint settles races between replicas.
    if consume:
        _consume(jti, exp)  # type: ignore[arg-type]
    return Attested(user=user, jti=jti, exp=exp)  # type: ignore[arg-type]


def spend(attested: Attested) -> None:
    """Spend the jti of an assertion verified with ``consume=False``: 401 when it was used."""
    _consume(attested.jti, attested.exp)


def _consume(jti: str, exp: int) -> None:
    now = timezone.now()
    AgentccUsedAssertion.objects.filter(
        expires_at__lt=now - timedelta(seconds=REPLAY_RETENTION_SECONDS)
    ).delete()
    try:
        with transaction.atomic():
            AgentccUsedAssertion.objects.create(
                jti=jti,
                expires_at=datetime.fromtimestamp(exp, tz=UTC),
            )
    except IntegrityError:
        raise _invalid() from None
