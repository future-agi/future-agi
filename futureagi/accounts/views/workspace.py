import re
import ssl

import structlog
from django.contrib.auth.tokens import (
    default_token_generator,
)
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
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
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    _refuse_peer_workspace_admin_rows,
    actor_may_rewrite_pending_invites,
    actor_outranks_pending_invites,
    assign_pending_workspace_seat,
    invalidate_invite_links_after_raise,
    pending_invite_grants,
    pending_workspace_invitee_rows,
    pending_workspace_invitees,
    record_invite_editor,
    set_member_workspace_role,
)
from accounts.services.workspace_membership import (
    create_workspace_membership,
    is_legacy_org_account,
)
from accounts.utils import (
    generate_password,
    lock_account_and_membership,
    resolve_org,
    resolve_org_role,
)
from accounts.views.workspace_management import lock_pending_invites
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import can_assign_workspace_level, can_invite_at_level
from tfc.settings import settings
from tfc.utils.api_contracts import validated_request
from tfc.utils.email import email_helper
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


def _name_from_email(email):
    """A display name from the part of ``email`` before the ``@``: digits,
    dots, underscores and dashes become spaces, and each word is
    capitalized."""
    name = re.sub(r"[0-9._-]+", " ", email.split("@")[0])
    return " ".join(word.capitalize() for word in name.split())


def _send_email_on_commit(subject, template, context, recipients):
    """Send an email once the current transaction commits; a rolled-back
    transaction sends nothing. The arguments are bound now, per call. A
    failed send is logged and does not stop the callbacks queued after it.
    A named function, not ``functools.partial``: Django's robust handler
    logs the callback's ``__qualname__``, which a partial does not have."""

    def send_email_after_commit():
        email_helper(subject, template, context, recipients)

    transaction.on_commit(send_email_after_commit, robust=True)


class WorkspaceManagementView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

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

    @validated_request(
        request_serializer=WorkspaceCreateRequestSerializer,
        responses={201: WorkspaceCreateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @transaction.atomic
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

        # Check permissions: only org-level OWNER/ADMIN can create workspaces
        # Workspace admins cannot create new workspaces
        org_role = resolve_org_role(user, organization)
        has_org_permission = org_role and org_role in [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
        ]

        if not has_org_permission:
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        workspace_name = request.validated_data.get("name")
        if not workspace_name:
            return self._gm.bad_request("Workspace name is required")

        # Check if workspace already exists
        if Workspace.objects.filter(
            name=workspace_name, organization=organization
        ).exists():
            return self._gm.bad_request("Workspace with this name already exists")

        # Validate emails and role
        emails = request.validated_data.get("emails", [])
        role = request.validated_data.get("role", "")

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

        # Lock order, as on every member-changing path and in
        # OrganizationInvite.accept(): the named accounts first, then their
        # pending invites (pk order), then their org rows and seats. A pending
        # invitee's account row is written when a new seat resets its accept
        # links.
        lowered = [email.lower() for email in emails]
        locked_accounts = (
            User.objects.select_for_update(no_key=True)
            .annotate(email_lower=Lower("email"))
            .filter(email_lower__in=lowered)
            .order_by("pk")
        )
        locked_ids = {account.pk for account in locked_accounts}
        # Only the locked accounts' invites: an account made after the lock
        # above is reported back below, not handled.
        lock_pending_invites(
            organization, [account.email for account in locked_accounts]
        )
        # Each address is matched to the locked account stored with exactly
        # that address; failing that, to the one locked account with it in
        # another case. Two accounts that differ only in case, neither named
        # exactly, match neither: the address is reported back.
        locked_by_exact_email: dict[str, User] = {}
        locked_by_folded_email: dict[str, list[User]] = {}
        for account in locked_accounts:
            locked_by_exact_email[account.email] = account
            locked_by_folded_email.setdefault(account.email.lower(), []).append(account)
        # An account made for one of the addresses after the lock above is
        # not locked; it is reported back rather than handled, so no org row
        # or seat is locked ahead of its account.
        unlocked = set(
            User.objects.annotate(email_lower=Lower("email"))
            .filter(email_lower__in=lowered)
            .exclude(pk__in=locked_ids)
            .values_list("email_lower", flat=True)
        )
        # Pending invitees are decided from their invites, not from the org
        # row: a re-sent invite can leave a waiting invitee's org row active,
        # and a seat in the new workspace is a raise of that invite. A
        # deactivated account is left to the paths below, as before. Keyed by
        # account, so each address is first matched to its account below.
        pending = {
            row.user_id: row
            for row in pending_workspace_invitee_rows(
                organization, lowered, user_ids=locked_ids
            )
            if row.user_id != user.pk and not row.user.is_deactivated
        }
        # A pending invite is extended only by an actor who could change it on
        # the members role endpoint: one ranked below them. Any other is left
        # as it is and its address reported back; the workspace and the other
        # seats are still made.
        out_of_rank = {
            user_id
            for user_id, row in pending.items()
            if not actor_outranks_pending_invites(
                organization=organization,
                actor_level=Level.from_string(str(org_role)),
                target_user=row.user,
            )
        }

        try:
            # Create new workspace
            workspace = Workspace.objects.create(
                name=workspace_name,
                display_name=request.validated_data.get("display_name", workspace_name),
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
            # Each account is handled once, however often and in whatever case
            # its address is named; accounts whose addresses differ only in
            # case are each handled when named exactly. An address with no
            # account is handled once whatever its case.
            handled_accounts: set[object] = set()
            handled_addresses: set[str] = set()
            changed_error = "Account changed during the request; retry."
            for email in emails:
                email_key = email.lower()
                if email_key in unlocked:
                    if email_key not in handled_addresses:
                        handled_addresses.add(email_key)
                        failed_users.append({"email": email, "error": changed_error})
                    continue
                # The locked account with exactly this address, else the only
                # one with it in another case.
                member = locked_by_exact_email.get(email)
                if member is None:
                    folded = locked_by_folded_email.get(email_key, [])
                    if len(folded) > 1:
                        if email not in handled_addresses:
                            handled_addresses.add(email)
                            failed_users.append(
                                {
                                    "email": email,
                                    "error": "Address matches more than one account.",
                                }
                            )
                        continue
                    member = folded[0] if folded else None
                if member is not None:
                    if member.pk in handled_accounts:
                        continue
                    handled_accounts.add(member.pk)
                else:
                    if email_key in handled_addresses:
                        continue
                    handled_addresses.add(email_key)
                waiting_membership = (
                    pending.get(member.pk) if member is not None else None
                )
                if waiting_membership is not None:
                    if waiting_membership.user_id in out_of_rank:
                        failed_users.append(
                            {
                                "email": email,
                                "error": get_error_message("ROLE_ASSIGN_FORBIDDEN"),
                            }
                        )
                        continue
                    invitee = waiting_membership.user
                    # A savepoint per address: an error below rolls back the
                    # seat and the link reset together, never one without the
                    # other.
                    with transaction.atomic():
                        grants_before = pending_invite_grants(organization, invitee)
                        # The seat waits for the accept; the pending invite
                        # carries it.
                        assign_pending_workspace_seat(
                            org_membership=waiting_membership,
                            workspace=workspace,
                            seat=None,
                            level=Level.get_default_ws_level(
                                Level.from_string(str(role))
                            ),
                            actor=user,
                        )
                        # The pending invite now holds this actor's choices, so
                        # it names them as the inviter.
                        record_invite_editor(
                            organization=organization,
                            target_user=invitee,
                            actor=user,
                        )
                        # A raise makes accept links sent before it unusable;
                        # the invitee is sent a new one.
                        invalidate_invite_links_after_raise(
                            organization=organization,
                            target_user=invitee,
                            before=grants_before,
                            resend_from=user,
                        )
                    added_users.append(email)
                    continue
                try:
                    if member is None:
                        raise User.DoesNotExist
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
                    # Check if user exists in another organization: a locked
                    # account with this address that is not an active member
                    # here.
                    user_in_other_org = member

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
                        # Create new user for this organization. An error here
                        # is left to the handler below, as on the pending
                        # invitee path: the whole create is rolled back and
                        # refused, so the response never names an account
                        # that was not kept.
                        if User.objects.filter(email__iexact=email).exists():
                            # Made after the account lock: not handled
                            # unlocked.
                            failed_users.append(
                                {"email": email, "error": changed_error}
                            )
                            continue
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
                        new_member = User.objects.create(
                            email=email,
                            name=name,
                            organization=organization,
                            organization_role=org_role,
                            is_active=False,  # User needs to activate account
                            invited_by=user,
                            config={"defaultWorkspaceId": str(workspace.id)},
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

                        uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
                        token = default_token_generator.make_token(new_member)

                        # Send invitation email with credentials once the
                        # create commits; a rolled-back create sends nothing.
                        ssl_context = ssl.create_default_context()
                        _send_email_on_commit(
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
            # Nothing of a failed create is kept: not the workspace, not the
            # seats or invite changes made before the failure, and no email
            # queued for after the commit.
            transaction.set_rollback(True)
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
                has_workspace_permission = (
                    workspace_membership.role == OrganizationRoles.WORKSPACE_ADMIN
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

        workspace.save()

        response_data = {
            "workspace": {
                "id": str(workspace.id),
                "name": workspace.name,
                "display_name": workspace.display_name,
                "description": workspace.description,
            },
            "message": "Workspace updated successfully",
        }

        return self._gm.success_response(response_data)

    @validated_request(
        responses={200: WorkspaceDeleteResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def delete(self, request, workspace_id=None, *args, **kwargs):
        """Delete a workspace"""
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
        workspace.is_active = False
        workspace.save()

        # Remove all workspace memberships
        WorkspaceMembership.no_workspace_objects.filter(workspace=workspace).update(
            is_active=False
        )

        return self._gm.success_response({"message": "Workspace deleted successfully"})


class WorkspaceMembershipView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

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
                has_workspace_permission = (
                    workspace_membership.role == OrganizationRoles.WORKSPACE_ADMIN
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

        # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN
        org_role = resolve_org_role(user, organization)
        has_org_permission = org_role and org_role in [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
        ]

        def actor_seat_level(lock):
            seats = WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace, user=user, is_active=True
            )
            if lock:
                seats = seats.select_for_update()
            actor_seat = seats.first()
            return actor_seat.level_or_legacy if actor_seat else 0

        # Read without a lock here; it is read again under its lock after the
        # named accounts are locked below.
        actor_ws_level = 0
        if not has_org_permission:
            actor_ws_level = actor_seat_level(lock=False)
            if actor_ws_level < Level.WORKSPACE_ADMIN:
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )

        users_data = request.validated_data.get("users", [])
        if not isinstance(users_data, list):
            return self._gm.bad_request("Users data must be a list")

        # Define organization-level and workspace-level roles
        organization_level_roles = [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
            OrganizationRoles.MEMBER,
            OrganizationRoles.MEMBER_VIEW_ONLY,
        ]

        # Every role is checked before any account or membership is written.
        # Organization roles are for organization owners and admins only, up
        # to their own level, as in the invite and role-update views.
        for user_data in users_data:
            requested_role = user_data.get("role", OrganizationRoles.WORKSPACE_MEMBER)
            if requested_role not in OrganizationRoles.values:
                return self._gm.bad_request(
                    "Invalid role. Must be one of: "
                    + ", ".join(OrganizationRoles.values)
                )
            if requested_role not in organization_level_roles:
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
            if not can_invite_at_level(
                Level.from_string(org_role), Level.from_string(requested_role)
            ):
                return self._gm.forbidden_response(
                    get_error_message("INVITE_LEVEL_FORBIDDEN")
                )

        added_users = []
        errors = []
        assignments = []

        for user_data in users_data:
            user_email = user_data.get("email", "").lower()
            user_role = user_data.get("role", OrganizationRoles.WORKSPACE_MEMBER)

            if not user_email:
                errors.append({"email": user_email, "error": "Email is required"})
                continue

            if not isinstance(user_role, str) or user_role not in Level.STRING_TO_LEVEL:
                errors.append({"email": user_email, "error": "Invalid role"})
                continue
            ws_level = Level.get_default_ws_level(Level.from_string(user_role))
            assignments.append((user_email, user_role, ws_level))

        emails = [email for email, _, _ in assignments]
        # Lock order, as on every member-changing path and in
        # OrganizationInvite.accept(): the named accounts first, then their
        # pending invites (pk order), then the actor's seat, then the named
        # accounts' org rows and seats. A pending invitee's account row is
        # written when a raise resets its accept links. The actor's own
        # account is locked with them, in the same pk order, as their seat is
        # locked below: that seat can be a named seat of a concurrent request.
        named_or_actor = Q(email_lower__in=emails)
        if not has_org_permission:
            named_or_actor |= Q(pk=user.pk)
        list(
            User.objects.select_for_update(no_key=True)
            .annotate(email_lower=Lower("email"))
            .filter(named_or_actor)
            .order_by("pk")
        )
        lock_pending_invites(organization, emails)
        if not has_org_permission:
            actor_ws_level = actor_seat_level(lock=True)
            if actor_ws_level < Level.WORKSPACE_ADMIN:
                return self._gm.forbidden_response(
                    get_error_message("UNAUTHORIZED_ACCESS")
                )
        pending = pending_workspace_invitees(organization, emails)
        if any(row.user.is_deactivated for row in pending.values()):
            return self._gm.bad_request(get_error_message("CANNOT_INVITE_ADDRESS"))
        # An account of another organization that was turned off comes back
        # only through Reactivate, as on the invite endpoints. Checked before
        # any write.
        turned_off = (
            User.objects.annotate(email_lower=Lower("email"))
            .filter(email_lower__in=emails, is_active=False)
            .exclude(organization=organization)
        )
        if any(account.is_deactivated for account in turned_off):
            return self._gm.bad_request(get_error_message("CANNOT_INVITE_ADDRESS"))
        seats = (
            WorkspaceMembership._base_manager.select_for_update(of=("self",))
            .annotate(email_lower=Lower("user__email"))
            .filter(
                Q(is_active=True, deleted=False)
                | Q(user_id__in=[row.user_id for row in pending.values()]),
                workspace=workspace,
                email_lower__in=emails,
            )
            .order_by("pk")
        )
        existing_seats = {seat.user_id: seat for seat in seats}
        if not has_org_permission and not can_assign_workspace_level(
            actor_ws_level,
            max((level for _, _, level in assignments), default=0),
            max((seat.level_or_legacy for seat in existing_seats.values()), default=0),
        ):
            return self._gm.forbidden_response(
                get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
            )
        # A pending invite is extended or changed only by an actor who could
        # change it on the members role endpoint: below org Admin, one they
        # could have sent; an org Admin, one ranked below them.
        named_accounts = User.objects.annotate(email_lower=Lower("email")).filter(
            email_lower__in=emails
        )
        for account in named_accounts.order_by("pk"):
            if has_org_permission:
                allowed = actor_outranks_pending_invites(
                    organization=organization,
                    actor_level=Level.from_string(org_role),
                    target_user=account,
                )
            else:
                allowed = actor_may_rewrite_pending_invites(
                    organization=organization, actor=user, target_user=account
                )
            if not allowed:
                return self._gm.forbidden_response(
                    get_error_message("ROLE_ASSIGN_FORBIDDEN")
                )

        for user_email, user_role, ws_level in assignments:
            ws_role = Level.to_ws_role(ws_level)
            account_created = False
            try:
                # Find user in organization
                waiting_membership = pending.get(user_email)
                target_user = (
                    waiting_membership.user
                    if waiting_membership is not None
                    else User.objects.filter(
                        email__iexact=user_email, organization=organization
                    ).first()
                )

                if not target_user:
                    # Check if user is invited to organization
                    org_membership = OrganizationMembership.objects.filter(
                        user__email__iexact=user_email,
                        organization=organization,
                        is_active=True,
                    ).first()

                    if org_membership:
                        target_user = org_membership.user
                    else:
                        # Check if user exists in another organization, an
                        # account still to be activated there included. One
                        # turned off was refused above.
                        user_in_other_org = (
                            User.objects.filter(email__iexact=user_email)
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
                                    OrganizationMembership.objects.create(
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
                                errors.append(
                                    {
                                        "email": user_email,
                                        "error": f"Failed to invite existing user: {str(e)}",
                                    }
                                )
                                continue
                        else:
                            # Create new user for this organization
                            try:
                                name = _name_from_email(user_email)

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
                                target_user = User.objects.create(
                                    email=user_email,
                                    name=name,
                                    organization=organization,
                                    invited_by=user,
                                    organization_role=org_role,
                                    is_active=False,  # User needs to activate account
                                    config={"defaultWorkspaceId": str(workspace.id)},
                                )
                                account_created = True

                                # Set password
                                target_user.set_password(password)
                                target_user.save()

                                uidb64 = urlsafe_base64_encode(
                                    force_bytes(target_user.pk)
                                )
                                token = default_token_generator.make_token(target_user)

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
                                errors.append(
                                    {
                                        "email": user_email,
                                        "error": f"Failed to create new user: {str(e)}",
                                    }
                                )
                                continue

                # Check if user is already in workspace
                existing_membership = existing_seats.get(target_user.pk)

                if existing_membership is None:
                    action = "added"
                elif (existing_membership.role, existing_membership.level) != (
                    ws_role,
                    ws_level,
                ):
                    action = "role_updated"
                else:
                    action = "already_member"

                # A savepoint per address: an error below rolls back the raise
                # and the link reset together, never one without the other.
                with transaction.atomic():
                    grants_before = pending_invite_grants(organization, target_user)
                    if waiting_membership is not None:
                        existing_seats[target_user.pk] = assign_pending_workspace_seat(
                            org_membership=waiting_membership,
                            workspace=workspace,
                            seat=existing_membership,
                            level=ws_level,
                            actor=user,
                        )
                        # The pending invite now holds this actor's choices, so
                        # it names them as the inviter, whatever their rank.
                        record_invite_editor(
                            organization=organization,
                            target_user=target_user,
                            actor=user,
                        )
                        # A raise makes accept links sent before it unusable;
                        # the invitee is sent a new one.
                        invalidate_invite_links_after_raise(
                            organization=organization,
                            target_user=target_user,
                            before=grants_before,
                            resend_from=user,
                        )
                    elif existing_membership is None:
                        link = {}
                        if not account_created and is_legacy_org_account(
                            target_user, organization
                        ):
                            # An existing account read from the legacy user
                            # fields keeps its org role: no Viewer org
                            # membership is created in its place.
                            link["organization_membership"] = None
                        existing_seats[target_user.pk] = create_workspace_membership(
                            workspace=workspace,
                            user=target_user,
                            role=ws_role,
                            level=ws_level,
                            invited_by=user,
                            **link,
                        )
                    elif action == "role_updated":
                        # A pending invite's entry for this workspace changes
                        # too.
                        set_member_workspace_role(
                            organization=organization,
                            target_user=target_user,
                            membership=existing_membership,
                            role=ws_role,
                            level=ws_level,
                        )
                        record_invite_editor(
                            organization=organization,
                            target_user=target_user,
                            actor=user,
                        )
                        invalidate_invite_links_after_raise(
                            organization=organization,
                            target_user=target_user,
                            before=grants_before,
                            resend_from=user,
                        )
                added_users.append(
                    {
                        "email": target_user.email,
                        "name": target_user.name,
                        "role": user_role,
                        "action": action,
                    }
                )

            except Exception as e:
                errors.append(
                    {"email": user_email, "error": f"Failed to add user: {str(e)}"}
                )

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
                has_workspace_permission = (
                    workspace_membership.role == OrganizationRoles.WORKSPACE_ADMIN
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
