"""Read-only discovery of an exact Observe target for a workspace-pinned personal API key.

``GET /accounts/omega/observe-target/?project_id=<uuid>``: an Omega agent or CLI holding a key
pinned to one workspace confirms which Observe project its traces belong to. The key is
admitted by ``accounts.omega_api_key`` (enabled, not revoked, unexpired, a person's own key whose
owner is still an active member), must be pinned to an active workspace of its organization that
the owner can access (an active workspace seat or organization admin), and the workspace must be
admitted to Omega (``accounts.omega_admission``). Browser sessions and
cookies are refused, and so is a project whose name another project of that workspace shares.
"""

from __future__ import annotations

from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import (
    AuthenticationFailed,
    NotFound,
    PermissionDenied,
    Throttled,
)
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import WorkspaceMembership
from accounts.omega_admission import require_platform
from accounts.omega_api_key import authenticate_api_key
from accounts.omega_throttles import OmegaObserveTargetThrottle
from accounts.serializers.omega_observe_target import (
    OmegaObserveTargetQuerySerializer,
    OmegaObserveTargetResponseSerializer,
)
from tfc.constants.levels import Level
from tfc.routers import primary_required

THROTTLED_MESSAGE = (
    "Too many Observe target lookups for this API key. Try again shortly."
)


def _project_model():
    from tracer.models.project import Project

    return Project


@primary_required
def _require_workspace_access(key: OrgApiKey, workspace) -> None:
    owner_id = key.user_id
    if owner_id is None:
        raise PermissionDenied("The API key owner has no access to this workspace.")
    membership = (
        OrganizationMembership.no_workspace_objects.filter(
            user_id=owner_id,
            organization_id=key.organization_id,
            is_active=True,
        )
        .only("level", "role")
        .first()
    )
    if membership is None:
        raise PermissionDenied("The API key owner has no access to this workspace.")
    if membership.level_or_legacy >= Level.ADMIN:
        return
    has_seat = WorkspaceMembership.no_workspace_objects.filter(
        user_id=owner_id,
        workspace=workspace,
        is_active=True,
    ).exists()
    if not has_seat:
        raise PermissionDenied("The API key owner has no access to this workspace.")


class OmegaObserveKeyAuthentication(BaseAuthentication):
    def authenticate_header(self, request):
        return "ApiKey"

    def authenticate(self, request):
        # No ambient browser session, cached principal or fallback workspace may authorize this.
        if request.headers.get("Authorization") is not None or request.COOKIES:
            raise AuthenticationFailed("An API key pair is required.")
        api_key = request.headers.get("X-Api-Key", "")
        secret_key = request.headers.get("X-Secret-Key", "")
        if not api_key or not secret_key:
            raise AuthenticationFailed("An API key pair is required.")
        # Every attempt counts against the key it names before the secret is checked, so
        # guessing a secret is limited too.
        throttle = OmegaObserveTargetThrottle()
        if not throttle.allow_request(request, None):
            raise Throttled(wait=throttle.wait(), detail=THROTTLED_MESSAGE)
        key = authenticate_api_key(api_key, secret_key)
        workspace = key.workspace
        if (
            workspace is None
            or workspace.deleted
            or not workspace.is_active
            or workspace.organization_id != key.organization_id
        ):
            raise PermissionDenied("An active workspace-pinned API key is required.")
        _require_workspace_access(key, workspace)
        for header, expected in (
            ("X-Organization-Id", str(key.organization_id)),
            ("X-Workspace-Id", str(workspace.pk)),
        ):
            if request.headers.get(header, expected) != expected:
                raise PermissionDenied(
                    "The requested scope does not match the API key."
                )
        return None, key


class OmegaObserveKeyPermission(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.auth, OrgApiKey)


class OmegaObserveTargetView(APIView):
    authentication_classes = [OmegaObserveKeyAuthentication]
    permission_classes = [OmegaObserveKeyPermission]
    throttle_classes = []
    http_method_names = ["get", "head", "options"]
    # An Omega runtime lookup, not a customer SDK operation.
    swagger_schema = None

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        return response

    def get(self, request):
        query = OmegaObserveTargetQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        key = request.auth
        require_platform(key.organization_id, key.workspace_id, route="observe_target")
        # The collector resolves a project by name without its trace type. Refuse a name
        # collision instead of naming an Observe id whose traces could land in an experiment.
        projects = _project_model().no_workspace_objects.filter(
            organization_id=key.organization_id,
            workspace_id=key.workspace_id,
        )
        project = projects.filter(
            pk=query.validated_data["project_id"], trace_type="observe"
        ).first()
        if (
            project is None
            or projects.filter(name=project.name).exclude(pk=project.pk).exists()
        ):
            raise NotFound("The requested Observe target is unavailable.")
        payload = {
            "organizationId": str(key.organization_id),
            "workspaceId": str(key.workspace_id),
            "projectId": str(project.pk),
            "projectName": project.name,
        }
        OmegaObserveTargetResponseSerializer(data=payload).is_valid(
            raise_exception=True
        )
        return Response(payload)
