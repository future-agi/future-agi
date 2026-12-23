"""API endpoints for "World from your image" (container-image world inspections).

Thin view layer: feature-flag gate, auth, viewer RBAC, request validation, org/workspace
scoping, and delegation to `simulate.services.harness_image_worlds`.
"""

from django.conf import settings
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from simulate.serializers.harness_image_world import (
    HarnessImageWorldBuildRequestSerializer,
    HarnessImageWorldInspectRequestSerializer,
    HarnessImageWorldListResponseSerializer,
    HarnessImageWorldPublishRequestSerializer,
    HarnessImageWorldResponseSerializer,
    HarnessImageWorldReviewRequestSerializer,
)
from simulate.serializers.harness_job import HarnessJobReadSerializer
from simulate.services import harness_image_worlds
from simulate.services.harness_provider import (
    HostedHarnessProvider,
    request_organization,
    request_workspace,
)
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    EmptyRequestSerializer,
)


def _no_organization() -> Response:
    return Response(
        build_error_envelope(
            "Organization not found", status_code=status.HTTP_404_NOT_FOUND
        ),
        status=status.HTTP_404_NOT_FOUND,
    )


class HarnessImageWorldViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not getattr(settings, "HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED", False):
            raise HostedHarnessError(
                "container_image_worlds_disabled",
                "Container image worlds are not enabled in this deployment.",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(
                exc.as_dict(), status=exc.status_code, headers=exc.headers()
            )
        return super().handle_exception(exc)

    @validated_request(
        responses={
            200: HarnessImageWorldListResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
    )
    def list(self, request):
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        inspections = harness_image_worlds.list_inspections_for_scope(
            organization, request_workspace(request)
        )
        return Response(
            {
                "results": HarnessImageWorldResponseSerializer(
                    inspections, many=True
                ).data
            }
        )

    @viewer_denied("inspect a container image world")
    @validated_request(
        request_serializer=HarnessImageWorldInspectRequestSerializer,
        responses={
            201: HarnessImageWorldResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            422: ApiTextErrorResponseSerializer,
            502: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"])
    def inspect(self, request):
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        data = request.validated_data
        inspect_kwargs = {
            "image_ref": data["image_ref"],
            "runtime": data.get("runtime", harness_image_worlds.AUTO_RUNTIME),
            "name": data.get("name"),
            "registry_auth": data.get("registry_auth"),
        }
        if data.get("purpose") is not None:
            inspect_kwargs["purpose"] = data["purpose"]
        if data.get("input_modality") is not None:
            inspect_kwargs["input_modality"] = data["input_modality"]
        if data.get("openapi_spec") is not None:
            inspect_kwargs["openapi_spec"] = data["openapi_spec"]
        if data.get("mcp_tools") is not None:
            inspect_kwargs["mcp_tools"] = data["mcp_tools"]
        if data.get("schema_sql") is not None:
            inspect_kwargs["schema_sql"] = data["schema_sql"]
        inspection = harness_image_worlds.inspect_image_world(
            organization,
            request_workspace(request),
            request.user,
            **inspect_kwargs,
        )
        return Response(
            HarnessImageWorldResponseSerializer(inspection).data,
            status=status.HTTP_201_CREATED,
        )

    @validated_request(
        responses={
            200: HarnessImageWorldResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
    )
    def retrieve(self, request, pk=None):
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        inspection = harness_image_worlds.get_inspection_for_scope(
            organization, request_workspace(request), pk
        )
        return Response(HarnessImageWorldResponseSerializer(inspection).data)

    @viewer_denied("review a container image world")
    @validated_request(
        request_serializer=HarnessImageWorldReviewRequestSerializer,
        responses={
            200: HarnessImageWorldResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        inspection = harness_image_worlds.get_inspection_for_scope(
            organization, request_workspace(request), pk
        )
        data = request.validated_data
        updated = harness_image_worlds.review_image_world(
            inspection,
            section=data["section"],
            approved=data["approved"],
            personal_data_actions=data.get("personal_data_actions"),
        )
        return Response(HarnessImageWorldResponseSerializer(updated).data)

    @viewer_denied("build a container image world")
    @validated_request(
        request_serializer=HarnessImageWorldBuildRequestSerializer,
        responses={
            202: HarnessJobReadSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            422: ApiTextErrorResponseSerializer,
            502: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def build(self, request, pk=None):
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        inspection = harness_image_worlds.get_inspection_for_scope(
            organization, request_workspace(request), pk
        )
        data = request.validated_data
        with harness_image_worlds.build_options_scope(
            purpose=data.get("purpose"),
            agent_contract=data.get("agent_contract"),
            input_modality=data.get("input_modality"),
        ):
            return HostedHarnessProvider().create_image_world_design(
                request, inspection
            )

    @viewer_denied("prove a container image world")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: HarnessImageWorldResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            422: ApiTextErrorResponseSerializer,
            502: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def prove(self, request, pk=None):
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        inspection = harness_image_worlds.get_inspection_for_scope(
            organization, request_workspace(request), pk
        )
        proved = harness_image_worlds.prove_image_world(inspection)
        return Response(HarnessImageWorldResponseSerializer(proved).data)

    @viewer_denied("publish a container image world")
    @validated_request(
        request_serializer=HarnessImageWorldPublishRequestSerializer,
        responses={
            201: HarnessImageWorldResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            422: ApiTextErrorResponseSerializer,
            502: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        inspection = harness_image_worlds.get_inspection_for_scope(
            organization, request_workspace(request), pk
        )
        published = harness_image_worlds.publish_image_world(
            inspection,
            name=request.validated_data.get("name"),
        )
        return Response(
            HarnessImageWorldResponseSerializer(published).data,
            status=status.HTTP_201_CREATED,
        )
