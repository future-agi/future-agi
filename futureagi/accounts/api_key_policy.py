"""Shared API-key admission, scope enforcement, and org-key retirement policy."""

from __future__ import annotations

import os
from functools import partial

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from accounts.api_key_constants import (
    PERSONAL_KEY_CREATE_URL,
    RETIRED_KEY_TYPES,
    RETIREMENT_REASON,
)
from accounts.api_key_revocation import publish_key_revocation
from accounts.key_scopes import refuse_scoped_key_request
from accounts.models import OrgApiKey
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.services.api_key_user import api_key_user
from accounts.services.org_api_key_secret import get_org_api_key_for_secret
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.routers import primary_required
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message

logger = structlog.get_logger(__name__)


def org_key_retirement_enforced() -> bool:
    """Whether legacy org-level (system/mcp/ingest) keys are hard-retired.

    Defaults to False for the upgrade grace window so existing production
    SDK/traceAI/agent integrations keep working until operators opt in via
    ENFORCE_ORG_KEY_RETIREMENT=true.
    """
    env_val = os.environ.get("ENFORCE_ORG_KEY_RETIREMENT")
    if env_val is not None:
        return env_val.strip().lower() in ("1", "true", "yes")
    return bool(getattr(settings, "ENFORCE_ORG_KEY_RETIREMENT", False))


class APIKeyRetired(AuthenticationFailed):
    default_code = "api_key_retired"
    default_detail = "Organization keys were retired. Create a personal key."
    create_url = PERSONAL_KEY_CREATE_URL


# Surfaces that never admit legacy organization-level keys even during the
# upgrade grace window (before ENFORCE_ORG_KEY_RETIREMENT=true).
# Prefix matches the omega-hub URL mount in tfc/urls.py.
_STRICT_RETIREMENT_PATH_PREFIXES = ("/omega-hub/",)


def _request_requires_retired_org_key_refusal(request) -> bool:
    if request is None:
        return False
    path = getattr(request, "path", "") or ""
    return path.startswith(_STRICT_RETIREMENT_PATH_PREFIXES)


def is_retired_key(row: OrgApiKey, *, request=None) -> bool:
    """Return True if the key was explicitly retired or falls under enforced retirement."""
    if getattr(row, "retired_at", None) is not None or bool(
        getattr(row, "retired_reason", "")
    ):
        return True
    if row.type in RETIRED_KEY_TYPES:
        if org_key_retirement_enforced():
            return True
        if row.type != "ingest" and _request_requires_retired_org_key_refusal(request):
            return True
    return False


def reject_if_retired(row: OrgApiKey, *, request=None) -> None:
    """Raise APIKeyRetired after secret verification when a key is retired."""
    if is_retired_key(row, request=request):
        raise APIKeyRetired()


@primary_required
def live_membership(user_id, organization_id):
    return OrganizationMembership._base_manager.filter(
        user_id=user_id,
        organization_id=organization_id,
        is_active=True,
        deleted=False,
        user__is_active=True,
    ).first()


def reject_if_expired(row: OrgApiKey) -> None:
    """Refuse an expired key and disable it once so repeated retries avoid UPDATEs."""
    if row.is_expired:
        if row.enabled:
            updated = OrgApiKey.no_workspace_objects.filter(
                pk=row.pk, enabled=True
            ).update(enabled=False)
            if updated:
                row.enabled = False
                publish_key_revocation(row)
        raise AuthenticationFailed(
            get_error_message("API_KEY_EXPIRED"),
            code=ApiErrorCode.API_KEY_EXPIRED,
        )


def membership_role(membership: OrganizationMembership) -> str:
    if membership.level is None:
        return membership.role
    return {
        Level.OWNER: OrganizationRoles.OWNER,
        Level.ADMIN: OrganizationRoles.ADMIN,
        Level.MEMBER: OrganizationRoles.MEMBER,
        Level.OPERATOR: OrganizationRoles.OPERATOR,
        Level.VIEWER: OrganizationRoles.MEMBER_VIEW_ONLY,
    }.get(membership.level, OrganizationRoles.MEMBER_VIEW_ONLY)


@primary_required
def admit_api_key(
    row: OrgApiKey | None,
    *,
    workspace_unavailable_on_write: bool = False,
    coding_agent_request: object | None = None,
):
    """Require a live person, org membership, and when pinned, workspace membership."""
    if (
        row is None
        or row.deleted
        or not row.enabled
        or is_retired_key(row)
        or row.type in RETIRED_KEY_TYPES
    ):
        raise AuthenticationFailed("Invalid API key or secret key")
    coding_agent = row.type == "coding_agent"
    if coding_agent:
        if (
            coding_agent_request is None
            or row.user_id is not None
            or not row.minted_by_id
            or not row.simulation_environment_id
            or not row.workspace_id
        ):
            raise AuthenticationFailed("Invalid API key or secret key")
        principal_id = row.minted_by_id
    elif row.type == "user" and row.user_id:
        principal_id = row.user_id
    else:
        user = api_key_user(row, minter_acts=True)
        if user is None:
            raise AuthenticationFailed("Invalid API key or secret key")
        principal_id = user.pk

    membership = live_membership(principal_id, row.organization_id)
    if membership is None or (coding_agent and membership.removed_at is not None):
        raise AuthenticationFailed("Invalid API key or secret key")

    if row.workspace_id is not None:
        has_global = (membership.level_or_legacy or 0) >= Level.ADMIN
        if not has_global:
            ws_member = WorkspaceMembership._base_manager.filter(
                user_id=principal_id,
                workspace_id=row.workspace_id,
                workspace__organization_id=row.organization_id,
                workspace__is_active=True,
                workspace__deleted=False,
                is_active=True,
                deleted=False,
            ).exists()
            if not ws_member:
                if workspace_unavailable_on_write:
                    raise PermissionDenied("Workspace access required.")
                raise AuthenticationFailed("Invalid API key or secret key")
    return membership.user, membership


@primary_required
def authenticate_api_key(
    api_key: str,
    secret_key: str,
    *,
    request=None,
    workspace_unavailable_on_write: bool = False,
    coding_agent_request: object | None = None,
):
    """Verify API key pair, check expiry/retirement/membership, and enforce key scope."""
    if not api_key or not secret_key or "\x00" in api_key or "\x00" in secret_key:
        raise AuthenticationFailed("Invalid API key or secret key")
    try:
        row = get_org_api_key_for_secret(
            OrgApiKey.no_workspace_objects.select_related(
                "organization", "workspace", "user", "minted_by"
            ),
            api_key,
            secret_key,
        )
    except OrgApiKey.DoesNotExist as exc:
        raise AuthenticationFailed("Invalid API key or secret key") from exc

    reject_if_expired(row)
    reject_if_retired(row, request=request)
    if row.type in RETIRED_KEY_TYPES:
        raise APIKeyRetired()
    user, membership = admit_api_key(
        row,
        workspace_unavailable_on_write=workspace_unavailable_on_write,
        coding_agent_request=coding_agent_request,
    )
    refuse_scoped_key_request(request, row)
    return user, row, membership


@primary_required
def retire_organization_keys(
    organization,
    *,
    reason: str = RETIREMENT_REASON,
    key_types=RETIRED_KEY_TYPES,
    using: str = "default",
) -> int:
    """Retire legacy org-level keys for an organization and publish revocations on commit."""
    now = timezone.now()
    retired_count = 0
    with transaction.atomic(using=using):
        rows = list(
            OrgApiKey._base_manager.using(using)
            .select_for_update()
            .filter(
                organization_id=getattr(organization, "pk", organization),
                type__in=key_types,
                deleted=False,
                retired_at__isnull=True,
            )
        )
        for row in rows:
            prior = bool(row.enabled)
            OrgApiKey._base_manager.using(using).filter(pk=row.pk).update(
                prior_enabled=prior,
                enabled=False,
                retired_at=now,
                retired_reason=reason,
            )
            row.prior_enabled = prior
            row.enabled = False
            row.retired_at = now
            row.retired_reason = reason
            transaction.on_commit(
                partial(publish_key_revocation, row),
                using=using,
                robust=True,
            )
            retired_count += 1
    return retired_count


def require_personal_key_session(request) -> None:
    """Proven browser access sessions only; never infer provenance from a user."""
    from rest_framework.authentication import SessionAuthentication

    session = getattr(request, "credential_provenance", None) == "interactive_session"
    if isinstance(
        getattr(request, "successful_authenticator", None), SessionAuthentication
    ):
        session = True
    if (
        not session
        or getattr(request, "org_api_key", None) is not None
        or getattr(request, "auth_scope", None) is not None
    ):
        raise PermissionDenied(
            "Sign in interactively to create your personal API key.",
            code="interactive_session_required",
        )
    org = getattr(request, "organization", None)
    if org is None or live_membership(request.user.pk, org.pk) is None:
        raise PermissionDenied("Active organization membership is required.")


def can_manage_member_keys(request) -> bool:
    org = getattr(request, "organization", None) or request.user.organization
    membership = live_membership(request.user.pk, org.pk) if org else None
    return membership is not None and membership_role(membership) in {
        OrganizationRoles.OWNER,
        OrganizationRoles.ADMIN,
    }
