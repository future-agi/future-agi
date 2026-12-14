"""REST endpoints for publishing environment releases to the organization and installing an
exact version. All routes are scoped to the caller's organization and workspace."""

from __future__ import annotations

from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from simulate.services.harness_provider import request_organization, request_workspace
from simulate.services.harness_release_publishing import (
    PublishingError,
    install_version,
    list_installs,
    list_versions,
    publish_release,
)
from tfc.permissions.utils import is_workspace_admin
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope


class PublishRequestSerializer(serializers.Serializer):
    release_id = serializers.UUIDField()


class VersionsQuerySerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)


class InstallRequestSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    version = serializers.IntegerField(min_value=1)


class InstallsQuerySerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, required=False, allow_blank=True)


def _error(message: str, status_code: int) -> Response:
    return Response(
        build_error_envelope(message, status_code=status_code), status=status_code
    )


def _invalid(serializer) -> Response:
    return Response(
        {"status": False, "result": serializer.errors},
        status=status.HTTP_400_BAD_REQUEST,
    )


class HarnessReleasePublishingViewSet(viewsets.ViewSet):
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
        request_serializer=PublishRequestSerializer, request_methods=["POST"]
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
                organization, body.validated_data["release_id"], request.user
            )
        except PublishingError as error:
            return _error(error.message, error.status_code)
        return Response(result)

    @action(detail=False, methods=["get"])
    def versions(self, request):
        organization, workspace, refusal = self._scope(request)
        if refusal is not None:
            return refusal
        query = VersionsQuerySerializer(data=request.query_params)
        if not query.is_valid():
            return _invalid(query)
        return Response(
            {
                "results": list_versions(
                    organization,
                    query.validated_data["name"],
                    include_private=is_workspace_admin(request.user, workspace),
                )
            }
        )

    @viewer_denied("install an environment")
    @validated_request(
        request_serializer=InstallRequestSerializer, request_methods=["POST"]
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

    @action(detail=False, methods=["get"])
    def installs(self, request):
        organization, workspace, refusal = self._scope(request)
        if refusal is not None:
            return refusal
        query = InstallsQuerySerializer(data=request.query_params)
        if not query.is_valid():
            return _invalid(query)
        return Response(
            {
                "results": list_installs(
                    organization, workspace, query.validated_data.get("name", "")
                )
            }
        )
