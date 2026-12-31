"""REST endpoints for publishing environment releases to the organization and installing an
exact version. All routes are scoped to the caller's organization and workspace."""

from __future__ import annotations

from functools import partial

from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from agentcc.permissions import RefusesSupportWritesMixin
from simulate.serializers.harness_release import HarnessReleaseSerializer
from simulate.services.harness_provider import request_organization, request_workspace
from simulate.services.harness_release_publishing import (
    PublishingError,
    install_version,
    list_installs,
    list_versions,
    publish_release,
)
from tfc.permissions.rbac import bound_key_names_other_workspace
from tfc.permissions.utils import is_workspace_admin
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    ViewerReadOnlyErrorSerializer,
)


class PublishRequestSerializer(serializers.Serializer):
    release_id = serializers.UUIDField()


class VersionsQuerySerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)


class InstallRequestSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    version = serializers.IntegerField(min_value=1)


class InstallsQuerySerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, required=False, allow_blank=True)


class HarnessReleaseVersionSerializer(serializers.Serializer):
    release_id = serializers.UUIDField()
    name = serializers.CharField()
    version = serializers.IntegerField()
    digest = serializers.CharField()
    visibility = serializers.CharField()
    published = serializers.BooleanField()
    published_at = serializers.DateTimeField(allow_null=True)
    published_by = serializers.UUIDField(allow_null=True)
    created_at = serializers.DateTimeField(allow_null=True)


class HarnessReleaseVersionsResponseSerializer(serializers.Serializer):
    results = HarnessReleaseVersionSerializer(many=True)


class HarnessReleaseInstallSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    release_id = serializers.UUIDField()
    name = serializers.CharField()
    version = serializers.IntegerField()
    digest = serializers.CharField()
    workspace_id = serializers.UUIDField()
    installed_by = serializers.UUIDField(allow_null=True)
    created_at = serializers.DateTimeField(allow_null=True)
    can_run = serializers.BooleanField()
    release = HarnessReleaseSerializer(allow_null=True)


class HarnessReleaseInstallsResponseSerializer(serializers.Serializer):
    results = HarnessReleaseInstallSerializer(many=True)


def _administers(request, workspace) -> bool:
    """Whether the caller is an admin of `workspace`. A key of one workspace acts there only."""
    return is_workspace_admin(
        request.user, workspace
    ) and not bound_key_names_other_workspace(request, workspace.id)


def _error(message: str, status_code: int) -> Response:
    return Response(
        build_error_envelope(message, status_code=status_code), status=status_code
    )


def _invalid(serializer) -> Response:
    return Response(
        {"status": False, "result": serializer.errors},
        status=status.HTTP_400_BAD_REQUEST,
    )


class HarnessReleasePublishingViewSet(RefusesSupportWritesMixin, viewsets.ViewSet):
    """Publish a private environment version to the organization, list an environment's
    versions, and install one exact version into the current workspace."""

    permission_classes = [IsAuthenticated]

    def _scope(self, request):
        organization = request_organization(request)
        workspace = request_workspace(request)
        if organization is None or workspace is None:
            return None, None, _error("Workspace not found", status.HTTP_404_NOT_FOUND)
        if workspace.organization_id != organization.id:
            return None, None, _error("Workspace not found", status.HTTP_404_NOT_FOUND)
        return organization, workspace, None

    @viewer_denied("publish an environment")
    @validated_request(
        request_serializer=PublishRequestSerializer,
        responses={
            200: HarnessReleaseVersionSerializer,
            400: ApiTextErrorResponseSerializer,
            403: ViewerReadOnlyErrorSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
        request_methods=["POST"],
    )
    @action(detail=False, methods=["post"])
    def publish(self, request):
        organization, workspace, refusal = self._scope(request)
        if refusal is not None:
            return refusal
        if not is_workspace_admin(request.user, workspace):
            return _error(
                "Only a workspace owner or admin can publish an environment.",
                status.HTTP_403_FORBIDDEN,
            )
        body = PublishRequestSerializer(data=request.data)
        if not body.is_valid():
            return _invalid(body)
        try:
            result = publish_release(
                organization,
                body.validated_data["release_id"],
                request.user,
                administers=partial(_administers, request),
            )
        except PublishingError as error:
            return _error(error.message, error.status_code)
        return Response(result)

    @validated_request(
        query_serializer=VersionsQuerySerializer,
        responses={
            200: HarnessReleaseVersionsResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"])
    def versions(self, request):
        organization, workspace, refusal = self._scope(request)
        if refusal is not None:
            return refusal
        params = request.validated_query_data
        return Response(
            {
                "results": list_versions(
                    organization,
                    params["name"],
                    include_private=is_workspace_admin(request.user, workspace),
                    administers=partial(_administers, request),
                )
            }
        )

    @viewer_denied("install an environment")
    @validated_request(
        request_serializer=InstallRequestSerializer,
        responses={
            200: HarnessReleaseInstallSerializer,
            201: HarnessReleaseInstallSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
        request_methods=["POST"],
    )
    @action(detail=False, methods=["post"])
    def install(self, request):
        organization, workspace, refusal = self._scope(request)
        if refusal is not None:
            return refusal
        body = InstallRequestSerializer(data=request.data)
        if not body.is_valid():
            return _invalid(body)
        try:
            result = install_version(
                organization,
                workspace,
                body.validated_data["name"],
                body.validated_data["version"],
                request.user,
            )
        except PublishingError as error:
            return _error(error.message, error.status_code)
        created = result.pop("created")
        return Response(
            result, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )

    @validated_request(
        query_serializer=InstallsQuerySerializer,
        responses={
            200: HarnessReleaseInstallsResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"])
    def installs(self, request):
        organization, workspace, refusal = self._scope(request)
        if refusal is not None:
            return refusal
        params = request.validated_query_data
        return Response(
            {"results": list_installs(organization, workspace, params.get("name", ""))}
        )
