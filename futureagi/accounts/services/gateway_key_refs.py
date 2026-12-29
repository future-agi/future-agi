"""Lookup and revocation helpers for gateway API keys and grants on member removal."""

from __future__ import annotations

from functools import partial

from django.db import transaction
from django.db.models import Q
from django.utils import timezone


def list_member_created_gateway_keys(organization, user_id) -> list[dict[str, str]]:
    """Return active gateway keys created by ``user_id`` in ``organization``.

    Only ``id`` and ``name`` are projected so key prefixes, hashes, and
    underlying gateway key identifiers are never fetched or returned.
    """
    if organization is None or user_id is None:
        return []

    try:
        from agentcc.models import AgentccAPIKey
    except ImportError:
        return []

    now = timezone.now()
    rows = (
        AgentccAPIKey.no_workspace_objects.filter(
            organization=organization,
            user_id=user_id,
            status=AgentccAPIKey.ACTIVE,
            deleted=False,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .order_by("name", "id")
        .values_list("id", "name")
    )
    return [{"id": str(key_id), "name": name} for key_id, name in rows]


def revoke_member_gateway_keys_in_atomic(
    organization,
    user_id,
    *,
    report_organization=None,
) -> list[dict[str, str]]:
    """Lock and mark REVOKED every active ``AgentccAPIKey`` for ``user_id``
    inside the caller's ``transaction.atomic()`` block, and schedule best-effort
    gateway revocation on commit.

    When ``organization`` is provided, only keys in that organization are
    revoked (preserving keys in other organizations). When ``organization`` is
    ``None`` (full account deletion/global deactivation), active keys across
    all organizations are revoked.

    Returns the non-secret ``[{"id", "name"}]`` list of active, non-deleted,
    non-expired keys that were revoked in ``report_organization`` (defaulting
    to ``organization``), preserving the existing member-removal response
    contract without exposing secrets, prefixes, hashes, or gateway key IDs.
    Safe and idempotent when called repeatedly or when no active keys exist.
    """
    if user_id is None:
        return []

    try:
        from agentcc.models.api_key import AgentccAPIKey
        from agentcc.models.deployment_grant import AgentccDeploymentGrant
        from agentcc.services.auth_bridge import revoke_gateway_key_best_effort
        from agentcc.services.deployment_grants import (
            REASON_KEY_REVOKED,
            REASON_PARENT_REVOKED,
        )
    except ImportError:
        return []

    member_active_qs = AgentccAPIKey._base_manager.filter(
        user_id=user_id,
        status=AgentccAPIKey.ACTIVE,
    )
    if organization is not None:
        member_active_qs = member_active_qs.filter(organization=organization)

    # Follow deployment_grants lock order (3 -> 4 -> 5):
    # 3) non-grant active keys (including parent agent keys) in pk order,
    # 4) deployment grant rows in pk order,
    # 5) grant API keys in pk order.
    grant_key_subquery = AgentccDeploymentGrant.objects.values("api_key_id")
    non_grant_keys = list(
        member_active_qs.select_for_update()
        .exclude(pk__in=grant_key_subquery)
        .order_by("pk")
    )
    non_grant_pks = [key.pk for key in non_grant_keys]
    non_grant_pk_set = set(non_grant_pks)

    grant_filter = Q(api_key_id__in=member_active_qs.values("pk"))
    if non_grant_pks:
        grant_filter |= Q(
            parent_key_id__in=non_grant_pks,
            revoked_at__isnull=True,
        )
    locked_grants = list(
        AgentccDeploymentGrant.objects.select_for_update()
        .filter(grant_filter)
        .order_by("pk")
    )

    grant_api_key_pks = {grant.api_key_id for grant in locked_grants}
    grant_keys: list[AgentccAPIKey] = []
    if grant_api_key_pks:
        grant_keys = list(
            AgentccAPIKey._base_manager.select_for_update()
            .filter(pk__in=grant_api_key_pks)
            .order_by("pk")
        )

    active_grant_keys = [
        key for key in grant_keys if key.status == AgentccAPIKey.ACTIVE
    ]
    keys_to_revoke = non_grant_keys + active_grant_keys
    if not keys_to_revoke and not any(g.revoked_at is None for g in locked_grants):
        return []

    now = timezone.now()
    org_id_filter = (
        getattr(organization, "pk", organization) if organization is not None else None
    )
    member_active_keys = non_grant_keys + [
        key
        for key in active_grant_keys
        if key.user_id == user_id
        and (org_id_filter is None or key.organization_id == org_id_filter)
    ]
    target_report_org = (
        report_organization if report_organization is not None else organization
    )
    reported_rows: list[tuple[str, str]] = []
    if target_report_org is not None:
        target_org_id = getattr(target_report_org, "pk", target_report_org)
        reported_rows = sorted(
            (
                (str(key.id), key.name)
                for key in member_active_keys
                if key.organization_id == target_org_id
                and not key.deleted
                and (key.expires_at is None or key.expires_at > now)
            ),
            key=lambda item: (item[1], item[0]),
        )

    pks = [key.pk for key in keys_to_revoke]
    seen_gw_ids: set[str] = set()
    gw_ids: list[str] = []
    for key in keys_to_revoke:
        if key.gateway_key_id and key.gateway_key_id not in seen_gw_ids:
            seen_gw_ids.add(key.gateway_key_id)
            gw_ids.append(key.gateway_key_id)

    if pks:
        AgentccAPIKey._base_manager.filter(pk__in=pks).update(
            status=AgentccAPIKey.REVOKED,
            updated_at=now,
        )

    parent_revoked_grant_pks = [
        grant.pk
        for grant in locked_grants
        if grant.revoked_at is None and grant.parent_key_id in non_grant_pk_set
    ]
    key_revoked_grant_pks = [
        grant.pk
        for grant in locked_grants
        if grant.revoked_at is None and grant.parent_key_id not in non_grant_pk_set
    ]
    if parent_revoked_grant_pks:
        AgentccDeploymentGrant.objects.filter(
            pk__in=parent_revoked_grant_pks,
            revoked_at__isnull=True,
        ).update(revoked_at=now, revoked_reason=REASON_PARENT_REVOKED)
    if key_revoked_grant_pks:
        AgentccDeploymentGrant.objects.filter(
            pk__in=key_revoked_grant_pks,
            revoked_at__isnull=True,
        ).update(revoked_at=now, revoked_reason=REASON_KEY_REVOKED)

    for gw_id in gw_ids:
        transaction.on_commit(partial(revoke_gateway_key_best_effort, gw_id))

    return [{"id": key_id, "name": name} for key_id, name in reported_rows]


def revoke_member_mcp_oauth_grants(user_id, *, organization_id=None) -> None:
    """Revoke MCP OAuth grants for ``user_id`` (optionally scoped to an org)."""
    if user_id is None:
        return
    try:
        from mcp_server.oauth_revocation import revoke_mcp_oauth_grants
    except ImportError:
        return
    revoke_mcp_oauth_grants(user_id=user_id, organization_id=organization_id)
