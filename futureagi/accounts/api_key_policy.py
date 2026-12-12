"""Shared API-key admission; coding agents opt in only through scoped HTTP."""

import os

import structlog
from django.conf import settings
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from accounts.api_key_constants import PERSONAL_KEY_CREATE_URL, RETIRED_KEY_TYPES
from accounts.api_key_lookup import find_api_key
from accounts.api_key_revocation import publish_key_revocation
from accounts.api_secrets import MAX_SECRET_LENGTH, verify_secret
from accounts.key_scopes import refuse_scoped_key_request
from accounts.models import OrgApiKey, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.routers import primary_required
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message

logger = structlog.get_logger(__name__)


def org_key_retirement_enforced() -> bool:
    """Whether legacy org-level (system/mcp/ingest) keys are hard-retired.

    Defaults to False for the upgrade grace window so existing production
    SDK/traceAI/agent integrations keep working with deprecation logging
    until operators opt in via ENFORCE_ORG_KEY_RETIREMENT=true.
    """
    env_val = os.environ.get("ENFORCE_ORG_KEY_RETIREMENT")
    if env_val is not None:
        return env_val.strip().lower() in ("1", "true", "yes")
    return bool(getattr(settings, "ENFORCE_ORG_KEY_RETIREMENT", False))


class APIKeyRetired(AuthenticationFailed):
    default_code = "api_key_retired"
    default_detail = "Organization keys were retired. Create a personal key."
    create_url = PERSONAL_KEY_CREATE_URL


def is_retired_key(row):
    if getattr(row, "retired_at", None) is not None or bool(
        getattr(row, "retired_reason", "")
    ):
        return True
    if row.type in RETIRED_KEY_TYPES:
        return org_key_retirement_enforced()
    return False


@primary_required
def live_membership(user_id, organization_id):
    return OrganizationMembership._base_manager.filter(
        user_id=user_id,
        organization_id=organization_id,
        is_active=True,
        deleted=False,
        user__is_active=True,
    ).first()


def reject_if_expired(row):
    """Refuse a key whose expiry has passed, and show it as disabled in the list.

    ``expires_at=None`` means the key never expires. The key is written only
    while it is still enabled, so retries against an expired key do not each cost
    an UPDATE. The ``api_key_expired`` code tells this apart from a wrong or
    disabled key, and a key switched off by its expiry keeps this answer.
    Switching it off drops its cached copies at once, as a switch-off in the
    admin does.
    """
    if row.is_expired:
        if row.enabled:
            row.enabled = False
            row.save(update_fields=["enabled"])
            publish_key_revocation(row)
        raise AuthenticationFailed(
            get_error_message("API_KEY_EXPIRED"),
            code=ApiErrorCode.API_KEY_EXPIRED,
        )


def membership_role(membership):
    if membership.level is None:
        return membership.role
    return {
        Level.OWNER: OrganizationRoles.OWNER,
        Level.ADMIN: OrganizationRoles.ADMIN,
        Level.MEMBER: OrganizationRoles.MEMBER,
        Level.VIEWER: OrganizationRoles.MEMBER_VIEW_ONLY,
    }.get(membership.level, OrganizationRoles.MEMBER_VIEW_ONLY)


@primary_required
def admit_api_key(
    row, *, workspace_unavailable_on_write=False, coding_agent_request=None
):
    """Require a live person, org membership and, when pinned, workspace membership.

    This predicate deliberately has no home-organization fallback and never
    creates membership. It cannot reveal retirement without a proven secret.
    """
    if row is None or row.deleted or not row.enabled or is_retired_key(row):
        raise AuthenticationFailed("Invalid API key or secret key")
    coding_agent = row.type == "coding_agent"
    if coding_agent:
        # NULL user is an intentional fail-closed guard for older builds. Never
        # turn this into a personal key, even temporarily on the returned row.
        if (
            coding_agent_request is None
            or row.user_id is not None
            or not row.minted_by_id
            or not row.simulation_environment_id
            or not row.workspace_id
            or not row.secret_key_hash
        ):
            raise AuthenticationFailed("Invalid API key or secret key")
        principal_id = row.minted_by_id
    elif row.type == "user" and row.user_id:
        principal_id = row.user_id
    elif row.type in RETIRED_KEY_TYPES and not org_key_retirement_enforced():
        # Grace window for legacy org-level keys (system/mcp/ingest).
        logger.warning(
            "deprecated_org_api_key_used",
            key_type=row.type,
            organization_id=str(row.organization_id),
            key_id=str(row.pk),
        )
        from accounts.services.api_key_user import api_key_user

        acting = api_key_user(row, minter_acts=False)
        if acting is None:
            raise AuthenticationFailed("Invalid API key or secret key")
        principal_id = acting.pk
    else:
        raise AuthenticationFailed("Invalid API key or secret key")
    membership = live_membership(principal_id, row.organization_id)
    if membership is None or (coding_agent and membership.removed_at is not None):
        raise AuthenticationFailed("Invalid API key or secret key")
    # Re-read the person before disclosing a destination-specific denial.
    user = User._base_manager.filter(pk=principal_id, is_active=True).first()
    if user is None:
        raise AuthenticationFailed("Invalid API key or secret key")
    if row.workspace_id and row.type != "system":
        from accounts.models.workspace import Workspace

        has_ws_seat = WorkspaceMembership._base_manager.filter(
            user_id=principal_id,
            workspace_id=row.workspace_id,
            is_active=True,
            deleted=False,
            workspace__is_active=True,
            workspace__deleted=False,
            workspace__organization_id=row.organization_id,
        ).exists()
        has_org_admin_ws = (
            not coding_agent
            and membership.level >= Level.ADMIN
            and Workspace._base_manager.filter(
                pk=row.workspace_id,
                is_active=True,
                deleted=False,
                organization_id=row.organization_id,
            ).exists()
        )
        if not (has_ws_seat or has_org_admin_ws):
            # HTTP writes must distinguish an unavailable destination from omission.
            # The secret and live person/org membership were already verified; reads
            # and non-HTTP callers retain their existing authentication failure.
            if workspace_unavailable_on_write:
                raise PermissionDenied(
                    "The selected workspace is unavailable. Select an accessible workspace and retry.",
                    code="workspace_unavailable",
                )
            if not coding_agent and coding_agent_request is not None:
                # Let APIKeyAuthentication._resolve_workspace raise PermissionDenied
                # ("Access denied to this workspace") when a bound non-admin key lacks
                # a seat in its bound workspace.
                pass
            else:
                raise AuthenticationFailed("Invalid API key or secret key")
    user.organization = row.organization
    user.organization_role = membership_role(membership)
    if coding_agent:
        row.minted_by = user
        # The HTTP opt-in is not a second policy. Route/method/environment
        # admission is mandatory here, under the same primary-read boundary.
        from simulate.authentication import refuse_coding_agent_request

        refuse_coding_agent_request(coding_agent_request, row)
    else:
        row.user = user
        # A narrow scope (read-only) answers only the routes that declare it.
        # ``coding_agent_request`` is the HTTP request for every caller that has
        # one; callers turning a key into a session or token pass none, and a
        # narrow key is refused there.
        refuse_scoped_key_request(coding_agent_request, row)
    return row


@primary_required
def authenticate_api_key(
    api_key,
    presented_secret,
    *,
    workspace_unavailable_on_write=False,
    coding_agent_request=None,
):
    """Only a stored hash proving possession permits the retirement message."""
    if (
        not api_key
        or not presented_secret
        or len(api_key) > MAX_SECRET_LENGTH
        or len(presented_secret) > MAX_SECRET_LENGTH
    ):
        raise AuthenticationFailed("Invalid API key or secret key")
    rows = OrgApiKey._base_manager.select_related("organization", "workspace", "user")
    row = rows.filter(api_key=api_key).first()
    if row is not None and is_retired_key(row):
        verdict = verify_secret(row.secret_key_hash, "", presented_secret)
        if row.secret_key_hash and verdict.ok:
            raise APIKeyRetired()
        raise AuthenticationFailed("Invalid API key or secret key")
    # Personal keys retain legacy resealing. Coding-agent keys must already
    # be sealed: an older pod's plaintext row cannot create this identity.
    rows = rows.exclude(type="coding_agent", secret_key_hash="")
    row = find_api_key(rows, api_key, presented_secret)
    # Only a proven secret gets the expiry answer; it comes before the enabled
    # check, so a key switched off by its expiry still answers as expired.
    if row is not None and not row.deleted:
        reject_if_expired(row)
    return admit_api_key(
        row,
        workspace_unavailable_on_write=workspace_unavailable_on_write,
        coding_agent_request=coding_agent_request,
    )


def require_personal_key_session(request):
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


def can_manage_member_keys(request):
    org = getattr(request, "organization", None) or request.user.organization
    membership = live_membership(request.user.pk, org.pk) if org else None
    return membership is not None and membership_role(membership) in {
        OrganizationRoles.OWNER,
        OrganizationRoles.ADMIN,
    }
