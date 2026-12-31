import json
import re
import traceback
from datetime import datetime
from functools import partial

import structlog
from django.core.cache import cache
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import (
    Case,
    CharField,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.deletion import ProtectedError, RestrictedError
from django.db.models.functions import Coalesce, Greatest, Lower
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import MemberWorkspaceAuthentication
from accounts.invite_tokens import invite_token_generator
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership, org_admin_q
from accounts.models.user import User
from accounts.models.workspace import (
    OrganizationRoles,
    Workspace,
    WorkspaceMembership,
    admitted_seat_level,
    seat_admits_workspace_admin,
)
from accounts.permissions import MemberWorkspaceScope, RefuseOrgApiKeyChanges
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    DeactivateUserResponseSerializer,
    DeleteUserResponseSerializer,
    ResendInviteResponseSerializer,
    SwitchWorkspaceResponseSerializer,
    TeamCreateErrorResponseSerializer,
    TeamCreateResponseSerializer,
    TeamRemoveResponseSerializer,
    TeamUsersResponseSerializer,
    UserListPaginatedResponseSerializer,
    UserRoleUpdateResponseSerializer,
    WorkspaceInviteResponseSerializer,
    WorkspaceListPaginatedResponseSerializer,
)
from accounts.serializers.user import (
    CreateMemberSerializer,
    TeamCreateRequestSerializer,
    UserSerializer,
)
from accounts.serializers.workspace import (
    DeactivateUserSerializer,
    DeleteUserSerializer,
    ResendInviteSerializer,
    SwitchWorkspaceSerializer,
    UserListRequestSerializer,
    UserListSerializer,
    UserRoleUpdateSerializer,
    WorkspaceInviteSerializer,
    WorkspaceListRequestSerializer,
    WorkspaceListSerializer,
)
from accounts.services.builder_plan_limit import (
    enforce_new_builder_seats,
    is_builder_level,
    is_builder_role_string,
)
from accounts.services.cache_after_commit import cache_after_commit
from accounts.services.invite_grants import InviteGrantRefused
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    _enforce_not_last_owner,
    _has_pending_invite,
    _invite_workspace_access,
    _merge_invite_workspace_access,
    lock_member_role_rows,
    lock_owner_accounts,
    locked_org_level,
)
from accounts.services.workspace_membership import (
    create_workspace_membership,
    resolve_org_membership,
)
from accounts.utils import (
    build_invite_accept_link,
    invite_resend_skip_event,
    lock_account_and_membership,
    lock_accounts_memberships_and_seats,
    persist_pending_org_invite,
    refresh_pending_invite_expiration,
    removed_membership_refusal,
    resolve_org,
    resolve_org_role,
    workspace_invite_has_deactivated_account,
)
from accounts.views.workspace import enforce_workspace_plan_limit
from analytics.utils import (
    MixpanelEvents,
    MixpanelModes,
    get_mixpanel_properties,
    mixpanel_tracker,
    track_mixpanel_event,
)
from common.utils.page_limits import clamp_page_size
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.constants.levels import Level
from tfc.constants.roles import RoleMapping
from tfc.ee_gating import FeatureUnavailable
from tfc.middleware.workspace_context import get_current_workspace
from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    _is_workspace_bound_key,
    bound_key_names_other_workspace,
)
from tfc.permissions.utils import can_invite_at_level, get_org_membership
from tfc.settings import settings
from tfc.settings.settings import ssl
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import has_no_workspace_access
from tfc.utils.email import email_helper
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tfc.utils.parse_errors import parse_serialized_errors
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)

try:
    from ee.usage.models.usage import (
        OrganizationSubscription,
        SubscriptionTierChoices,
    )
except ImportError:
    OrganizationSubscription = None
    SubscriptionTierChoices = None
try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_resource_request
except ImportError:
    log_and_deduct_cost_for_resource_request = None

logger = structlog.get_logger(__name__)


class SessionCacheUnavailableError(Exception):
    """Raised when session cache revocation fails and removal must fail closed."""


def _user_session_cache_keys(user_id, token_rows):
    keys = []
    for token_id, auth_type in token_rows:
        if auth_type == AuthTokenType.ACCESS.value:
            keys.append(f"access_token_{token_id}")
        elif auth_type == AuthTokenType.REFRESH.value:
            keys.append(f"refresh_token_{token_id}")
    keys.extend(
        [
            f"user_{user_id}",
            f"user_profile_{user_id}",
            f"user_org_{user_id}",
            f"user_workspace_{user_id}",
        ]
    )
    return keys


def revoke_user_sessions_in_atomic(
    user_id, *, organization_id=None, include_unscoped: bool = False
):
    """Deactivate DB tokens and delete session cache keys inside an atomic block.

    When ``organization_id`` is provided, only ``AuthToken`` rows scoped to that
    organization (plus unscoped rows when ``include_unscoped=True``) are
    deactivated and evicted, leaving tokens scoped to other organizations
    active while clearing user-level membership cache keys so access changes
    take effect immediately.

    Raises ``SessionCacheUnavailableError`` if the session cache cannot be
    updated so the caller's transaction rolls back and fails closed.
    """
    user_tokens = AuthToken.objects.filter(user_id=user_id, is_active=True)
    if organization_id is not None:
        if include_unscoped:
            user_tokens = user_tokens.filter(
                Q(scoped_organization_id=organization_id)
                | Q(scoped_organization__isnull=True)
            )
        else:
            user_tokens = user_tokens.filter(scoped_organization_id=organization_id)
    token_rows = list(user_tokens.values_list("id", "auth_type"))
    keys = _user_session_cache_keys(user_id, token_rows)
    user_tokens.update(is_active=False)
    try:
        for cache_key in keys:
            cache.delete(cache_key)
    except Exception as exc:  # noqa: BLE001 - fail closed when cache is down
        logger.error("redis_cache_clear_failed", user_id=str(user_id), error=str(exc))
        raise SessionCacheUnavailableError(
            "Session cache unavailable; session revocation failed"
        ) from exc


def revalidate_user_sockets_best_effort(user_id) -> bool:
    """Notify open sockets for ``user_id`` to recheck tokens and membership."""
    try:
        # Once this commits, every open socket of the user rechecks its token,
        # whichever organization it is bound to, and one opened with a retired
        # token closes.
        from sockets.membership import revalidate_user_sockets

        revalidate_user_sockets(user_id)

        logger.info("redis_cache_cleared", user_id=str(user_id))
        return True

    except Exception as e:  # noqa: BLE001 - best-effort socket revalidation
        logger.error(
            "user_socket_revalidation_failed", user_id=str(user_id), error=str(e)
        )
        return False


def clear_user_redis_cache(
    user_id,
    *,
    fail_closed: bool = False,
    organization_id=None,
    include_unscoped: bool = False,
):
    """
    Clear Redis cache entries for a user (access tokens and refresh tokens).
    When ``organization_id`` is set, only tokens scoped to that organization
    (plus unscoped tokens when ``include_unscoped=True``) are retired so
    sessions scoped to other organizations remain active.

    When ``fail_closed`` is True, raises ``SessionCacheUnavailableError`` if
    the session cache cannot be cleared so callers can roll back or refuse
    the membership change.
    """
    try:
        revoke_user_sessions_in_atomic(
            user_id,
            organization_id=organization_id,
            include_unscoped=include_unscoped,
        )
    except SessionCacheUnavailableError:
        if fail_closed:
            raise
        return False

    return revalidate_user_sockets_best_effort(user_id)


def _is_active_org_owner(user, organization, legacy_owner_ids) -> bool:
    """Whether ``user`` is an active Owner of ``organization``, read from the
    database under the locks, the way ``_enforce_not_last_owner`` counts:
    one of ``legacy_owner_ids`` (``lock_owner_accounts``), or an active
    membership row at Owner. The instance's unsaved fields are not read."""
    if str(user.pk) in {str(owner_id) for owner_id in legacy_owner_ids}:
        return True
    membership = OrganizationMembership.objects.filter(
        user_id=user.pk, organization=organization, is_active=True
    ).first()
    return membership is not None and membership.level_or_legacy >= Level.OWNER


def is_last_active_owner(target_user, organization) -> bool:
    """Lock ``target_user``'s account (with the legacy Owner accounts), then
    return True if it is the organization's last active Owner
    (``_enforce_not_last_owner``).

    Call inside the transaction that then demotes, removes or deactivates
    ``target_user``, before that write. The account row is locked first, as
    in ``update_member_role``.
    """
    # The target's account with the legacy Owner accounts, in one statement
    # in id order, before any membership row.
    legacy_owner_ids = lock_owner_accounts(organization, target_user.pk)
    if not _is_active_org_owner(target_user, organization, legacy_owner_ids):
        return False
    try:
        _enforce_not_last_owner(organization)
    except MemberRoleUpdateError:
        return True
    return False


class WorkspaceListAPIView(APIView):
    """API for getting paginated list of workspaces"""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    pagination_class = ExtendedPageNumberPagination

    @validated_request(
        query_serializer=WorkspaceListRequestSerializer,
        responses={
            200: WorkspaceListPaginatedResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def get(self, request):
        """Get paginated list of workspaces"""
        try:
            query = request.validated_query_data
            # Get query parameters instead of request data
            search_query = query.get("search", "")
            sort_value = query.get("sort", "")
            sort_params = [sort_value] if sort_value else []

            user = request.user
            organization = resolve_org(request)

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            org_level = user.get_membership_level(organization)
            if org_level is None:
                return self._gm.forbidden_response(get_error_message("NOT_ORG_MEMBER"))

            if org_level >= Level.ADMIN:
                # User can see all workspaces in the organization
                workspaces = Workspace.objects.filter(
                    organization=organization, is_active=True
                )
            else:
                # User can only see workspaces where they have membership
                user_workspace_ids = WorkspaceMembership.no_workspace_objects.filter(
                    user=user, is_active=True
                ).values_list("workspace_id", flat=True)

                workspaces = Workspace.objects.filter(
                    id__in=user_workspace_ids, organization=organization, is_active=True
                )

            # A bound key lists only its own workspace.
            if _is_workspace_bound_key(request):
                if bound_key_names_other_workspace(request, None):
                    return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
                workspaces = workspaces.filter(id=request.org_api_key.workspace_id)

            # Apply search filter
            if search_query:
                workspaces = workspaces.filter(
                    Q(name__icontains=search_query)
                    | Q(display_name__icontains=search_query)
                )

            # Apply sorting
            ALLOWED_WS_SORT_FIELDS = {"name", "display_name", "created_at"}
            if sort_params:
                for sort_field in sort_params:
                    if sort_field.startswith("-"):
                        field = sort_field[1:]
                        if field in ALLOWED_WS_SORT_FIELDS:
                            workspaces = workspaces.order_by(f"-{field}")
                    else:
                        if sort_field in ALLOWED_WS_SORT_FIELDS:
                            workspaces = workspaces.order_by(sort_field)
            else:
                # Default sorting
                workspaces = workspaces.order_by("-created_at")

            # Prefetch admin memberships (+ their users) so the serializer's
            # get_admin_names does not issue one query per workspace (N+1).
            # Use no_workspace_objects to match the serializer's manager
            # semantics (deleted=False only, no workspace-context filter).
            workspaces = workspaces.prefetch_related(
                Prefetch(
                    "memberships",
                    queryset=WorkspaceMembership.no_workspace_objects.filter(
                        role__in=[
                            OrganizationRoles.WORKSPACE_ADMIN,
                            OrganizationRoles.OWNER,
                            OrganizationRoles.ADMIN,
                        ],
                        is_active=True,
                    ).select_related("user"),
                    to_attr="admin_memberships_cache",
                )
            )

            # Use default pagination
            paginator = self.pagination_class()
            paginated_workspaces = paginator.paginate_queryset(workspaces, request)

            # Serialize results
            serializer = WorkspaceListSerializer(paginated_workspaces, many=True)
            data = serializer.data

            # Enrich with user's workspace level for each workspace
            ws_memberships = {
                str(wm.workspace_id): wm
                for wm in WorkspaceMembership.no_workspace_objects.filter(
                    user=user,
                    workspace__in=[w["id"] for w in data],
                    is_active=True,
                )
            }

            if org_level >= Level.ADMIN:
                # Org Admin+ auto-have WS Admin in all workspaces
                for ws_data in data:
                    ws_data["user_ws_level"] = Level.WORKSPACE_ADMIN
                    ws_data["user_ws_role"] = "Workspace Admin"
            else:
                # Look up actual workspace memberships
                for ws_data in data:
                    wm = ws_memberships.get(str(ws_data["id"]))
                    if wm:
                        level = wm.level_or_legacy
                        ws_data["user_ws_level"] = level
                        ws_data["user_ws_role"] = Level.to_ws_string(level)
                    else:
                        ws_data["user_ws_level"] = None
                        ws_data["user_ws_role"] = None

            return paginator.get_paginated_response(data)

        except Exception as e:
            logger.exception(f"Error while fetching workspace list: {str(e)}")
            return self._gm.bad_request("Error while fetching workspace list")


def _restore_invited_workspace_membership(workspace, member, role, inviter):
    seat = (
        WorkspaceMembership._base_manager.select_for_update()
        .filter(workspace=workspace, user=member, deleted=True)
        .first()
    )
    if seat is None:
        return False
    seat.deleted = False
    seat.deleted_at = None
    seat.is_active = True
    seat.role = role
    seat.level = Level.from_string(role)
    seat.invited_by = inviter
    seat.organization_membership = resolve_org_membership(
        member, workspace.organization
    )
    seat.save()
    return True


class WorkspaceInviteAPIView(APIView):
    """API for inviting users to workspaces"""

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=WorkspaceInviteSerializer,
        responses={200: WorkspaceInviteResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        """Invite users to workspaces"""
        try:
            data = request.validated_data

            user = request.user
            organization = resolve_org(request)

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            emails = data["emails"]
            role = data["role"]
            select_all = data.get("select_all", False)
            workspace_ids = data.get("workspace_ids", [])

            # Validate at least one email provided
            if not emails:
                return self._gm.bad_request("At least one email is required")

            # Validate email format
            email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
            for email in emails:
                if not re.match(email_pattern, email):
                    return self._gm.bad_request(f"Invalid email format: {email}")

            # Determine which workspaces to include based on select_all logic
            if select_all:
                # Include all workspaces except those in workspace_ids (excluded workspaces)
                all_workspaces = Workspace.objects.filter(
                    organization=organization, is_active=True
                )
                if workspace_ids:
                    # Exclude the specified workspaces
                    workspaces = all_workspaces.exclude(id__in=workspace_ids)
                else:
                    # Include all workspaces (no exclusions)
                    workspaces = all_workspaces
            else:
                # Include only the specified workspaces
                if not workspace_ids:
                    return self._gm.bad_request(
                        "workspace_ids is required when select_all is False"
                    )

                workspaces = Workspace.objects.filter(
                    id__in=workspace_ids, organization=organization, is_active=True
                )

                if len(workspaces) != len(workspace_ids):
                    return self._gm.bad_request(
                        "Some workspaces not found or don't belong to your organization"
                    )

            if not workspaces.exists():
                return self._gm.bad_request("No valid workspaces found for invitation")

            workspaces = workspaces.order_by("pk")
            target_workspace_ids = list(workspaces.values_list("id", flat=True))

            # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN for all target workspaces
            org_role = resolve_org_role(user, organization)
            has_org_permission = org_role and org_role in [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
            ]

            has_workspace_permission = False
            if not has_org_permission:
                # Check if user is workspace admin for ALL target workspaces
                workspace_ids_list = list(workspaces.values_list("id", flat=True))
                user_workspace_admins = WorkspaceMembership.no_workspace_objects.filter(
                    workspace_id__in=workspace_ids_list,
                    user=user,
                    role=OrganizationRoles.WORKSPACE_ADMIN,
                    is_active=True,
                ).values_list("workspace_id", flat=True)

                # User must be admin for all workspaces they're trying to invite to
                if len(user_workspace_admins) == len(workspace_ids_list):
                    has_workspace_permission = True

            if not (has_org_permission or has_workspace_permission):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            # Define organization-level and workspace-level roles
            organization_level_roles = [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
                OrganizationRoles.MEMBER,
                OrganizationRoles.MEMBER_VIEW_ONLY,
            ]
            workspace_level_roles = [
                OrganizationRoles.WORKSPACE_ADMIN,
                OrganizationRoles.WORKSPACE_MEMBER,
                OrganizationRoles.WORKSPACE_VIEWER,
            ]

            # Restrict workspace admins from assigning organization-level roles
            # Only org owners/admins can assign organization-level roles
            if role in organization_level_roles and not has_org_permission:
                return self._gm.forbidden_response(
                    "Only organization owners or admins can assign organization-level roles (owner, admin, member, member_view_only)"
                )

            # Enforce invite level rule: actor can only invite at or below own level
            if role in organization_level_roles and has_org_permission:
                actor_level = Level.from_string(org_role)
                target_level = Level.from_string(role)
                if not can_invite_at_level(actor_level, target_level):
                    return self._gm.forbidden_response(
                        get_error_message("INVITE_LEVEL_FORBIDDEN")
                    )

            # Validate that the role is either organization-level or workspace-level
            if (
                role not in organization_level_roles
                and role not in workspace_level_roles
            ):
                return self._gm.bad_request(
                    f"Invalid role. Must be either an organization-level role ({', '.join([r.value for r in organization_level_roles])}) or a workspace-level role ({', '.join([r.value for r in workspace_level_roles])})"
                )

            # Determine workspace role: if role is org-level, map to workspace role; otherwise use role as-is
            if role in organization_level_roles:
                # Map organization role to workspace role
                from tfc.constants.roles import RoleMapping

                workspace_role = RoleMapping.get_workspace_role(role)
            else:
                # Role is already a workspace-level role
                workspace_role = role

            from accounts.services.workspace_membership import workspace_role_and_level

            stored_ws_role, stored_ws_level = workspace_role_and_level(workspace_role)

            # Below org Admin, only a workspace role below Workspace Admin may be
            # given, as on the organization invite and workspace member endpoints.
            if not has_org_permission and stored_ws_level >= Level.WORKSPACE_ADMIN:
                return self._gm.forbidden_response(
                    get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
                )

            # The check locks the account rows, so it needs a transaction. It is
            # a short one: the accounts are locked and read again with the writes.
            with cooperative_pg_response_writer(), transaction.atomic():
                has_deactivated_account = workspace_invite_has_deactivated_account(
                    emails
                )
            if has_deactivated_account:
                return self._gm.bad_request(get_error_message("CANNOT_INVITE_ADDRESS"))

            # Preflight every address once (case-insensitively, covering both
            # primary-org and secondary-org memberships) before writing
            # anything or dispatching any invitation email.
            results = []
            errors = []
            resolved_batch: list[tuple[str, User | None]] = []
            first_workspace = workspaces.first()

            from accounts.services.invite_identity import (
                InviteAddressRefused,
                resolve_invite_account,
            )

            for raw_email in emails:
                email = raw_email.strip().lower()
                try:
                    resolve_invite_account(raw_email, allow_new=True)
                except InviteAddressRefused:
                    errors.append(
                        {
                            "email": email,
                            "error": get_error_message("CANNOT_INVITE_ADDRESS"),
                        }
                    )
                    continue

                org_members_by_id: dict = {}
                for mem in OrganizationMembership.all_objects.select_related(
                    "user"
                ).filter(
                    organization=organization,
                    deleted=False,
                    user__email__iexact=email,
                ):
                    if mem.user_id is not None:
                        org_members_by_id[mem.user_id] = mem.user
                for legacy_user in User.objects.filter(
                    email__iexact=email, organization=organization
                ):
                    org_members_by_id.setdefault(legacy_user.id, legacy_user)

                if len(org_members_by_id) > 1:
                    errors.append(
                        {
                            "email": email,
                            "error": get_error_message("CANNOT_INVITE_ADDRESS"),
                        }
                    )
                    continue

                target_user = next(iter(org_members_by_id.values()), None)
                if target_user is not None:
                    refusal_code = removed_membership_refusal(
                        target_user, organization, email
                    )
                    if refusal_code is not None:
                        logger.info(
                            "workspace_invite_refused_removed_membership",
                            user_id=str(target_user.id),
                            invite_expired=refusal_code == "INVITE_PENDING_EXPIRED",
                        )
                        errors.append(
                            {
                                "email": email,
                                "error": get_error_message(refusal_code),
                            }
                        )
                        continue
                    # Enforce caller rank vs target level before mutating
                    # an existing active workspace membership.
                    for workspace in workspaces:
                        existing_ws = WorkspaceMembership.no_workspace_objects.filter(
                            workspace=workspace,
                            user=target_user,
                            is_active=True,
                            deleted=False,
                        ).first()
                        if existing_ws is None:
                            continue
                        if has_org_permission:
                            caller_ws_level = Level.from_string(org_role)
                        else:
                            caller_ws_row = (
                                WorkspaceMembership.no_workspace_objects.filter(
                                    workspace=workspace,
                                    user=user,
                                    is_active=True,
                                    deleted=False,
                                ).first()
                            )
                            caller_ws_level = (
                                caller_ws_row.level_or_legacy
                                if caller_ws_row is not None
                                else 0
                            )
                        if existing_ws.level_or_legacy >= caller_ws_level:
                            errors.append(
                                {
                                    "email": email,
                                    "workspace_id": str(workspace.id),
                                    "error": "You can only change the workspace role of someone below your level.",
                                }
                            )
                    if any(err.get("email") == email for err in errors):
                        continue
                elif not first_workspace:
                    errors.append(
                        {
                            "email": email,
                            "error": "No valid workspace found for invitation",
                        }
                    )
                    continue

                resolved_batch.append((email, target_user))

            if errors:
                return self._gm.bad_request(
                    {
                        "results": [],
                        "total_invited": 0,
                        "select_all": select_all,
                        "total_workspaces": workspaces.count(),
                        "errors": errors,
                    }
                )

            pending_emails: list[tuple[str, str, dict, list[str]]] = []

            with cooperative_pg_response_writer(), transaction.atomic():
                # Batch-lock ALL existing target users -> org memberships ->
                # workspace seats in canonical PK order before iterating so
                # concurrent multi-user invites cannot deadlock AB-BA.
                # Invited accounts from other organizations join too: the loop
                # locks them, and every account row comes before the first
                # membership row. Accounts are matched on the lowercased
                # address, as in the check above, since the loop looks them up
                # by it and two accounts can differ only in letter case.
                addresses = [email for email, _ in resolved_batch]
                member_ids = [target.pk for _, target in resolved_batch if target]
                invited_accounts = (
                    User.objects.using("default")
                    .alias(email_lower=Lower("email"))
                    .filter(Q(email_lower__in=addresses) | Q(pk__in=member_ids))
                )
                accounts_to_lock = list(invited_accounts)
                if stored_ws_level >= Level.WORKSPACE_ADMIN:
                    # The caller's rows join the same ordered statements, so
                    # their organization role stays as read below until the
                    # writes commit.
                    accounts_to_lock.append(user)
                locked_org_mems, _locked_seats = lock_accounts_memberships_and_seats(
                    organization,
                    accounts_to_lock,
                    workspace_ids=target_workspace_ids,
                )
                # Read the caller's account and organization role again under
                # those locks and before the first write, so a change made
                # since the check above is respected.
                if stored_ws_level >= Level.WORKSPACE_ADMIN:
                    caller = User.objects.filter(pk=user.pk, is_active=True).first()
                    current_org_role = (
                        resolve_org_role(caller, organization) if caller else None
                    )
                    if current_org_role not in [
                        OrganizationRoles.OWNER,
                        OrganizationRoles.ADMIN,
                    ]:
                        return self._gm.forbidden_response(
                            get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
                        )
                # Read every invited account again under the same locks and
                # before the first write, so one deactivated since the check
                # above refuses the whole request, whichever organization it
                # belongs to.
                for account in invited_accounts.all():
                    if account.is_deactivated:
                        logger.info(
                            "workspace_invite_refused_deactivated_account",
                            user_id=str(account.pk),
                        )
                        return self._gm.bad_request(
                            get_error_message("CANNOT_INVITE_ADDRESS")
                        )
                if is_builder_role_string(role):
                    enforce_new_builder_seats(
                        organization,
                        [
                            target.pk if target is not None else None
                            for _, target in resolved_batch
                        ],
                    )
                for email, target_user in resolved_batch:
                    if target_user is not None:
                        org_mem = locked_org_mems.get(target_user.pk)
                        if org_mem and not org_mem.is_active:
                            org_mem.is_active = True
                            org_mem.deleted = False
                            org_mem.deleted_at = None
                            org_mem.invited_by = user
                            if role in organization_level_roles:
                                org_mem.role = role
                                org_mem.level = Level.from_string(role)
                            org_mem.save()

                        # Add user to workspaces
                        created = False
                        for workspace in workspaces:
                            if _restore_invited_workspace_membership(
                                workspace, target_user, workspace_role, user
                            ):
                                created = False
                            else:
                                membership, created = (
                                    WorkspaceMembership.no_workspace_objects.get_or_create(
                                        workspace=workspace,
                                        user=target_user,
                                        defaults={
                                            "role": stored_ws_role,
                                            "level": stored_ws_level,
                                            "invited_by": user,
                                            "is_active": True,
                                            "organization_membership": (
                                                resolve_org_membership(
                                                    target_user,
                                                    workspace.organization,
                                                )
                                            ),
                                        },
                                    )
                                )

                                if not created:
                                    membership.role = stored_ws_role
                                    membership.level = stored_ws_level
                                    membership.save()

                        results.append(
                            {
                                "email": email,
                                "status": "added" if created else "updated",
                                "workspaces": [str(w.id) for w in workspaces],
                                "select_all": select_all,
                                "total_workspaces": workspaces.count(),
                            }
                        )
                    else:
                        # An address whose account is in another organization
                        # gets a real invite that waits for its accept, as on
                        # /accounts/organization/invite/, and the same answer as
                        # an unknown address. Its own organization is not changed.
                        user_in_other_org = User.objects.filter(
                            email__iexact=email
                        ).exists()

                        if user_in_other_org:
                            from accounts.views.rbac_views import (
                                invite_account_from_another_org,
                            )

                            try:
                                already_member = invite_account_from_another_org(
                                    organization,
                                    user,
                                    email,
                                    (
                                        Level.from_string(role)
                                        if role in organization_level_roles
                                        else Level.VIEWER
                                    ),
                                    [
                                        {
                                            "workspace_id": str(w.id),
                                            "level": stored_ws_level,
                                        }
                                        for w in workspaces
                                    ],
                                    below_admin=not has_org_permission,
                                )
                            except InviteAddressRefused:
                                errors.append(
                                    {
                                        "email": email,
                                        "error": get_error_message(
                                            "CANNOT_INVITE_ADDRESS"
                                        ),
                                    }
                                )
                                continue
                            results.append(
                                {
                                    "email": email,
                                    "status": (
                                        "updated" if already_member else "invited"
                                    ),
                                    "workspaces": [str(w.id) for w in workspaces],
                                    "select_all": select_all,
                                    "total_workspaces": workspaces.count(),
                                }
                            )
                            continue

                        # Create new user for this organization
                        if first_workspace is None:
                            continue
                        try:
                            username = email.split("@")[0]
                            name = re.sub(r"[0-9._-]+", " ", username)
                            name = " ".join(word.capitalize() for word in name.split())

                            if role in organization_level_roles:
                                org_role = role
                            else:
                                org_role = None

                            new_member = User.objects.create(
                                email=email,
                                name=name,
                                organization=organization,
                                organization_role=org_role,
                                is_active=False,
                                invited_by=user,
                                config={"defaultWorkspaceId": str(first_workspace.id)},
                            )

                            new_member.set_unusable_password()
                            new_member.save()

                            for workspace in workspaces:
                                if not _restore_invited_workspace_membership(
                                    workspace, new_member, workspace_role, user
                                ):
                                    create_workspace_membership(
                                        workspace=workspace,
                                        user=new_member,
                                        role=workspace_role,
                                        invited_by=user,
                                    )

                            persist_pending_org_invite(
                                organization=organization,
                                target_email=email,
                                org_role=org_role,
                                workspace_role=workspace_role,
                                workspaces=workspaces,
                                invited_by=user,
                                accepted_by=new_member,
                            )

                            uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
                            token = invite_token_generator.make_token(new_member)
                            pending_emails.append(
                                (
                                    f"You are invited to join {organization.display_name if organization.display_name else organization.name} - Future AGI",
                                    "member_invite.html",
                                    {
                                        "org_name": organization.display_name
                                        or organization.name,
                                        "workspace_name": first_workspace.display_name
                                        or first_workspace.name,
                                        "invited_by": user.name,
                                        "email": email,
                                        "app_url": settings.APP_URL,
                                        "ssl": ssl,
                                        "uid": str(uidb64),
                                        "token": token,
                                    },
                                    [email],
                                )
                            )

                            results.append(
                                {
                                    "email": email,
                                    "status": "invited",
                                    "workspaces": [str(w.id) for w in workspaces],
                                    "select_all": select_all,
                                    "total_workspaces": workspaces.count(),
                                }
                            )

                        except (OSError, RuntimeError, ValueError, TypeError) as e:
                            logger.error(
                                "workspace_invite_new_member_failed",
                                organization_id=str(organization.id),
                                error_type=type(e).__name__,
                            )
                            continue

            # Send invite emails after the invite transaction commits so the
            # caller sees per-address delivery failures instead of silent success.
            if pending_emails:
                failed_email_recipients: set[str] = set()
                for subject, template, ctx, recipients in pending_emails:
                    try:
                        email_helper(subject, template, ctx, recipients)
                    except (
                        OSError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                    ) as exc:
                        logger.error(
                            "workspace_invite_email_failed",
                            organization_id=str(organization.id),
                            error_type=type(exc).__name__,
                        )
                        failed_email_recipients.update(
                            r.strip().lower() for r in recipients if isinstance(r, str)
                        )
                if failed_email_recipients:
                    for item in results:
                        if (
                            item.get("email", "").strip().lower()
                            in failed_email_recipients
                        ):
                            item["status"] = "invite_saved_email_not_sent"

            response_data = {
                "results": results,
                "total_invited": len(results),
                "select_all": select_all,
                "total_workspaces": workspaces.count(),
            }
            if errors:
                response_data["errors"] = errors

            return self._gm.success_response(response_data)

        except FeatureUnavailable:
            # Plan / contract limit refusal: surface the 402 with its upgrade CTA.
            raise
        except Exception as e:
            logger.exception(f"Error in inviting users to workspace: {str(e)}")
            return self._gm.bad_request("Error in inviting users to workspace")


def _user_list_membership_role(memberships):
    """Return the active organization grant as a role on each listed user."""
    cases = []
    for level, role in sorted(Level.LEVEL_TO_ORG_STRING.items(), reverse=True):
        if level == Level.ADMIN:
            grant = org_admin_q()
        else:
            legacy_roles = [
                name
                for name, value in Level.ORG_STRING_TO_LEVEL.items()
                if value == level
            ]
            grant = Q(level__gte=level) | Q(level__isnull=True, role__in=legacy_roles)
        cases.append(When(grant, then=Value(role)))
    return Subquery(
        memberships.filter(user_id=OuterRef("pk"))
        .annotate(list_role=Case(*cases, output_field=CharField()))
        .values("list_role")[:1]
    )


class UserListAPIView(APIView):
    """API for getting paginated list of users with filtering at workspace level"""

    authentication_classes = [MemberWorkspaceAuthentication]
    permission_classes = [IsAuthenticated, MemberWorkspaceScope]
    _gm = GeneralMethods()
    pagination_class = ExtendedPageNumberPagination

    @validated_request(
        query_serializer=UserListRequestSerializer,
        responses={
            200: UserListPaginatedResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def get(self, request):
        """Get paginated list of users with filtering at workspace level"""
        try:
            query = request.validated_query_data
            # Get query parameters instead of request data
            search_query = query.get("search", "")
            filter_status = query.get("filter_status", [])
            filter_role = query.get("filter_role", [])
            ordering = query.get("sort", [])

            user = request.user
            organization = resolve_org(request)

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            # Resolve workspace context: prefer explicit query param, else request-global, else org default
            workspace_id = query.get("workspace_id")
            if bound_key_names_other_workspace(request, workspace_id):
                return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
            current_workspace = None
            if workspace_id:
                try:
                    current_workspace = Workspace.objects.get(
                        id=workspace_id, organization=organization, is_active=True
                    )
                except Workspace.DoesNotExist:
                    return self._gm.bad_request(
                        "Invalid workspace_id or workspace not in your organization"
                    )
            else:
                current_workspace = get_current_workspace()
                # A request authentication marked (no seat in any workspace)
                # is never placed in the default workspace.
                if not current_workspace and not has_no_workspace_access(request):
                    try:
                        current_workspace = Workspace.objects.get(
                            organization=organization, is_default=True, is_active=True
                        )
                    except Workspace.DoesNotExist:
                        return self._gm.bad_request("No workspace context available")
            if bound_key_names_other_workspace(
                request, getattr(current_workspace, "id", None)
            ):
                return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)

            # Check permissions: organization Member or above, or workspace
            # Admin. The stored levels decide; the legacy role text is read
            # only where a level is absent.
            caller_membership = get_org_membership(user, organization=organization)
            if caller_membership is not None:
                has_org_permission = caller_membership.level_or_legacy >= Level.MEMBER
            else:
                org_role = resolve_org_role(user, organization)
                has_org_permission = bool(
                    org_role
                    and org_role
                    in [
                        OrganizationRoles.OWNER,
                        OrganizationRoles.ADMIN,
                        OrganizationRoles.MEMBER,
                    ]
                )

            has_workspace_permission = False
            if current_workspace and not has_org_permission:
                try:
                    workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                        workspace=current_workspace, user=user, is_active=True
                    )
                    has_workspace_permission = seat_admits_workspace_admin(
                        workspace_membership
                    )
                except WorkspaceMembership.DoesNotExist:
                    pass

            if not (has_org_permission or has_workspace_permission):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            workspace_user_ids = WorkspaceMembership.no_workspace_objects.filter(
                workspace=current_workspace, is_active=True
            ).values("user_id")
            memberships = OrganizationMembership.no_workspace_objects.filter(
                organization=organization, is_active=True
            )
            bound_key = _is_workspace_bound_key(request)
            list_org_role = _user_list_membership_role(memberships)
            if bound_key:
                # Organization admins have access without a workspace membership.
                include_by_role = org_admin_q()
            else:
                include_by_role = (
                    org_admin_q()
                    | Q(level__in=[Level.MEMBER, Level.VIEWER])
                    | Q(
                        level__isnull=True,
                        role__in=[
                            OrganizationRoles.MEMBER,
                            OrganizationRoles.MEMBER_VIEW_ONLY,
                        ],
                    )
                )
            org_user_ids = memberships.filter(
                Q(user_id__in=workspace_user_ids) | include_by_role
            ).values("user_id")
            users = User.objects.filter(id__in=org_user_ids).annotate(
                list_org_role=list_org_role
            )

            # Apply search filter
            if search_query:
                users = users.filter(
                    Q(name__icontains=search_query) | Q(email__icontains=search_query)
                )

            # Apply status filter (supports: All status, Active, Inactive, Request pending, Request expired)
            if filter_status:
                normalized_statuses = {
                    str(s).strip().lower() for s in filter_status if str(s).strip()
                }
                if "all status" not in normalized_statuses:
                    status_q = Q()
                    # Active users
                    if "active" in normalized_statuses:
                        status_q |= Q(is_active=True)
                    # Inactive users (not invited or invitation context not applicable)
                    if "inactive" in normalized_statuses:
                        status_q |= Q(is_active=False, invited_by__isnull=True)
                    # Request Pending users (invited but not activated)
                    if (
                        "request pending" in normalized_statuses
                        or "request_pending" in normalized_statuses
                        or "request-pending" in normalized_statuses
                        or "pending" in normalized_statuses
                    ):
                        status_q |= Q(is_active=False, invited_by__isnull=False)
                    # Request Expired users (invitation exists but is no longer active)
                    if (
                        "request expired" in normalized_statuses
                        or "request_expired" in normalized_statuses
                        or "request-expired" in normalized_statuses
                        or "expired" in normalized_statuses
                    ):
                        try:
                            expired_invited_user_ids = (
                                OrganizationMembership.objects.filter(
                                    organization=organization, is_active=False
                                ).values_list("user_id", flat=True)
                            )
                            status_q |= Q(id__in=expired_invited_user_ids)
                        except Exception:
                            # If membership model isn't available or any error occurs, skip expired filtering
                            pass
                    if status_q.children:
                        users = users.filter(status_q)

            # Prepare annotations for computed fields used in sorting and filtering
            # 1) Workspace role subquery
            ws_role_sq = Subquery(
                WorkspaceMembership.no_workspace_objects.filter(
                    workspace=current_workspace, user_id=OuterRef("pk"), is_active=True
                ).values("role")[:1]
            )

            # Invitation existence checks for status
            active_invite_exists = Exists(
                OrganizationMembership.objects.filter(
                    user_id=OuterRef("pk"), organization=organization, is_active=True
                )
            )
            any_invite_exists = Exists(
                OrganizationMembership.objects.filter(
                    user_id=OuterRef("pk"), organization=organization
                )
            )

            # 2) Annotate workspace role field first so it can be reused in subsequent annotations
            users = users.annotate(ws_role=ws_role_sq)

            # 3) Rank mappings (higher number = higher precedence)
            # Normalize everything to workspace-level for display/filter/sort
            ws_role_rank = Case(
                When(ws_role=OrganizationRoles.WORKSPACE_ADMIN, then=Value(50)),
                When(ws_role=OrganizationRoles.WORKSPACE_MEMBER, then=Value(30)),
                When(ws_role=OrganizationRoles.WORKSPACE_VIEWER, then=Value(10)),
                default=Value(0),
                output_field=IntegerField(),
            )

            # Derived workspace-rank from org role
            org_as_ws_rank = Case(
                When(
                    list_org_role__in=[
                        OrganizationRoles.OWNER,
                        OrganizationRoles.ADMIN,
                    ],
                    then=Value(50),
                ),
                When(list_org_role=OrganizationRoles.MEMBER, then=Value(30)),
                When(list_org_role=OrganizationRoles.MEMBER_VIEW_ONLY, then=Value(10)),
                default=Value(0),
                output_field=IntegerField(),
            )

            users = users.alias(
                ws_role_rank=ws_role_rank, org_as_ws_rank=org_as_ws_rank
            )

            # 4) Effective workspace role and rank, plus status
            effective_role = Case(
                When(
                    Q(org_as_ws_rank__gte=F("ws_role_rank"))
                    & Q(
                        list_org_role__in=[
                            OrganizationRoles.OWNER,
                            OrganizationRoles.ADMIN,
                        ]
                    ),
                    then=Value(OrganizationRoles.WORKSPACE_ADMIN),
                ),
                When(
                    Q(org_as_ws_rank__gte=F("ws_role_rank"))
                    & Q(list_org_role=OrganizationRoles.MEMBER),
                    then=Value(OrganizationRoles.WORKSPACE_MEMBER),
                ),
                When(
                    Q(org_as_ws_rank__gte=F("ws_role_rank"))
                    & Q(list_org_role=OrganizationRoles.MEMBER_VIEW_ONLY),
                    then=Value(OrganizationRoles.WORKSPACE_VIEWER),
                ),
                default=Coalesce(
                    F("ws_role"), Value(OrganizationRoles.WORKSPACE_MEMBER)
                ),
                output_field=CharField(),
            )

            users = users.alias(
                computed_workspace_role=effective_role,
                computed_role_rank=Greatest(F("org_as_ws_rank"), F("ws_role_rank")),
                computed_status=Case(
                    When(
                        Q(invited_by__isnull=False) & Q(is_active=False),
                        then=Value("Request Pending"),
                    ),
                    When(is_active=False, then=Value("Inactive")),
                    When(active_invite_exists, then=Value("Request Pending")),
                    When(any_invite_exists, then=Value("Request Expired")),
                    default=Value("Active"),
                    output_field=CharField(),
                ),
            )

            # Apply role filter on effective workspace role (after annotations)
            if filter_role:
                users = users.filter(computed_workspace_role__in=filter_role)

            if ordering:
                users = users.order_by(*ordering)
            else:
                users = users.order_by("-created_at")

            # Use default pagination
            paginator = self.pagination_class()
            paginated_users = paginator.paginate_queryset(users, request)

            # Serialize results with context for role determination
            serializer = UserListSerializer(
                paginated_users,
                many=True,
                context={
                    "request": request,
                    "organization": organization,
                    "use_list_org_role": True,
                },
            )

            # Add workspace context to response
            response_data = serializer.data
            response_data = list(response_data)  # Convert to list if it's not already

            # Add workspace-specific information
            page_users = paginated_users or []
            for user_data in response_data:
                user_obj = next(
                    (u for u in page_users if str(u.id) == user_data["id"]), None
                )
                if user_obj:
                    list_org_role = getattr(user_obj, "list_org_role", None)
                    # Get workspace membership details or derive from org role
                    try:
                        workspace_membership = (
                            WorkspaceMembership.no_workspace_objects.get(
                                workspace=current_workspace,
                                user=user_obj,
                                is_active=True,
                            )
                        )
                        user_data["workspace_role"] = workspace_membership.role
                        if bound_key and list_org_role in (
                            OrganizationRoles.OWNER,
                            OrganizationRoles.ADMIN,
                        ):
                            # The role the role filter used: organization-wide
                            # access outranks a lower explicit workspace row.
                            user_data["workspace_role"] = (
                                OrganizationRoles.WORKSPACE_ADMIN
                            )
                        user_data["workspace_member_since"] = (
                            workspace_membership.created_at.strftime("%Y-%m-%d")
                            if workspace_membership.created_at
                            else ""
                        )
                        user_data["invited_by"] = (
                            workspace_membership.invited_by.name
                            if workspace_membership.invited_by
                            else None
                        )
                    except WorkspaceMembership.DoesNotExist:
                        user_data["workspace_role"] = (
                            RoleMapping.get_workspace_role(list_org_role)
                            if list_org_role
                            else None
                        )
                        user_data["workspace_member_since"] = ""
                        user_data["invited_by"] = None

            return paginator.get_paginated_response(response_data)

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in getting users list: {str(e)}")
            return self._gm.bad_request("Error in getting users list")


class UserRoleUpdateAPIView(APIView):
    """API for updating user roles at both organization and workspace levels"""

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=UserRoleUpdateSerializer,
        responses={200: UserRoleUpdateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        """Update user role at organization or workspace level"""
        try:
            data = request.validated_data

            user = request.user
            organization = resolve_org(request)

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            target_user_id = data["user_id"]
            new_role = data["new_role"]

            target_membership = (
                OrganizationMembership.all_objects.select_related("user")
                .filter(user_id=target_user_id, organization=organization)
                .order_by("deleted", "-is_active", "-updated_at")
                .first()
            )
            if target_membership is None:
                return self._gm.not_found("User not found in organization")
            if target_membership.deleted:
                return self._gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))
            target_user = target_membership.user

            # Prevent changing own role
            if target_user == user:
                return self._gm.bad_request("Cannot change your own role")

            # Resolve workspace context: prefer explicit request data, then query param, then request-global
            workspace_id = (
                data.get("workspace_id")
                or request.query_params.get("workspace_id")
                or request.query_params.get("workspaceId")
            )
            named = (
                data.get("workspace_id"),
                request.query_params.get("workspace_id"),
                request.query_params.get("workspaceId"),
            )
            if any(bound_key_names_other_workspace(request, ws) for ws in named):
                return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
            current_workspace = None
            if workspace_id:
                try:
                    current_workspace = Workspace.objects.get(
                        id=workspace_id, organization=organization, is_active=True
                    )
                except Workspace.DoesNotExist:
                    return self._gm.bad_request(
                        "Invalid workspace_id or workspace not in your organization"
                    )
            else:
                current_workspace = get_current_workspace()
                if not current_workspace:
                    try:
                        current_workspace = Workspace.objects.get(
                            organization=organization, is_default=True, is_active=True
                        )
                    except Workspace.DoesNotExist:
                        # No workspace context - will update organization role
                        pass

            # Define organization-level and workspace-level roles
            organization_level_roles = [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
                OrganizationRoles.MEMBER,
                OrganizationRoles.MEMBER_VIEW_ONLY,
            ]
            workspace_level_roles = [
                OrganizationRoles.WORKSPACE_ADMIN,
                OrganizationRoles.WORKSPACE_MEMBER,
                OrganizationRoles.WORKSPACE_VIEWER,
            ]

            # Validate that the role is either organization-level or workspace-level
            if (
                new_role not in organization_level_roles
                and new_role not in workspace_level_roles
            ):
                return self._gm.bad_request(
                    f"Invalid role. Must be either an organization-level role ({', '.join([r.value for r in organization_level_roles])}) or a workspace-level role ({', '.join([r.value for r in workspace_level_roles])})"
                )

            # Determine workspace role: if role is org-level, map to workspace role; otherwise use role as-is
            if new_role in organization_level_roles:
                # Map organization role to workspace role
                workspace_role = RoleMapping.get_workspace_role(new_role)
            else:
                # Role is already a workspace-level role
                workspace_role = new_role

            # Access checks read the numeric level, so every write below sets
            # the level together with the role name.
            workspace_level = Level.from_string(workspace_role)

            max_retry_attempts = 3
            for attempt in range(max_retry_attempts):
                try:
                    return self._apply_role_update_locked(
                        user=user,
                        organization=organization,
                        target_user=target_user,
                        target_user_id=target_user_id,
                        new_role=new_role,
                        organization_level_roles=organization_level_roles,
                        current_workspace=current_workspace,
                        workspace_role=workspace_role,
                        workspace_level=workspace_level,
                    )
                except OperationalError as exc:
                    cause = getattr(exc, "__cause__", None)
                    sqlstate = getattr(cause, "sqlstate", None) or getattr(
                        cause, "pgcode", None
                    )
                    if sqlstate in ("40P01", "40001"):
                        if attempt + 1 < max_retry_attempts:
                            continue
                        return Response(
                            {
                                "status": "error",
                                "result": "Concurrent role update conflict, please retry",
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                    raise

        except FeatureUnavailable:
            raise
        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in updating user role: {str(e)}")
            return self._gm.bad_request("Error in updating user role")

    def _apply_role_update_locked(
        self,
        *,
        user,
        organization,
        target_user,
        target_user_id,
        new_role,
        organization_level_roles,
        current_workspace,
        workspace_role,
        workspace_level,
    ):
        with cooperative_pg_response_writer(), transaction.atomic():
            # Acquire locks in canonical order (accounts -> pending invites
            # -> organization memberships -> workspace seats) before reading
            # actor or target authority so concurrent demotions or removals
            # cannot race past the authorization checks.
            locked = lock_member_role_rows(
                organization=organization,
                actor_id=user.pk,
                target_user_id=target_user.pk,
                lock_invites=True,
                lock_seats=True,
            )
            if not locked.active_by_id.get(user.pk):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            actor_level = locked_org_level(user, organization, locked.org_memberships)
            has_org_permission = actor_level >= Level.MEMBER

            actor_ws_seat = (
                next(
                    (
                        seat
                        for seat in locked.workspace_seats
                        if seat.user_id == user.pk
                        and seat.workspace_id == current_workspace.id
                        and seat.is_active
                        and not seat.deleted
                    ),
                    None,
                )
                if current_workspace
                else None
            )
            actor_ws_level = admitted_seat_level(actor_ws_seat)
            has_workspace_permission = (
                actor_ws_level >= Level.WORKSPACE_ADMIN
                if current_workspace and not has_org_permission
                else False
            )

            # Refuse organization-level roles from callers without an org
            # Owner/Admin/Member role (for example a workspace-only admin).
            # Org Members pass this gate and are refused in the organization
            # branch below, so only org Owners/Admins can assign them.
            if new_role in organization_level_roles and not has_org_permission:
                return self._gm.forbidden_response(
                    "Only organization owners or admins can assign organization-level roles (owner, admin, member, member_view_only)"
                )

            if not (has_org_permission or has_workspace_permission):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            # The target's organization membership and level, read under lock
            # (including an inactive non-deleted row).
            target_membership = next(
                (
                    row
                    for row in locked.org_memberships
                    if row.user_id == target_user.pk and not row.deleted
                ),
                None,
            )
            if target_membership is None:
                return self._gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))
            target_level = locked_org_level(
                target_user,
                organization,
                locked.org_memberships,
                include_inactive=True,
            )
            # A member whose org row is inactive with no pending invite was
            # removed or deactivated; reactivate them first, as on the members
            # endpoint. A pending invitee's row is inactive until they accept.
            if not target_membership.is_active and not _has_pending_invite(
                organization, target_user.id
            ):
                return self._gm.bad_request(
                    get_error_message("MEMBER_DEACTIVATED_ROLE_UPDATE")
                )
            # Workspace rows written below are active only with an active org
            # membership; a pending invitee's rows stay inactive until the
            # invite is accepted.
            target_is_active = bool(target_membership.is_active)

            if new_role in organization_level_roles:
                # Update organization-level role
                # Only org-level OWNER/ADMIN can update organization roles
                if actor_level < Level.ADMIN:
                    return self._gm.forbidden_response(
                        get_error_message("UNAUTHORIZED_ACCESS")
                    )

                new_level = Level.from_string(new_role)

                # Assign only at or below your own level, and change only
                # members below you (owners may change owners).
                if not can_invite_at_level(actor_level, new_level) or (
                    actor_level < Level.OWNER and target_level >= actor_level
                ):
                    return self._gm.forbidden_response(
                        get_error_message("ROLE_ASSIGN_FORBIDDEN")
                    )

                # Prevent demoting the last owner. Only active owners are
                # counted, so the check applies only to an active target;
                # lowering a pending Owner invitee leaves the count as is.
                # Whether the target is an active Owner is read under the
                # locks, not from the level read before them.
                if new_level < Level.OWNER and is_last_active_owner(
                    target_user, organization
                ):
                    return self._gm.bad_request("Cannot demote the last owner")

                if is_builder_level(new_level) or is_builder_level(workspace_level):
                    enforce_new_builder_seats(organization, [target_user.pk])

                if target_user.organization_id == organization.pk:
                    target_user.organization_role = new_role
                    target_user.save(update_fields=["organization_role"])
                target_membership.role = new_role
                target_membership.level = new_level
                target_membership.save(update_fields=["role", "level"])
                # Admin/Owner hold workspace admin in every workspace.
                # Leaving Admin/Owner lowers each of the target's workspace
                # rows in this organization to at most the new role's
                # workspace level, matching the invite entries below, so
                # no workspace admin row is left behind. Rows already at
                # or below that level are kept; the requested workspace is
                # set to that level below.
                if target_level >= Level.ADMIN and new_level < Level.ADMIN:
                    for ws_row in (
                        WorkspaceMembership._base_manager.select_for_update(
                            of=("self",)
                        )
                        .filter(
                            user=target_user,
                            workspace__organization=organization,
                        )
                        .order_by("id")
                    ):
                        if ws_row.level_or_legacy > workspace_level:
                            ws_row.level = workspace_level
                            ws_row.role = workspace_role
                            ws_row.save(update_fields=["level", "role", "updated_at"])
                # A pending invite would otherwise restore its old levels
                # when accepted. This workspace gets the new role's
                # workspace level. Leaving Admin/Owner, which listed every
                # workspace as workspace admin, also lowers the other
                # entries to that level; otherwise they are kept.
                current_ws_id = str(current_workspace.id) if current_workspace else None
                locked_invite_ids = list(locked.checked_invite_levels)
                for invite in (
                    OrganizationInvite.objects.filter(
                        pk__in=locked_invite_ids,
                        organization=organization,
                        status=InviteStatus.PENDING,
                    ).order_by("pk")
                    if locked_invite_ids
                    else ()
                ):
                    old_invite_level = invite.level or 0
                    clamp_other_entries = (
                        old_invite_level >= Level.ADMIN and new_level < Level.ADMIN
                    )
                    entries = [
                        {
                            "workspace_id": str(entry["workspace_id"]),
                            "level": (
                                min(
                                    entry.get("level", Level.WORKSPACE_VIEWER),
                                    workspace_level,
                                )
                                if clamp_other_entries
                                else entry.get("level", Level.WORKSPACE_VIEWER)
                            ),
                        }
                        for entry in invite.workspace_access or []
                        if entry.get("workspace_id")
                        and str(entry["workspace_id"]) != current_ws_id
                    ]
                    if current_ws_id:
                        entries.append(
                            {
                                "workspace_id": current_ws_id,
                                "level": workspace_level,
                            }
                        )
                    invite.level = new_level
                    invite.workspace_access = _invite_workspace_access(
                        organization=organization,
                        new_level=new_level,
                        workspace_access=entries,
                        workspace_access_provided=True,
                    )
                    invite.save(update_fields=["level", "workspace_access"])

                # If workspace context exists, also update workspace membership
                if current_workspace:
                    existing_membership = (
                        WorkspaceMembership._base_manager.select_for_update()
                        .filter(
                            workspace=current_workspace,
                            user=target_user,
                        )
                        .first()
                    )
                    if existing_membership and existing_membership.deleted:
                        # Restore the soft-deleted membership; it is
                        # active only if the target's org membership is.
                        existing_membership.deleted = False
                        existing_membership.is_active = target_is_active
                        existing_membership.role = workspace_role
                        existing_membership.level = workspace_level
                        existing_membership.invited_by = user
                        existing_membership.save()
                    elif existing_membership:
                        # Becomes active only with an active org
                        # membership; a pending invitee's row stays
                        # inactive until the invite is accepted.
                        existing_membership.role = workspace_role
                        existing_membership.level = workspace_level
                        existing_membership.is_active = target_is_active
                        existing_membership.save()
                    else:
                        # Create the workspace membership, active only
                        # if the target's org membership is.
                        create_workspace_membership(
                            workspace=current_workspace,
                            user=target_user,
                            role=workspace_role,
                            level=workspace_level,
                            is_active=target_is_active,
                            invited_by=user,
                        )

                return self._gm.success_response(
                    {
                        "message": "User organization role updated successfully",
                        "user_id": str(target_user_id),
                        "new_role": new_role,
                        "workspace_role": (
                            workspace_role.value if current_workspace else None
                        ),
                        "workspace": (
                            current_workspace.name if current_workspace else None
                        ),
                        "level": "organization",
                    }
                )
            else:
                # Update workspace-level role only
                if not current_workspace:
                    return self._gm.bad_request(
                        "Workspace context is required for workspace-level roles"
                    )

                # Below org Admin, only an admin of this workspace may change
                # its roles, as on the members endpoint, and only to a role
                # below workspace admin.
                if actor_level < Level.ADMIN and actor_ws_level < Level.WORKSPACE_ADMIN:
                    return self._gm.forbidden_response(
                        get_error_message("WS_ADMIN_REQUIRED")
                    )
                if (
                    actor_level < Level.ADMIN
                    and workspace_level >= Level.WORKSPACE_ADMIN
                ):
                    return self._gm.forbidden_response(
                        get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
                    )
                actor_effective_level = max(actor_level, actor_ws_level)

                # Change only members below you in this workspace, counting
                # the higher of their organization and workspace level, and
                # including a row that is not active yet (a pending invite).
                # Org Owners/Admins may change any workspace role.
                if actor_level < Level.ADMIN:
                    target_ws_membership = next(
                        (
                            seat
                            for seat in locked.workspace_seats
                            if seat.user_id == target_user.pk
                            and seat.workspace_id == current_workspace.id
                            and not seat.deleted
                        ),
                        None,
                    )
                    target_ws_level = (
                        target_ws_membership.level_or_legacy
                        if target_ws_membership
                        else 0
                    )
                    if max(target_level, target_ws_level) >= actor_effective_level:
                        return self._gm.forbidden_response(
                            get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                        )

                # Additional check: workspace admins cannot change other workspace admins (only org owners/admins can)
                existing_membership = (
                    WorkspaceMembership._base_manager.select_for_update()
                    .filter(
                        workspace=current_workspace,
                        user=target_user,
                    )
                    .first()
                )
                if (
                    existing_membership is not None
                    and not existing_membership.deleted
                    and existing_membership.is_active
                    and existing_membership.level_or_legacy >= Level.WORKSPACE_ADMIN
                    and new_role != OrganizationRoles.WORKSPACE_ADMIN
                    and not has_org_permission
                ):
                    return self._gm.forbidden_response(
                        "Only organization owners/admins can change workspace admin roles"
                    )

                if is_builder_level(workspace_level):
                    enforce_new_builder_seats(organization, [target_user.pk])

                if (
                    existing_membership is not None
                    and not existing_membership.deleted
                    and existing_membership.is_active
                ):
                    existing_membership.role = new_role
                    existing_membership.level = workspace_level
                    existing_membership.save()
                elif existing_membership and existing_membership.deleted:
                    # Restore the soft-deleted membership; it is active
                    # only with an active org membership (or none, for an
                    # account read from the legacy fields).
                    existing_membership.deleted = False
                    existing_membership.is_active = target_is_active
                    existing_membership.role = new_role
                    existing_membership.level = workspace_level
                    existing_membership.invited_by = user
                    existing_membership.save()
                elif existing_membership:
                    # Becomes active only with an active org membership
                    # (or none, for an account read from the legacy
                    # fields); a pending invitee's row stays inactive
                    # until the invite is accepted.
                    existing_membership.role = new_role
                    existing_membership.level = workspace_level
                    existing_membership.is_active = target_is_active
                    existing_membership.save()
                else:
                    # Create the workspace membership, active only with
                    # an active org membership (or none, for an account
                    # read from the legacy fields).
                    create_workspace_membership(
                        workspace=current_workspace,
                        user=target_user,
                        role=new_role,
                        level=workspace_level,
                        is_active=target_is_active,
                        invited_by=user,
                    )

                # A pending invite would otherwise restore its old level for
                # this workspace when accepted. Other workspaces keep theirs.
                locked_invite_ids = list(locked.checked_invite_levels)
                for invite in (
                    OrganizationInvite.objects.filter(
                        pk__in=locked_invite_ids,
                        organization=organization,
                        status=InviteStatus.PENDING,
                    ).order_by("pk")
                    if locked_invite_ids
                    else ()
                ):
                    invite.workspace_access = _merge_invite_workspace_access(
                        existing=invite.workspace_access,
                        desired=[
                            {
                                "workspace_id": str(current_workspace.id),
                                "level": workspace_level,
                            }
                        ],
                        revoke_scope={current_workspace.id},
                    )
                    invite.save(update_fields=["workspace_access"])

                return self._gm.success_response(
                    {
                        "message": "User workspace role updated successfully",
                        "user_id": str(target_user_id),
                        "new_role": new_role,
                        "workspace": current_workspace.name,
                        "level": "workspace",
                    }
                )


class ResendInviteAPIView(APIView):
    """API for resending invites with workspace context"""

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=ResendInviteSerializer,
        responses={200: ResendInviteResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        """Resend invitation email with workspace context"""
        try:
            data = request.validated_data

            user = request.user
            organization = resolve_org(request)

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            # Check permissions
            org_role = resolve_org_role(user, organization)
            if not org_role or org_role not in [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
            ]:
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            target_user_id = data["user_id"]

            target_membership = (
                OrganizationMembership.no_workspace_objects.select_related("user")
                .filter(
                    user_id=target_user_id,
                    organization=organization,
                    deleted=False,
                )
                .order_by("-is_active", "-updated_at")
                .first()
            )
            if target_membership is not None:
                target_user = target_membership.user
            else:
                candidate = User.objects.filter(id=target_user_id).first()
                if (
                    candidate is None
                    or not OrganizationInvite.pending_for(candidate)
                    .filter(organization=organization)
                    .exists()
                ):
                    return self._gm.not_found("User not found in organization")
                target_user = candidate

            # Get current workspace context
            current_workspace = get_current_workspace()
            # Validate workspace belongs to organization
            if current_workspace and current_workspace.organization != organization:
                current_workspace = None

            # Only an account still waiting on a pending invite gets a fresh
            # password and a link. A deactivated or active account, or one
            # without a pending invitation, keeps its password, gets no link,
            # and receives the usual answer.
            skip_event = invite_resend_skip_event(target_user, organization)
            if skip_event:
                logger.info(skip_event, user_id=str(target_user.id))
                return self._sent_response(target_user_id, current_workspace)

            # Refresh the matching OrganizationInvite's expiry too, so this
            # path behaves the same as InviteResendAPIView (#2437), with the
            # same resend rule, checked before anything is written.
            try:
                pending_invite = refresh_pending_invite_expiration(
                    organization, target_user.email, actor=user, user=target_user
                )
            except InviteGrantRefused as refused:
                return self._gm.forbidden_response(refused.message)
            if pending_invite is None:
                logger.info(
                    "invite_email_skipped_no_pending_invite",
                    user_id=str(target_user.id),
                )
                return self._sent_response(target_user_id, current_workspace)

            # Rotate the password under the user-first no-key row lock used by
            # sign-in token issuance, retiring any prior challenges and tokens
            # inside the same transaction. Only the account's home organization
            # does: the password also stands behind that one's earlier links,
            # and another organization renews nothing but its own invitation.
            from accounts.services.two_factor_challenge import invalidate_challenges
            from sockets.membership import revalidate_user_sockets

            with transaction.atomic():
                locked_user = (
                    User.objects.select_for_update(no_key=True)
                    .filter(pk=target_user.pk)
                    .first()
                )
                has_org_link = locked_user is not None and (
                    OrganizationMembership.no_workspace_objects.filter(
                        user=locked_user,
                        organization=organization,
                        deleted=False,
                    ).exists()
                    or OrganizationInvite.pending_for(locked_user)
                    .filter(organization=organization)
                    .exists()
                )
                if (
                    locked_user is None
                    or locked_user.is_deactivated
                    or locked_user.is_active
                    or not has_org_link
                ):
                    return self._sent_response(target_user_id, current_workspace)
                target_user = locked_user
                is_home = locked_user.organization_id == organization.pk
                if is_home:
                    invalidate_challenges(locked_user)
                    locked_user.set_unusable_password()
                    locked_user.save(update_fields=["password"])

                    refresh_ids = list(
                        AuthToken.objects.filter(
                            user=locked_user,
                            is_active=True,
                            auth_type=AuthTokenType.REFRESH.value,
                        ).values_list("id", flat=True)
                    )
                    AuthToken.objects.filter(id__in=refresh_ids).update(is_active=False)

                    access_ids = list(
                        AuthToken.objects.filter(
                            user=locked_user,
                            is_active=True,
                            auth_type=AuthTokenType.ACCESS.value,
                        ).values_list("id", flat=True)
                    )
                    AuthToken.objects.filter(id__in=access_ids).update(is_active=False)
                    revalidate_user_sockets(locked_user.pk)

            if is_home:
                cache_after_commit(
                    "invite_resend",
                    partial(invalidate_challenges, target_user),
                    *(
                        partial(cache.delete, f"refresh_token_{pk}")
                        for pk in refresh_ids
                    ),
                    *(partial(cache.delete, f"access_token_{pk}") for pk in access_ids),
                )

            # Send invitation email with workspace context
            try:
                from tfc.ee_gating import is_oss

                invite_link = build_invite_accept_link(
                    target_user, offer=pending_invite, mailbox_only=not is_oss()
                )
                uidb64, token = invite_link.rsplit("/", 2)[1:]

                email_context = {
                    "email": target_user.email,
                    "org_name": organization.display_name or organization.name,
                    "app_url": settings.APP_URL,
                    "ssl": ssl,
                    "uid": uidb64,
                    "token": token,
                }

                # Add workspace information if available
                if current_workspace:
                    shown_name = (
                        current_workspace.display_name or current_workspace.name
                    )
                    email_context["workspace_name"] = shown_name
                    email_context["subject"] = (
                        f"You are invited to join {organization.display_name or organization.name} - {shown_name} - Future AGI"
                    )
                else:
                    email_context["subject"] = (
                        f"You are invited to join {organization.display_name or organization.name} - Future AGI"
                    )

                email_helper(
                    email_context["subject"],
                    "member_invite.html",
                    email_context,
                    [target_user.email],
                )
            except Exception as e:
                # The email carries the invite link, and a mail error can quote
                # it: log the class and answer fixed text.
                logger.error(
                    "invite_resend_email_failed",
                    user_id=str(target_user.id),
                    error_type=type(e).__name__,
                )
                return self._gm.bad_request("Failed to send email")

            return self._sent_response(target_user_id, current_workspace)

        except Exception as e:
            logger.info(f"Error in resending invite: {str(e)}")
            return self._gm.bad_request("Error in resending invite")

    def _sent_response(self, target_user_id, current_workspace):
        response_data = {
            "message": "Invitation email sent successfully",
            "user_id": str(target_user_id),
        }

        # Add workspace context to response
        if current_workspace:
            response_data["workspace"] = current_workspace.name

        return self._gm.success_response(response_data)


def _effective_org_rank_level(user, organization) -> int:
    """Resolve a user's stored organization membership level (excluding
    unaccepted pending invites) using the shared organization access helper."""
    from accounts.services.organization_access import target_membership_level

    return target_membership_level(user, organization)


def _actor_outranks_target_for_org_action(actor, target, organization) -> bool:
    """Return True iff ``actor`` may manage ``target`` in ``organization``
    via the shared member-management role check."""
    from accounts.services.organization_access import can_manage_member

    return can_manage_member(actor, target, organization, include_pending_invites=True)


def _org_account_delete_refusal(actor, target, organization) -> tuple[int, str] | None:
    """Locked checks before deleting ``target``'s account from ``organization``.

    Call inside the transaction that deletes the account, before any write.
    The legacy Owner accounts are locked with both accounts in one statement
    in id order, account rows before membership rows. Then the deletion is
    refused for an inactive actor, a target no longer in ``organization``,
    the last Owner, a target the actor does not outrank, and an account that
    also belongs to another organization: the ``delete-users`` checks,
    without its linked-row check, so these routes keep clearing ``invited_by``
    and ``created_by`` on delete. Returns ``(status, message)`` on refusal.
    """
    from accounts.views.signup import _account_deletion_error

    lock_owner_accounts(organization, actor.pk, target.pk)
    if not User.objects.filter(pk=actor.pk, is_active=True).exists():
        return (403, get_error_message("UNAUTHORIZED_ACCESS"))
    if not User.objects.filter(pk=target.pk, organization=organization).exists():
        return (404, "User not found in organization")
    # Prevent deleting the last owner, counted from the membership rows
    # before anything is written.
    if is_last_active_owner(target, organization):
        return (400, "Cannot delete the last owner")
    if not _actor_outranks_target_for_org_action(actor, target, organization):
        return (403, "Only organization owners can delete another owner or admin")
    error = _account_deletion_error(actor, target, organization, check_dependents=False)
    if error == "You cannot delete a user at or above your own level.":
        return (403, error)
    if error:
        return (400, error)
    return None


def _org_delete_refusal_response(gm, refusal):
    code, message = refusal
    if code == 403:
        return gm.forbidden_response(message)
    if code == 404:
        return gm.not_found(message)
    return gm.bad_request(message)


def _retire_user_gateway_keys_in_atomic(
    target, *, report_organization=None, actor=None
) -> None:
    """Lock and mark REVOKED every active AgentccAPIKey (and any live
    deployment grants tied to those keys) belonging to ``target`` across all
    organizations before account deletion, scheduling gateway revocations on
    commit."""
    from accounts.services.gateway_key_refs import (
        revoke_member_gateway_keys_in_atomic,
    )

    kwargs = {"revoke_ordinary": True}
    if report_organization is not None:
        kwargs["report_organization"] = report_organization
    if actor is not None:
        kwargs["actor"] = actor
    revoke_member_gateway_keys_in_atomic(None, target.pk, **kwargs)


def _publish_key_revocations_on_commit(target) -> None:
    """Lock the API keys ``target`` holds or minted, in every workspace, and
    publish their revocations once the surrounding transaction commits.

    Call before deleting the account: the key rows are deleted with it, and
    collectors must drop their cached copies too.
    """
    from functools import partial

    from accounts import key_cache
    from accounts.models.user import OrgApiKey

    keys = list(
        OrgApiKey._base_manager.select_for_update()
        .filter(Q(user=target) | Q(minted_by=target))
        .order_by("pk")
        .values_list("api_key", "secret_key")
    )
    for api_key, secret_key in keys:
        transaction.on_commit(
            partial(key_cache.publish_key_revocation, api_key, secret_key)
        )


class DeleteUserAPIView(APIView):
    """API for deleting users or removing invites at both organization and workspace levels"""

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=DeleteUserSerializer,
        responses={200: DeleteUserResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        """Delete user or remove invite at organization or workspace level"""
        try:
            data = request.validated_data

            user = request.user
            organization = resolve_org(request)

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            # Check permissions
            org_role = resolve_org_role(user, organization)
            if not org_role or org_role not in [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
            ]:
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            target_user_id = data["user_id"]

            try:
                target_user = User.objects.get(
                    id=target_user_id, organization=organization
                )
            except User.DoesNotExist:
                return self._gm.not_found("User not found in organization")

            # Prevent deleting self
            if target_user == user:
                return self._gm.bad_request("Cannot delete your own account")

            # Get current workspace context
            current_workspace = get_current_workspace()
            # Validate workspace belongs to organization
            if current_workspace and current_workspace.organization != organization:
                current_workspace = None

            if current_workspace:
                # Workspace-level deletion - remove from current workspace only
                with transaction.atomic():
                    lock_account_and_membership(organization, target_user)
                    if not _actor_outranks_target_for_org_action(
                        user, target_user, organization
                    ):
                        return self._gm.forbidden_response(
                            "Only organization owners can remove another owner or admin"
                        )
                    active_rows = list(
                        WorkspaceMembership.no_workspace_objects.select_for_update(
                            of=("self",)
                        )
                        .filter(
                            user=target_user,
                            workspace__organization=organization,
                            is_active=True,
                        )
                        .order_by("pk")
                    )
                    workspace_membership = next(
                        (
                            row
                            for row in active_rows
                            if row.workspace_id == current_workspace.pk
                        ),
                        None,
                    )
                    if workspace_membership is None:
                        return self._gm.bad_request(
                            "User is not a member of the current workspace"
                        )

                    # Check if user has permission to remove this user
                    if (
                        workspace_membership.role == OrganizationRoles.WORKSPACE_ADMIN
                        and org_role != OrganizationRoles.OWNER
                    ):
                        return self._gm.forbidden_response(
                            "Only organization owners can remove workspace admins"
                        )

                    # Every active below-Admin org member keeps at least one workspace.
                    target_rank = _effective_org_rank_level(target_user, organization)
                    if target_rank < Level.ADMIN and len(active_rows) <= 1:
                        return self._gm.bad_request(
                            get_error_message("CANNOT_REMOVE_LAST_WS")
                        )

                    workspace_membership.is_active = False
                    workspace_membership.deleted = True
                    workspace_membership.save()
                    from accounts.key_cache import revoke_keys_on_commit
                    from accounts.models.user import OrgApiKey

                    revoke_keys_on_commit(
                        OrgApiKey.no_workspace_objects.filter(
                            user=target_user, workspace=current_workspace
                        ),
                        disable=False,
                    )

                    return self._gm.success_response(
                        {
                            "message": f"User removed from workspace '{current_workspace.display_name or current_workspace.name}' successfully",
                            "user_id": str(target_user_id),
                            "workspace": current_workspace.name,
                            "level": "workspace",
                        }
                    )
            else:
                # Organization-level deletion - remove from all workspaces and delete user
                with transaction.atomic():
                    refusal = _org_account_delete_refusal(
                        user, target_user, organization
                    )
                    if refusal is not None:
                        return _org_delete_refusal_response(self._gm, refusal)

                    # Clear Redis cache for immediate logout (fail closed if cache down)
                    clear_user_redis_cache(target_user_id, fail_closed=True)

                    # Remove from all workspaces
                    removed_ws_ids = list(
                        WorkspaceMembership.no_workspace_objects.filter(
                            user=target_user,
                            workspace__organization=organization,
                            is_active=True,
                        ).values_list("workspace_id", flat=True)
                    )
                    WorkspaceMembership.no_workspace_objects.filter(
                        user=target_user, workspace__organization=organization
                    ).update(is_active=False, deleted=True)
                    if removed_ws_ids:
                        from accounts.signals.membership_signals import (
                            schedule_virtual_bundle_group_resync,
                        )

                        schedule_virtual_bundle_group_resync(
                            organization.id, workspace_ids=removed_ws_ids
                        )

                    _publish_key_revocations_on_commit(target_user)
                    _retire_user_gateway_keys_in_atomic(
                        target_user,
                        report_organization=organization,
                        actor=request.user,
                    )

                    # Delete user
                    target_user.delete()

                return self._gm.success_response(
                    {
                        "message": "User deleted from organization successfully",
                        "user_id": str(target_user_id),
                        "level": "organization",
                    }
                )

        except SessionCacheUnavailableError:
            return Response(
                {
                    "status": False,
                    "result": {
                        "error": "Session cache unavailable; please try again.",
                        "error_code": "SERVICE_UNAVAILABLE",
                    },
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as e:
            logger.exception(f"Error in deleting user: {str(e)}")
            return self._gm.bad_request("Error in deleting user")


class DeactivateUserAPIView(APIView):
    """API for deactivating users (marking as inactive)"""

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=DeactivateUserSerializer,
        responses={200: DeactivateUserResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        """Deactivate user by marking is_active as False"""
        try:
            data = request.validated_data

            user = request.user
            organization = resolve_org(request)

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            # Check permissions
            org_role = resolve_org_role(user, organization)
            if not org_role or org_role not in [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
            ]:
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            target_user_id = data["user_id"]

            try:
                target_user = User.objects.get(
                    id=target_user_id, organization=organization
                )
            except User.DoesNotExist:
                return self._gm.not_found("User not found in organization")

            # Prevent deactivating self
            if target_user == user:
                return self._gm.bad_request("Cannot deactivate your own account")

            try:
                with transaction.atomic():
                    with cooperative_pg_response_writer():
                        # Lock accounts before memberships to enforce last-owner
                        # and rank checks on fresh state.
                        lock_owner_accounts(organization, user.pk, target_user.pk)
                        # Lock the account before its memberships to count active owners.
                        if is_last_active_owner(target_user, organization):
                            return self._gm.bad_request(
                                "Cannot deactivate the last owner"
                            )
                        if not _actor_outranks_target_for_org_action(
                            user, target_user, organization
                        ):
                            return self._gm.forbidden_response(
                                "Only organization owners can deactivate another owner or admin"
                            )

                        # Clear Redis cache for immediate logout in this organization
                        # without retiring sessions scoped to other organizations
                        # (fail closed if cache down).
                        clear_user_redis_cache(
                            target_user_id,
                            fail_closed=True,
                            organization_id=organization.id,
                            include_unscoped=True,
                        )

                    # Close any pending invites in this organization before updating memberships.
                    OrganizationInvite.cancel_pending_for(target_user, organization)

                    # Deactivate organization membership for this org
                    OrganizationMembership.no_workspace_objects.filter(
                        user=target_user, organization=organization
                    ).update(is_active=False, updated_at=timezone.now())
                    from mcp_server.oauth_revocation import revoke_mcp_oauth_grants

                    revoke_mcp_oauth_grants(
                        user_id=target_user.id, organization_id=organization.id
                    )

                    # Deactivate all workspace memberships for this user in this org
                    deactivated_ws_ids = list(
                        WorkspaceMembership.no_workspace_objects.filter(
                            user=target_user,
                            workspace__organization=organization,
                            is_active=True,
                        ).values_list("workspace_id", flat=True)
                    )
                    WorkspaceMembership.no_workspace_objects.filter(
                        user=target_user, workspace__organization=organization
                    ).update(is_active=False)
                    if deactivated_ws_ids:
                        from accounts.signals.membership_signals import (
                            schedule_virtual_bundle_group_resync,
                        )

                        schedule_virtual_bundle_group_resync(
                            organization.id, workspace_ids=deactivated_ws_ids
                        )

                    # Only deactivate user globally if they have no other active
                    # org memberships
                    has_other_orgs = OrganizationMembership.no_workspace_objects.filter(
                        user=target_user, is_active=True
                    ).exists()
                    from accounts.services.gateway_key_refs import (
                        revoke_member_gateway_keys_in_atomic,
                    )

                    revoke_member_gateway_keys_in_atomic(
                        organization if has_other_orgs else None,
                        target_user.id,
                        report_organization=organization,
                        actor=request.user,
                    )
                    if not has_other_orgs:
                        # Recorded as this organization's, so only it can
                        # turn the account back on.
                        target_user.deactivate_account(organization.id)
            except SessionCacheUnavailableError:
                return Response(
                    {
                        "status": False,
                        "result": {
                            "error": "Session cache unavailable; please try again.",
                            "error_code": "SERVICE_UNAVAILABLE",
                        },
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

            # The membership bulk updates above send no model signal.
            from sockets.membership import close_sockets_for_membership

            close_sockets_for_membership(target_user_id, organization.id)

            return self._gm.success_response(
                {
                    "message": "User deactivated successfully",
                    "user_id": str(target_user_id),
                    "user_email": target_user.email,
                    "user_name": target_user.name,
                }
            )

        except Exception as e:
            logger.exception(f"Error in deactivating user: {str(e)}")
            return self._gm.bad_request("Error in deactivating user")


class SwitchWorkspaceAPIView(APIView):
    """API for switching workspaces with proper validation"""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=SwitchWorkspaceSerializer,
        responses={200: SwitchWorkspaceResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        """Switch to a different workspace with proper validation"""
        try:
            data = request.validated_data

            user = request.user
            organization = resolve_org(request)

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            new_workspace_id = data["new_workspace_id"]
            if bound_key_names_other_workspace(request, new_workspace_id):
                return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)

            try:
                workspace = Workspace.objects.get(
                    id=new_workspace_id, organization=organization, is_active=True
                )
            except Workspace.DoesNotExist:
                return self._gm.not_found(
                    "Workspace not found or doesn't belong to your organization"
                )

            # Check if user has access to this workspace
            try:
                membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=workspace, user=user, is_active=True
                )
                workspace_role = membership.role
                access_type = "workspace_member"
            except WorkspaceMembership.DoesNotExist:
                if not user.has_global_workspace_access(organization):
                    return self._gm.forbidden_response(
                        "You don't have access to this workspace"
                    )
                workspace_role = OrganizationRoles.WORKSPACE_ADMIN
                access_type = "global_access"

            # Update user's config with current workspace (default too, for
            # backward compatibility), and orgWorkspaceMap so an org switch
            # remembers this workspace.
            org_workspace_map = dict((user.config or {}).get("orgWorkspaceMap", {}))
            org_workspace_map[str(organization.id)] = str(new_workspace_id)
            user.update_config(
                currentWorkspaceId=str(new_workspace_id),
                defaultWorkspaceId=str(new_workspace_id),
                orgWorkspaceMap=org_workspace_map,
            )

            return self._gm.success_response(
                {
                    "message": "Workspace switched successfully",
                    "workspace": {
                        "id": str(workspace.id),
                        "name": workspace.name,
                        "display_name": workspace.display_name,
                        "description": workspace.description,
                        "is_default": workspace.is_default,
                    },
                    "user_role": workspace_role,
                    "access_type": access_type,
                    "organization": organization.display_name or organization.name,
                }
            )

        except Exception as e:
            logger.exception(f"Error in switching workspace: {str(e)}")
            return self._gm.bad_request("Error in switching workspace")


class ManageTeamView(APIView):
    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()

    @validated_request(
        responses={200: TeamUsersResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        user = request.user
        organization = resolve_org(request)
        org_role = resolve_org_role(user, organization)
        if not org_role or org_role != OrganizationRoles.OWNER:
            return self._gm.forbidden_response(
                get_error_message("ONLY_OWNER_CAN_VIEW_TEAMS")
            )

        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        # Get workspace context if provided
        workspace_id = request.query_params.get("workspace_id")
        if bound_key_names_other_workspace(request, workspace_id):
            return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
        bound_key = _is_workspace_bound_key(request)
        if bound_key and not workspace_id:
            # A bound key reads its own workspace when it names none.
            workspace_id = str(request.org_api_key.workspace_id)
        workspace = None
        if workspace_id:
            try:
                workspace = Workspace.objects.get(
                    id=workspace_id, organization=organization, is_active=True
                )
            except Workspace.DoesNotExist:
                return self._gm.bad_request("Invalid workspace ID")

        member_id = kwargs.get("member_id")
        search_query = request.query_params.get("search_query", "")
        is_active = request.query_params.get("is_active", "true")
        if is_active == "false":
            is_active = False
        elif is_active == "true":
            is_active = True
        else:
            return self._gm.bad_request(get_error_message("INVALID_VALUE_OF_is_active"))

        page_size = clamp_page_size(request.query_params.get("page_size"), default=10)
        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except (ValueError, TypeError):
            page = 1

        # Get all organization members (primary + invited), deduplicated
        team_members_qs = User.objects.filter(
            Q(organization=organization) | Q(invited_organizations=organization),
            is_active=is_active,
        )
        if bound_key and workspace is not None:
            # Members of the key's workspace, and the organization Admins who
            # have access to it.
            in_workspace = WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace, is_active=True
            ).values("user_id")
            org_admins = OrganizationMembership.no_workspace_objects.filter(
                org_admin_q(), organization=organization, is_active=True
            ).values("user_id")
            team_members_qs = team_members_qs.filter(
                Q(id__in=in_workspace) | Q(id__in=org_admins)
            )
        org_rows = OrganizationMembership._base_manager.filter(
            user_id=OuterRef("pk"), organization=organization
        )
        live_rows = org_rows.filter(deleted=False)
        if is_active:
            # Leave out members whose membership here was removed or
            # deactivated. Kept: accounts with an active row and accounts with
            # no row at all (legacy). Invitees who have not joined yet are
            # inactive accounts, listed with is_active=false.
            team_members_qs = team_members_qs.filter(
                ~Q(Exists(org_rows)) | Q(Exists(live_rows.filter(is_active=True)))
            )
        else:
            # Leave out removed accounts (soft-deleted membership with no live
            # row) and cancelled invitees (cancelled invite with no pending
            # invite), while keeping pending never-joined invitees and
            # deactivated accounts.
            pending_invites = OrganizationInvite.no_workspace_objects.filter(
                organization=organization,
                target_email__iexact=OuterRef("email"),
                status=InviteStatus.PENDING,
            )
            cancelled_invites = OrganizationInvite.no_workspace_objects.filter(
                organization=organization,
                target_email__iexact=OuterRef("email"),
                status=InviteStatus.CANCELLED,
            )
            team_members_qs = team_members_qs.filter(
                ~Q(Exists(org_rows)) | Q(Exists(live_rows))
            ).exclude(Q(Exists(cancelled_invites)) & ~Q(Exists(pending_invites)))
        if search_query:
            team_members_qs = team_members_qs.filter(
                Q(name__icontains=search_query) | Q(email__icontains=search_query)
            )
        if member_id:
            team_members_qs = team_members_qs.filter(id=member_id)
        team_members_qs = team_members_qs.distinct()

        total_count = team_members_qs.count()
        if member_id and total_count == 0:
            return self._gm.not_found("Member not found in organization")

        # Apply pagination
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        team_members = list(team_members_qs[start_idx:end_idx])

        serializer = UserSerializer(team_members, many=True)
        user_data = serializer.data

        for user in user_data:
            timestamp = user["created_at"]
            dt = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%fZ")
            date_str = dt.strftime("%Y-%m-%d")
            user["created_at"] = date_str

            # Add status information
            user_obj = next((m for m in team_members if str(m.id) == user["id"]), None)
            if user_obj:
                # Determine user status

                if (
                    user_obj.invited_by and not user_obj.is_active
                ) or _has_pending_invite(organization, user_obj.id):
                    user["status"] = "Request Pending"
                elif not user_obj.is_active:
                    user["status"] = "Inactive"
                elif user_obj.organization:
                    user["status"] = "Active"
                elif user_obj.invited_organizations.exists():
                    # Check if any invitation is still active
                    try:
                        active_invitations = OrganizationMembership.objects.filter(
                            user=user_obj, organization=organization, is_active=True
                        )
                        if active_invitations.exists():
                            user["status"] = "Request Pending"
                        else:
                            user["status"] = "Request Expired"
                    except Exception:
                        user["status"] = "Request Expired"
                else:
                    user["status"] = "Active"

                # Add membership type information
                resolved_org_role = user_obj.get_organization_role(organization)
                if user_obj.organization == organization:
                    user["membership_type"] = "primary"
                    # Return org role when set, else fall back to workspace role
                    if resolved_org_role:
                        user["role"] = resolved_org_role
                    elif workspace:
                        # Try to get workspace role
                        try:
                            ws_membership = (
                                WorkspaceMembership.no_workspace_objects.get(
                                    workspace=workspace, user=user_obj, is_active=True
                                )
                            )
                            user["role"] = ws_membership.role
                        except WorkspaceMembership.DoesNotExist:
                            user["role"] = None
                    else:
                        user["role"] = None
                else:
                    user["membership_type"] = "invited"
                    user["role"] = resolved_org_role or "Unknown"

                # Keep organization_role scoped to this organization rather than
                # leaking the member's legacy home-organization role text.
                user["organization_role"] = user.get("role")

                # Add workspace membership information
                if workspace:
                    try:
                        workspace_membership = (
                            WorkspaceMembership.no_workspace_objects.get(
                                workspace=workspace, user=user_obj, is_active=True
                            )
                        )
                        user["workspace_role"] = workspace_membership.role
                        user["workspace_member"] = True
                    except WorkspaceMembership.DoesNotExist:
                        user["workspace_role"] = None
                        user["workspace_member"] = False
                else:
                    # Show all workspaces the user is a member of
                    user["workspaces"] = []
                    for (
                        ws_membership
                    ) in WorkspaceMembership.no_workspace_objects.filter(
                        user=user_obj,
                        workspace__organization=organization,
                        is_active=True,
                    ):
                        user["workspaces"].append(
                            {
                                "id": str(ws_membership.workspace.id),
                                "name": ws_membership.workspace.name,
                                "role": ws_membership.role,
                            }
                        )

        response = {}
        response["org_name"] = organization.display_name or organization.name
        response["is_new"] = bool(organization.is_new)
        if workspace:
            response["workspace_name"] = workspace.name
        response["results"] = user_data
        response["total"] = total_count

        return self._gm.success_response(response)

    @validated_request(
        request_serializer=TeamCreateRequestSerializer,
        responses={
            201: TeamCreateResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
            400: TeamCreateErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_data
            user = request.user
            organization = resolve_org(request)
            org_role = resolve_org_role(user, organization)
            if not org_role or org_role != OrganizationRoles.OWNER:
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            if not organization:
                return self._gm.bad_request(
                    get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
                )

            if kwargs.get("member_id"):
                return self._gm.bad_request(
                    "Member-specific team create is not supported. Use /accounts/team/users/."
                )

            # Handle organization name update
            org_display_name = validated_data.get("org_name")
            if org_display_name:
                organization.name = org_display_name
                organization.display_name = org_display_name
                # Subscription tracking requires ee — skip the lookup and report
                # the org as unmanaged when absent.
                if OrganizationSubscription is not None:
                    try:
                        subscription = OrganizationSubscription.objects.get(
                            organization=organization
                        ).get_subscription_name()
                    except OrganizationSubscription.DoesNotExist:
                        subscription = SubscriptionTierChoices.FREE.value
                else:
                    subscription = None
                mixpanel_tracker.update_org_details(
                    org_id=str(organization.id),
                    org_name=org_display_name,
                    subscription=subscription,
                    user_id=user.id,
                )
            organization.is_new = False
            update_fields = ["is_new", "display_name"]
            if org_display_name:
                update_fields.append("name")
            # Column-scoped so a stale instance cannot re-gate a released org.
            organization.save(update_fields=update_fields)

            # Handle workspace creation/management
            workspace_data = validated_data.get("workspace", {})
            workspace = None
            if workspace_data:
                workspace_name = workspace_data.get("name")
                workspace_display_name = workspace_data.get(
                    "display_name", workspace_name
                )
                workspace_description = workspace_data.get("description", "")

                if workspace_name:
                    # Check if workspace already exists, by the name it was
                    # created with or else by the one a rename gave it, which
                    # is the one people see.
                    rows = Workspace.objects.filter(organization=organization)
                    workspace = (
                        rows.filter(name=workspace_name).first()
                        or rows.filter(is_active=True, display_name=workspace_name)
                        .order_by("created_at")
                        .first()
                    )
                    if workspace:
                        # Update existing workspace. Looking it up by its old
                        # name does not take back a rename.
                        if workspace_data.get("display_name"):
                            workspace.display_name = workspace_display_name
                        if "description" in workspace_data:
                            workspace.description = workspace_description
                        workspace.save()
                    else:
                        with transaction.atomic():
                            # Refuse past the plan / contract workspace
                            # limit (Cloud only); holds the org row lock.
                            enforce_workspace_plan_limit(organization)

                            # Create new workspace
                            workspace = Workspace.objects.create(
                                name=workspace_name,
                                display_name=workspace_display_name,
                                description=workspace_description,
                                organization=organization,
                                created_by=user,
                            )

                            # Add organization owner to workspace with admin role
                            create_workspace_membership(
                                workspace=workspace,
                                user=user,
                                role=OrganizationRoles.WORKSPACE_ADMIN,
                                invited_by=user,
                            )

            # If no specific workspace, use default workspace
            if not workspace:
                try:
                    workspace = Workspace.objects.get(
                        organization=organization, is_default=True, is_active=True
                    )
                except Workspace.DoesNotExist:
                    # Create default workspace if it doesn't exist
                    workspace = Workspace.objects.create(
                        name="default",
                        display_name="Default Workspace",
                        description="Default workspace for the organization",
                        organization=organization,
                        is_default=True,
                        created_by=user,
                    )

                    # Add organization owner to default workspace
                    create_workspace_membership(
                        workspace=workspace,
                        user=user,
                        role=OrganizationRoles.WORKSPACE_ADMIN,
                        invited_by=user,
                    )

            members_data = validated_data.get("members", [])
            if not isinstance(members_data, list):
                return self._gm.bad_request(get_error_message("INVALID_DATA_TYPE"))

            created_members = []
            errors = []

            # Define organization-level and workspace-level roles
            organization_level_roles = [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
                OrganizationRoles.MEMBER,
                OrganizationRoles.MEMBER_VIEW_ONLY,
            ]
            workspace_level_roles = [
                OrganizationRoles.WORKSPACE_ADMIN,
                OrganizationRoles.WORKSPACE_MEMBER,
                OrganizationRoles.WORKSPACE_VIEWER,
            ]

            eligible_members = []
            seen_emails = set()

            for index, raw_member_data in enumerate(members_data):
                member_data = dict(raw_member_data)
                serializer = CreateMemberSerializer(data=member_data)

                if not serializer.is_valid():
                    errors.append(
                        {
                            "index": index,
                            "email": member_data.get("email"),
                            "error": parse_serialized_errors(serializer),
                        }
                    )
                    continue

                raw_member_email = member_data["email"].strip()
                member_data["email"] = raw_member_email.lower()

                role = member_data.get("role") or member_data.get("organization_role")
                if not role:
                    errors.append(
                        {
                            "index": index,
                            "email": member_data.get("email"),
                            "error": "Role is required. Must be either an organization-level role or workspace-level role",
                        }
                    )
                    continue

                if (
                    role not in organization_level_roles
                    and role not in workspace_level_roles
                ):
                    errors.append(
                        {
                            "index": index,
                            "email": member_data.get("email"),
                            "error": f"Invalid role. Must be either an organization-level role ({', '.join([r.value for r in organization_level_roles])}) or a workspace-level role ({', '.join([r.value for r in workspace_level_roles])})",
                        }
                    )
                    continue

                if role in organization_level_roles:
                    org_role = role
                    workspace_role = RoleMapping.get_workspace_role(role)
                else:
                    org_role = None
                    workspace_role = role

                if member_data["email"] in seen_emails:
                    errors.append(
                        {
                            "index": index,
                            "email": member_data["email"],
                            "error": get_error_message("EMAIL_ALREADY_EXIST"),
                        }
                    )
                    continue

                from accounts.services.invite_identity import (
                    InviteAddressRefused,
                    resolve_invite_account,
                )

                try:
                    resolved_account = resolve_invite_account(
                        raw_member_email, allow_new=True
                    )
                except InviteAddressRefused:
                    errors.append(
                        {
                            "index": index,
                            "email": raw_member_email,
                            "error": get_error_message("CANNOT_INVITE_ADDRESS"),
                        }
                    )
                    continue

                if resolved_account is not None:
                    if resolved_account.organization_id == organization.pk:
                        errors.append(
                            {
                                "index": index,
                                "email": member_data["email"],
                                "error": "User is already a member of this organization",
                            }
                        )
                        continue
                    errors.append(
                        {
                            "index": index,
                            "email": member_data["email"],
                            "error": get_error_message("USER_ALREADY_EXISTS"),
                        }
                    )
                    continue

                seen_emails.add(member_data["email"])
                eligible_members.append((index, member_data, org_role, workspace_role))

            # Refuse the whole batch before metering, accounts and emails, so
            # the owner hears about the limit instead of the invited people.
            enforce_new_builder_seats(
                organization,
                [
                    None
                    for _, _, _, workspace_role in eligible_members
                    if is_builder_role_string(workspace_role)
                ],
            )

            if eligible_members:
                org_user_ids = OrganizationMembership.no_workspace_objects.filter(
                    organization=organization, is_active=True
                ).values_list("user_id", flat=True)
                user_count = User.objects.filter(id__in=org_user_ids).count()
                logger.info(
                    "member_count: %s user_count: %s",
                    len(eligible_members),
                    user_count,
                )
                # Resource limit / billing requires ee — skip the deduction and
                # treat as always-allowed when absent.
                if log_and_deduct_cost_for_resource_request is not None:
                    call_log_row = log_and_deduct_cost_for_resource_request(
                        organization,
                        APICallTypeChoices.USER_ADD.value,
                        config={
                            "user_count": user_count,
                            "extra_users": len(eligible_members),
                        },
                        workspace=workspace,
                    )
                else:
                    call_log_row = None
                if log_and_deduct_cost_for_resource_request is not None and (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    config = (
                        json.loads(call_log_row.config)
                        if call_log_row is not None and call_log_row.config
                        else {}
                    )
                    sub_name = config.get("subscription_name")
                    tier = SubscriptionTierChoices(sub_name) if sub_name else sub_name
                    return self._gm.too_many_requests(
                        {
                            "errors": [
                                {
                                    "error": get_error_message(
                                        "MEMBER_LIMIT_REACHED"
                                    ).format(
                                        tier,
                                        config.get("limit"),
                                    )
                                }
                            ]
                        }
                    )

            for index, member_data, org_role, workspace_role in eligible_members:
                try:
                    # Keep the member, membership and accept-invite record
                    # together. Email failure must not roll back these records.
                    with transaction.atomic():
                        # Checked again under the organization lock: another
                        # request may have taken the seat since the batch check.
                        if is_builder_role_string(workspace_role):
                            enforce_new_builder_seats(organization, [None])
                        new_member = User.objects.create(
                            email=member_data["email"],
                            name=member_data["name"],
                            organization=organization,
                            organization_role=org_role,  # None for workspace-level roles
                            is_active=False,
                            invited_by=request.user,
                        )
                        new_member.set_unusable_password()
                        new_member.save()

                        # Add user to workspace with determined workspace role
                        self._add_user_to_workspace(
                            new_member,
                            workspace,
                            workspace_role,
                            request.user,
                        )

                        persist_pending_org_invite(
                            organization=organization,
                            target_email=member_data["email"],
                            org_role=org_role,
                            workspace_role=workspace_role,
                            workspaces=[workspace],
                            invited_by=request.user,
                            accepted_by=new_member,
                        )

                    member_response = UserSerializer(new_member).data
                    try:
                        token = invite_token_generator.make_token(new_member)
                        uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
                        email_helper(
                            f"You are invited by {organization.display_name if organization.display_name else organization.name} - Future AGI",
                            "member_invite.html",
                            {
                                "email": member_data["email"],
                                "uid": str(uidb64),
                                "token": token,
                                "workspace_name": workspace.display_name
                                or workspace.name,
                                "app_url": settings.APP_URL,
                                "ssl": ssl,
                            },
                            [member_data["email"]],
                        )
                    except Exception:
                        # Mail exceptions can contain credentials or invite links.
                        logger.warning(
                            "invite_email_failed",
                            user_id=str(new_member.id),
                        )
                        member_response["invite_email_warning"] = (
                            "Member added, but the invitation email could not be sent. "
                            "Open Members to resend the invite or copy an invite link "
                            "if available."
                        )
                    created_members.append(member_response)

                except FeatureUnavailable as refusal:
                    errors.append(
                        {
                            "index": index,
                            "email": member_data["email"],
                            "error": str(refusal.detail),
                        }
                    )
                except IntegrityError:
                    errors.append(
                        {
                            "index": index,
                            "email": member_data.get("email"),
                            "error": get_error_message("EMAIL_ALREADY_EXIST"),
                        }
                    )

            response_data = {
                "created_members": created_members,
                "workspace": {
                    "id": str(workspace.id),
                    "name": workspace.name,
                    "display_name": workspace.display_name,
                },
            }

            properties = get_mixpanel_properties(
                user=request.user, mode=MixpanelModes.EMAIL.value
            )
            track_mixpanel_event(MixpanelEvents.SET_UP_ORG.value, properties)

            if errors:
                response_data["message"] = (
                    "Some members could not be added. Correct the errors and try again."
                )
                response_data["errors"] = errors
                return self._gm.bad_request(response_data)

            return self._gm.create_response(response_data)
        except FeatureUnavailable:
            # Plan / contract limit refusal: surface the 402 with its upgrade CTA.
            raise
        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in managing users: {str(e)}")
            return self._gm.bad_request("Error in managing users")

    def _add_user_to_workspace(self, user, workspace, role, invited_by):
        """Helper method to add user to workspace"""
        try:
            from accounts.services.workspace_membership import workspace_role_and_level

            ws_role, ws_level = workspace_role_and_level(role)

            # Check if user is already a member of this workspace
            existing_membership = WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace, user=user, is_active=True
            ).first()

            if existing_membership:
                # Update existing membership role and level together
                if (
                    existing_membership.role != ws_role
                    or existing_membership.level != ws_level
                ):
                    existing_membership.role = ws_role
                    existing_membership.level = ws_level
                    existing_membership.save()
            else:
                # Check if there's a soft-deleted membership that we should reactivate
                existing_deleted_membership = WorkspaceMembership.all_objects.filter(
                    workspace=workspace,
                    user=user,
                    deleted=True,
                ).first()

                if existing_deleted_membership:
                    # Reactivate the soft-deleted membership with matching role and level
                    existing_deleted_membership.deleted = False
                    existing_deleted_membership.is_active = True
                    existing_deleted_membership.role = ws_role
                    existing_deleted_membership.level = ws_level
                    existing_deleted_membership.invited_by = invited_by
                    existing_deleted_membership.save()
                    from accounts.models.audit_log import AuditAction, AuditScope
                    from tfc.utils.audit import log_audit

                    log_audit(
                        organization=workspace.organization,
                        action=AuditAction.WS_MEMBER_REACTIVATED,
                        scope=AuditScope.WORKSPACE,
                        target_id=user.id,
                        changes={
                            "workspace_id": str(workspace.id),
                            "role": role,
                        },
                        actor=invited_by,
                    )
                else:
                    # Create new workspace membership
                    create_workspace_membership(
                        workspace=workspace,
                        user=user,
                        role=role,
                        invited_by=invited_by,
                        is_active=True,
                    )
                    from accounts.models.audit_log import AuditAction, AuditScope
                    from tfc.utils.audit import log_audit

                    log_audit(
                        organization=workspace.organization,
                        action=AuditAction.WS_MEMBER_ADDED,
                        scope=AuditScope.WORKSPACE,
                        target_id=user.id,
                        changes={
                            "workspace_id": str(workspace.id),
                            "role": role,
                        },
                        actor=invited_by,
                    )
        except Exception as e:
            logger.error(
                "workspace_member_add_failed",
                user_id=str(user.id),
                workspace_id=str(workspace.id),
                error_type=type(e).__name__,
            )
            raise

    @validated_request(
        responses={200: TeamRemoveResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def delete(self, request, member_id=None, *args, **kwargs):
        user = request.user
        organization = resolve_org(request)
        org_role = resolve_org_role(user, organization)
        if not org_role or org_role != OrganizationRoles.OWNER:
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        if not member_id:
            return self._gm.bad_request(get_error_message("MEMBER_ID_NOT_MENTIONED"))

        # Get optional workspace_id from query params
        workspace_id = request.query_params.get("workspace_id")
        if bound_key_names_other_workspace(request, workspace_id):
            return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
        workspace = None
        if workspace_id:
            try:
                workspace = Workspace.objects.get(
                    id=workspace_id, organization=organization, is_active=True
                )
            except Workspace.DoesNotExist:
                return self._gm.bad_request("Invalid workspace ID")

        # Check if member is a primary member or invited member
        member = get_object_or_404(User, id=member_id)

        if member == user:
            return self._gm.bad_request(get_error_message("USER_CANNOT_REMOVE_ORG"))

        # Check if member belongs to this organization
        if member.organization == organization:
            # Primary member - remove from organization (this will delete the user entirely)
            if workspace:
                # Remove from specific workspace only
                with transaction.atomic():
                    lock_account_and_membership(organization, member)
                    active_rows = list(
                        WorkspaceMembership.no_workspace_objects.select_for_update(
                            of=("self",)
                        )
                        .filter(
                            user=member,
                            workspace__organization=organization,
                            is_active=True,
                        )
                        .order_by("pk")
                    )
                    workspace_membership = next(
                        (
                            row
                            for row in active_rows
                            if row.workspace_id == workspace.pk
                        ),
                        None,
                    )
                    if workspace_membership is None:
                        return self._gm.bad_request(
                            f"Member is not part of workspace '{workspace.display_name or workspace.name}'"
                        )
                    target_rank = _effective_org_rank_level(member, organization)
                    if target_rank < Level.ADMIN and len(active_rows) <= 1:
                        return self._gm.bad_request(
                            get_error_message("CANNOT_REMOVE_LAST_WS")
                        )
                    workspace_membership.is_active = False
                    workspace_membership.save()
                    from accounts.key_cache import revoke_keys_on_commit
                    from accounts.models.user import OrgApiKey

                    revoke_keys_on_commit(
                        OrgApiKey.no_workspace_objects.filter(
                            user=member, workspace=workspace
                        ),
                        disable=True,
                    )
                return self._gm.success_response(
                    {
                        "message": f"Member removed from workspace '{workspace.display_name or workspace.name}' successfully.",
                        "removed_from": "workspace_only",
                    }
                )
            else:
                # Remove from all workspaces and organization (full removal)
                try:
                    with transaction.atomic():
                        # Account rows before membership rows, in canonical order.
                        refusal = _org_account_delete_refusal(
                            user, member, organization
                        )
                        if refusal is not None:
                            return _org_delete_refusal_response(self._gm, refusal)
                        removed_ws_ids = list(
                            WorkspaceMembership.no_workspace_objects.filter(
                                user=member,
                                workspace__organization=organization,
                                is_active=True,
                            ).values_list("workspace_id", flat=True)
                        )
                        WorkspaceMembership.no_workspace_objects.filter(
                            user=member, workspace__organization=organization
                        ).update(is_active=False)
                        if removed_ws_ids:
                            from accounts.signals.membership_signals import (
                                schedule_virtual_bundle_group_resync,
                            )

                            schedule_virtual_bundle_group_resync(
                                organization.id, workspace_ids=removed_ws_ids
                            )
                        revoke_user_sessions_in_atomic(member.id)
                        transaction.on_commit(lambda: clear_user_redis_cache(member.id))
                        _publish_key_revocations_on_commit(member)
                        _retire_user_gateway_keys_in_atomic(
                            member,
                            report_organization=organization,
                            actor=request.user,
                        )
                        member.delete()
                except (ProtectedError, RestrictedError):
                    return self._gm.bad_request(
                        "This member's records must be kept. Deactivate the member instead."
                    )
                except SessionCacheUnavailableError:
                    return Response(
                        {
                            "status": False,
                            "result": {
                                "error": "Session cache unavailable; please try again.",
                                "error_code": "SERVICE_UNAVAILABLE",
                            },
                        },
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )

                return self._gm.success_response(
                    {
                        "message": "Member removed from all workspaces and organization successfully.",
                        "removed_from": "all_workspaces_and_organization",
                    }
                )

        elif member.invited_organizations.filter(id=organization.id).exists():
            # Invited member - remove from organization membership
            if workspace:
                # Remove from specific workspace only
                with transaction.atomic():
                    locked_membership = lock_account_and_membership(
                        organization, member
                    )
                    if locked_membership is None or not locked_membership.is_active:
                        return self._gm.bad_request("Member not found in organization")
                    active_rows = list(
                        WorkspaceMembership.no_workspace_objects.select_for_update(
                            of=("self",)
                        )
                        .filter(
                            user=member,
                            workspace__organization=organization,
                            is_active=True,
                        )
                        .order_by("pk")
                    )
                    workspace_membership = next(
                        (
                            row
                            for row in active_rows
                            if row.workspace_id == workspace.pk
                        ),
                        None,
                    )
                    if workspace_membership is None:
                        return self._gm.bad_request(
                            f"Invited member is not part of workspace '{workspace.display_name or workspace.name}'"
                        )
                    if (
                        locked_membership.level_or_legacy < Level.ADMIN
                        and len(active_rows) <= 1
                    ):
                        return self._gm.bad_request(
                            get_error_message("CANNOT_REMOVE_LAST_WS")
                        )
                    workspace_membership.is_active = False
                    workspace_membership.save()
                    from accounts.key_cache import revoke_keys_on_commit
                    from accounts.models.user import OrgApiKey

                    revoke_keys_on_commit(
                        OrgApiKey.no_workspace_objects.filter(
                            user=member, workspace=workspace
                        ),
                        disable=True,
                    )
                return self._gm.success_response(
                    {
                        "message": f"Invited member removed from workspace '{workspace.display_name or workspace.name}' successfully.",
                        "removed_from": "workspace_only",
                    }
                )
            else:
                # Remove from all workspaces and organization invitation
                try:
                    with transaction.atomic():
                        # Lock account row before membership rows in canonical order.
                        locked_membership = lock_account_and_membership(
                            organization, member
                        )
                        if locked_membership is None or not locked_membership.is_active:
                            return self._gm.bad_request(
                                "Member not found in organization"
                            )
                        removed_ws_ids = list(
                            WorkspaceMembership.no_workspace_objects.filter(
                                user=member,
                                workspace__organization=organization,
                                is_active=True,
                            ).values_list("workspace_id", flat=True)
                        )
                        WorkspaceMembership.no_workspace_objects.filter(
                            user=member, workspace__organization=organization
                        ).update(is_active=False)
                        if removed_ws_ids:
                            from accounts.signals.membership_signals import (
                                schedule_virtual_bundle_group_resync,
                            )

                            schedule_virtual_bundle_group_resync(
                                organization.id, workspace_ids=removed_ws_ids
                            )
                        from functools import partial

                        from accounts.key_cache import publish_key_revocation
                        from accounts.models.user import OrgApiKey
                        from accounts.services.gateway_key_refs import (
                            revoke_member_gateway_keys_in_atomic,
                            revoke_member_mcp_oauth_grants,
                        )

                        revoke_user_sessions_in_atomic(
                            member.id,
                            organization_id=organization.id,
                            include_unscoped=True,
                        )
                        transaction.on_commit(
                            partial(
                                clear_user_redis_cache,
                                member.id,
                                organization_id=organization.id,
                                include_unscoped=True,
                            )
                        )
                        for (
                            api_key,
                            secret_key,
                        ) in OrgApiKey.no_workspace_objects.filter(
                            user_id=member.id,
                            organization=organization,
                        ).values_list("api_key", "secret_key"):
                            if api_key:
                                transaction.on_commit(
                                    partial(publish_key_revocation, api_key, secret_key)
                                )
                        revoke_member_gateway_keys_in_atomic(
                            organization, member.id, actor=request.user
                        )
                        revoke_member_mcp_oauth_grants(
                            member.id, organization_id=organization.id
                        )
                        locked_membership.delete()
                except SessionCacheUnavailableError:
                    return Response(
                        {
                            "status": False,
                            "result": {
                                "error": "Session cache unavailable; please try again.",
                                "error_code": "SERVICE_UNAVAILABLE",
                            },
                        },
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
                return self._gm.success_response(
                    {
                        "message": "Invited member removed from all workspaces and organization successfully.",
                        "removed_from": "all_workspaces_and_organization",
                    }
                )
        else:
            return self._gm.bad_request("Member not found in organization")
