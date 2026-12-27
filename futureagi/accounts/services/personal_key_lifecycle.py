"""Invalidate a departing person's credentials without affecting other members."""

from __future__ import annotations

from functools import partial

from django.db import transaction
from django.db.models import Q


def revoke_personal_keys(
    user_id,
    organization_id=None,
    *,
    using: str = "default",
    revoke_ordinary_gateway_keys=False,
    actor=None,
):
    """Revoke a departing user's service grants, OrgApiKeys, gateway agent and
    grant keys, and MCP grants. The ordinary gateway keys the user created stay
    with the organization unless ``revoke_ordinary_gateway_keys`` is set."""
    from accounts import api_key_revocation
    from accounts.models import OrgApiKey
    from accounts.services.gateway_key_refs import (
        revoke_member_gateway_keys_in_atomic,
        revoke_member_mcp_oauth_grants,
    )
    from accounts.services.service_grants import revoke_person_grants

    revoke_person_grants(user_id, organization_id, using=using)

    keys = (
        OrgApiKey._base_manager.using(using)
        .filter(
            Q(user_id=user_id) | Q(minted_by_id=user_id),
            enabled=True,
        )
        .exclude(type="system")
    )
    if organization_id is not None:
        keys = keys.filter(organization_id=organization_id)
    for key in keys:
        OrgApiKey._base_manager.using(using).filter(pk=key.pk).update(enabled=False)
        key.enabled = False
        transaction.on_commit(
            partial(api_key_revocation.publish_key_revocation, key),
            using=using,
            robust=True,
        )

    if organization_id is not None:
        revoke_member_gateway_keys_in_atomic(
            organization_id,
            user_id,
            revoke_ordinary=revoke_ordinary_gateway_keys,
            actor=actor,
        )
    revoke_member_mcp_oauth_grants(user_id, organization_id=organization_id)
