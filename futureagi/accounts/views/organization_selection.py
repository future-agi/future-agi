import logging
from uuid import UUID

from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    CurrentOrganizationResponseSerializer,
    OrganizationSelectionListResponseSerializer,
    OrganizationSelectResponseSerializer,
    OrganizationSwitchRequestSerializer,
    OrganizationSwitchResponseSerializer,
)
from accounts.services.scope_selection import credential_organization_id
from accounts.services.workspace_membership import resolve_org_membership
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_api_request, validated_request
from tfc.utils.general_methods import GeneralMethods

logger = logging.getLogger(__name__)


def _org_role_label(membership: OrganizationMembership) -> str | None:
    """Return the organization role label derived from the membership level."""
    if membership.level is not None:
        label = Level.LEVEL_TO_ORG_STRING.get(
            membership.level_or_legacy, membership.role
        )
        return str(label) if label is not None else None
    return str(membership.role) if membership.role is not None else None


def _validate_uuid(value):
    """Validate that value is a valid UUID string."""
    try:
        UUID(str(value))
        return True
    except (ValueError, AttributeError):
        return False


def _selection_write_refusal(request, organization_id):
    """Refuse API-key, read-only session, and cross-organization switches before any lookup."""
    from accounts.authentication import is_support_session

    if getattr(request, "org_api_key", None) is not None:
        return "Organization API keys cannot change the saved organization selection."
    if is_support_session(request):
        return "Read-only sessions cannot change the saved organization selection."
    bound_id = credential_organization_id(request)
    if bound_id is not None and str(bound_id) != str(organization_id):
        return "You don't have access to this organization"
    return None


class OrganizationSelectionView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=OrganizationSwitchRequestSerializer,
        responses={
            200: OrganizationSelectResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        """Select an organization for the current session."""
        try:
            organization_id = request.validated_data["organization_id"]

            refusal = _selection_write_refusal(request, organization_id)
            if refusal is not None:
                return self._gm.forbidden_response(refusal)

            try:
                selected_org = Organization.objects.get(id=organization_id)
            except Organization.DoesNotExist:
                return self._gm.bad_request("Organization not found")

            if not request.user.can_access_organization(selected_org):
                return self._gm.forbidden_response(
                    "You don't have access to this organization"
                )

            # Update config with new key, and the legacy key for backward compat
            request.user.update_config(
                currentOrganizationId=str(selected_org.id),
                selected_organization_id=str(selected_org.id),
            )

            return self._gm.success_response(
                {
                    "message": f"Successfully selected organization: {selected_org.display_name or selected_org.name}",
                    "organization": {
                        "id": str(selected_org.id),
                        "name": selected_org.name,
                        "display_name": selected_org.display_name,
                    },
                }
            )

        except Exception as e:
            logger.error(f"Failed to select organization: {str(e)}")
            return self._gm.bad_request("Failed to select organization")

    @validated_request(
        responses={
            200: OrganizationSelectionListResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        """List organizations available to this session or key."""
        bound_id = credential_organization_id(request)
        try:
            user = request.user
            if bound_id is not None:
                org = Organization.objects.get(pk=bound_id)
                membership = resolve_org_membership(user, org)
                role = (
                    _org_role_label(membership)
                    if membership
                    else user.get_organization_role(org)
                )
                if role is None:
                    return self._gm.forbidden_response(
                        "You don't have access to this organization"
                    )
                return self._gm.success_response(
                    {
                        "organizations": [
                            {
                                "id": str(org.id),
                                "name": org.name,
                                "display_name": org.display_name,
                                "role": role,
                                "level": membership.level_or_legacy
                                if membership
                                else None,
                                "is_selected": True,
                            }
                        ],
                        "total_count": 1,
                    }
                )
            # Use the org resolved by middleware (respects X-Organization-Id
            # header) so the frontend sees the correct "selected" state.
            current_org = getattr(request, "organization", None)
            current_org_id = (
                str(current_org.id)
                if current_org
                else (
                    user.config.get("currentOrganizationId")
                    or user.config.get("selected_organization_id")
                )
            )
            seen_org_ids = set()
            user_organizations = []

            # A pending invitation waits for the invited user to accept it
            # through the link in its email. Only one whose email had no such
            # link, and asked the user to sign in instead, is accepted here:
            # a person who is already signed in loads this list and never
            # posts /accounts/token/ again. An API key, another automated
            # caller or a support session is not the user saying yes.
            from accounts.authentication import (
                is_browser_session,
                is_support_session,
            )
            from accounts.services.token_service import accept_sign_in_invites

            if is_browser_session(request) and not is_support_session(request):
                accept_sign_in_invites(user)

            # Get all active memberships (primary source of truth)
            memberships = OrganizationMembership.no_workspace_objects.filter(
                user=user, is_active=True
            ).select_related("organization")

            for membership in memberships:
                org = membership.organization
                seen_org_ids.add(org.id)
                user_organizations.append(
                    {
                        "id": str(org.id),
                        "name": org.name,
                        "display_name": org.display_name,
                        "role": _org_role_label(membership),
                        "level": membership.level_or_legacy,
                        "is_selected": str(org.id) == current_org_id,
                    }
                )

            # Include legacy FK org if not in memberships (safety net)
            # But only if user actually has access to it
            if user.organization and user.organization.id not in seen_org_ids:
                org = user.organization
                # Verify user still has access (not deactivated)
                if user.can_access_organization(org):
                    user_organizations.insert(
                        0,
                        {
                            "id": str(org.id),
                            "name": org.name,
                            "display_name": org.display_name,
                            "role": user.organization_role,
                            "level": None,
                            "is_selected": str(org.id) == current_org_id,
                        },
                    )

            # Default selection: first org if nothing is selected
            if (
                not any(o["is_selected"] for o in user_organizations)
                and user_organizations
            ):
                user_organizations[0]["is_selected"] = True

            return self._gm.success_response(
                {
                    "organizations": user_organizations,
                    "total_count": len(user_organizations),
                }
            )

        except Exception as e:
            logger.error(f"Failed to get organizations: {str(e)}")
            return self._gm.bad_request("Failed to get organizations")


class SwitchOrganizationView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=OrganizationSwitchRequestSerializer,
        responses={
            200: OrganizationSwitchResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        """Switch to a different organization.

        Returns the target org's last-used workspace (from orgWorkspaceMap)
        or its default workspace, so the frontend can update both contexts.
        """
        try:
            organization_id = request.validated_data["organization_id"]

            refusal = _selection_write_refusal(request, organization_id)
            if refusal is not None:
                return self._gm.forbidden_response(refusal)

            try:
                selected_org = Organization.objects.get(id=organization_id)
            except Organization.DoesNotExist:
                return self._gm.bad_request("Organization not found")

            user = request.user

            if not user.can_access_organization(selected_org):
                return self._gm.forbidden_response(
                    "You don't have access to this organization"
                )

            # Get user's membership for role info
            membership = user.get_membership(selected_org)
            org_role = (
                _org_role_label(membership) if membership else user.organization_role
            )
            org_level = membership.level_or_legacy if membership else None

            # Resolve workspace for this org: the last-used or default workspace
            # when the user can access it, else the user's own seat there. With
            # no seat none is named and no workspace selection is stored.
            workspace = self._resolve_workspace_for_org(user, selected_org)

            # Get workspace role
            ws_role = user.get_workspace_role(workspace) if workspace else None

            # Update user config (keeping the legacy key for backward compat)
            changes: dict[str, object] = {
                "currentOrganizationId": str(selected_org.id),
                "selected_organization_id": str(selected_org.id),
            }
            if workspace:
                org_workspace_map = dict((user.config or {}).get("orgWorkspaceMap", {}))
                org_workspace_map[str(selected_org.id)] = str(workspace.id)
                changes["currentWorkspaceId"] = str(workspace.id)
                changes["orgWorkspaceMap"] = org_workspace_map
            user.update_config(**changes)

            response_data = {
                "organization": {
                    "id": str(selected_org.id),
                    "name": selected_org.name,
                    "display_name": selected_org.display_name,
                    "ws_enabled": selected_org.ws_enabled,
                },
                "org_role": org_role,
                "org_level": org_level,
                "workspace_role": ws_role,
            }

            if workspace:
                response_data["workspace"] = {
                    "id": str(workspace.id),
                    "name": workspace.name,
                    "display_name": workspace.display_name,
                    "is_default": workspace.is_default,
                }

            return self._gm.success_response(response_data)

        except Exception as e:
            logger.exception(f"Failed to switch organization: {str(e)}")
            return self._gm.bad_request("Failed to switch organization")

    def _resolve_workspace_for_org(self, user, organization):
        """Resolve a workspace of the given org that the user can use, or None.

        The last-used workspace, else the organization's default workspace,
        each only when the user can access it. When the organization has no
        default workspace, an organization Admin or Owner gets one, with a
        seat, by the bootstrap rule authentication applies. Otherwise the
        user's own active seat in the organization: the active, undeleted
        workspace created first, then lowest id. None only when the user has
        no such seat in the organization, and then nothing is created.
        """
        from accounts.authentication import APIKeyAuthentication

        # 1. Check orgWorkspaceMap
        org_workspace_map = user.config.get("orgWorkspaceMap", {})
        last_ws_id = org_workspace_map.get(str(organization.id))

        if last_ws_id:
            try:
                ws = Workspace.objects.get(
                    id=last_ws_id, organization=organization, is_active=True
                )
                if user.can_access_workspace(ws):
                    return ws
            except (Workspace.DoesNotExist, ValueError):
                pass

        # 2. The org's default workspace, when the user can access it.
        default = Workspace.objects.filter(
            organization=organization, is_default=True, is_active=True
        ).first()
        if default is not None and user.can_access_workspace(default):
            return default

        # 3. No default workspace yet: only an organization Admin or Owner
        # bootstraps it, with a seat. A concurrent first login may create it
        # first; the bootstrap then returns that workspace.
        if default is None:
            bootstrapped = APIKeyAuthentication()._get_or_create_default_workspace(
                user, organization
            )
            if bootstrapped is not None:
                return bootstrapped

        # 4. The user's own active seat in an active, undeleted workspace of
        # the org, in a fixed order: the workspace created first, then the
        # lowest id. No such seat means no workspace.
        seat = (
            WorkspaceMembership.no_workspace_objects.filter(
                user=user,
                workspace__organization=organization,
                workspace__is_active=True,
                workspace__deleted=False,
                is_active=True,
            )
            .select_related("workspace")
            .order_by("workspace__created_at", "workspace__id")
            .first()
        )
        return seat.workspace if seat is not None else None


@swagger_auto_schema(
    method="get",
    responses={200: CurrentOrganizationResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
@validated_api_request(
    responses={200: CurrentOrganizationResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
    document=False,
)
def get_current_organization(request):
    """Get the currently selected organization for the user."""
    _gm = GeneralMethods()

    try:
        user = request.user
        bound_id = credential_organization_id(request)
        if bound_id is not None:
            selected_org = Organization.objects.filter(pk=bound_id).first()
            source = "resolved"
        elif hasattr(request, "organization"):
            selected_org = request.organization
            source = "resolved"
        else:
            # Fallback: check config
            selected_org_id = user.config.get(
                "currentOrganizationId"
            ) or user.config.get("selected_organization_id")
            selected_org = None
            source = None

            if selected_org_id and _validate_uuid(selected_org_id):
                try:
                    selected_org = Organization.objects.get(id=selected_org_id)
                    if not user.can_access_organization(selected_org):
                        selected_org = None
                    else:
                        source = "selected"
                except Organization.DoesNotExist:
                    selected_org = None

            # Fallback to primary organization
            if selected_org is None and user.organization:
                selected_org = user.organization
                source = "primary"

        membership = user.get_membership(selected_org) if selected_org else None
        if selected_org is not None and membership is not None:
            return _gm.success_response(
                {
                    "organization": {
                        "id": str(selected_org.id),
                        "name": selected_org.name,
                        "display_name": selected_org.display_name,
                        "ws_enabled": selected_org.ws_enabled,
                    },
                    "role": _org_role_label(membership),
                    "level": membership.level_or_legacy,
                    "source": source,
                }
            )

        return _gm.success_response(
            {"organization": None, "message": "No organization available"}
        )

    except Exception as e:
        logger.error(f"Failed to get current organization: {str(e)}")
        return _gm.bad_request("Failed to get current organization")
