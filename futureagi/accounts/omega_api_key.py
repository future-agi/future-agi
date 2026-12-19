"""The API keys the Omega credential endpoints accept: a person's own, current key.

A key pair is admitted only when every one of these holds:

- the public id names a key that is not deleted (revoked) and the secret matches it,
  compared in constant time after a lookup by the public id;
- the key is enabled and not past its ``expires_at``;
- its owner (``user``) is an active user and an active member of the key's organization.

Anything else is ``401 exchange_refused``, with one message for every case, so a caller
learns nothing about which check failed. A matching, current key of another type (an
organization's ``system`` key, an ``mcp``, ``ingest`` or other service key) names no
accountable person, so it is refused ``403 omega_key_not_admitted``.

Unlike the platform's general key authentication, this never writes (an expired key is
refused, not disabled here) and never lets a key act as anyone but its owner.
"""

from __future__ import annotations

import hmac

from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from accounts.api_key_policy import is_retired_key
from accounts.key_scopes import SCOPE_FULL, refuse_scoped_key_request
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from tfc.routers import primary_required

EXCHANGE_REFUSED = "exchange_refused"
KEY_NOT_ADMITTED = "omega_key_not_admitted"
PERSONAL_KEY_TYPE = "user"
MAX_KEY_LENGTH = 255
_REFUSED_MESSAGE = "Invalid API key or secret key."


def refused(message=_REFUSED_MESSAGE):
    return AuthenticationFailed(message, code=EXCHANGE_REFUSED)


@primary_required
def authenticate_api_key(api_key: str, secret_key: str) -> OrgApiKey:
    """The admitted personal key ``api_key`` names, or the refusal to raise."""
    if (
        not api_key
        or not secret_key
        or len(api_key) > MAX_KEY_LENGTH
        or len(secret_key) > MAX_KEY_LENGTH
        or "\x00" in api_key
        or "\x00" in secret_key
    ):
        raise refused()
    key = (
        OrgApiKey.no_workspace_objects.select_related(
            "organization", "workspace", "user"
        )
        .filter(api_key=api_key)
        .first()
    )
    stored_secret = str(getattr(key, "secret_key", "") or "")
    # Compared even when no key matched, so a miss costs what a wrong secret costs.
    matched = hmac.compare_digest(
        stored_secret.encode("utf-8"), secret_key.encode("utf-8")
    )
    if key is None or not stored_secret or not matched:
        raise refused()
    if key.enabled and key.is_expired:
        # An expired key is switched off, as the native key authentication does.
        OrgApiKey.no_workspace_objects.filter(pk=key.pk, enabled=True).update(
            enabled=False
        )
        raise refused()
    if not key.enabled or key.is_expired or is_retired_key(key):
        raise refused()
    if key.type != PERSONAL_KEY_TYPE:
        raise PermissionDenied(
            "Only a person's own API key can be used with Omega.",
            code=KEY_NOT_ADMITTED,
        )
    owner = key.user
    if owner is None or not owner.is_active:
        raise refused()
    if not OrganizationMembership.no_workspace_objects.filter(
        user_id=owner.pk,
        organization_id=key.organization_id,
        is_active=True,
    ).exists():
        raise refused()
    refuse_scoped_key_request(None, key)
    return key


@primary_required
def key_is_current(key_id, user, organization) -> bool:
    """Whether the key admitted earlier in this request is still a current personal key.

    Read again just before minting, so a key disabled, deleted or expired while the request
    was being served mints nothing.
    """
    if key_id is None:
        return False
    key = (
        OrgApiKey.no_workspace_objects.filter(
            pk=key_id,
            user=user,
            organization=organization,
            type=PERSONAL_KEY_TYPE,
            enabled=True,
        )
        .only("pk", "expires_at", "type", "scope", "retired_at", "retired_reason")
        .first()
    )
    if key is None or is_retired_key(key):
        return False
    if (getattr(key, "scope", None) or SCOPE_FULL) != SCOPE_FULL:
        return False
    return key.expires_at is None or key.expires_at > timezone.now()
