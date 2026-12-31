import re
import ssl
from dataclasses import dataclass
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import F, Q
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import MemberWorkspaceAuthentication
from accounts.invite_tokens import invite_token_generator
from accounts.key_cache import revoke_keys_on_commit
from accounts.models import Organization, OrgApiKey, User
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import (
    MemberWorkspaceScope,
    RefuseOrgApiKeyChanges,
    RequiresUserSignIn,
    refuse_org_api_key_change,
    refuse_support_session,
)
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
from accounts.services.builder_plan_limit import (
    enforce_new_builder_seats,
    is_builder_level,
)
from accounts.services.invite_identity import InviteAddressRefused
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    _refuse_peer_workspace_admin_rows,
    lock_member_role_rows,
    locked_org_level,
)
from accounts.services.offboarding import holds_workspace_admin_seat
from accounts.services.workspace_members import seats_still_in_organization
from accounts.services.workspace_membership import (
    ORGANIZATION_ROLE_VALUES,
    UnknownWorkspaceRole,
    create_workspace_membership,
    workspace_role_and_level,
)
from accounts.utils import (
    persist_pending_org_invite,
    resolve_org,
    resolve_org_role,
    workspace_invite_has_deactivated_account,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_gating import FeatureUnavailable
from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    _is_workspace_bound_key,
    bound_key_names_other_workspace,
)
from tfc.permissions.utils import (
    can_invite_at_level,
    get_effective_workspace_level,
    get_org_membership,
)
from tfc.settings import settings
from tfc.utils.api_contracts import validated_request
from tfc.utils.email import email_helper
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)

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


WORKSPACE_LIMIT_RESOURCE = "workspaces"
PLANS_UPGRADE_URL = "/dashboard/settings/pricing"


def _workspace_plan_limit(organization, current_count: int) -> tuple[int | None, bool]:
    """Return ``(limit, refused)`` for the org's next workspace.

    ``limit`` is the effective workspace limit, or None when uncapped.
    ``refused`` is True when the Pricing V2 reader refused outright; the
    limit it reported is returned as-is so the refusal names the real
    contract limit.

    Pricing V2 state (plan ladder plus any active contract override) is the
    authority when the cloud reader is installed; otherwise the plan
    entitlement is used. -1 and an unconfigured entitlement mean uncapped.
    """
    try:
        from ee.cloud.billing import entitlements_v2 as ev2
    except ImportError:
        ev2 = None
    if ev2 is not None:
        try:
            result = ev2.check_v2_limit(
                organization,
                WORKSPACE_LIMIT_RESOURCE,
                current_or_requested=current_count,
                increment=1,
            )
        except Exception:
            logger.warning(
                "workspace_v2_limit_check_failed",
                org_id=str(organization.id),
                exc_info=True,
            )
        else:
            if isinstance(result, dict):
                limit = result.get("limit")
                if result.get("allowed") is True:
                    return None, False
                # A V2 refusal always refuses, whatever limit it reports.
                if isinstance(limit, int) and not isinstance(limit, bool):
                    return limit, True
                return current_count, True

    from ee.usage.services.entitlements import Entitlements

    limit = Entitlements.get_entitlement(
        str(organization.id), WORKSPACE_LIMIT_RESOURCE, use_cache=False
    )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        return None, False
    return limit, False


def enforce_workspace_plan_limit(organization) -> None:
    """Refuse a new workspace once the org is at its plan or contract limit.

    Workspace counts are a cloud-plan concept, so self-hosted deployments are
    uncapped. The caller must hold a transaction: the organization row is
    locked so concurrent creates cannot both pass the count.
    """
    try:
        from ee.usage.deployment import DeploymentMode
    except ImportError:
        return
    if not DeploymentMode.is_cloud():
        return

    Organization.objects.select_for_update(no_key=True).filter(
        pk=organization.pk
    ).first()
    current_count = Workspace.objects.filter(
        organization=organization, is_active=True
    ).count()
    try:
        limit, refused = _workspace_plan_limit(organization, current_count)
    except Exception:
        logger.exception("workspace_limit_check_failed", org_id=str(organization.id))
        raise FeatureUnavailable(
            WORKSPACE_LIMIT_RESOURCE,
            detail="Feature entitlement service is unavailable.",
            metadata={"resource": WORKSPACE_LIMIT_RESOURCE},
        ) from None
    if not refused and (limit is None or current_count < limit):
        return

    noun = "workspace" if limit == 1 else "workspaces"
    raise FeatureUnavailable(
        WORKSPACE_LIMIT_RESOURCE,
        detail=(
            f"Your plan allows {limit} {noun} and this organization has "
            f"{current_count}. Upgrade your plan to create more workspaces."
        ),
        code="ENTITLEMENT_LIMIT",
        upgrade_cta={"text": "View plans", "url": PLANS_UPGRADE_URL},
        metadata={
            "resource": WORKSPACE_LIMIT_RESOURCE,
            "current_usage": current_count,
            "limit": limit,
            "upgrade_url": PLANS_UPGRADE_URL,
        },
    )


WORKSPACE_NAME_MAX_LENGTH = 255
WORKSPACE_NAME_TOO_LONG = (
    f"Workspace name can have at most {WORKSPACE_NAME_MAX_LENGTH} characters"
)


def _deliver_workspace_emails(
    pending_emails: list[tuple[str, str, dict, list[str], str]],
    *,
    workspace_id: str,
    event_name: str,
) -> None:
    """Send queued workspace invitation emails after the DB transaction commits.

    Mail errors can repeat the address, password or link: log only the failure
    class and identifiers, never the message text or recipients.
    """
    for subject, template, context, recipients, user_id in pending_emails:
        try:
            email_helper(subject, template, context, recipients)
        except Exception as exc:  # noqa: BLE001 - post-commit mail boundary
            logger.error(
                event_name,
                workspace_id=workspace_id,
                user_id=user_id,
                error_type=type(exc).__name__,
            )


def _name_from_email(email):
    """The display name given to an account created from an invite address."""
    name = re.sub(r"[0-9._-]+", " ", email.split("@")[0])
    return " ".join(word.capitalize() for word in name.split())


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
        # A bound key reads only its own workspace's detail.
        if workspace_id and bound_key_names_other_workspace(request, workspace_id):
            return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
        user = request.user
        organization = resolve_org(request)
        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        org_level = user.get_membership_level(organization)
        if org_level is None:
            return self._gm.forbidden_response(get_error_message("NOT_ORG_MEMBER"))

        if org_level < Level.ADMIN:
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
        elif _is_workspace_bound_key(request):
            # A bound key lists only its own workspace.
            if bound_key_names_other_workspace(request, None):
                return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
            workspaces = workspaces.filter(id=request.org_api_key.workspace_id)

        # Apply ordering
        workspaces = workspaces.order_by("-created_at")

        workspace_list = list(workspaces)
        workspace_ids = [ws.id for ws in workspace_list]
        member_counts: dict = {}
        if workspace_ids:
            all_seats = WorkspaceMembership.no_workspace_objects.filter(
                workspace_id__in=workspace_ids, is_active=True
            ).select_related("user", "organization_membership")
            valid_seats = _filter_non_deactivated_seats(
                seats_still_in_organization(all_seats, organization)
            )
            for seat in valid_seats:
                member_counts[seat.workspace_id] = (
                    member_counts.get(seat.workspace_id, 0) + 1
                )

        workspace_data = []
        for workspace in workspace_list:
            member_count = member_counts.get(workspace.id, 0)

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
                    "created_by": (
                        workspace.created_by.name if workspace.created_by else None
                    ),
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
        """Create a new workspace.

        Requires an active Admin or Owner organization membership; an account without an active Admin/Owner membership or legacy admin
        role in the resolved organization fails closed with HTTP 403.
        """
        if kwargs.get("workspace_id"):
            return self._gm.bad_request(
                "Workspace detail POST is not supported; use /accounts/workspaces/ to create a workspace"
            )

        # Inviting members with the new workspace is a member change; refuse
        # organization API keys before any role, workspace, or name checks.
        emails = request.validated_data.get("emails", [])
        if emails:
            refuse_org_api_key_change(request)

        # A bound key acts only in its own workspace, so it creates none.
        if _is_workspace_bound_key(request):
            return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)

        organization = resolve_org(request)
        if not organization:
            return self._gm.bad_request(
                get_error_message("USER_ORGANIZATION_CONNECTION_ERROR")
            )

        # Hold the creator's authority stable until all seats have been granted.
        # Take the revision writer first, matching User.save's lock order.
        with cooperative_pg_response_writer():
            user = (
                User.objects.select_for_update(no_key=True)
                .filter(pk=request.user.pk, is_active=True)
                .first()
            )
        if user is None:
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))
        memberships = OrganizationMembership.no_workspace_objects.filter(
            user=user,
            organization=organization,
        ).select_for_update(no_key=True)
        org_membership = memberships.first()
        if org_membership is None:
            # Order the legacy role check against the FK check on a first membership.
            # Lock any membership that committed while we waited for the account.
            User.objects.select_for_update().get(pk=user.pk)
            org_membership = memberships.first()
        if org_membership is None:
            actor_level = user.get_membership_level(organization)
        else:
            actor_level = (
                org_membership.level_or_legacy if org_membership.is_active else None
            )
        if actor_level is None or actor_level < Level.ADMIN:
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        workspace_name = request.validated_data.get("name")
        if not workspace_name:
            return self._gm.bad_request("Workspace name is required")
        shown_name = request.validated_data.get("display_name") or workspace_name
        if max(len(workspace_name), len(shown_name)) > WORKSPACE_NAME_MAX_LENGTH:
            return self._gm.bad_request(WORKSPACE_NAME_TOO_LONG)

        # Check if workspace already exists
        if Workspace.objects.filter(
            name=workspace_name, organization=organization
        ).exists():
            return self._gm.bad_request("Workspace with this name already exists")

        # Refuse past the plan / contract workspace limit (Cloud only).
        enforce_workspace_plan_limit(organization)

        # Validate emails and role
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

        invite_level = Level.STRING_TO_LEVEL.get(role)
        if emails and (
            invite_level is None or not can_invite_at_level(actor_level, invite_level)
        ):
            return self._gm.forbidden_response(
                get_error_message("INVITE_LEVEL_FORBIDDEN"),
            )

        try:
            if workspace_invite_has_deactivated_account(emails):
                return self._gm.bad_request(get_error_message("CANNOT_INVITE_ADDRESS"))

            # Lock every user row found by requested email (including accounts
            # in other organizations) in canonical pk order before the org lock.
            normalized_emails = sorted(
                {e.strip().lower() for e in emails if isinstance(e, str) and e.strip()}
            )
            if normalized_emails:
                email_q = Q()
                for normalized_email in normalized_emails:
                    email_q |= Q(email__iexact=normalized_email)
                list(
                    User.objects.select_for_update(no_key=True)
                    .filter(email_q)
                    .order_by("pk")
                )

            # Create new workspace under a per-org row lock so concurrent
            # requests cannot race past the active workspace plan limit.
            with transaction.atomic():
                Organization.objects.select_for_update(no_key=True).get(
                    pk=organization.pk
                )
                if Workspace.objects.filter(
                    name=workspace_name, organization=organization
                ).exists():
                    return self._gm.bad_request(
                        "Workspace with this name already exists"
                    )
                workspace = Workspace.objects.create(
                    name=workspace_name,
                    display_name=shown_name,
                    description=request.validated_data.get("description", ""),
                    organization=organization,
                    created_by=user,
                )

            # Add creator as workspace admin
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
            other_org_users: list[dict[str, str]] = []
            pending_emails: list[tuple[str, str, dict, list[str], str]] = []
            seen_emails: set[str] = set()
            from accounts.services.invite_identity import (
                InviteAddressRefused,
                resolve_invite_account,
            )

            for raw_email in emails:
                # Keep the submitted spelling for exact-first resolution; new
                # addresses are stored lower-case, as the other invite paths do.
                submitted_email = raw_email.strip()
                email = submitted_email.lower()
                if email in seen_emails:
                    continue
                seen_emails.add(email)
                try:
                    member = resolve_invite_account(submitted_email, allow_new=True)
                except InviteAddressRefused:
                    failed_users.append(
                        {
                            "email": email,
                            "error": get_error_message("CANNOT_INVITE_ADDRESS"),
                        }
                    )
                    continue

                if member is not None:
                    has_active_org_membership = (
                        OrganizationMembership.no_workspace_objects.filter(
                            user=member, organization=organization, is_active=True
                        ).exists()
                    )
                    if not has_active_org_membership:
                        failed_users.append(
                            {
                                "email": email,
                                "error": get_error_message("CANNOT_INVITE_ADDRESS"),
                            }
                        )
                        continue
                    # Don't create duplicate membership for creator
                    if member != user:
                        member_org_mem = (
                            OrganizationMembership.no_workspace_objects.filter(
                                user=member, organization=organization, is_active=True
                            ).first()
                        )
                        create_workspace_membership(
                            workspace=workspace,
                            user=member,
                            role=role,
                            level=invite_level,
                            organization_membership=member_org_mem,
                            invited_by=user,
                        )
                        added_users.append(email)
                else:
                    if False:
                        pass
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

                            # Determine organization role
                            if role in organization_level_roles:
                                # Role is organization-level, use it for org role
                                org_role = role
                            else:
                                # Role is workspace-level, don't set organization role
                                # User will only have workspace-level access
                                org_role = None

                            with transaction.atomic():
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
                                new_member.set_unusable_password()
                                new_member.save()

                                # Add user to workspace
                                create_workspace_membership(
                                    workspace=workspace,
                                    user=new_member,
                                    role=role,
                                    level=invite_level,
                                    invited_by=user,
                                )

                            uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
                            token = invite_token_generator.make_token(new_member)

                            # Queue invitation email for delivery only after commit.
                            ssl_context = ssl.create_default_context()
                            pending_emails.append(
                                (
                                    f"You are invited to join {organization.display_name if organization.display_name else organization.name} - Future AGI",
                                    "member_invite.html",
                                    {
                                        "org_name": organization.display_name
                                        or organization.name,
                                        "workspace_name": workspace.display_name,
                                        "invited_by": user.name,
                                        "email": email,
                                        "app_url": settings.APP_URL,
                                        "ssl": ssl_context,
                                        "uid": str(uidb64),
                                        "token": token,
                                    },
                                    [email],
                                    str(new_member.pk),
                                )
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

            if pending_emails:
                ws_id = str(workspace.id)
                queued = list(pending_emails)
                transaction.on_commit(
                    lambda: _deliver_workspace_emails(
                        queued,
                        workspace_id=ws_id,
                        event_name="workspace_new_member_email_failed",
                    )
                )

            return self._gm.create_response(response_data)

        except FeatureUnavailable:
            raise
        except Exception as e:
            transaction.set_rollback(True)
            logger.exception(f"Failed to create workspace: {str(e)}")
            return self._gm.bad_request("Failed to create workspace")

    @validated_request(
        request_serializer=WorkspaceUpdateRequestSerializer,
        responses={200: WorkspaceUpdateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def put(self, request, workspace_id=None, *args, **kwargs):
        """Update workspace details"""
        # Whether production data may be imported is decided by a person's own
        # sign-in. Refused ahead of any read or write, so the other fields sent
        # with it are not saved either.
        if "allow_production_scenarios" in request.validated_data:
            RequiresUserSignIn().has_permission(request, self)
            refuse_support_session(request)

        if not workspace_id:
            return self._gm.bad_request("workspace_id is required")

        # A bound key updates only its own workspace.
        if bound_key_names_other_workspace(request, workspace_id):
            return self._gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)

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

        # The rule the settings page shows its Save by: an older seat stores the
        # label "Workspace Admin" where a newer one stores the role value.
        has_workspace_permission = not has_org_permission and (
            holds_workspace_admin_seat(user, workspace)
        )

        if not (has_org_permission or has_workspace_permission):
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        if "display_name" in request.validated_data:
            if len(request.validated_data["display_name"]) > WORKSPACE_NAME_MAX_LENGTH:
                return self._gm.bad_request(WORKSPACE_NAME_TOO_LONG)

        # Save only the fields sent. The row was read earlier in the request, so
        # saving all of it could undo a change made since, such as an admin
        # turning allow_production_scenarios off.
        update_fields = ["updated_at"]
        for field in ("display_name", "description", "allow_production_scenarios"):
            if field in request.validated_data:
                setattr(workspace, field, request.validated_data[field])
                update_fields.append(field)

        workspace.save(update_fields=update_fields)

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

        # The gateway keys made for this workspace alone (agent and deployment grant
        # keys) are revoked first. A key that the gateway does not confirm is marked
        # revoked here and left out of its next key list, and after a call without
        # an answer the gateway is not asked again, so it cannot refuse the delete.
        # Other keys serve the organization's applications and go on working.
        from django.utils import timezone

        from agentcc.services.auth_bridge import retire_workspace_keys

        delete_started_at = timezone.now()
        handled_key_ids: set[object] = set()
        retire_workspace_keys(
            workspace, confirmed_ids=handled_key_ids, continue_on_error=True
        )

        # Both writes land together or not at all, so a failure part way never
        # leaves active memberships in an inactive workspace. Lock affected
        # members in deterministic ascending id order (matching member-removal
        # paths) and re-check remaining active workspace seats so a concurrent
        # removal or delete never strands a member with zero active workspaces.
        with transaction.atomic():
            member_user_ids = list(
                WorkspaceMembership.no_workspace_objects.filter(
                    workspace=workspace,
                    is_active=True,
                )
                .order_by("user_id")
                .values_list("user_id", flat=True)
                .distinct()
            )
            if member_user_ids:
                # Canonical batched PK-ordered locks: ALL User -> ALL OrganizationMembership
                # before locking Workspace and WorkspaceMembership rows.
                list(
                    User.objects.select_for_update(no_key=True)
                    .filter(pk__in=member_user_ids)
                    .order_by("pk")
                )
                list(
                    OrganizationMembership.all_objects.select_for_update()
                    .filter(organization=organization, user_id__in=member_user_ids)
                    .order_by("pk")
                )

            locked_workspace = (
                Workspace.no_workspace_objects.select_for_update(no_key=True)
                .filter(pk=workspace.pk, organization=organization, is_active=True)
                .first()
            )
            if locked_workspace is None:
                return self._gm.not_found("Workspace not found")
            if locked_workspace.is_default:
                return self._gm.bad_request("Cannot delete default workspace")
            workspace = locked_workspace

            all_active_seats = (
                list(
                    WorkspaceMembership.no_workspace_objects.select_for_update(
                        of=("self",)
                    )
                    .filter(
                        user_id__in=member_user_ids,
                        workspace__organization=organization,
                        workspace__is_active=True,
                        workspace__deleted=False,
                        is_active=True,
                    )
                    .select_related("user", "organization_membership")
                    .order_by("pk")
                )
                if member_user_ids
                else []
            )
            active_seats = [
                seat for seat in all_active_seats if seat.workspace_id == workspace.pk
            ]
            other_ws_user_ids = {
                seat.user_id
                for seat in all_active_seats
                if seat.workspace_id != workspace.pk
            }
            sole_seats = [
                seat for seat in active_seats if seat.user_id not in other_ws_user_ids
            ]
            if sole_seats:
                default_ws = (
                    Workspace.no_workspace_objects.filter(
                        organization=organization,
                        is_default=True,
                        is_active=True,
                        deleted=False,
                    )
                    .exclude(pk=workspace.pk)
                    .first()
                )
                if default_ws is None:
                    affected = ", ".join(
                        sorted(
                            {
                                seat.user.email or str(seat.user_id)
                                for seat in sole_seats
                            }
                        )
                    )
                    return self._gm.bad_request(
                        "Cannot delete workspace because the organization has no "
                        f"default workspace for sole-workspace members: {affected}"
                    )
                for seat in sole_seats:
                    capped_level = min(seat.level_or_legacy, Level.WORKSPACE_MEMBER)
                    WorkspaceMembership._base_manager.update_or_create(
                        workspace=default_ws,
                        user_id=seat.user_id,
                        defaults={
                            "organization_membership": seat.organization_membership,
                            "level": capped_level,
                            "role": Level.to_ws_role(capped_level),
                            "is_active": True,
                            "deleted": False,
                            "deleted_at": None,
                            "invited_by": user,
                        },
                    )

            # Soft delete workspace
            locked_workspace.is_active = False
            locked_workspace.save(update_fields=["is_active", "updated_at"])

            # Remove all workspace memberships
            WorkspaceMembership.no_workspace_objects.filter(
                workspace=locked_workspace
            ).update(is_active=False)

            from tracer.services.attachments.retention import (
                fence_workspace,
                run_deletion_hook,
            )

            # Deny attachment reads in every project of the workspace; the lifecycle
            # sweep then tombstones their occurrences and the erase drain the bytes.
            # The hook runs in a savepoint, so it never fails the delete.
            run_deletion_hook(fence_workspace, workspace_id=locked_workspace.id)

        # Revoke any such keys stored while the delete ran; keys handled in the
        # first pass are skipped, and each late key is attempted on the gateway
        # and marked revoked locally.
        retire_workspace_keys(
            workspace,
            resend_revoked=False,
            resend_revoked_since=delete_started_at,
            skip_revoked_ids=handled_key_ids,
            continue_on_error=True,
        )

        return self._gm.success_response({"message": "Workspace deleted successfully"})


def _deactivated_user_ids(users) -> set:
    inactive_ids = [u.id for u in users if u is not None and not u.is_active]
    if not inactive_ids:
        return set()
    return set(
        User.objects.filter(id__in=inactive_ids)
        .filter(User.ever_activated_q())
        .values_list("id", flat=True)
    )


def _filter_non_deactivated_seats(seats):
    deactivated_ids = _deactivated_user_ids([seat.user for seat in seats])
    if not deactivated_ids:
        return seats
    return [seat for seat in seats if seat.user_id not in deactivated_ids]


def _active_org_inviter_ids(seats, organization) -> set:
    inviters = {
        seat.invited_by_id: seat.invited_by
        for seat in seats
        if seat.invited_by_id is not None
    }
    if not inviters:
        return set()

    inviter_ids = list(inviters)
    active_member_ids = set(
        OrganizationMembership.objects.filter(
            organization=organization,
            user_id__in=inviter_ids,
            is_active=True,
            deleted=False,
        ).values_list("user_id", flat=True)
    )
    legacy_candidates = [
        uid
        for uid, inviter in inviters.items()
        if uid not in active_member_ids and inviter.organization_id == organization.id
    ]
    if legacy_candidates:
        users_with_any_row = set(
            OrganizationMembership._base_manager.filter(
                organization=organization, user_id__in=legacy_candidates
            ).values_list("user_id", flat=True)
        )
        active_member_ids.update(
            uid for uid in legacy_candidates if uid not in users_with_any_row
        )

    deactivated = _deactivated_user_ids(
        [inviters[uid] for uid in active_member_ids if uid in inviters]
    )
    return active_member_ids - deactivated


@dataclass
class _LockedMemberTargets:
    """Membership rows locked once for WorkspaceMembershipView.post."""

    target_ids: set
    users_by_id: dict
    org_users_by_email: dict
    live_org_memberships: list
    active_org_memberships_by_email: dict
    removed_org_member_ids: frozenset


def _membership_waiting_on_invite(account, organization):
    """The inactive membership of a person who has not accepted their pending
    invite here yet, or None when it was removed or turned off.

    The caller holds the locks on the account and its membership rows. The
    paths that send, change, cancel or accept an invite lock the account
    first, so the invite is only read here.
    """
    invite = (
        OrganizationInvite.pending_for(account)
        .filter(organization=organization)
        .first()
    )
    if invite is None:
        return None
    # The row OrganizationInvite.accept() makes active.
    membership = (
        OrganizationMembership.all_objects.filter(
            user=account, organization=organization
        )
        .order_by("deleted", F("deleted_at").desc(nulls_last=True), "-updated_at")
        .first()
    )
    if membership is None or invite.is_for_removed_membership(account, membership):
        return None
    return membership


def _has_removed_org_membership(target_user, organization) -> bool:
    if OrganizationMembership.objects.filter(
        user=target_user,
        organization=organization,
        is_active=True,
        deleted=False,
    ).exists():
        return False
    return OrganizationMembership._base_manager.filter(
        user=target_user, organization=organization
    ).exists()


class WorkspaceMembershipView(APIView):
    authentication_classes = [MemberWorkspaceAuthentication]
    permission_classes = [IsAuthenticated, MemberWorkspaceScope, RefuseOrgApiKeyChanges]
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

        # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN,
        # by the caller's stored levels; role text only where no membership
        # row exists.
        caller_membership = get_org_membership(user, organization=organization)
        if caller_membership is not None:
            has_org_permission = caller_membership.level_or_legacy >= Level.ADMIN
        else:
            org_role = resolve_org_role(user, organization)
            has_org_permission = bool(
                org_role
                and org_role in [OrganizationRoles.OWNER, OrganizationRoles.ADMIN]
            )

        has_workspace_permission = False
        if not has_org_permission:
            # A workspace_admin seat counts only while its holder is still in
            # the organization: a seat granted after removal links to no membership.
            ws_level = get_effective_workspace_level(
                user, workspace.id, organization=organization
            )
            has_workspace_permission = (
                ws_level is not None and ws_level >= Level.WORKSPACE_ADMIN
            )

        if not (has_org_permission or has_workspace_permission):
            return self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        # Get workspace members. A seat left behind by someone no longer in the
        # organization is neither listed nor found, as in the other member list.
        memberships = WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, is_active=True
        ).select_related("user", "organization_membership", "invited_by")
        if member_id:
            memberships = memberships.filter(user_id=member_id)
        seats = _filter_non_deactivated_seats(
            seats_still_in_organization(memberships, organization)
        )
        if member_id and not seats:
            return self._gm.not_found("User not found in workspace")

        active_inviters = _active_org_inviter_ids(seats, organization)
        members_data = []
        for membership in seats:
            inviter_name = (
                membership.invited_by.name
                if membership.invited_by_id in active_inviters
                and membership.invited_by is not None
                else None
            )
            members_data.append(
                {
                    "user_id": str(membership.user.id),
                    "email": membership.user.email,
                    "name": membership.user.name,
                    "role": membership.role,
                    "joined_at": membership.created_at.strftime("%Y-%m-%d"),
                    "invited_by": inviter_name,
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

        # Check permissions: allow org-level OWNER/ADMIN or workspace-level ADMIN.
        # The caller's organization level is their membership's level, which
        # decides over its role text, here and for the roles granted below.
        actor_level = user.get_membership_level(organization) or 0
        has_org_permission = actor_level >= Level.ADMIN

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

        emails = [
            email
            for user_data in users_data
            if (email := (user_data.get("email") or "").strip().lower())
        ]

        # Below org Admin, reject forbidden target roles before locking rows.
        if not has_org_permission:
            role_refusal = self._sub_admin_requested_role_refusal(users_data)
            if role_refusal is not None:
                return role_refusal

        # Lock every existing candidate account and its membership rows once
        # in canonical pk order so the grant check and attach loop act on the
        # same locked membership snapshot.
        locked_targets = self._lock_member_targets(organization, workspace, emails)

        # Below org Admin, the rules of the workspace role-update and removal
        # paths apply, checked for every entry before the first write.
        if not has_org_permission:
            refusal = self._sub_admin_grant_refusal(
                organization,
                workspace,
                users_data,
                locked_targets=locked_targets,
            )
            if refusal is not None:
                return refusal

        if workspace_invite_has_deactivated_account(emails):
            return self._gm.bad_request(get_error_message("CANNOT_INVITE_ADDRESS"))

        # The whole batch is checked before the first write, outside the
        # per-entry error handling below, so a refusal stays a 402.
        enforce_new_builder_seats(
            organization,
            self._builder_seat_targets(organization, users_data, locked_targets),
        )

        # Define organization-level and workspace-level roles
        organization_level_roles = [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
            OrganizationRoles.MEMBER,
            OrganizationRoles.MEMBER_VIEW_ONLY,
        ]
        added_users = []
        errors = []
        pending_emails: list[tuple[str, str, dict, list[str], str]] = []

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
                # Resolve user and live-membership state from the locked snapshot.
                target_user = locked_targets.org_users_by_email.get(user_email)
                waiting_membership = None

                if (
                    target_user
                    and target_user.pk in locked_targets.removed_org_member_ids
                ):
                    # Someone who has not accepted their invite yet gets the
                    # seat now and can use it once they accept. A removed
                    # member is refused.
                    waiting_membership = _membership_waiting_on_invite(
                        target_user, organization
                    )
                    if waiting_membership is None:
                        errors.append(
                            {
                                "email": user_email,
                                "error": "User does not have an active organization membership",
                            }
                        )
                        continue

                if not target_user:
                    org_membership = locked_targets.active_org_memberships_by_email.get(
                        user_email
                    )

                    if org_membership:
                        target_user = locked_targets.users_by_id.get(
                            org_membership.user_id
                        )
                    else:
                        # An address whose account is in another
                        # organization gets a real invite that waits for its
                        # accept, as on /accounts/organization/invite/, and the
                        # same answer as an unknown address. Its own
                        # organization is not changed.
                        user_in_other_org = (
                            User.objects.filter(email__iexact=user_email)
                            .exclude(organization=organization)
                            .exists()
                        )

                        if user_in_other_org:
                            from accounts.views.rbac_views import (
                                invite_account_from_another_org,
                            )

                            try:
                                invite_account_from_another_org(
                                    organization,
                                    user,
                                    user_email,
                                    (
                                        Level.from_string(user_role)
                                        if user_role in organization_level_roles
                                        else Level.VIEWER
                                    ),
                                    [
                                        {
                                            "workspace_id": str(workspace.id),
                                            "level": stored_level,
                                        }
                                    ],
                                    below_admin=not has_org_permission,
                                )
                            except InviteAddressRefused:
                                errors.append(
                                    {
                                        "email": user_email,
                                        "error": get_error_message(
                                            "CANNOT_INVITE_ADDRESS"
                                        ),
                                    }
                                )
                                continue
                            added_users.append(
                                {
                                    "email": user_email,
                                    "name": _name_from_email(user_email),
                                    "role": stored_role,
                                    "action": "added",
                                }
                            )
                            continue
                        else:
                            # Create new user for this organization
                            try:
                                name = _name_from_email(user_email)

                                # Determine organization role
                                if user_role in organization_level_roles:
                                    # Role is organization-level, use it for org role
                                    org_role = user_role
                                else:
                                    # Role is workspace-level, don't set organization role
                                    # User will only have workspace-level access
                                    org_role = None

                                with transaction.atomic():
                                    # Create new user
                                    target_user = User.objects.create(
                                        email=user_email,
                                        name=name,
                                        organization=organization,
                                        invited_by=user,
                                        organization_role=org_role,
                                        is_active=False,  # User needs to activate account
                                        config={
                                            "defaultWorkspaceId": str(workspace.id)
                                        },
                                    )

                                    # Account has no usable password until the invitee sets one via the link
                                    target_user.set_unusable_password()
                                    target_user.save()
                                    locked_targets.org_users_by_email[user_email] = (
                                        target_user
                                    )
                                    locked_targets.users_by_id[target_user.pk] = (
                                        target_user
                                    )

                                # The accept link needs a pending invite.
                                persist_pending_org_invite(
                                    organization=organization,
                                    target_email=user_email,
                                    org_role=org_role,
                                    workspace_role=stored_role,
                                    workspaces=[workspace],
                                    invited_by=user,
                                )

                                uidb64 = urlsafe_base64_encode(
                                    force_bytes(target_user.pk)
                                )
                                token = invite_token_generator.make_token(target_user)

                                # Queue invitation email for delivery only after commit.
                                ssl_context = ssl.create_default_context()
                                pending_emails.append(
                                    (
                                        f"You are invited to join {organization.display_name if organization.display_name else organization.name} - Future AGI",
                                        "member_invite.html",
                                        {
                                            "org_name": organization.display_name
                                            or organization.name,
                                            "workspace_name": workspace.display_name
                                            or workspace.name,
                                            "invited_by": user.name,
                                            "email": user_email,
                                            "app_url": settings.APP_URL,
                                            "ssl": ssl_context,
                                            "uid": str(uidb64),
                                            "token": token,
                                        },
                                        [user_email],
                                        str(target_user.pk),
                                    )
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

                if target_user is None:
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
                    membership_link = (
                        {"organization_membership": waiting_membership}
                        if waiting_membership is not None
                        else {}
                    )
                    create_workspace_membership(
                        workspace=workspace,
                        user=target_user,
                        role=stored_role,
                        level=stored_level,
                        invited_by=user,
                        **membership_link,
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
            transaction.set_rollback(True)
            response_data["added_users"] = []
            response_data["errors"] = errors
            return self._gm.bad_request(response_data)

        if pending_emails:
            ws_id = str(workspace.id)
            queued = list(pending_emails)
            transaction.on_commit(
                lambda: _deliver_workspace_emails(
                    queued,
                    workspace_id=ws_id,
                    event_name="workspace_member_email_failed",
                )
            )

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
            # The caller's and the member's account rows, then their membership
            # rows, in the order the other member-changing paths take them.
            # Everything below, the caller's authority included, is read after
            # these locks, so a removal of the same member or a demotion of the
            # caller running alongside is seen before anything is decided.
            locked = lock_member_role_rows(
                organization=organization,
                actor_id=user.pk,
                target_user_id=target_user.pk,
                include_owner_rows=False,
            )
            # The member's active rows across the organization, the caller's
            # row here, and every active Workspace Admin row of this workspace,
            # in one statement in id order, so concurrent removals serialize
            # and count what landed first without AB-BA deadlocks.
            locked_seats = list(
                WorkspaceMembership.no_workspace_objects.select_for_update(of=("self",))
                .filter(
                    Q(user_id=member_id, workspace__organization=organization)
                    | Q(user_id=user.pk, workspace=workspace)
                    | Q(workspace=workspace, role=OrganizationRoles.WORKSPACE_ADMIN),
                    is_active=True,
                )
                .order_by("pk")
            )
            refusal = self._locked_caller_refusal(
                user, organization, workspace, locked, locked_seats
            )
            if refusal is not None:
                return refusal
            has_org_permission = (
                locked_org_level(user, organization, locked.org_memberships)
                >= Level.ADMIN
            )
            try:
                membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=workspace, user_id=member_id, is_active=True
                )
            except WorkspaceMembership.DoesNotExist:
                return self._gm.not_found("User not found in workspace")

            # Below org Admin, org Admins and Owners and other Workspace Admins
            # stay.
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

            # Every org member keeps at least one workspace, regardless of the
            # caller's role; removing the member from the organization is the
            # path to remove their access entirely.
            active_ws_count = WorkspaceMembership.no_workspace_objects.filter(
                user_id=member_id,
                workspace__organization=organization,
                workspace__is_active=True,
                is_active=True,
            ).count()
            if active_ws_count <= 1:
                return self._gm.bad_request(get_error_message("CANNOT_REMOVE_LAST_WS"))

            # Soft delete membership
            membership.is_active = False
            membership.save()
            revoke_keys_on_commit(
                OrgApiKey.no_workspace_objects.filter(
                    user_id=member_id, workspace=workspace
                ),
                disable=False,
            )

        return self._gm.success_response(
            {"message": "User removed from workspace successfully"}
        )

    def _locked_caller_refusal(
        self, user, organization, workspace, locked, locked_seats
    ):
        """The answer refusing a removal when the caller, read again under the
        locks, is no longer an org Admin or Owner nor a Workspace Admin of
        ``workspace``, or None when the removal may go ahead."""
        refused = self._gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))
        if not locked.active_by_id.get(user.pk):
            return refused
        caller_rows = [
            row
            for row in locked.org_memberships
            if row.user_id == user.pk and row.organization_id == organization.pk
        ]
        if caller_rows:
            if not any(row.is_active and not row.deleted for row in caller_rows):
                return refused
        elif user.organization_id != organization.pk:
            return refused
        if locked_org_level(user, organization, locked.org_memberships) >= Level.ADMIN:
            return None
        caller_seat = next(
            (
                seat
                for seat in locked_seats
                if seat.user_id == user.pk and seat.workspace_id == workspace.pk
            ),
            None,
        )
        if caller_seat is None or caller_seat.role != OrganizationRoles.WORKSPACE_ADMIN:
            return refused
        return None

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
        return None

    def _sub_admin_requested_role_refusal(self, users_data):
        for user_data in users_data:
            requested_role = user_data.get("role", OrganizationRoles.WORKSPACE_MEMBER)
            _, requested_level = workspace_role_and_level(requested_role)
            if requested_level >= Level.WORKSPACE_ADMIN:
                return self._gm.forbidden_response(
                    get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
                )
        return None

    def _builder_seat_targets(
        self, organization, users_data, locked_targets
    ) -> list[UUID | None]:
        """Who the batch gives a builder role, once per address: the account id,
        or None for an address with no account in this organization. A removed
        member is left out, because the add loop refuses that entry; a person
        still waiting on their invite gets the seat now, so they count."""
        targets: dict[str, UUID | None] = {}
        for user_data in users_data:
            email = (user_data.get("email") or "").strip().lower()
            _, level = workspace_role_and_level(
                user_data.get("role", OrganizationRoles.WORKSPACE_MEMBER)
            )
            if not email or not is_builder_level(level):
                continue
            account = locked_targets.org_users_by_email.get(email)
            membership = locked_targets.active_org_memberships_by_email.get(email)
            if account is not None:
                if (
                    account.pk not in locked_targets.removed_org_member_ids
                    or _membership_waiting_on_invite(account, organization) is not None
                ):
                    targets[email] = account.pk
            else:
                targets[email] = membership.user_id if membership else None
        return list(targets.values())

    def _lock_member_targets(
        self, organization, workspace, emails
    ) -> _LockedMemberTargets:
        """Lock candidate accounts and their org/workspace memberships in canonical pk order."""
        normalized = {
            str(email).strip().lower() for email in emails if str(email).strip()
        }
        if not normalized:
            return _LockedMemberTargets(
                target_ids=set(),
                users_by_id={},
                org_users_by_email={},
                live_org_memberships=[],
                active_org_memberships_by_email={},
                removed_org_member_ids=frozenset(),
            )

        # Only the accounts the add loop resolves: in this organization by
        # account or by an active membership. No other account is locked.
        accounts = User.objects.filter(email__in=normalized, organization=organization)
        members_here = OrganizationMembership.no_workspace_objects.filter(
            user__email__in=normalized, organization=organization, is_active=True
        )
        target_ids = set(accounts.values_list("pk", flat=True))
        target_ids.update(members_here.values_list("user_id", flat=True))
        if not target_ids:
            return _LockedMemberTargets(
                target_ids=set(),
                users_by_id={},
                org_users_by_email={},
                live_org_memberships=[],
                active_org_memberships_by_email={},
                removed_org_member_ids=frozenset(),
            )

        # The account rows, then the membership rows, each in id order: the
        # order the other member-changing paths take them.
        locked_users = list(
            User.objects.select_for_update(no_key=True)
            .filter(pk__in=target_ids)
            .order_by("pk")
        )
        all_org_memberships = list(
            OrganizationMembership.all_objects.select_for_update()
            .filter(user_id__in=target_ids, organization=organization)
            .order_by("pk")
        )
        list(
            WorkspaceMembership._base_manager.select_for_update()
            .filter(workspace=workspace, user_id__in=target_ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )

        users_by_id = {u.pk: u for u in locked_users}
        org_users_by_email: dict = {}
        for account in locked_users:
            if account.organization_id == organization.pk:
                org_users_by_email.setdefault(account.email.lower(), account)

        rows_by_user: dict = {}
        live_org_memberships: list = []
        active_org_memberships_by_email: dict = {}
        for membership in all_org_memberships:
            rows_by_user.setdefault(membership.user_id, []).append(membership)
            if not membership.deleted:
                live_org_memberships.append(membership)
                if membership.is_active:
                    member_account = users_by_id.get(membership.user_id)
                    if member_account is not None:
                        active_org_memberships_by_email.setdefault(
                            member_account.email.lower(), membership
                        )

        removed_org_member_ids = frozenset(
            uid
            for uid, rows in rows_by_user.items()
            if rows and not any(not row.deleted and row.is_active for row in rows)
        )

        return _LockedMemberTargets(
            target_ids=target_ids,
            users_by_id=users_by_id,
            org_users_by_email=org_users_by_email,
            live_org_memberships=live_org_memberships,
            active_org_memberships_by_email=active_org_memberships_by_email,
            removed_org_member_ids=removed_org_member_ids,
        )

    def _sub_admin_grant_refusal(
        self, organization, workspace, users_data, *, locked_targets=None
    ):
        """The answer refusing an add or role change by a Workspace Admin below
        org Admin, or None when every entry may go ahead.

        As on the workspace role-update paths: the role given is below
        Workspace Admin, and an org Admin or Owner, or a member whose row in
        this workspace is at Workspace Admin, is not changed here. The named
        members' account rows, then their membership rows, are locked first
        and held until the request's transaction ends, so the rows read here
        are the ones the writes after it change."""
        role_refusal = self._sub_admin_requested_role_refusal(users_data)
        if role_refusal is not None:
            return role_refusal

        if locked_targets is None:
            emails = [
                str(user_data.get("email", "")).lower() for user_data in users_data
            ]
            locked_targets = self._lock_member_targets(organization, workspace, emails)

        if not locked_targets.target_ids:
            return None

        if any(
            m.level_or_legacy >= Level.ADMIN
            for m in locked_targets.live_org_memberships
        ):
            return self._gm.forbidden_response(
                get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
            )
        try:
            for target_id in locked_targets.target_ids:
                _refuse_peer_workspace_admin_rows(target_id, [workspace.id])
        except MemberRoleUpdateError as exc:
            return self._gm.forbidden_response(get_error_message(exc.code))
        return None
