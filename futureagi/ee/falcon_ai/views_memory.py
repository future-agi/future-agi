from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefuseOrgApiKeyReview
from ee.falcon_ai.memory_access import (
    MEMORY_APPROVE_DENIED,
    MemoryChanged,
    approve_memory_version,
    approve_memory_versions,
    is_active_admin,
    memories_for_review,
    save_memory_text,
)
from ee.falcon_ai.models import FalconMemory
from ee.falcon_ai.serializers_contracts import (
    FalconErrorResponseSerializer,
    FalconMemoryDetailResponseSerializer,
    FalconMemoryListResponseSerializer,
)
from ee.falcon_ai.serializers_memory import (
    FalconMemoryApproveAllResponseSerializer,
    FalconMemoryApproveAllSerializer,
    FalconMemoryApproveSerializer,
    FalconMemoryCreateSerializer,
    FalconMemoryReviewListResponseSerializer,
    FalconMemoryReviewSerializer,
    FalconMemorySerializer,
)
from ee.falcon_ai.workspace_scope import scoped_workspace
from tfc.utils.base_viewset import reads_every_workspace, without_workspace
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


class MemoryListView(APIView):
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

        serializer = FalconMemoryCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data

        # From a person's own sign-in, a person typed this text, so the input
        # is clean; the write still marks the memory for review unless that
        # person is an Admin or Owner. Text sent with an API key (the system
        # key included) may come from anywhere, so it is not clean and always
        # marks the memory: a key cannot vouch for memory.
        memory, created = save_memory_text(
            workspace=workspace,
            organization=organization,
            user=request.user,
            key=data["key"],
            value=data["value"],
            source="user",
            clean_input=getattr(request, "org_api_key", None) is None,
        )

        result_serializer = FalconMemorySerializer(memory)
        return Response(
            {"status": True, "result": result_serializer.data},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class MemoryDeleteView(APIView):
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

        try:
            memory = FalconMemory.objects.get(
                id=memory_id, organization=organization, workspace=workspace
            )
        except FalconMemory.DoesNotExist:
            return _gm.not_found("Memory not found")

        memory.delete()
        return Response({"status": True}, status=status.HTTP_204_NO_CONTENT)


class MemoryReviewListView(APIView):
    """The memories an organization Admin or Owner should review.

    Within the request's workspace, each memory that is not trusted for a
    reader who wrote none of it (marked for review, text changed outside
    tracked writes, an unclean write, or an approval or writer that is no
    longer an active Admin or Owner), newest first, at most
    ``REVIEW_LIST_LIMIT``. Each carries ``version``, the hash an approval
    must send to ``approve/`` or ``approve-all/``. Only from a person's own
    sign-in: an API key is refused.
    """

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyReview]

    REVIEW_LIST_LIMIT = 500

    @swagger_auto_schema(
        responses={
            200: FalconMemoryReviewListResponseSerializer,
            403: FalconErrorResponseSerializer,
        }
    )
    def get(self, request):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)

        if not organization or not workspace:
            return _gm.forbidden_response("Organization and workspace context required")
        if not is_active_admin(request.user, organization):
            return _gm.forbidden_response(MEMORY_APPROVE_DENIED)

        memories = (
            FalconMemory.no_workspace_objects.filter(
                organization=organization, workspace=workspace
            )
            .select_related("created_by")
            .order_by("-updated_at")
        )
        waiting = memories_for_review(memories, organization)[: self.REVIEW_LIST_LIMIT]
        serializer = FalconMemoryReviewSerializer(waiting, many=True)
        return Response({"status": True, "results": serializer.data})


class MemoryApproveAllView(APIView):
    """An organization Admin or Owner approves the memories they reviewed.

    The request lists each memory id with the ``version`` the approver saw.
    Within the request's workspace, each memory whose text still has that
    version is approved, also one approved before (the approval then records
    this approver and time); one whose text changed, or that is outside the
    workspace, is skipped. Nothing else is approved, and each approval is
    logged. Only from a person's own sign-in: an API key is refused.
    """

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyReview]

    @swagger_auto_schema(
        request_body=FalconMemoryApproveAllSerializer,
        responses={
            200: FalconMemoryApproveAllResponseSerializer,
            400: FalconErrorResponseSerializer,
            403: FalconErrorResponseSerializer,
        },
    )
    def post(self, request):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)

        if not organization or not workspace:
            return _gm.forbidden_response("Organization and workspace context required")
        if not is_active_admin(request.user, organization):
            return _gm.forbidden_response(MEMORY_APPROVE_DENIED)

        serializer = FalconMemoryApproveAllSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        result = approve_memory_versions(
            [
                (item["id"], item["version"])
                for item in serializer.validated_data["memories"]
            ],
            user=request.user,
            organization=organization,
            workspace=workspace,
        )
        return Response(
            {
                "status": True,
                "approved": len(result["approved"]),
                "approved_ids": result["approved"],
                "skipped": len(result["skipped"]),
                "skipped_ids": result["skipped"],
            }
        )


class MemoryApproveView(APIView):
    """An organization Admin or Owner approves the text of a memory they saw.

    The request carries the memory's ``version`` as the list returned it. The
    row is locked and approved only if its text still has that version;
    otherwise the answer is 409 and nothing changes. Approval clears
    needs_review and always records this approver and time, so the memory is
    trusted while the approver stays an Admin or Owner and nobody below
    Admin, or from unclean input, writes to it again (see
    ee.falcon_ai.memory_access). Only from a person's own sign-in: an API key
    is refused.
    """

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyReview]

    @swagger_auto_schema(
        request_body=FalconMemoryApproveSerializer,
        responses={
            200: FalconMemoryDetailResponseSerializer,
            400: FalconErrorResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
            409: FalconErrorResponseSerializer,
        },
    )
    def post(self, request, memory_id):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)

        # A workspace outside the organization is refused, as in the list.
        if not organization or (
            workspace is None and getattr(request, "workspace", None) is not None
        ):
            return _gm.forbidden_response("Organization and workspace context required")
        if not is_active_admin(request.user, organization):
            return _gm.forbidden_response(MEMORY_APPROVE_DENIED)

        serializer = FalconMemoryApproveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        filters = {"organization": organization}
        if workspace:
            filters["workspace"] = workspace

        try:
            memory = approve_memory_version(
                memory_id=memory_id,
                version=serializer.validated_data["version"],
                user=request.user,
                **filters,
            )
        except MemoryChanged:
            return _gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                "This memory changed after it was loaded. Reload it, review "
                "the current text and approve again.",
            )
        if memory is None:
            return _gm.not_found("Memory not found")

        return Response(
            {"status": True, "result": FalconMemorySerializer(memory).data}
        )
