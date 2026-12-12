import re
import ssl

import structlog
from django.db import transaction
from django.db.models import Q
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import allows_no_workspace
from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import (
    Workspace,
    WorkspaceMembership,
    seat_admits_workspace_admin,
)
from accounts.permissions import RefuseOrgApiKeyChanges, refuse_org_api_key_change
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    WorkspaceCreateRequestSerializer,
    WorkspaceCreateResponseSerializer,
    WorkspaceDeleteResponseSerializer,
    WorkspaceManagementListResponseSerializer,
    WorkspaceMemberRemoveResponseSerializer,
    WorkspaceMembersAddResponseSerializer,
    WorkspaceMembersListResponseSerializer,
    WorkspaceMembersRequestSerializer,
    WorkspaceUpdateRequestSerializer,
    WorkspaceUpdateResponseSerializer,
)
from accounts.services.hard_erase_issuance_entry import request_issuance_entry
from accounts.services.identity_issuance import create_person, issue_membership
from accounts.services.invitation_links import make_invitation_token
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    _refuse_peer_workspace_admin_rows,
)
from accounts.services.offboarding import (
    actor_outranks_in_workspace,
    holds_workspace_admin_seat,
    workspace_rank,
)
from accounts.services.workspace_landing import resolve_user_workspace
from accounts.services.workspace_membership import (
    ORGANIZATION_ROLE_VALUES,
    UnknownWorkspaceRole,
    create_workspace_membership,
    workspace_role_and_level,
)
from accounts.utils import (
    generate_password,
    lock_account_and_membership,
    persist_pending_org_invite,
    resolve_org,
    resolve_org_role,
    workspace_invite_has_deactivated_account,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import can_invite_at_level
from tfc.settings import settings
from tfc.utils.api_contracts import validated_request
from tfc.utils.email import email_helper
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# Per-address failure text returned to the caller. The exception text is never
# returned: the invitation email carries the new password and the activation
# link, and a mail error can quote either.
INVITE_FAILED_MESSAGE = "Could not send the invitation."
ADD_FAILED_MESSAGE = "Could not add this user."


def _check_workspace_plan_limit(organization) -> dict | None:
    """Return a 402 error payload if creating another workspace would exceed the
    organization's plan or active contract workspace limit, or None if allowed."""
    try:
        from ee.usage.deployment import DeploymentMode

        # Count limits are a cloud-plan concept (see Entitlements.can_create):
        # OSS and self-hosted EE deployments are uncapped.
        if not DeploymentMode.is_cloud():
            return None
    except ImportError:
        return None

    org_id = str(organization.id)
    current_count = Workspace.objects.filter(
        organization=organization, is_active=True
    ).count()

    # 1. Prefer Pricing V2 cloud entitlement check (honors active custom contracts
    #    and V2 plan ladder: Developer=1, Team=3, Business=10, Enterprise=unlimited).
    try:
        from ee.cloud.billing import entitlements_v2 as ev2

        result = ev2.check_v2_limit(
            organization,
            "workspaces",
            current_or_requested=current_count,
            increment=1,
        )
        if isinstance(result, dict) and not result.get("allowed", True):
            limit_val = result.get("limit")
            upgrade_plan = result.get("upgrade_plan") or "team"
            return {
                "status": False,
                "error_code": result.get("error_code") or "PLAN_LIMIT_EXCEEDED",
                "message": (
                    result.get("reason")
                    or f"Workspace limit reached ({current_count}/{limit_val}). "
                    f"Upgrade your plan to create more workspaces."
                ),
                "resource": "workspaces",
                "current": current_count,
                "limit": limit_val,
                "upgrade_plan": upgrade_plan,
                "upgrade_url": result.get("upgrade_url")
                or "/dashboard/settings/pricing",
            }
        if isinstance(result, dict) and result.get("allowed", False):
            return None
    except Exception:
        logger.debug(
            "workspace_v2_limit_check_unavailable", org_id=org_id, exc_info=True
        )

    # 2. Fallback to Entitlements.get_entitlement("workspaces") when ee.cloud is absent.
    try:
        from ee.usage.services.entitlements import Entitlements

        limit_val = Entitlements.get_entitlement(org_id, "workspaces")
        if (
            not isinstance(limit_val, bool)
            and isinstance(limit_val, int)
            and limit_val >= 0
            and current_count >= limit_val
        ):
            return {
                "status": False,
                "error_code": "PLAN_LIMIT_EXCEEDED",
                "message": (
                    f"Workspace limit reached ({current_count}/{limit_val}). "
                    "Upgrade your plan to create more workspaces."
                ),
                "resource": "workspaces",
                "current": current_count,
                "limit": limit_val,
                "upgrade_plan": "team",
                "upgrade_url": "/dashboard/settings/pricing",
            }
    except Exception:
        logger.debug(
            "workspace_entitlement_limit_check_unavailable",
            org_id=org_id,
            exc_info=True,
        )

    return None


class WorkspaceManagementView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    # Mounted with and without {workspace_id}: POST creates on the collection
    # route, PUT and DELETE act on the detail route.
    swagger_route_operation_ids = {
        (
            "post",
            "/accounts/workspaces/{workspace_id}/",
        ): "accounts_workspaces_detail_create",
        ("put", "/accounts/workspaces/"): "accounts_workspaces_collection_update",
        ("delete", "/accounts/workspaces/"): "accounts_workspaces_collection_delete",
    }

    @validated_request(
        responses={
            200: WorkspaceManagementListResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def get(self, request, workspace_id=None, *args, **kwargs):
        """Get workspaces for the current organization"""
        user = request.user
        organization = resolve_org(request)
        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN
        org_role = resolve_org_role(user, organization)
        has_org_permission = org_role and org_role in [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
        ]

        # For GET, workspace admins can see workspaces they're members of
        # This is handled by filtering workspaces they have access to
        if not has_org_permission:
            # User can only see workspaces where they have membership
            user_workspace_ids = WorkspaceMembership.no_workspace_objects.filter(
                user=user, is_active=True
            ).values_list("workspace_id", flat=True)
            workspaces = Workspace.objects.filter(
                id__in=user_workspace_ids, organization=organization, is_active=True
            )
        else:
            # User can see all workspaces in the organization
            workspaces = Workspace.objects.filter(
                organization=organization, is_active=True
            )

        if workspace_id:
            workspaces = workspaces.filter(id=workspace_id)
            if not workspaces.exists():
                return self._gm.not_found("Workspace not found")

        # Apply ordering
        workspaces = workspaces.order_by("-created_at")

        workspace_data = []
        for workspace in workspaces:
            # Get member count for each workspace
            member_count = WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace, is_active=True
            ).count()

            workspace_data.append(
                {
                    "id": str(workspace.id),
                    "name": workspace.name,
                    "display_name": workspace.display_name,
                    "description": workspace.description,
                    "is_default": workspace.is_default,
                    "allow_production_scenarios": workspace.allow_production_scenarios,
                    "member_count": member_count,
                    "created_at": workspace.created_at.strftime("%Y-%m-%d"),
                    "created_by": workspace.created_by.name,
                }
            )

        response = {
            "organization": organization.display_name or organization.name,
            "workspaces": workspace_data,
            "total": len(workspace_data),
        }

        return self._gm.success_response(response)

    @allows_no_workspace("POST")
    @validated_request(
        request_serializer=WorkspaceCreateRequestSerializer,
        responses={201: WorkspaceCreateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @transaction.atomic
    @request_issuance_entry
    def post(self, request, *args, **kwargs):
        """Create a new workspace"""
        if kwargs.get("workspace_id"):
            return self._gm.bad_request(
                "Workspace detail POST is not supported; use /accounts/workspaces/ to create a workspace"
            )

        user = request.user
        organization = resolve_org(request)
        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        # The POST-only empty-landing marker permits bootstrap, not authority:
        # recheck the live global role here before any workspace can be created.
        if not user.has_global_workspace_access(organization):
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        workspace_name = request.validated_data.get("name")
        if not workspace_name:
            return self._gm.bad_request("Workspace name is required")

        # Check if workspace already exists
        if Workspace.objects.filter(
            name=workspace_name, organization=organization
        ).exists():
            return self._gm.bad_request("Workspace with this name already exists")

        # Enforce plan / custom contract workspace limit on Cloud billing orgs.
        limit_denial = _check_workspace_plan_limit(organization)
        if limit_denial is not None:
            return Response(limit_denial, status=status.HTTP_402_PAYMENT_REQUIRED)

        # Validate emails and role
        emails = request.validated_data.get("emails", [])
        role = request.validated_data.get("role", "")
        if emails:
            # Inviting members with the new workspace is a member change.
            refuse_org_api_key_change(request)

        if not isinstance(emails, list):
            return self._gm.bad_request("Emails must be a list")

        # Validate email format
        import re as email_re

        email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
        for email in emails:
            if not email_re.match(email_pattern, email):
                return self._gm.bad_request(f"Invalid email format: {email}")

        # Role is only required when inviting members
        if emails and not role:
            return self._gm.bad_request("Role is required when inviting members")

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
            role
            and role not in organization_level_roles
            and role not in workspace_level_roles
        ):
            return self._gm.bad_request(
                f"Invalid role. Must be either an organization-level role ({', '.join([r.value for r in organization_level_roles])}) or a workspace-level role ({', '.join([r.value for r in workspace_level_roles])})"
            )

        # Nobody invites people at an organization role above their own.
        if (
            emails
            and role in organization_level_roles
            and not can_invite_at_level(
                Level.STRING_TO_LEVEL.get(resolve_org_role(user, organization), 0),
                Level.STRING_TO_LEVEL[role],
            )
        ):
            return self._gm.forbidden_response(
                get_error_message("INVITE_LEVEL_FORBIDDEN")
            )

        try:
            if workspace_invite_has_deactivated_account(emails):
                return self._gm.bad_request(get_error_message("CANNOT_INVITE_ADDRESS"))

            # Create new workspace under a per-org row lock so concurrent
            # requests cannot race past the active workspace plan limit.
            with transaction.atomic():
                Organization.objects.select_for_update().get(pk=organization.pk)
                if Workspace.objects.filter(
                    name=workspace_name, organization=organization
                ).exists():
                    return self._gm.bad_request(
                        "Workspace with this name already exists"
                    )
                limit_denial = _check_workspace_plan_limit(organization)
                if limit_denial is not None:
                    return Response(
                        limit_denial, status=status.HTTP_402_PAYMENT_REQUIRED
                    )
                workspace = Workspace.objects.create(
                    name=workspace_name,
                    display_name=request.validated_data.get(
                        "display_name", workspace_name
                    ),
                    description=request.validated_data.get("description", ""),
                    organization=organization,
                    created_by=user,
                )

            # Add creator as workspace admin
            org_membership = OrganizationMembership.no_workspace_objects.filter(
                user=user, organization=organization, is_active=True
            ).first()
            create_workspace_membership(
                workspace=workspace,
                user=user,
                role=OrganizationRoles.WORKSPACE_ADMIN,
                level=Level.WORKSPACE_ADMIN,
                organization_membership=org_membership,
                invited_by=user,
            )

            # Add specified users by email with the specified role
            added_users = []
            created_users = []
            failed_users = []
            other_org_users = []
            for email in emails:
                try:
                    # Find user by email in the organization
                    member = User.objects.get(email=email)
                    if not OrganizationMembership.no_workspace_objects.filter(
                        user=member, organization=organization, is_active=True
                    ).exists():
                        raise User.DoesNotExist

                    # Don't create duplicate membership for creator
                    if member != user:
                        member_org_mem = (
                            OrganizationMembership.no_workspace_objects.filter(
                                user=member, organization=organization, is_active=True
                            ).first()
                        )
                        ws_level = Level.STRING_TO_LEVEL.get(str(role))
                        create_workspace_membership(
                            workspace=workspace,
                            user=member,
                            role=role,
                            level=ws_level,
                            organization_membership=member_org_mem,
                            invited_by=user,
                        )
                        added_users.append(email)

                except User.DoesNotExist:
                    # Check if user exists in another organization
                    user_in_other_org = (
                        User.objects.filter(email=email)
                        .exclude(
                            id__in=OrganizationMembership.no_workspace_objects.filter(
                                organization=organization, is_active=True
                            ).values_list("user_id", flat=True)
                        )
                        .first()
                    )

                    if user_in_other_org:
                        other_org_users.append(
                            {
                                "email": email,
                                "error": "User already exists in another organization. Workspace has been created.",
                            }
                        )
                        # return self._gm.bad_request(
                        #     f"User with email {email} already exists in another organization. Workspace has been created."
                        # )
                        # User exists in another organization - invite them to this organization
                        # try:
                        #     from accounts.models.organization_membership import (
                        #         OrganizationMembership,
                        #     )

                        #     # Check if already invited
                        #     existing_invite = OrganizationMembership.objects.filter(
                        #         user=user_in_other_org,
                        #         organization=organization,
                        #         is_active=True,
                        #     ).first()

                        #     if existing_invite:
                        #         # User already invited, add to workspace
                        #         WorkspaceMembership.no_workspace_objects.create(
                        #             workspace=workspace,
                        #             user=user_in_other_org,
                        #             role=role,
                        #             invited_by=user,
                        #         )
                        #         added_users.append(email)
                        #     else:
                        #         # Determine organization role for invitation
                        #         if role in organization_level_roles:
                        #             org_role = role
                        #         else:
                        #             # Role is workspace-level, don't set organization role
                        #             # User will only have workspace-level access
                        #             org_role = None

                        #         # Create invitation to organization
                        #         OrganizationMembership.objects.create(
                        #             user=user_in_other_org,
                        #             organization=organization,
                        #             role=org_role,
                        #             invited_by=user,
                        #             is_active=True,
                        #         )

                        #         # Add user to workspace
                        #         WorkspaceMembership.no_workspace_objects.create(
                        #             workspace=workspace,
                        #             user=user_in_other_org,
                        #             role=role,
                        #             invited_by=user,
                        #         )
                        #         added_users.append(email)

                        #         # Send invitation email to existing user
                        #         ssl_context = ssl.create_default_context()
                        #         email_helper(
                        #             f"You are invited to join {organization.display_name if organization.display_name else organization.name} - Future AGI",
                        #             "existing_user_invite.html",
                        #             {
                        #                 "org_name": organization.display_name
                        #                 or organization.name,
                        #                 "workspace_name": workspace.name,
                        #                 "invited_by": user.name,
                        #                 "app_url": settings.APP_URL,
                        #                 "ssl": ssl_context,
                        #             },
                        #             [email],
                        #         )

                        # except Exception as e:
                        #     # Log error but continue with other users
                        #     print(f"Failed to invite existing user {email}: {str(e)}")
                        #     continue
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

                            # Add user to workspace
                            create_workspace_membership(
                                workspace=workspace,
                                user=new_member,
                                role=role,
                                invited_by=user,
                            )
                            landing_workspace = resolve_user_workspace(
                                new_member, organization
                            )
                            if landing_workspace is not None:
                                new_member.config["defaultWorkspaceId"] = str(
                                    landing_workspace.id
                                )
                                new_member.save(update_fields=["config"])

                            uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
                            invite = persist_pending_org_invite(
                                organization,
                                email,
                                org_role,
                                role,
                                [workspace],
                                user,
                            )
                            token = make_invitation_token(new_member, invite)

                            # Send invitation email with credentials
                            ssl_context = ssl.create_default_context()
                            email_helper(
                                f"You are invited to join {organization.display_name if organization.display_name else organization.name} - Future AGI",
                                "member_invite.html",
                                {
                                    "org_name": organization.display_name
                                    or organization.name,
                                    "workspace_name": workspace.name,
                                    "invited_by": user.name,
                                    "email": email,
                                    "password": password,
                                    "app_url": settings.APP_URL,
                                    "ssl": ssl_context,
                                    "uid": str(uidb64),
                                    "token": token,
                                },
                                [email],
                            )

                            created_users.append(email)
                            added_users.append(email)

                        except Exception as e:  # noqa: BLE001 - per-user boundary
                            # Log error but continue with other users. Mail
                            # errors can repeat the address, password or link,
                            # so log the failure class only and answer with
                            # fixed text.
                            logger.error(
                                "workspace_new_member_create_failed",
                                workspace_id=str(workspace.id),
                                error_type=type(e).__name__,
                            )
                            failed_users.append(
                                {"email": email, "error": INVITE_FAILED_MESSAGE}
                            )
                            continue

            response_data = {
                "workspace": {
                    "id": str(workspace.id),
                    "name": workspace.name,
                    "display_name": workspace.display_name,
                    "description": workspace.description,
                },
                "message": "Workspace created successfully",
                "added_users": added_users,
                "created_users": created_users,
                "total_users_added": len(added_users),
                "total_users_created": len(created_users),
                "failed_users": failed_users,
                "other_org_users": other_org_users,
            }

            return self._gm.create_response(response_data)

        except Exception as e:
            logger.exception(f"Failed to create workspace: {str(e)}")
            return self._gm.bad_request("Failed to create workspace")

    @validated_request(
        request_serializer=WorkspaceUpdateRequestSerializer,
        responses={200: WorkspaceUpdateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def put(self, request, workspace_id=None, *args, **kwargs):
        """Update workspace details"""
        if not workspace_id:
            return self._gm.bad_request("workspace_id is required")

        user = request.user
        organization = resolve_org(request)
        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        try:
            workspace = Workspace.objects.get(
                id=workspace_id, organization=organization, is_active=True
            )
        except Workspace.DoesNotExist:
            return self._gm.not_found("Workspace not found")

        # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN
        org_role = resolve_org_role(user, organization)
        has_org_permission = org_role and org_role in [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
        ]

        has_workspace_permission = False
        if not has_org_permission:
            try:
                workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=workspace, user=user, is_active=True
                )
                has_workspace_permission = seat_admits_workspace_admin(
                    workspace_membership
                )
            except WorkspaceMembership.DoesNotExist:
                pass

        if not (has_org_permission or has_workspace_permission):
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        # Update workspace fields
        if "display_name" in request.validated_data:
            workspace.display_name = request.validated_data["display_name"]
        if "description" in request.validated_data:
            workspace.description = request.validated_data["description"]
        if "allow_production_scenarios" in request.validated_data:
            workspace.allow_production_scenarios = request.validated_data[
                "allow_production_scenarios"
            ]

        workspace.save()

        response_data = {
            "workspace": {
                "id": str(workspace.id),
                "name": workspace.name,
                "display_name": workspace.display_name,
                "description": workspace.description,
                "allow_production_scenarios": workspace.allow_production_scenarios,
            },
            "message": "Workspace updated successfully",
        }

        return self._gm.success_response(response_data)

    @validated_request(
        responses={200: WorkspaceDeleteResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def delete(self, request, workspace_id=None, *args, **kwargs):
        """Delete a workspace"""
        # Deleting a workspace ends every membership in it.
        refuse_org_api_key_change(request)
        if not workspace_id:
            return self._gm.bad_request("workspace_id is required")

        user = request.user
        organization = resolve_org(request)
        org_role = resolve_org_role(user, organization) if organization else None
        if not org_role or org_role != OrganizationRoles.OWNER:
            return self._gm.forbidden_response(
                get_error_message("ONLY_OWNER_CAN_DELETE_WORKSPACES")
            )

        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        try:
            workspace = Workspace.objects.get(
                id=workspace_id, organization=organization, is_active=True
            )
        except Workspace.DoesNotExist:
            return self._gm.not_found("Workspace not found")

        # Prevent deletion of default workspace
        if workspace.is_default:
            return self._gm.bad_request("Cannot delete default workspace")

        # Soft delete workspace
        # The deployment grants of the workspace end with it (a post_save hook
        # in agentcc), in the same transaction.
        with transaction.atomic():
            workspace.is_active = False
            workspace.save()

            # Remove all workspace memberships
            WorkspaceMembership.no_workspace_objects.filter(workspace=workspace).update(
                is_active=False
            )

        return self._gm.success_response({"message": "Workspace deleted successfully"})


class WorkspaceMembershipView(APIView):
    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    _gm = GeneralMethods()
    # Mounted with and without {member_id}: POST adds on the members route,
    # DELETE removes on the member route.
    swagger_route_operation_ids = {
        (
            "post",
            "/accounts/workspaces/{workspace_id}/members/{member_id}/",
        ): "accounts_workspaces_members_detail_create",
        (
            "delete",
            "/accounts/workspaces/{workspace_id}/members/",
        ): "accounts_workspaces_members_collection_delete",
    }

    @validated_request(
        responses={
            200: WorkspaceMembersListResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def get(self, request, workspace_id, member_id=None, *args, **kwargs):
        """Get members of a specific workspace"""
        user = request.user
        organization = resolve_org(request)
        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        try:
            workspace = Workspace.objects.get(
                id=workspace_id, organization=organization, is_active=True
            )
        except Workspace.DoesNotExist:
            return self._gm.not_found("Workspace not found")

        # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN
        org_role = resolve_org_role(user, organization)
        has_org_permission = org_role and org_role in [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
        ]

        has_workspace_permission = False
        if not has_org_permission:
            try:
                workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=workspace, user=user, is_active=True
                )
                has_workspace_permission = seat_admits_workspace_admin(
                    workspace_membership
                )
            except WorkspaceMembership.DoesNotExist:
                pass

        if not (has_org_permission or has_workspace_permission):
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        # Get workspace members
        memberships = WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, is_active=True
        ).select_related("user")
        if member_id:
            memberships = memberships.filter(user_id=member_id)
            if not memberships.exists():
                return self._gm.not_found("User not found in workspace")

        members_data = []
        for membership in memberships:
            members_data.append(
                {
                    "user_id": str(membership.user.id),
                    "email": membership.user.email,
                    "name": membership.user.name,
                    "role": membership.role,
                    "joined_at": membership.created_at.strftime("%Y-%m-%d"),
                    "invited_by": (
                        membership.invited_by.name if membership.invited_by else None
                    ),
                }
            )

        response = {
            "workspace": {
                "id": str(workspace.id),
                "name": workspace.name,
                "display_name": workspace.display_name,
            },
            "members": members_data,
            "total": len(members_data),
        }

        return self._gm.success_response(response)

    @validated_request(
        request_serializer=WorkspaceMembersRequestSerializer,
        responses={
            201: WorkspaceMembersAddResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @transaction.atomic
    @request_issuance_entry
    def post(self, request, workspace_id, *args, **kwargs):
        """Add users to workspace"""
        if kwargs.get("member_id"):
            return self._gm.bad_request(
                "Workspace member detail POST is not supported; use /members/ to add users"
            )

        user = request.user
        organization = resolve_org(request)
        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        try:
            workspace = Workspace.objects.get(
                id=workspace_id, organization=organization, is_active=True
            )
        except Workspace.DoesNotExist:
            return self._gm.not_found("Workspace not found")

        # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN.
        # The caller's organization level is their membership's level, which
        # decides over its role text, here and for the roles granted below.
        actor_level = user.get_membership_level(organization) or 0
        org_role = resolve_org_role(user, organization)
        has_org_permission = actor_level >= Level.ADMIN

        # Below organization Admin, the actor must hold a Workspace Admin seat
        # here: Workspace Admin role text and a rank of Workspace Admin.
        has_workspace_permission = not has_org_permission and (
            holds_workspace_admin_seat(user, workspace)
        )

        if not (has_org_permission or has_workspace_permission):
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        users_data = request.validated_data.get("users", [])
        if not isinstance(users_data, list):
            return self._gm.bad_request("Users data must be a list")

        # Every role is checked before any account or membership is written.
        # Organization roles are for organization owners and admins only, up
        # to their own level, as in the invite and role-update views.
        for user_data in users_data:
            requested_role = user_data.get("role", OrganizationRoles.WORKSPACE_MEMBER)
            try:
                workspace_role_and_level(requested_role)
            except UnknownWorkspaceRole as error:
                return self._gm.bad_request(str(error))
            if requested_role not in ORGANIZATION_ROLE_VALUES:
                continue
            if not has_org_permission:
                logger.info(
                    "workspace_member_add_refused_organization_role",
                    workspace_id=str(workspace.id),
                    user_id=str(user.id),
                )
                return self._gm.forbidden_response(
                    "Only organization owners or admins can assign "
                    "organization-level roles (owner, admin, member, "
                    "member_view_only)"
                )
            if not can_invite_at_level(actor_level, Level.from_string(requested_role)):
                return self._gm.forbidden_response(
                    get_error_message("INVITE_LEVEL_FORBIDDEN")
                )

        # Below org Admin, the rules of the workspace role-update and removal
        # paths apply, checked for every entry before the first write.
        if not has_org_permission:
            refusal = self._sub_admin_grant_refusal(organization, workspace, users_data)
            if refusal is not None:
                return refusal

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
        # Before any write: an existing member's seat changes only for people
        # the actor outranks, every role is a known one, and none is above the
        # actor's own.
        known_roles = organization_level_roles + workspace_level_roles
        actor_level = Level.STRING_TO_LEVEL.get(org_role, 0)
        ws_cap = workspace_rank(org_role, user, workspace)
        for user_data in users_data:
            role = user_data.get("role", OrganizationRoles.WORKSPACE_MEMBER)
            existing = (
                WorkspaceMembership.no_workspace_objects.filter(
                    workspace=workspace,
                    user__email=str(user_data.get("email") or "").lower(),
                    is_active=True,
                )
                .select_related("user")
                .first()
            )
            if (
                existing is not None
                and existing.role != role
                and not actor_outranks_in_workspace(
                    org_role, user, existing.user, workspace
                )
            ):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )
            if role not in known_roles:
                return self._gm.bad_request(
                    "Invalid role. Must be one of: "
                    + ", ".join(r.value for r in known_roles)
                )
            cap = actor_level if role in organization_level_roles else ws_cap
            if not can_invite_at_level(cap, Level.STRING_TO_LEVEL[role]):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

        added_users = []
        errors = []

        for user_data in users_data:
            user_email = user_data.get("email", "").lower()
            user_role = user_data.get("role", OrganizationRoles.WORKSPACE_MEMBER)
            # The membership holds the workspace role; ``user_role`` is still
            # the organization role for an account created below.
            stored_role, stored_level = workspace_role_and_level(user_role)

            if not user_email:
                errors.append({"email": user_email, "error": "Email is required"})
                continue

            try:
                # Find user in organization
                target_user = User.objects.filter(
                    email=user_email, organization=organization
                ).first()

                if not target_user:
                    # Check if user is invited to organization
                    from accounts.models.organization_membership import (
                        OrganizationMembership,
                    )

                    org_membership = OrganizationMembership.objects.filter(
                        user__email=user_email,
                        organization=organization,
                        is_active=True,
                    ).first()

                    if org_membership:
                        target_user = org_membership.user
                    else:
                        # Check if user exists in another organization
                        user_in_other_org = (
                            User.objects.filter(email=user_email, is_active=True)
                            .exclude(organization=organization)
                            .first()
                        )

                        if user_in_other_org:
                            return self._gm.bad_request(
                                "User already exists in another organization"
                            )
                            # User exists in another organization - invite them to this organization
                            try:
                                # Check if already invited
                                existing_invite = OrganizationMembership.objects.filter(
                                    user=user_in_other_org,
                                    organization=organization,
                                    is_active=True,
                                ).first()

                                if not existing_invite:
                                    # Determine organization role for invitation
                                    if user_role in organization_level_roles:
                                        org_role = user_role
                                    else:
                                        # Role is workspace-level, don't set organization role
                                        # User will only have workspace-level access
                                        org_role = None

                                    # Create invitation to organization
                                    issue_membership(
                                        OrganizationMembership.objects,
                                        "create",
                                        user=user_in_other_org,
                                        organization=organization,
                                        role=org_role,
                                        invited_by=user,
                                        is_active=True,
                                    )

                                target_user = user_in_other_org

                                # Send invitation email to existing user
                                ssl_context = ssl.create_default_context()
                                email_helper(
                                    f"You are invited to join {organization.display_name if organization.display_name else organization.name} - Future AGI",
                                    "existing_user_invite.html",
                                    {
                                        "org_name": organization.display_name
                                        or organization.name,
                                        "workspace_name": workspace.name,
                                        "invited_by": user.name,
                                        "app_url": settings.APP_URL,
                                        "ssl": ssl_context,
                                    },
                                    [user_email],
                                )
                            except Exception as e:
                                logger.error(
                                    "workspace_existing_member_invite_failed",
                                    workspace_id=str(workspace.id),
                                    error_type=type(e).__name__,
                                )
                                errors.append(
                                    {
                                        "email": user_email,
                                        "error": INVITE_FAILED_MESSAGE,
                                    }
                                )
                                continue
                        else:
                            # Create new user for this organization
                            try:
                                # Extract name from email (username part)
                                username = user_email.split("@")[0]
                                # Remove numbers and special characters, capitalize first letter of each word
                                name = re.sub(r"[0-9._-]+", " ", username)
                                name = " ".join(
                                    word.capitalize() for word in name.split()
                                )

                                # Generate password for new user
                                password = generate_password()

                                # Determine organization role
                                if user_role in organization_level_roles:
                                    # Role is organization-level, use it for org role
                                    org_role = user_role
                                else:
                                    # Role is workspace-level, don't set organization role
                                    # User will only have workspace-level access
                                    org_role = None

                                # Create new user
                                target_user = create_person(
                                    email=user_email,
                                    name=name,
                                    organization=organization,
                                    invited_by=user,
                                    organization_role=org_role,
                                    is_active=False,  # User needs to activate account
                                    config={},
                                )

                                # Set password
                                target_user.set_password(password)
                                target_user.save()

                                uidb64 = urlsafe_base64_encode(
                                    force_bytes(target_user.pk)
                                )
                                invite = persist_pending_org_invite(
                                    organization,
                                    user_email,
                                    org_role,
                                    user_role,
                                    [workspace],
                                    user,
                                )
                                token = make_invitation_token(target_user, invite)

                                # Send invitation email with credentials
                                ssl_context = ssl.create_default_context()
                                email_helper(
                                    f"You are invited to join {organization.display_name if organization.display_name else organization.name} - Future AGI",
                                    "member_invite.html",
                                    {
                                        "org_name": organization.display_name
                                        or organization.name,
                                        "workspace_name": workspace.name,
                                        "invited_by": user.name,
                                        "email": user_email,
                                        "password": password,
                                        "app_url": settings.APP_URL,
                                        "ssl": ssl_context,
                                        "uid": str(uidb64),
                                        "token": token,
                                    },
                                    [user_email],
                                )

                            except Exception as e:
                                # Mail errors can repeat the address, password
                                # or link: log the class, answer with fixed text.
                                logger.error(
                                    "workspace_member_create_failed",
                                    workspace_id=str(workspace.id),
                                    error_type=type(e).__name__,
                                )
                                errors.append(
                                    {
                                        "email": user_email,
                                        "error": INVITE_FAILED_MESSAGE,
                                    }
                                )
                                continue

                # Check if user is already in workspace
                existing_membership = WorkspaceMembership.no_workspace_objects.filter(
                    workspace=workspace, user=target_user, is_active=True
                ).first()

                if existing_membership:
                    # Update role if different; the level is written with it
                    old_role = existing_membership.role
                    old_level = existing_membership.level
                    role_changed = existing_membership.role != stored_role
                    if role_changed or existing_membership.level != stored_level:
                        existing_membership.role = stored_role
                        existing_membership.level = stored_level
                        existing_membership.save()
                        from accounts.models.audit_log import AuditAction, AuditScope
                        from tfc.utils.audit import log_audit

                        log_audit(
                            organization=workspace.organization,
                            action=AuditAction.WS_MEMBER_ROLE_UPDATED,
                            scope=AuditScope.WORKSPACE,
                            target_id=target_user.id,
                            changes={
                                "workspace_id": str(workspace.id),
                                "role": {"old": old_role, "new": stored_role},
                                "level": {"old": old_level, "new": stored_level},
                            },
                            actor=user,
                        )
                    added_users.append(
                        {
                            "email": target_user.email,
                            "name": target_user.name,
                            "role": stored_role,
                            "action": (
                                "role_updated" if role_changed else "already_member"
                            ),
                        }
                    )
                else:
                    # Add user to workspace
                    create_workspace_membership(
                        workspace=workspace,
                        user=target_user,
                        role=stored_role,
                        level=stored_level,
                        invited_by=user,
                    )
                    from accounts.models.audit_log import AuditAction, AuditScope
                    from tfc.utils.audit import log_audit

                    log_audit(
                        organization=workspace.organization,
                        action=AuditAction.WS_MEMBER_ADDED,
                        scope=AuditScope.WORKSPACE,
                        target_id=target_user.id,
                        changes={
                            "workspace_id": str(workspace.id),
                            "role": stored_role,
                            "level": stored_level,
                        },
                        actor=user,
                    )
                    added_users.append(
                        {
                            "email": target_user.email,
                            "name": target_user.name,
                            "role": stored_role,
                            "action": "added",
                        }
                    )
                if not (target_user.config or {}).get("defaultWorkspaceId"):
                    landing_workspace = resolve_user_workspace(
                        target_user, organization
                    )
                    if landing_workspace is not None:
                        target_user.config = {
                            **(target_user.config or {}),
                            "defaultWorkspaceId": str(landing_workspace.id),
                        }
                        target_user.save(update_fields=["config"])

            except Exception as e:
                logger.error(
                    "workspace_members_add_failed",
                    workspace_id=str(workspace.id),
                    error_type=type(e).__name__,
                )
                errors.append({"email": user_email, "error": ADD_FAILED_MESSAGE})

        response_data = {
            "workspace": {"id": str(workspace.id), "name": workspace.name},
            "added_users": added_users,
        }

        if errors:
            response_data["errors"] = errors
            return self._gm.bad_request(response_data)

        return self._gm.create_response(response_data)

    @validated_request(
        responses={
            200: WorkspaceMemberRemoveResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def delete(self, request, workspace_id, member_id=None, *args, **kwargs):
        """Remove user from workspace"""
        if not member_id:
            return self._gm.bad_request("member_id is required")

        user = request.user
        organization = resolve_org(request)
        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        try:
            workspace = Workspace.objects.get(
                id=workspace_id, organization=organization, is_active=True
            )
        except Workspace.DoesNotExist:
            return self._gm.not_found("Workspace not found")

        # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN
        org_role = resolve_org_role(user, organization)
        has_org_permission = org_role and org_role in [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
        ]

        has_workspace_permission = False
        if not has_org_permission:
            try:
                workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=workspace, user=user, is_active=True
                )
                has_workspace_permission = seat_admits_workspace_admin(
                    workspace_membership
                )
            except WorkspaceMembership.DoesNotExist:
                pass

        if not (has_org_permission or has_workspace_permission):
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        # Only a member of this workspace is looked up, so no other account's
        # row is locked below.
        target_user = User.objects.filter(
            id=member_id,
            workspace_memberships__workspace=workspace,
            workspace_memberships__is_active=True,
        ).first()
        if target_user is None:
            return self._gm.not_found("User not found in workspace")

        with transaction.atomic():
            # The member's account row, then the membership rows, in the order
            # the other member-changing paths take them. Everything below is
            # read after these locks, so a removal of the same member running
            # alongside is seen before anything is decided.
            lock_account_and_membership(organization, target_user)
            # The member's row here and every active Workspace Admin row of
            # this workspace, in one statement in id order, so two removals of
            # different admins wait on each other and the second counts what
            # the first left, and neither holds a row the other needs first.
            list(
                WorkspaceMembership.no_workspace_objects.select_for_update()
                .filter(
                    Q(user_id=member_id) | Q(role=OrganizationRoles.WORKSPACE_ADMIN),
                    workspace=workspace,
                    is_active=True,
                )
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            try:
                membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=workspace, user_id=member_id, is_active=True
                )
            except WorkspaceMembership.DoesNotExist:
                return self._gm.not_found("User not found in workspace")

            # A member may leave; anyone else's seat follows the workspace rank rule.
            if membership.user_id != user.id and not actor_outranks_in_workspace(
                org_role, user, membership.user, workspace
            ):
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

            # Below org Admin, the rules of WorkspaceMemberRemoveAPIView,
            # checked before any write: org Admins and Owners and other
            # Workspace Admins stay, and so does a member's last workspace.
            if not has_org_permission:
                refusal = self._sub_admin_removal_refusal(
                    organization, workspace, member_id
                )
                if refusal is not None:
                    return refusal

            # Prevent removing the last admin
            if membership.role == OrganizationRoles.WORKSPACE_ADMIN:
                admin_count = WorkspaceMembership.no_workspace_objects.filter(
                    workspace=workspace,
                    role=OrganizationRoles.WORKSPACE_ADMIN,
                    is_active=True,
                ).count()
                if admin_count <= 1:
                    return self._gm.bad_request(
                        "Cannot remove the last admin from workspace"
                    )

            # Soft delete membership
            membership.is_active = False
            membership.save()

        return self._gm.success_response(
            {"message": "User removed from workspace successfully"}
        )

    def _sub_admin_removal_refusal(self, organization, workspace, member_id):
        """The answer refusing a removal by a Workspace Admin below org Admin,
        or None when the removal may go ahead. Called with the member's
        account and membership rows locked, so the rows it counts are read
        after any removal of the same member that ran first."""
        target_org_membership = OrganizationMembership.no_workspace_objects.filter(
            user_id=member_id, organization=organization
        ).first()
        if (
            target_org_membership
            and target_org_membership.level_or_legacy >= Level.ADMIN
        ):
            return self._gm.forbidden_response(
                get_error_message("CANNOT_REMOVE_ORG_ADMIN_FROM_WS")
            )
        try:
            _refuse_peer_workspace_admin_rows(member_id, [workspace.id])
        except MemberRoleUpdateError as exc:
            return self._gm.forbidden_response(get_error_message(exc.code))
        # Every org member keeps at least one workspace. Counted across all
        # of them, not only the request's.
        active_ws_count = WorkspaceMembership.no_workspace_objects.filter(
            user_id=member_id,
            workspace__organization=organization,
            is_active=True,
        ).count()
        if active_ws_count <= 1:
            return self._gm.bad_request(get_error_message("CANNOT_REMOVE_LAST_WS"))
        return None

    def _sub_admin_grant_refusal(self, organization, workspace, users_data):
        """The answer refusing an add or role change by a Workspace Admin below
        org Admin, or None when every entry may go ahead.

        As on the workspace role-update paths: the role given is below
        Workspace Admin, and an org Admin or Owner, or a member whose row in
        this workspace is at Workspace Admin, is not changed here. The named
        members' account rows, then their membership rows, are locked first
        and held until the request's transaction ends, so the rows read here
        are the ones the writes after it change."""
        for user_data in users_data:
            requested_role = user_data.get("role", OrganizationRoles.WORKSPACE_MEMBER)
            _, requested_level = workspace_role_and_level(requested_role)
            if requested_level >= Level.WORKSPACE_ADMIN:
                return self._gm.forbidden_response(
                    get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
                )

        # Only the accounts the add loop resolves: in this organization by
        # account or by an active membership. No other account is locked.
        emails = {str(user_data.get("email", "")).lower() for user_data in users_data}
        accounts = User.objects.filter(email__in=emails, organization=organization)
        members_here = OrganizationMembership.no_workspace_objects.filter(
            user__email__in=emails, organization=organization, is_active=True
        )
        target_ids = set(accounts.values_list("pk", flat=True))
        target_ids.update(members_here.values_list("user_id", flat=True))
        if not target_ids:
            return None

        # The account rows, then the membership rows, each in id order: the
        # order the other member-changing paths take them.
        list(
            User.objects.select_for_update(no_key=True)
            .filter(pk__in=target_ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        org_memberships = list(
            OrganizationMembership.no_workspace_objects.select_for_update()
            .filter(user_id__in=target_ids, organization=organization)
            .order_by("pk")
        )
        list(
            WorkspaceMembership._base_manager.select_for_update()
            .filter(workspace=workspace, user_id__in=target_ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )

        if any(m.level_or_legacy >= Level.ADMIN for m in org_memberships):
            return self._gm.forbidden_response(
                get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
            )
        try:
            for target_id in target_ids:
                _refuse_peer_workspace_admin_rows(target_id, [workspace.id])
        except MemberRoleUpdateError as exc:
            return self._gm.forbidden_response(get_error_message(exc.code))
        return None
