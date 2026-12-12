import json
import re
import traceback
from datetime import datetime

import structlog
from django.core.cache import cache
from django.db import IntegrityError, transaction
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
from django.db.models.functions import Coalesce, Greatest
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import allows_no_workspace
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import (
    OrganizationRoles,
    Workspace,
    WorkspaceMembership,
    seat_admits_workspace_admin,
)
from accounts.permissions import RefuseOrgApiKeyChanges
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
from accounts.services.auth_cache import revoke_cached_access_token
from accounts.services.hard_erase_issuance_entry import request_issuance_entry
from accounts.services.identity_issuance import create_person, issue_membership
from accounts.services.invitation_links import make_invitation_token, pending_invitation
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    _enforce_not_last_owner,
    _has_pending_invite,
    _invite_workspace_access,
    _merge_invite_workspace_access,
    lock_owner_accounts,
    write_org_level,
)
from accounts.services.offboarding import (
    actor_outranks,
    actor_outranks_in_workspace,
    holds_workspace_admin_seat,
    offboard_organization_member,
    organization_level,
    workspace_rank,
)
from accounts.services.selection_preferences import save_switch_preferences
from accounts.services.team_members import (
    active_owner_count,
    readmit_retained_member,
    team_members_for_organization,
)
from accounts.services.workspace_landing import resolve_user_workspace
from accounts.services.workspace_membership import (
    create_workspace_membership,
    resolve_org_membership,
)
from accounts.utils import (
    generate_password,
    persist_pending_org_invite,
    refresh_pending_invite_expiration,
    resolve_org,
    resolve_org_role,
    workspace_invite_has_deactivated_account,
)
from analytics.utils import (
    MixpanelEvents,
    MixpanelModes,
    get_mixpanel_properties,
    mixpanel_tracker,
    track_mixpanel_event,
)
from common.utils.page_limits import enforce_page_size, page_bounds
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.constants.levels import Level
from tfc.constants.roles import RoleMapping
from tfc.middleware.workspace_context import get_current_workspace
from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    bound_key_names_other_workspace,
)
from tfc.permissions.utils import can_invite_at_level
from tfc.settings import settings
from tfc.settings.settings import ssl
from tfc.utils.api_contracts import validated_request
from tfc.utils.email import email_helper
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tfc.utils.parse_errors import parse_serialized_errors
from tfc.utils.tenant_scope import counts_as_member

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


def clear_user_redis_cache(user_id):
    """
    Clear all Redis cache entries for a user (access tokens and refresh tokens)
    This ensures immediate logout when user is deleted or deactivated
    """
    try:
        # Get all active tokens for the user
        user_tokens = AuthToken.objects.filter(user_id=user_id, is_active=True)

        # Clear access token cache entries
        for token in user_tokens.filter(auth_type=AuthTokenType.ACCESS.value):
            revoke_cached_access_token(str(token.id), cache_backend=cache)
            logger.info("Cleared access token cache", token_id=str(token.id))

        # Clear refresh token cache entries
        for token in user_tokens.filter(auth_type=AuthTokenType.REFRESH.value):
            cache_key = f"refresh_token_{str(token.id)}"
            cache.delete(cache_key)
            logger.info(f"Cleared refresh token cache: {cache_key}")

        # Clear any other potential user-related cache entries
        # This is a safety measure to catch any other cached user data
        try:
            # Clear any user-specific cache keys that might exist
            user_cache_patterns = [
                f"user_{user_id}",
                f"user_profile_{user_id}",
                f"user_org_{user_id}",
                f"user_workspace_{user_id}",
            ]
            for pattern in user_cache_patterns:
                cache.delete(pattern)
                logger.info(f"Cleared potential user cache: {pattern}")
        except Exception as cache_error:
            logger.warning(
                f"Error clearing additional user cache patterns: {str(cache_error)}"
            )

        # Deactivate all tokens in database
        user_tokens.update(is_active=False)

        logger.info(f"Cleared Redis cache for user {user_id}")
        return True

    except Exception as e:  # noqa: BLE001 - best-effort cleanup
        logger.error(f"Error clearing Redis cache for user {user_id}: {str(e)}")
        return False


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

            # Check if user has global workspace access (Owner, Admin roles)
            if user.has_global_workspace_access(organization):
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
            from tfc.constants.levels import Level

            org_membership = OrganizationMembership.objects.filter(
                user=user, organization=organization, is_active=True
            ).first()
            org_level = org_membership.level_or_legacy if org_membership else 0
            ws_memberships = {
                str(wm.workspace_id): wm
                for wm in WorkspaceMembership.no_workspace_objects.filter(
                    user=user,
                    workspace__in=[w["id"] for w in data],
                    is_active=True,
                )
            }

            if org_level and org_level >= Level.ADMIN:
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

        except APIException:
            raise
        except Exception as e:
            logger.exception(f"Error while fetching workspace list: {str(e)}")
            return self._gm.bad_request("Error while fetching workspace list")


class WorkspaceInviteAPIView(APIView):
    """API for inviting users to workspaces"""

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=WorkspaceInviteSerializer,
        responses={200: WorkspaceInviteResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @transaction.atomic
    @request_issuance_entry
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

            # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN for all target workspaces
            org_role = resolve_org_role(user, organization)
            has_org_permission = org_role and org_role in [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
            ]

            # The actor's standing in each target workspace: an organization
            # Admin or Owner by that role, anyone else by its own seat there,
            # at the lower of the seat's stored level and its role text. Below
            # organization Admin, the actor must administer every target.
            seat_ranks = [workspace_rank(org_role, user, ws) for ws in workspaces]
            has_workspace_permission = not has_org_permission and all(
                holds_workspace_admin_seat(user, ws) for ws in workspaces
            )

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

            # No seat is granted above the actor's own standing in its workspace.
            granted_level = Level.STRING_TO_LEVEL[workspace_role]
            if not all(can_invite_at_level(rank, granted_level) for rank in seat_ranks):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            # Before any write: re-inviting someone already here may restore
            # their membership or change a seat only when the actor outranks them.
            for email in emails:
                existing = User.objects.filter(
                    email=email.lower(), organization=organization
                ).first()
                if existing is not None and not self._may_reinvite(
                    user, org_role, existing, organization, workspaces, workspace_role
                ):
                    return self._gm.forbidden_response(
                        get_error_message("UNAUTHORIZED_ACCESS")
                    )

            if workspace_invite_has_deactivated_account(emails):
                return self._gm.bad_request(get_error_message("CANNOT_INVITE_ADDRESS"))

            results = []
            errors = []

            for email in emails:
                email = email.lower()

                # Check if user exists in organization
                try:
                    target_user = User.objects.get(
                        email=email, organization=organization
                    )

                    # Reactivate org membership if it was deactivated
                    # (e.g. user was deactivated then re-invited).
                    # Without this, login returns requires_org_setup=True.
                    org_mem = OrganizationMembership.all_objects.filter(
                        user=target_user, organization=organization
                    ).first()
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
                    for workspace in workspaces:
                        # Check if there's a soft-deleted membership that we should reactivate
                        existing_deleted_membership = (
                            WorkspaceMembership.all_objects.filter(
                                workspace=workspace,
                                user=target_user,
                                deleted=True,
                            ).first()
                        )

                        if existing_deleted_membership:
                            # Reactivate the soft-deleted membership
                            existing_deleted_membership.deleted = False
                            existing_deleted_membership.is_active = True
                            existing_deleted_membership.role = workspace_role
                            existing_deleted_membership.level = Level.STRING_TO_LEVEL[
                                workspace_role
                            ]
                            existing_deleted_membership.invited_by = user
                            existing_deleted_membership.save()
                            created = False
                            membership = existing_deleted_membership
                        else:
                            # No soft-deleted membership exists, create or get existing active one
                            membership, created = issue_membership(
                                WorkspaceMembership.no_workspace_objects,
                                "get_or_create",
                                workspace=workspace,
                                user=target_user,
                                defaults={
                                    "role": workspace_role,
                                    "invited_by": user,
                                    "is_active": True,
                                    "organization_membership": (
                                        resolve_org_membership(
                                            target_user, workspace.organization
                                        )
                                    ),
                                },
                            )

                            if not created:
                                # Update existing membership; the stored level
                                # follows the role.
                                membership.role = workspace_role
                                membership.level = Level.STRING_TO_LEVEL[workspace_role]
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

                except User.DoesNotExist:
                    # User doesn't exist in organization
                    # Check if user exists in another organization
                    user_in_other_org = (
                        User.objects.filter(email=email, is_active=True)
                        .exclude(organization=organization)
                        .first()
                    )

                    if user_in_other_org:
                        return self._gm.bad_request(
                            "User already exists in another organization"
                        )
                    else:
                        # Create new user for this organization
                        try:
                            # Extract name from email (username part)
                            username = email.split("@")[0]
                            # Remove numbers and special characters, capitalize first letter of each word
                            name = re.sub(r"[0-9._-]+", " ", username)
                            name = " ".join(word.capitalize() for word in name.split())

                            # Generate password for new user
                            password = generate_password()

                            # Determine organization role
                            if role in organization_level_roles:
                                # Role is organization-level, use it for org role
                                org_role = role
                            else:
                                # Role is workspace-level, don't set organization role
                                # User will only have workspace-level access
                                org_role = None

                            # Create new user
                            new_member = create_person(
                                email=email,
                                name=name,
                                organization=organization,
                                organization_role=org_role,
                                is_active=False,  # User needs to activate account
                                invited_by=user,
                                config={},
                            )

                            # Set password
                            new_member.set_password(password)
                            new_member.save()

                            # Add user to ALL selected workspaces
                            for workspace in workspaces:
                                # Check if there's a soft-deleted membership first (unlikely for new user, but handle it)
                                existing_deleted_membership = (
                                    WorkspaceMembership.all_objects.filter(
                                        workspace=workspace,
                                        user=new_member,
                                        deleted=True,
                                    ).first()
                                )

                                if existing_deleted_membership:
                                    # Reactivate the soft-deleted membership
                                    existing_deleted_membership.deleted = False
                                    existing_deleted_membership.is_active = True
                                    existing_deleted_membership.role = workspace_role
                                    existing_deleted_membership.level = (
                                        Level.STRING_TO_LEVEL[workspace_role]
                                    )
                                    existing_deleted_membership.invited_by = user
                                    existing_deleted_membership.save()
                                else:
                                    create_workspace_membership(
                                        workspace=workspace,
                                        user=new_member,
                                        role=workspace_role,
                                        invited_by=user,
                                    )

                            landing_workspace = resolve_user_workspace(
                                new_member, organization
                            )
                            if landing_workspace is None:
                                raise ValueError("No active workspace for invitation")
                            new_member.config["defaultWorkspaceId"] = str(
                                landing_workspace.id
                            )
                            new_member.save(update_fields=["config"])

                            persist_pending_org_invite(
                                organization=organization,
                                target_email=email,
                                org_role=org_role,
                                workspace_role=workspace_role,
                                workspaces=workspaces,
                                invited_by=user,
                            )

                            # Send invitation email with credentials
                            # ssl_context = ssl.create_default_context()
                            uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
                            token = make_invitation_token(
                                new_member, pending_invitation(new_member, organization)
                            )
                            email_helper(
                                f"You are invited to join {organization.display_name if organization.display_name else organization.name} - Future AGI",
                                "member_invite.html",
                                {
                                    "org_name": organization.display_name
                                    or organization.name,
                                    "workspace_name": landing_workspace.name,
                                    "invited_by": user.name,
                                    "email": email,
                                    "password": password,
                                    "app_url": settings.APP_URL,
                                    "ssl": ssl,
                                    "uid": str(uidb64),
                                    "token": token,
                                },
                                [email],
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

                        except Exception as e:
                            # Log error but continue with other users. Mail
                            # errors can repeat the address, password or link,
                            # so log the failure class only.
                            logger.error(
                                "workspace_invite_new_member_failed",
                                organization_id=str(organization.id),
                                error_type=type(e).__name__,
                            )
                            continue

            response_data = {
                "results": results,
                "total_invited": len(results),
                "select_all": select_all,
                "total_workspaces": workspaces.count(),
            }

            if errors:
                response_data["errors"] = errors
                return self._gm.bad_request(response_data)

            return self._gm.success_response(response_data)

        except Exception as e:
            logger.exception(f"Error in inviting users to workspace: {str(e)}")
            return self._gm.bad_request("Error in inviting users to workspace")

    @staticmethod
    def _may_reinvite(actor, actor_role, target, organization, workspaces, ws_role):
        """MemberReactivateAPIView's rule for a removed or deactivated member,
        and the workspace rank rule for a seat that would be restored or whose
        role or level would change."""
        membership = OrganizationMembership.all_objects.filter(
            user=target, organization=organization
        ).first()
        if (
            membership is not None
            and not membership.is_active
            and not actor_outranks(actor_role, target, organization)
        ):
            return False
        ws_level = Level.STRING_TO_LEVEL[ws_role]
        for seat in WorkspaceMembership._base_manager.filter(
            workspace__in=workspaces, user=target
        ).select_related("workspace__organization"):
            changes = (
                seat.deleted or seat.role != ws_role or seat.level_or_legacy != ws_level
            )
            if changes and not actor_outranks_in_workspace(
                actor_role, actor, target, seat.workspace
            ):
                return False
        return True


class UserListAPIView(APIView):
    """API for getting paginated list of users with filtering at workspace level"""

    permission_classes = [IsAuthenticated]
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

            # Prefer explicit query param, then request-global, then user landing.
            workspace_id = query.get("workspace_id")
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
                    current_workspace = resolve_user_workspace(user, organization)
                if not current_workspace:
                    return self._gm.bad_request("No workspace context available")

            # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN
            org_role = resolve_org_role(user, organization)
            has_org_permission = org_role and org_role in [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
                OrganizationRoles.MEMBER,
            ]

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

            # Build base queryset: include users who either
            # - are explicit members of the current workspace, or
            # - have an organization-level role implying workspace access (Owner/Admin/Member/Viewer)
            allowed_org_roles = [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
                OrganizationRoles.MEMBER,
                OrganizationRoles.MEMBER_VIEW_ONLY,
            ]

            org_user_ids = OrganizationMembership.no_workspace_objects.filter(
                organization=organization, is_active=True
            ).values_list("user_id", flat=True)
            users = User.objects.filter(id__in=org_user_ids).filter(
                Q(
                    id__in=WorkspaceMembership.no_workspace_objects.filter(
                        workspace=current_workspace, is_active=True
                    ).values_list("user_id", flat=True)
                )
                | Q(organization_role__in=allowed_org_roles)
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
            org_role_rank = Case(
                When(organization_role=OrganizationRoles.OWNER, then=Value(70)),
                When(organization_role=OrganizationRoles.ADMIN, then=Value(60)),
                When(organization_role=OrganizationRoles.MEMBER, then=Value(40)),
                When(
                    organization_role=OrganizationRoles.MEMBER_VIEW_ONLY, then=Value(20)
                ),
                default=Value(0),
                output_field=IntegerField(),
            )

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
                    organization_role__in=[
                        OrganizationRoles.OWNER,
                        OrganizationRoles.ADMIN,
                    ],
                    then=Value(50),
                ),
                When(organization_role=OrganizationRoles.MEMBER, then=Value(30)),
                When(
                    organization_role=OrganizationRoles.MEMBER_VIEW_ONLY, then=Value(10)
                ),
                default=Value(0),
                output_field=IntegerField(),
            )

            users = users.annotate(
                org_role_rank=org_role_rank,
                ws_role_rank=ws_role_rank,
                org_as_ws_rank=org_as_ws_rank,
            )

            # 4) Effective workspace role and rank, plus status
            effective_role = Case(
                When(
                    Q(org_as_ws_rank__gte=F("ws_role_rank"))
                    & Q(
                        organization_role__in=[
                            OrganizationRoles.OWNER,
                            OrganizationRoles.ADMIN,
                        ]
                    ),
                    then=Value(OrganizationRoles.WORKSPACE_ADMIN),
                ),
                When(
                    Q(org_as_ws_rank__gte=F("ws_role_rank"))
                    & Q(organization_role=OrganizationRoles.MEMBER),
                    then=Value(OrganizationRoles.WORKSPACE_MEMBER),
                ),
                When(
                    Q(org_as_ws_rank__gte=F("ws_role_rank"))
                    & Q(organization_role=OrganizationRoles.MEMBER_VIEW_ONLY),
                    then=Value(OrganizationRoles.WORKSPACE_VIEWER),
                ),
                default=Coalesce(
                    F("ws_role"), Value(OrganizationRoles.WORKSPACE_MEMBER)
                ),
                output_field=CharField(),
            )

            users = users.annotate(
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
                paginated_users, many=True, context={"request": request}
            )

            # Add workspace context to response
            response_data = serializer.data
            response_data = list(response_data)  # Convert to list if it's not already

            # Add workspace-specific information
            for user_data in response_data:
                user_obj = next(
                    (u for u in paginated_users if str(u.id) == user_data["id"]), None
                )
                if user_obj:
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
                        # Derive workspace role from organization role for non-members
                        # If organization_role is None, user is workspace-only, so no default role
                        if user_obj.organization_role:
                            user_data["workspace_role"] = (
                                RoleMapping.get_workspace_role(
                                    user_obj.organization_role
                                )
                            )
                        else:
                            user_data["workspace_role"] = None
                        user_data["workspace_member_since"] = ""
                        user_data["invited_by"] = None

            return paginator.get_paginated_response(response_data)

        except APIException:
            raise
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
    @request_issuance_entry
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

            try:
                target_user = User.objects.get(
                    id=target_user_id, organization=organization
                )
            except User.DoesNotExist:
                return self._gm.not_found("User not found in organization")
            # Someone removed from the organization is not managed here.
            if not counts_as_member(target_user, organization):
                return self._gm.not_found("User not found in organization")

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
                    current_workspace = resolve_user_workspace(user, organization)
                # None is valid for an organization-role update; workspace-role
                # updates below require an accessible workspace context.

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

            # Check permissions: allow org-level OWNER/ADMIN/MEMBER or workspace-level ADMIN
            org_role = resolve_org_role(user, organization)
            has_org_permission = org_role and org_role in [
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
                OrganizationRoles.MEMBER,
            ]

            has_workspace_permission = False
            if current_workspace and not has_org_permission:
                try:
                    user_workspace_membership = (
                        WorkspaceMembership.no_workspace_objects.get(
                            workspace=current_workspace, user=user, is_active=True
                        )
                    )
                    has_workspace_permission = seat_admits_workspace_admin(
                        user_workspace_membership
                    )
                except WorkspaceMembership.DoesNotExist:
                    pass

            # Refuse organization-level roles from callers without an org
            # Owner/Admin/Member role (for example a workspace-only admin).
            # Org Members pass this gate and are refused in the organization
            # branch below, so only org Owners/Admins can assign them.
            if new_role in organization_level_roles and not has_org_permission:
                return self._gm.forbidden_response(
                    "Only organization owners or admins can assign organization-level roles (owner, admin, member, member_view_only)"
                )

            # Validate that the role is either organization-level or workspace-level
            if (
                new_role not in organization_level_roles
                and new_role not in workspace_level_roles
            ):
                return self._gm.bad_request(
                    f"Invalid role. Must be either an organization-level role ({', '.join([r.value for r in organization_level_roles])}) or a workspace-level role ({', '.join([r.value for r in workspace_level_roles])})"
                )

            if not (has_org_permission or has_workspace_permission):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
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
            user.get_membership_level(organization) or 0

            # The target's organization level, including an inactive row.
            target_membership = OrganizationMembership.all_objects.filter(
                user=target_user, organization=organization, deleted=False
            ).first()
            target_level = (
                target_membership.level_or_legacy
                if target_membership
                else Level.ORG_STRING_TO_LEVEL.get(
                    target_user.organization_role or "", 0
                )
            )
            # Only accounts with no membership row at all are read from the
            # legacy user fields. A target whose rows here are all deleted is
            # not a member of this organization, as on the members endpoint.
            if (
                target_membership is None
                and OrganizationMembership._base_manager.filter(
                    user=target_user, organization=organization
                ).exists()
            ):
                return self._gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))
            # A member whose org row is inactive with no pending invite was
            # removed or deactivated; reactivate them first, as on the members
            # endpoint. A pending invitee's row is inactive until they accept.
            if (
                target_membership is not None
                and not target_membership.is_active
                and not _has_pending_invite(organization, target_user.id)
            ):
                return self._gm.bad_request(
                    get_error_message("MEMBER_DEACTIVATED_ROLE_UPDATE")
                )
            # Workspace rows written below are active only with an active org
            # membership (or none, for an account read from the legacy
            # fields); a pending invitee's rows stay inactive until the invite
            # is accepted.
            target_is_active = target_membership is None or bool(
                target_membership.is_active
            )

            if new_role in organization_level_roles:
                # Update organization-level role
                # Only org-level OWNER/ADMIN can update organization roles
                org_role = resolve_org_role(user, organization)
                if not org_role or org_role not in [
                    OrganizationRoles.OWNER,
                    OrganizationRoles.ADMIN,
                ]:
                    return self._gm.forbidden_response(
                        get_error_message("UNAUTHORIZED_ACCESS")
                    )

                # Member removal's rank rule, and no role above the actor's own.
                if not actor_outranks(
                    org_role, target_user, organization
                ) or not can_invite_at_level(
                    Level.STRING_TO_LEVEL.get(org_role, 0),
                    Level.STRING_TO_LEVEL[new_role],
                ):
                    return self._gm.forbidden_response(
                        get_error_message("UNAUTHORIZED_ACCESS")
                    )

                new_level = Level.STRING_TO_LEVEL[new_role]
                with transaction.atomic():
                    # Prevent demoting the last owner, by the account field and
                    # by the live membership.
                    if new_role != OrganizationRoles.OWNER:
                        if target_user.organization_role == OrganizationRoles.OWNER:
                            owner_count = (
                                User.objects.select_for_update()
                                .filter(
                                    organization=organization,
                                    organization_role=OrganizationRoles.OWNER,
                                    is_active=True,
                                )
                                .count()
                            )
                            if owner_count <= 1:
                                return self._gm.bad_request(
                                    "Cannot demote the last owner"
                                )
                        if (
                            organization_level(target_user, organization) >= Level.OWNER
                            and active_owner_count(organization) <= 1
                        ):
                            return self._gm.bad_request("Cannot demote the last owner")

                    # The live membership carries the rank; the account field
                    # mirrors it. The current workspace's seat is set below.
                    write_org_level(
                        organization=organization,
                        target_user=target_user,
                        new_level=new_level,
                        skip_workspace_id=(
                            current_workspace.id if current_workspace else None
                        ),
                    )

                # If workspace context exists, also update workspace membership
                if current_workspace:
                    try:
                        workspace_membership = (
                            WorkspaceMembership.no_workspace_objects.get(
                                workspace=current_workspace,
                                user=target_user,
                                is_active=True,
                            )
                        )
                        # Update existing membership with mapped workspace role
                        workspace_membership.role = workspace_role
                        workspace_membership.level = Level.STRING_TO_LEVEL[
                            workspace_role
                        ]
                        workspace_membership.save()
                    except WorkspaceMembership.DoesNotExist:
                        # Check if there's a soft-deleted membership that we should reactivate
                        existing_deleted_membership = (
                            WorkspaceMembership.all_objects.filter(
                                workspace=current_workspace,
                                user=target_user,
                                deleted=True,
                            ).first()
                        )

                        if existing_deleted_membership:
                            # Reactivate the soft-deleted membership
                            existing_deleted_membership.deleted = False
                            existing_deleted_membership.is_active = True
                            existing_deleted_membership.role = workspace_role
                            existing_deleted_membership.level = Level.STRING_TO_LEVEL[
                                workspace_role
                            ]
                            existing_deleted_membership.invited_by = user
                            existing_deleted_membership.save()
                        else:
                            # Create workspace membership if it doesn't exist
                            create_workspace_membership(
                                workspace=current_workspace,
                                user=target_user,
                                role=workspace_role,
                                is_active=True,
                                invited_by=user,
                            )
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
                                ws_row.save(
                                    update_fields=["level", "role", "updated_at"]
                                )
                    # A pending invite would otherwise restore its old levels
                    # when accepted. This workspace gets the new role's
                    # workspace level. Leaving Admin/Owner, which listed every
                    # workspace as workspace admin, also lowers the other
                    # entries to that level; otherwise they are kept.
                    current_ws_id = (
                        str(current_workspace.id) if current_workspace else None
                    )
                    for invite in OrganizationInvite.objects.filter(
                        organization=organization,
                        target_email__iexact=target_user.email,
                        status=InviteStatus.PENDING,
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
                        try:
                            workspace_membership = (
                                WorkspaceMembership.no_workspace_objects.get(
                                    workspace=current_workspace,
                                    user=target_user,
                                    is_active=True,
                                )
                            )
                            # Update existing membership with mapped workspace role
                            workspace_membership.role = workspace_role
                            workspace_membership.level = workspace_level
                            workspace_membership.save()
                        except WorkspaceMembership.DoesNotExist:
                            # Any other row for this workspace is soft-deleted
                            # or inactive (for example a pending invitee's);
                            # update it, since a second row cannot be created.
                            existing_membership = (
                                WorkspaceMembership._base_manager.filter(
                                    workspace=current_workspace,
                                    user=target_user,
                                ).first()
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

                # Below org Admin, only an admin of this workspace may set its
                # roles, and only for people ranked below the actor.
                is_org_admin = org_role in [
                    OrganizationRoles.OWNER,
                    OrganizationRoles.ADMIN,
                ]
                actor_row = WorkspaceMembership.no_workspace_objects.filter(
                    workspace=current_workspace, user=user, is_active=True
                ).first()
                administers = is_org_admin or seat_admits_workspace_admin(actor_row)
                if not administers or not actor_outranks_in_workspace(
                    org_role, user, target_user, current_workspace
                ):
                    return self._gm.forbidden_response(
                        get_error_message("UNAUTHORIZED_ACCESS")
                    )

                # Additional check: workspace admins cannot change other workspace admins (only org owners/admins can)
                try:
                    workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                        workspace=current_workspace, user=target_user, is_active=True
                    )
                    if (
                        workspace_membership.level_or_legacy >= Level.WORKSPACE_ADMIN
                        and new_role != OrganizationRoles.WORKSPACE_ADMIN
                        and not is_org_admin
                    ):
                        return self._gm.forbidden_response(
                            "Only organization owners/admins can change workspace admin roles"
                        )
                    # Update existing membership; the stored level follows it.
                    workspace_membership.role = new_role
                    workspace_membership.level = Level.STRING_TO_LEVEL[new_role]
                    workspace_membership.save()
                except WorkspaceMembership.DoesNotExist:
                    # Any other row for this workspace is soft-deleted or
                    # inactive (for example a pending invitee's); update it,
                    # since a second row cannot be created.
                    existing_membership = WorkspaceMembership._base_manager.filter(
                        workspace=current_workspace,
                        user=target_user,
                    ).first()

                    if existing_deleted_membership:
                        # Reactivate the soft-deleted membership
                        existing_deleted_membership.deleted = False
                        existing_deleted_membership.is_active = True
                        existing_deleted_membership.role = new_role
                        existing_deleted_membership.level = Level.STRING_TO_LEVEL[
                            new_role
                        ]
                        existing_deleted_membership.invited_by = user
                        existing_deleted_membership.save()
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
                for invite in OrganizationInvite.objects.filter(
                    organization=organization,
                    target_email__iexact=target_user.email,
                    status=InviteStatus.PENDING,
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

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in updating user role: {str(e)}")
            return self._gm.bad_request("Error in updating user role")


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

            try:
                target_user = User.objects.get(
                    id=target_user_id, organization=organization
                )
            except User.DoesNotExist:
                return self._gm.not_found("User not found in organization")

            # Get current workspace context
            current_workspace = get_current_workspace()
            # Validate workspace belongs to organization
            if current_workspace and current_workspace.organization != organization:
                current_workspace = None

            from accounts.models.organization_invite import (
                InviteStatus,
                OrganizationInvite,
            )
            from accounts.views.rbac_views import _actor_outranks_invitee

            invite = (
                OrganizationInvite.objects.filter(
                    organization=organization,
                    target_email__iexact=target_user.email,
                    status=InviteStatus.PENDING,
                )
                .order_by("-created_at")
                .first()
            )
            if invite is None:
                return self._gm.not_found(
                    "Pending invitation not found in organization"
                )

            actor_level = user.get_membership_level(organization)
            if actor_level is None or not _actor_outranks_invitee(
                actor_level, invite, organization
            ):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            # Renew only this org's invitation, never the shared identity credential.
            refresh_pending_invite_expiration(organization, target_user.email)

            # Send invitation email with workspace context
            try:
                # Generate token and uid for invitation link
                token = make_invitation_token(
                    target_user, pending_invitation(target_user, organization)
                )
                uidb64 = urlsafe_base64_encode(force_bytes(target_user.pk))

                email_context = {
                    "email": target_user.email,
                    "org_name": organization.display_name or organization.name,
                    "app_url": settings.APP_URL,
                    "ssl": ssl,
                    "uid": str(uidb64),
                    "token": token,
                }

                # Add workspace information if available
                if current_workspace:
                    email_context["workspace_name"] = current_workspace.name
                    email_context["subject"] = (
                        f"You are invited to join {organization.display_name or organization.name} - {current_workspace.name} - Future AGI"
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
                # The email carries the new password and the invite link, and a
                # mail error can quote either: log the class, answer fixed text.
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

            # Both the workspace and the organization paths act on the target.
            if not actor_outranks(org_role, target_user, organization):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            # Get current workspace context
            current_workspace = get_current_workspace()
            # Validate workspace belongs to organization
            if current_workspace and current_workspace.organization != organization:
                current_workspace = None

            if current_workspace:
                # Workspace-level deletion - remove from current workspace only
                try:
                    workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                        workspace=current_workspace, user=target_user, is_active=True
                    )

                    # Check if user has permission to remove this user
                    if (
                        workspace_membership.role == OrganizationRoles.WORKSPACE_ADMIN
                        and org_role != OrganizationRoles.OWNER
                    ):
                        return self._gm.forbidden_response(
                            "Only organization owners can remove workspace admins"
                        )

                    workspace_membership.is_active = False
                    workspace_membership.deleted = True
                    workspace_membership.save()

                    return self._gm.success_response(
                        {
                            "message": f"User removed from workspace '{current_workspace.name}' successfully",
                            "user_id": str(target_user_id),
                            "workspace": current_workspace.name,
                            "level": "workspace",
                        }
                    )

                except WorkspaceMembership.DoesNotExist:
                    return self._gm.bad_request(
                        "User is not a member of the current workspace"
                    )
            else:
                # Authoritative membership + owner census under the shared org lock.
                # The service enforces this for every caller, including native tools.
                try:
                    offboard_organization_member(
                        target_user, organization, actor=request.user
                    )
                except ValueError as exc:
                    return self._gm.bad_request(str(exc))

                return self._gm.success_response(
                    {
                        "message": "User deleted from organization successfully",
                        "user_id": str(target_user_id),
                        "level": "organization",
                    }
                )

        except Exception as e:
            logger.exception(f"Error in deleting user: {str(e)}")
            return self._gm.bad_request("Error in deleting user")


class DeactivateUserAPIView(APIView):
    """Deactivate access to the acting organization, retaining the person."""

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=DeactivateUserSerializer,
        responses={200: DeactivateUserResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        """Deactivate only this organization's grants and credentials."""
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
                target_user = User.objects.get(id=target_user_id)
                if not counts_as_member(target_user, organization):
                    raise User.DoesNotExist
            except User.DoesNotExist:
                return self._gm.not_found("User not found in organization")

            # Prevent deactivating self
            if target_user == user:
                return self._gm.bad_request("Cannot deactivate your own account")

            with transaction.atomic():
                # Serialize this route's owner removals on the organization,
                # and consult authoritative memberships, not stale User roles.
                type(organization).objects.select_for_update().get(pk=organization.pk)
                if not actor_outranks(org_role, target_user, organization):
                    return self._gm.forbidden_response(
                        get_error_message("UNAUTHORIZED_ACCESS")
                    )
                membership = OrganizationMembership.no_workspace_objects.filter(
                    user=target_user, organization=organization, is_active=True
                ).first()
                target_is_owner = (
                    membership.level_or_legacy >= Level.OWNER
                    if membership
                    else resolve_org_role(target_user, organization)
                    == OrganizationRoles.OWNER
                )
                if target_is_owner:
                    owner_count = active_owner_count(organization)
                    if owner_count <= 1:
                        return self._gm.bad_request("Cannot deactivate the last owner")

                # Never make an unserialized zero-membership decision about
                # User.is_active: foreign creation/reactivation may commit now.
                offboard_organization_member(
                    target_user, organization, actor=request.user
                )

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
    @allows_no_workspace("POST")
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

            save_switch_preferences(user, organization, workspace)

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
    # Mounted with and without {member_id}: POST invites on the collection
    # route, DELETE removes on the detail route.
    swagger_route_operation_ids = {
        (
            "post",
            "/accounts/team/users/{member_id}/",
        ): "accounts_team_users_detail_create",
        ("delete", "/accounts/team/users/"): "accounts_team_users_collection_delete",
    }

    @validated_request(
        responses={200: TeamUsersResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        enforce_page_size(request.query_params.get("page_size"))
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

        try:
            page_size = request.query_params.get("page_size", 10)
            page = request.query_params.get("page", 1)
            page = int(page)
            page_size = int(page_size)
        except (ValueError, TypeError):
            page_size = 10
            page = 1

        # Filter authoritative membership before pagination and count. A stale
        # legacy organization FK or invited-organizations M2M grants nothing.
        team_members_qs = team_members_for_organization(organization).filter(
            is_active=is_active,
        )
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
        start_idx, end_idx = page_bounds(page, page_size, total_count, first_page=1)
        team_members = list(team_members_qs[start_idx:end_idx])

        serializer = UserSerializer(team_members, many=True)
        user_data = serializer.data
        org_memberships = {
            row.user_id: row
            for row in OrganizationMembership.no_workspace_objects.filter(
                organization=organization,
                user_id__in=[member.pk for member in team_members],
            )
        }

        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        pending_invites = {
            invite.target_email.lower(): invite
            for invite in OrganizationInvite.objects.filter(
                organization=organization,
                status=InviteStatus.PENDING,
                target_email__in=[member.email for member in team_members],
            )
        }
        for user in user_data:
            timestamp = user["created_at"]
            dt = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%fZ")
            date_str = dt.strftime("%Y-%m-%d")
            user["created_at"] = date_str

            # Add status information
            user_obj = next((m for m in team_members if str(m.id) == user["id"]), None)
            if user_obj:
                membership = org_memberships.get(user_obj.pk)
                user["membership_type"] = (
                    "primary"
                    if user_obj.organization_id == organization.pk
                    else "invited"
                )
                if membership is not None:
                    user["status"] = (
                        "Active"
                        if membership.is_active and user_obj.is_active
                        else "Request Pending"
                        if user_obj.invited_by_id and not user_obj.is_active
                        else "Inactive"
                    )
                    user["role"] = (
                        Level.to_org_string(membership.level)
                        if membership.level is not None
                        else membership.role
                    )
                    pending_invite = pending_invites.get(user_obj.email.lower())
                    if user["status"] == "Request Pending" and pending_invite:
                        # The provisional membership is deliberately least-privilege;
                        # display the offer, not a grant the invitee does not yet own.
                        user["role"] = Level.to_org_string(pending_invite.level)
                    user["organization_role"] = user["role"]
                else:
                    # Only truly legacy identities reach this fallback; the
                    # queryset already excluded inactive/deleted membership history.
                    user["status"] = (
                        "Request Pending"
                        if user_obj.invited_by_id and not user_obj.is_active
                        else "Active"
                        if user_obj.is_active
                        else "Inactive"
                    )
                    user["role"] = user_obj.organization_role
                    if not user["role"] and workspace:
                        ws_membership = WorkspaceMembership.no_workspace_objects.filter(
                            workspace=workspace, user=user_obj, is_active=True
                        ).first()
                        user["role"] = ws_membership.role if ws_membership else None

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
        response["org_name"] = organization.display_name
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
    @request_issuance_entry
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
                organization.name = org_display_name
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
            organization.save()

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
                    # Check if workspace already exists
                    try:
                        workspace = Workspace.objects.get(
                            name=workspace_name, organization=organization
                        )
                        # Update existing workspace
                        workspace.display_name = workspace_display_name
                        workspace.description = workspace_description
                        workspace.save()
                    except Workspace.DoesNotExist:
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

            org_user_ids = OrganizationMembership.no_workspace_objects.filter(
                organization=organization, is_active=True
            ).values_list("user_id", flat=True)
            user_count = User.objects.filter(id__in=org_user_ids).count()
            logger.info(f"member_count: {len(members_data)} user_count: {user_count}")
            # Resource limit / billing requires ee — skip the deduction and
            # treat as always-allowed when absent.
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    APICallTypeChoices.USER_ADD.value,
                    config={"user_count": user_count, "extra_users": len(members_data)},
                    workspace=workspace,
                )
            else:
                call_log_row = None
            if log_and_deduct_cost_for_resource_request is not None:
                if call_log_row is None:
                    return self._gm.bad_request(
                        "Unable to verify member limit right now. Please try again."
                    )
                if call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value:
                    config = json.loads(call_log_row.config)
                    return self._gm.too_many_requests(
                        {
                            "errors": [
                                {
                                    "error": get_error_message(
                                        "MEMBER_LIMIT_REACHED"
                                    ).format(
                                        SubscriptionTierChoices(
                                            config.get("subscription_name")
                                        ),
                                        config.get("limit"),
                                    )
                                }
                            ]
                        }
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

            for index, member_data in enumerate(members_data):
                member_data = dict(member_data)
                serializer = CreateMemberSerializer(data=member_data)

                if serializer.is_valid():
                    try:
                        member_data["email"] = member_data["email"].lower()

                        # Get role from member_data - can be organization_role or a generic role field
                        # Support both old format (organization_role) and new format (role)
                        role = member_data.get("role") or member_data.get(
                            "organization_role"
                        )

                        if not role:
                            errors.append(
                                {
                                    "index": index,
                                    "email": member_data.get("email"),
                                    "error": "Role is required. Must be either an organization-level role or workspace-level role",
                                }
                            )
                            continue

                        # Validate that the role is either organization-level or workspace-level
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

                        # Determine organization role and workspace role
                        if role in organization_level_roles:
                            # Organization-level role: set org role and map to workspace role
                            org_role = role
                            workspace_role = RoleMapping.get_workspace_role(role)
                        else:
                            # Workspace-level role: don't set org role, use role as workspace role
                            org_role = None
                            workspace_role = role

                        # A retained identity is not an active member merely
                        # because User.organization still points at this tenant.
                        existing_user = User.objects.filter(
                            email=member_data["email"]
                        ).first()
                        if existing_user:
                            if counts_as_member(existing_user, organization):
                                errors.append(
                                    {
                                        "index": index,
                                        "email": member_data["email"],
                                        "error": "User is already a member of this organization",
                                    }
                                )
                                continue
                            departed = OrganizationMembership._base_manager.filter(
                                user=existing_user, organization=organization
                            ).exists()
                            if existing_user.is_active and departed:
                                readmit_retained_member(
                                    existing_user,
                                    organization,
                                    role=org_role,
                                    workspace=workspace,
                                    workspace_role=workspace_role,
                                    actor=request.user,
                                )
                                created_members.append(
                                    UserSerializer(existing_user).data
                                )
                                continue
                            if not existing_user.is_active and departed:
                                from accounts.services.offboarding import (
                                    reinvite_removed_member,
                                )
                                from accounts.utils import build_invite_accept_link

                                reinvite_removed_member(
                                    existing_user,
                                    organization,
                                    role=org_role,
                                    workspace=workspace,
                                    workspace_role=workspace_role,
                                    actor=request.user,
                                )
                                member_response = UserSerializer(existing_user).data
                                # Reuse the existing identity and password; send
                                # the accept link, never a replacement password.
                                try:
                                    email_helper(
                                        "You are invited to join - Future AGI",
                                        "invite_user.html",
                                        {
                                            "org_name": organization.display_name
                                            or organization.name,
                                            "invited_by": request.user.name,
                                            "invite_link": build_invite_accept_link(
                                                existing_user, organization=organization
                                            ),
                                            "app_url": settings.APP_URL,
                                            "ssl": ssl,
                                        },
                                        [existing_user.email],
                                    )
                                except Exception:
                                    member_response["invite_email_warning"] = (
                                        "Invitation created; use Members to resend the email."
                                    )
                                created_members.append(member_response)
                                continue
                            # Preserve the pre-existing flow for unrelated identities.
                            errors.append(
                                {
                                    "index": index,
                                    "email": member_data["email"],
                                    "error": get_error_message("USER_ALREADY_EXISTS"),
                                }
                            )
                            continue

                        # Keep the member, membership and accept-invite record
                        # together. Email failure must not roll back these records.
                        with transaction.atomic():
                            new_member = create_person(
                                email=member_data["email"],
                                name=member_data["name"],
                                organization=organization,
                                organization_role=org_role,  # None for workspace-level roles
                                is_active=False,
                                invited_by=request.user,
                            )
                            password = generate_password()
                            new_member.set_password(password)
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
                            )

                        member_response = UserSerializer(new_member).data
                        try:
                            token = make_invitation_token(
                                new_member, pending_invitation(new_member, organization)
                            )
                            uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
                            email_helper(
                                f"You are invited by {organization.display_name if organization.display_name else organization.name} - Future AGI",
                                "member_invite.html",
                                {
                                    "password": password,
                                    "email": member_data["email"],
                                    "uid": str(uidb64),
                                    "token": token,
                                    "workspace_name": workspace.name,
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

                    except IntegrityError:
                        errors.append(
                            {
                                "index": index,
                                "email": member_data.get("email"),
                                "error": get_error_message("EMAIL_ALREADY_EXIST"),
                            }
                        )
                else:
                    errors.append(
                        {
                            "index": index,
                            "email": member_data.get("email"),
                            "error": parse_serialized_errors(serializer),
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
        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in managing users: {str(e)}")
            return self._gm.bad_request("Error in managing users")

    def _add_user_to_workspace(self, user, workspace, role, invited_by):
        """Helper method to add user to workspace"""
        try:
            # Check if user is already a member of this workspace
            existing_membership = WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace, user=user, is_active=True
            ).first()

            if existing_membership:
                # Update existing membership role if different
                if existing_membership.role != role:
                    existing_membership.role = role
                    if role in Level.STRING_TO_LEVEL:
                        existing_membership.level = Level.STRING_TO_LEVEL[role]
                    existing_membership.save()
            else:
                # Check if there's a soft-deleted membership that we should reactivate
                existing_deleted_membership = WorkspaceMembership.all_objects.filter(
                    workspace=workspace,
                    user=user,
                    deleted=True,
                ).first()

                if existing_deleted_membership:
                    # Reactivate the soft-deleted membership
                    existing_deleted_membership.deleted = False
                    existing_deleted_membership.is_active = True
                    existing_deleted_membership.role = role
                    if role in Level.STRING_TO_LEVEL:
                        existing_deleted_membership.level = Level.STRING_TO_LEVEL[role]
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

        # Check if member is a primary member or invited member. An unknown
        # id answers like a user outside this organization.
        member = User.objects.filter(id=member_id).first()
        if member is None:
            return self._gm.not_found("Member not found in organization")

        if member == user:
            return self._gm.bad_request(get_error_message("USER_CANNOT_REMOVE_ORG"))

        # Check if member belongs to this organization: the legacy
        # organization field counts only with membership here or a pending
        # invitation to it (counts_as_member), so a removed member is not a
        # primary one.
        if member.organization == organization and counts_as_member(
            member, organization
        ):
            # Primary member - revoke only this organization's access.
            if workspace:
                # Remove from specific workspace only
                try:
                    workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                        workspace=workspace, user=member, is_active=True
                    )
                    workspace_membership.is_active = False
                    workspace_membership.save()
                    return self._gm.success_response(
                        {
                            "message": f"Member removed from workspace '{workspace.name}' successfully.",
                            "removed_from": "workspace_only",
                        }
                    )
                except WorkspaceMembership.DoesNotExist:
                    return self._gm.bad_request(
                        f"Member is not part of workspace '{workspace.name}'"
                    )
            else:
                offboard_organization_member(member, organization, actor=request.user)
                return self._gm.success_response(
                    {
                        "message": "Member removed from all workspaces and organization successfully.",
                        "removed_from": "all_workspaces_and_organization",
                    }
                )

        elif member.invited_organizations.filter(id=organization.id).exists():
            # Invited member - remove from organization membership
            try:
                OrganizationMembership.objects.get(
                    user=member, organization=organization, is_active=True
                )

                if workspace:
                    # Remove from specific workspace only
                    try:
                        workspace_membership = (
                            WorkspaceMembership.no_workspace_objects.get(
                                workspace=workspace, user=member, is_active=True
                            )
                        )
                        workspace_membership.is_active = False
                        workspace_membership.save()
                        return self._gm.success_response(
                            {
                                "message": f"Invited member removed from workspace '{workspace.name}' successfully.",
                                "removed_from": "workspace_only",
                            }
                        )
                    except WorkspaceMembership.DoesNotExist:
                        return self._gm.bad_request(
                            f"Invited member is not part of workspace '{workspace.name}'"
                        )
                else:
                    offboard_organization_member(
                        member, organization, actor=request.user
                    )
                    return self._gm.success_response(
                        {
                            "message": "Invited member removed from all workspaces and organization successfully.",
                            "removed_from": "all_workspaces_and_organization",
                        }
                    )

            except OrganizationMembership.DoesNotExist:
                return self._gm.not_found("Member not found in organization")
        else:
            return self._gm.not_found("Member not found in organization")
