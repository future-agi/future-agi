import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import RefusesSupportSession, RequiresUserSignIn
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AdditionalOrganizationCreateResponseSerializer,
    OrganizationCreateRequestSerializer,
    OrganizationCreateResponseSerializer,
    OrganizationNameRequestSerializer,
    OrganizationUpdateRequestSerializer,
    OrganizationUpdateResponseSerializer,
)
from accounts.services.scope_selection import credential_organization_id
from accounts.services.workspace_membership import create_workspace_membership
from accounts.utils import process_post_registration
from tfc.constants.email import default_organization_name
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


def _seed_selfhost_mcp_default(organization):
    from agentcc.services.config_push import OrgConfigRejected
    from agentcc.services.org_config_service import seed_selfhost_mcp_default

    try:
        seed_selfhost_mcp_default(organization)
    except (DatabaseError, OrgConfigRejected, ValueError):
        logger.warning(
            "agentcc_selfhost_mcp_seed_failed",
            org_id=str(organization.id),
            exc_info=True,
        )


def _provision_default_subscription(organization):
    """Ensure a newly created organization has a default Free/Developer
    OrganizationSubscription row so billing/upgrade/add-card endpoints work.
    No-op when ``ee`` is absent.
    """
    try:
        from ee.usage.utils.usage_entries import (
            create_organization_subscription_if_not_exists,
        )
    except ImportError:
        return None
    return create_organization_subscription_if_not_exists(organization)


class OrganizationCreateAPIView(APIView):
    """
    POST /accounts/organizations/create/

    For users who were removed from their org and want to start fresh.
    Only accessible to authenticated users with no current organization.
    """

    permission_classes = [IsAuthenticated, RefusesSupportSession]

    @validated_request(
        request_serializer=OrganizationNameRequestSerializer,
        responses={
            201: OrganizationCreateResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        gm = GeneralMethods()
        if credential_organization_id(request) is not None:
            return gm.forbidden_response(
                "An independent user session is required to create an organization."
            )
        user = request.user

        # Only allow org-less users (membership is source of truth)
        has_org = OrganizationMembership.no_workspace_objects.filter(
            user=user, is_active=True
        ).exists()
        if has_org:
            return gm.bad_request("You already belong to an organization.")

        org_name = (request.validated_data.get("organization_name") or "").strip()
        if not org_name:
            org_name = default_organization_name(user.email)

        with transaction.atomic():
            # 1. Create Organization
            organization = Organization.objects.create(name=org_name)

            # Safety net: set legacy FK so request.user.organization works
            user.organization = organization
            user.organization_role = "Owner"
            user.save(update_fields=["organization", "organization_role"])

            # 2. Create OrganizationMembership
            org_membership, _ = OrganizationMembership.objects.get_or_create(
                user=user,
                organization=organization,
                defaults={
                    "role": "Owner",
                    "level": Level.OWNER,
                    "is_active": True,
                },
            )

            # 4. Create default Workspace
            workspace = Workspace.objects.create(
                name="Default Workspace",
                display_name="Default Workspace",
                description="Default workspace for the organization",
                organization=organization,
                is_default=True,
                created_by=user,
            )

            # 5. Create WorkspaceMembership
            create_workspace_membership(
                workspace=workspace,
                user=user,
                role=OrganizationRoles.WORKSPACE_ADMIN,
                level=Level.WORKSPACE_ADMIN,
                organization_membership=org_membership,
                manager=WorkspaceMembership.objects,
            )

            # 6. Create system API key
            OrgApiKey.no_workspace_objects.create(
                organization=organization,
                type="system",
            )

            # 7. Set user config
            user.update_config(
                currentWorkspaceId=str(workspace.id),
                defaultWorkspaceId=str(workspace.id),
                selected_organization_id=str(organization.id),
                currentOrganizationId=str(organization.id),
            )

        _provision_default_subscription(organization)
        _seed_selfhost_mcp_default(organization)

        # 8. Trigger post-registration onboarding. The welcome email goes only
        # to an account with no usable password, so a user who already signs
        # in with a password gets none here.
        try:
            process_post_registration(
                str(user.id), organization_id=str(organization.id)
            )
        except Exception:
            logger.exception(
                "Failed to trigger post-registration onboarding",
                user_id=str(user.id),
                organization_id=str(organization.id),
            )

        return gm.success_response(
            {
                "organization_id": str(organization.id),
                "organization_name": organization.name,
                "workspace_id": str(workspace.id),
                "message": "Organization created successfully.",
            },
            status=status.HTTP_201_CREATED,
        )


class OrganizationUpdateAPIView(APIView):
    """
    PATCH /accounts/organizations/update/

    Update the current organization's name/display_name.
    Only accessible to Owner or Admin of the organization.
    """

    permission_classes = [
        IsAuthenticated,
        RequiresUserSignIn,
        RefusesSupportSession,
    ]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=OrganizationUpdateRequestSerializer,
        responses={
            200: OrganizationUpdateResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def patch(self, request):
        org = getattr(request, "organization", None)
        if not org:
            return self._gm.bad_request("No organization context.")

        user_role = request.user.get_organization_role(org)
        if user_role not in [
            OrganizationRoles.OWNER.value,
            OrganizationRoles.ADMIN.value,
        ]:
            return self._gm.forbidden_response(
                "Only owners and admins can update organization settings."
            )

        name = request.validated_data.get("name")
        display_name = request.validated_data.get("display_name")

        if name is not None:
            name = name.strip()
            if not name:
                return self._gm.bad_request("Organization name cannot be empty.")
            org.name = name

        if display_name is not None:
            org.display_name = display_name.strip()

        org.save(update_fields=["name", "display_name"])

        return self._gm.success_response(
            {
                "id": str(org.id),
                "name": org.name,
                "display_name": org.display_name,
            }
        )


class CreateAdditionalOrganizationView(APIView):
    """
    POST /accounts/organizations/new/

    Create a new organization for an already-authenticated user.
    Unlike OrganizationCreateAPIView (which is for org-less users),
    this allows any user to create additional organizations.
    The user becomes Owner of the new org via OrganizationMembership.
    Does NOT change user.organization FK (primary org stays the same).
    """

    permission_classes = [IsAuthenticated, RefusesSupportSession]

    @validated_request(
        request_serializer=OrganizationCreateRequestSerializer,
        responses={
            201: AdditionalOrganizationCreateResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        gm = GeneralMethods()
        if credential_organization_id(request) is not None:
            return gm.forbidden_response(
                "An independent user session is required to create an organization."
            )
        user = request.user

        org_name = (request.validated_data.get("name") or "").strip()
        display_name = (request.validated_data.get("display_name") or "").strip()

        if not org_name:
            return gm.bad_request("Organization name is required.")

        is_superuser = bool(getattr(user, "is_superuser", False))
        max_orgs_per_user = int(getattr(settings, "MAX_ORGANIZATIONS_PER_USER", 5))
        rate_limit_per_hour = int(
            getattr(settings, "ORG_CREATE_RATE_LIMIT_PER_HOUR", 5)
        )
        rate_window_seconds = int(
            getattr(settings, "ORG_CREATE_RATE_WINDOW_SECONDS", 3600)
        )

        # Rate-limit org creation per user to stop automated multi-org farming.
        rate_key = f"org_create_rate:{user.pk}"
        if not is_superuser and rate_limit_per_hour > 0:
            try:
                current_attempts = int(cache.get(rate_key) or 0)
            except (OSError, TypeError, ValueError):
                logger.warning(
                    "org_creation_rate_cache_read_failed", user_id=str(user.pk)
                )
                current_attempts = 0
            if current_attempts >= rate_limit_per_hour:
                logger.warning(
                    "org_creation_rate_limited",
                    user_id=str(user.pk),
                    attempts=current_attempts,
                    limit=rate_limit_per_hour,
                )
                return gm.custom_error_response(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "Too many organizations created recently. Please try again later.",
                )

        with transaction.atomic():
            if not is_superuser and max_orgs_per_user > 0:
                owned_count = OrganizationMembership.no_workspace_objects.filter(
                    user=user,
                    role=OrganizationRoles.OWNER,
                    is_active=True,
                    deleted=False,
                ).count()
                if owned_count >= max_orgs_per_user:
                    logger.warning(
                        "org_creation_cap_exceeded",
                        user_id=str(user.pk),
                        owned_count=owned_count,
                        cap=max_orgs_per_user,
                    )
                    return gm.custom_error_response(
                        status.HTTP_403_FORBIDDEN,
                        f"Organization limit reached (maximum {max_orgs_per_user} organizations per user). Contact support to request an increase.",
                    )

            # 1. Create Organization (skip one-time signup promo credit on additional orgs)
            organization = Organization(
                name=org_name,
                display_name=display_name or org_name,
            )
            organization._skip_signup_credit = True  # type: ignore[attr-defined]
            organization._created_by_user_id = str(user.pk)  # type: ignore[attr-defined]
            organization.save(force_insert=True)

            # Safety net: set legacy FK only if user doesn't already belong to an org
            if not user.organization_id:
                user.organization = organization
                user.organization_role = OrganizationRoles.OWNER.value
                user.save(update_fields=["organization", "organization_role"])

            # 2. Create OrganizationMembership (user is Owner)
            org_membership = OrganizationMembership.no_workspace_objects.create(
                user=user,
                organization=organization,
                role=OrganizationRoles.OWNER,
                level=Level.OWNER,
                is_active=True,
            )

            # 3. Create default Workspace
            workspace = Workspace.objects.create(
                name="Default Workspace",
                display_name="Default Workspace",
                description="Default workspace for the organization",
                organization=organization,
                is_default=True,
                created_by=user,
            )

            # 4. Create WorkspaceMembership
            create_workspace_membership(
                workspace=workspace,
                user=user,
                role=OrganizationRoles.WORKSPACE_ADMIN,
                level=Level.WORKSPACE_ADMIN,
                organization_membership=org_membership,
            )

            # 5. Create system API key
            OrgApiKey.no_workspace_objects.create(
                organization=organization,
                type="system",
            )

        _provision_default_subscription(organization)
        _seed_selfhost_mcp_default(organization)

        if not is_superuser and rate_limit_per_hour > 0:
            try:
                if not cache.add(rate_key, 1, timeout=rate_window_seconds):
                    cache.incr(rate_key)
            except (OSError, TypeError, ValueError):
                logger.warning(
                    "org_creation_rate_cache_write_failed", user_id=str(user.pk)
                )

        logger.info(
            "Additional organization created",
            user_id=str(user.id),
            organization_id=str(organization.id),
        )

        return gm.success_response(
            {
                "organization": {
                    "id": str(organization.id),
                    "name": organization.name,
                    "display_name": organization.display_name,
                },
                "workspace": {
                    "id": str(workspace.id),
                    "name": workspace.name,
                    "display_name": workspace.display_name,
                    "is_default": workspace.is_default,
                },
                "message": "Organization created successfully.",
            },
            status=status.HTTP_201_CREATED,
        )
