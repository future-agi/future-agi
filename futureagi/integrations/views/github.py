from urllib.parse import urlencode

import structlog
from django.conf import settings
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from rest_framework import serializers
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession, RequiresUserSignIn
from integrations.models import (
    ORG_SCOPED_PLATFORMS,
    ConnectionStatus,
    IntegrationConnection,
)
from integrations.serializers.contracts import IntegrationEmptyRequestSerializer
from integrations.services.github_app import (
    can_manage_org_github,
    cancel_install_request,
    complete_github_install,
    pending_install_request,
    start_github_install,
)
from integrations.services.source_hosts import (
    SourceHost,
    SourceHostError,
    source_host,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiErrorWithDetailsResponseSerializer,
    StrictInputSerializer,
)
from tfc.utils.base_model import workspace_scope_q

logger = structlog.get_logger(__name__)

GITHUB_SIDE_PAGES = {
    "install": {
        "status": "Installed",
        "heading": "Future AGI is installed on GitHub",
        "message": (
            "If someone in your organization asked for this install, GitHub is "
            "now connected in their Future AGI account. They may need to "
            "refresh the page to see it."
        ),
    },
    "update": {
        "status": "Saved",
        "heading": "Your GitHub App settings are saved",
        "message": (
            "Future AGI picks up the new repository access on its own. "
            "Nothing else is needed."
        ),
    },
}


class GitHubInstallResultSerializer(serializers.Serializer):
    install_url = serializers.URLField()


class GitHubInstallResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GitHubInstallResultSerializer()


class GitHubInstallRequestResultSerializer(serializers.Serializer):
    requested = serializers.BooleanField()
    requested_at = serializers.DateTimeField(allow_null=True)


class GitHubInstallRequestResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GitHubInstallRequestResultSerializer()


class SourceRepositoriesQuerySerializer(StrictInputSerializer):
    q = serializers.CharField(
        required=False, allow_blank=True, max_length=100, default=""
    )
    page = serializers.IntegerField(
        required=False, min_value=1, max_value=200, default=1
    )


class SourceRepositorySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    full_name = serializers.CharField()
    default_branch = serializers.CharField(allow_blank=True)
    private = serializers.BooleanField()


class SourceRepositoriesResultSerializer(serializers.Serializer):
    repositories = SourceRepositorySerializer(many=True)
    next_page = serializers.IntegerField(allow_null=True)


class SourceRepositoriesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SourceRepositoriesResultSerializer()


class SourceBranchSerializer(serializers.Serializer):
    name = serializers.CharField()
    is_default = serializers.BooleanField()


class SourceBranchesResultSerializer(serializers.Serializer):
    branches = SourceBranchSerializer(many=True)


class SourceBranchesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SourceBranchesResultSerializer()


def _error(message: str, status_code: int, *, code: str | None = None) -> Response:
    return Response(
        build_error_envelope(message, status_code=status_code, code=code),
        status=status_code,
    )


class GitHubInstallView(APIView):
    # Linking an outside account needs the user's own sign-in.
    permission_classes = [IsAuthenticated, RequiresUserSignIn, RefusesSupportSession]

    @validated_request(
        IntegrationEmptyRequestSerializer,
        responses={
            200: GitHubInstallResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def post(self, request):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if (
            organization is None
            or not can_manage_org_github(request.user, organization)
            or (workspace is not None and workspace.organization_id != organization.id)
        ):
            return _error(
                "Organization admin access is required to connect GitHub.", 403
            )
        try:
            install_url = start_github_install(
                organization=organization, workspace=workspace, user=request.user
            )
        except ValueError as exc:
            return _error(str(exc), 400)
        return Response(
            GitHubInstallResponseSerializer(
                {"status": True, "result": {"install_url": install_url}}
            ).data
        )


def _integrations_url() -> str:
    app_url = settings.APP_BASE_URL or settings.BASE_URL
    return f"{app_url.rstrip('/')}/dashboard/settings/integrations"


def _popup_redirect(url: str) -> HttpResponseRedirect:
    response = HttpResponseRedirect(url)
    # The install can run in a popup the Integrations page opened. Django's
    # default Cross-Origin-Opener-Policy: same-origin on this cross-origin hop
    # moves the popup into a new browsing context group, so the opener reads it
    # as closed and the popup can no longer settle the attempt.
    # SecurityMiddleware only sets the header when the view has not.
    response["Cross-Origin-Opener-Policy"] = "unsafe-none"
    return response


def _callback_redirect(outcome: str) -> HttpResponseRedirect:
    return _popup_redirect(f"{_integrations_url()}?{urlencode({'github': outcome})}")


class GitHubInstallRequestView(APIView):
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    @validated_request(
        responses={
            200: GitHubInstallRequestResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request):
        organization = getattr(request, "organization", None)
        if organization is None:
            return _error("Organization context is required.", 400)
        requested_at = pending_install_request(organization)
        return Response(
            GitHubInstallRequestResponseSerializer(
                {
                    "status": True,
                    "result": {
                        "requested": requested_at is not None,
                        "requested_at": requested_at,
                    },
                }
            ).data
        )

    @validated_request(
        responses={
            200: GitHubInstallRequestResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def delete(self, request):
        organization = getattr(request, "organization", None)
        if organization is None:
            return _error("Organization context is required.", 400)
        if not can_manage_org_github(request.user, organization):
            return _error(
                "Organization admin access is required to change GitHub.", 403
            )
        cancel_install_request(organization)
        return Response(
            GitHubInstallRequestResponseSerializer(
                {"status": True, "result": {"requested": False, "requested_at": None}}
            ).data
        )


def github_install_callback(request: HttpRequest) -> HttpResponse:
    """GitHub's redirect after the install. Nothing is saved here: the request
    carries no session, so the app finishes it from the signed-in user."""
    state = request.GET.get("state", "")
    if not state:
        page = GITHUB_SIDE_PAGES.get(request.GET.get("setup_action", ""))
        if page and request.GET.get("installation_id", "").isdigit():
            return render(
                request,
                "integrations/github_installed.html",
                {**page, "integrations_url": _integrations_url()},
            )
        return _callback_redirect("error")
    app_url = settings.APP_BASE_URL or settings.BASE_URL
    handoff = {
        "github": "complete",
        "state": state,
        "setup_action": request.GET.get("setup_action", ""),
        "code": request.GET.get("code", ""),
        "installation_id": request.GET.get("installation_id", ""),
    }
    return _popup_redirect(
        f"{app_url.rstrip('/')}/dashboard/settings/integrations?"
        f"{urlencode({key: value for key, value in handoff.items() if value})}"
    )


class GitHubInstallCompleteSerializer(StrictInputSerializer):
    state = serializers.CharField(max_length=2048)
    setup_action = serializers.CharField(
        max_length=32, required=False, allow_blank=True, default=""
    )
    code = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    installation_id = serializers.CharField(
        max_length=32, required=False, allow_blank=True, default=""
    )


class GitHubInstallCompleteResultSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(
        choices=("connected", "requested", "already_connected")
    )


class GitHubInstallCompleteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GitHubInstallCompleteResultSerializer()


class GitHubInstallCompleteView(APIView):
    """The signed-in user finishes the install GitHub redirected them back from."""

    permission_classes = [IsAuthenticated, RequiresUserSignIn, RefusesSupportSession]

    @validated_request(
        GitHubInstallCompleteSerializer,
        responses={
            200: GitHubInstallCompleteResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorWithDetailsResponseSerializer,
            503: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def post(self, request):
        data = request.validated_data
        try:
            result = complete_github_install(
                state=data["state"],
                setup_action=data.get("setup_action", ""),
                code=data.get("code", ""),
                installation_id=data.get("installation_id", ""),
                user=request.user,
                request_organization=getattr(request, "organization", None),
            )
        except SourceHostError as exc:
            logger.warning("github_install_complete_refused", code=exc.code)
            return _error(str(exc), exc.status_code, code=exc.code)
        except ValueError as exc:
            logger.warning("github_install_complete_failed", exc_info=True)
            return _error(str(exc), 400)
        return Response(
            GitHubInstallCompleteResponseSerializer(
                {"status": True, "result": {"outcome": result.outcome}}
            ).data
        )


def _source_connection(
    request, connection_id
) -> tuple[IntegrationConnection, SourceHost] | Response:
    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    if not organization:
        return _error("Organization context is required.", 400)
    if workspace is None and not request.user.has_global_workspace_access(organization):
        return _error("Workspace context is required.", 400)
    if workspace is not None and workspace.organization_id != organization.id:
        return _error("Workspace context is required.", 400)
    scope = Q(platform__in=ORG_SCOPED_PLATFORMS)
    if workspace is not None:
        scope |= workspace_scope_q(IntegrationConnection, workspace)
    connection = IntegrationConnection.no_workspace_objects.filter(
        scope,
        pk=connection_id,
        organization=organization,
    ).first()
    host = source_host(connection.platform) if connection else None
    if connection is None or host is None:
        return _error("Source connection not found.", 404)
    if connection.status != ConnectionStatus.ACTIVE:
        return _error("Source connection is not active.", 409)
    return connection, host


def _host_failed(exc: SourceHostError, connection_id) -> Response:
    logger.warning(
        "source_host_listing_failed",
        connection_id=str(connection_id),
        code=exc.code,
    )
    return _error(exc.message, 503 if exc.retryable else 502)


class SourceRepositoriesView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=SourceRepositoriesQuerySerializer,
        responses={
            200: SourceRepositoriesResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            502: ApiErrorWithDetailsResponseSerializer,
            503: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, connection_id):
        found = _source_connection(request, connection_id)
        if isinstance(found, Response):
            return found
        connection, host = found
        query = request.validated_query_data
        try:
            page = host.list_repositories(
                connection, query=query["q"], page=query["page"]
            )
        except SourceHostError as exc:
            return _host_failed(exc, connection_id)
        return Response(
            SourceRepositoriesResponseSerializer(
                {
                    "status": True,
                    "result": {
                        "repositories": page.repositories,
                        "next_page": page.next_page,
                    },
                }
            ).data
        )


class SourceBranchesView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: SourceBranchesResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            502: ApiErrorWithDetailsResponseSerializer,
            503: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def get(self, request, connection_id, repository_id):
        found = _source_connection(request, connection_id)
        if isinstance(found, Response):
            return found
        connection, host = found
        try:
            branches = host.list_branches(connection, repository_id=repository_id)
        except SourceHostError as exc:
            return _host_failed(exc, connection_id)
        if branches is None:
            return _error("Repository not found in this connection.", 404)
        return Response(
            SourceBranchesResponseSerializer(
                {"status": True, "result": {"branches": branches}}
            ).data
        )
