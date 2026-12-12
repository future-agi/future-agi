from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ai_tools.base import ToolContext
from ee.falcon_ai._permissions import FalconAILicenseRequired
from ee.falcon_ai.models import FalconMemory
from ee.falcon_ai.serializers_contracts import (
    FalconErrorResponseSerializer,
    FalconMemoryDetailResponseSerializer,
    FalconMemoryListResponseSerializer,
)
from ee.falcon_ai.serializers_memory import (
    FalconMemoryCreateSerializer,
    FalconMemorySerializer,
)
from ee.falcon_ai.tools.context.memory_access import memory_write_denial
from ee.falcon_ai.workspace_scope import scoped_workspace
from tfc.utils.base_viewset import reads_every_workspace, without_workspace
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()

WRITE_REQUIRED = "Workspace write access is required to change shared memories."


def _memory_write_refusal(request, organization, workspace):
    """The save and delete tools' writer check, applied to a REST request."""
    context = ToolContext(
        user=request.user, organization=organization, workspace=workspace
    )
    if memory_write_denial(context) is None:
        return None
    return _gm.forbidden_response(WRITE_REQUIRED)


class MemoryListView(FalconAILicenseRequired, APIView):
    """List and create workspace memories."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: FalconMemoryListResponseSerializer,
            403: FalconErrorResponseSerializer,
        }
    )
    def get(self, request):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)

        # A workspace outside the organization is refused. A request without a
        # workspace reads only the workspaces its caller may read.
        if not organization or (
            workspace is None and getattr(request, "workspace", None) is not None
        ):
            return _gm.forbidden_response("Organization and workspace context required")

        memories = FalconMemory.objects.filter(organization=organization)

        if workspace:
            memories = memories.filter(workspace=workspace)
        else:
            memories = without_workspace(memories, request)

        serializer = FalconMemorySerializer(memories, many=True)
        return Response({"status": True, "results": serializer.data})

    @swagger_auto_schema(
        request_body=FalconMemoryCreateSerializer,
        responses={
            200: FalconMemoryDetailResponseSerializer,
            201: FalconMemoryDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
        },
    )
    def post(self, request):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)

        if not workspace:
            return _gm.forbidden_response("Organization and workspace context required")

        refusal = _memory_write_refusal(request, organization, workspace)
        if refusal is not None:
            return refusal

        serializer = FalconMemoryCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data

        memory, created = FalconMemory.save_value(
            organization=organization,
            workspace=workspace,
            key=data["key"],
            value=data["value"],
            source="user",
            user=request.user,
        )

        result_serializer = FalconMemorySerializer(memory)
        return Response(
            {"status": True, "result": result_serializer.data},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class MemoryDeleteView(FalconAILicenseRequired, APIView):
    """Delete a workspace memory."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            204: "Memory deleted",
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        }
    )
    def delete(self, request, memory_id):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)

        if not workspace:
            # Deleting needs a workspace in the organization. A caller who reads
            # no workspace without one has no memory to delete.
            if (
                organization
                and getattr(request, "workspace", None) is None
                and not reads_every_workspace(request)
            ):
                return _gm.not_found("Memory not found")
            return _gm.forbidden_response("Organization and workspace context required")

        # Before the lookup, so a read-only caller gets one answer for any id.
        refusal = _memory_write_refusal(request, organization, workspace)
        if refusal is not None:
            return refusal

        try:
            memory = FalconMemory.objects.get(
                id=memory_id, organization=organization, workspace=workspace
            )
        except FalconMemory.DoesNotExist:
            return _gm.not_found("Memory not found")

        memory.delete()
        return Response({"status": True}, status=status.HTTP_204_NO_CONTENT)
