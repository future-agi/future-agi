from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.utils.workspace_scope import (
    request_workspace_filter,
    require_request_workspace,
)
from simulate.models import SimulatorAgent
from simulate.serializers.simulator_agent import (
    SimulatorAgentDeleteResponseSerializer,
    SimulatorAgentListResponseSerializer,
    SimulatorAgentSerializer,
    SimulatorAgentValidationErrorResponseSerializer,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiErrorWithDetailsResponseSerializer
from tfc.utils.pagination import ExtendedPageNumberPagination


def _serializer_error_response(errors):
    return Response(errors, status=status.HTTP_400_BAD_REQUEST)


def simulator_agent_queryset(request):
    organization = getattr(request, "organization", None)
    if organization is None:
        return SimulatorAgent.no_workspace_objects.none()
    return SimulatorAgent.no_workspace_objects.filter(
        request_workspace_filter(request),
        organization=organization,
        deleted=False,
    )


class SimulatorAgentListView(APIView):
    """List simulator agents with pagination and search"""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: SimulatorAgentListResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def get(self, request):
        # Get query parameters
        search_query = request.GET.get("search", "").strip()
        try:
            page_size = int(request.GET.get("limit", 10))
            if page_size < 1:
                raise ValueError
        except ValueError:
            return Response(
                build_error_envelope(
                    "limit must be a positive integer.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    details={"limit": ["Must be a positive integer."]},
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        queryset = simulator_agent_queryset(request)

        # Apply search filter if provided
        if search_query:
            queryset = queryset.filter(
                Q(name__icontains=search_query)
                | Q(prompt__icontains=search_query)
                | Q(model__icontains=search_query)
                | Q(voice_provider__icontains=search_query)
            )

        # Order by created_at descending
        queryset = queryset.order_by("-created_at")

        # Apply pagination
        paginator = ExtendedPageNumberPagination()
        paginator.page_size = page_size
        paginated_queryset = paginator.paginate_queryset(queryset, request)

        # Serialize data
        serializer = SimulatorAgentSerializer(paginated_queryset, many=True)

        # Return paginated response
        return paginator.get_paginated_response(serializer.data)


class CreateSimulatorAgentView(APIView):
    """Create a new simulator agent"""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=SimulatorAgentSerializer,
        responses={
            201: SimulatorAgentSerializer,
            400: SimulatorAgentValidationErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        serializer_context=lambda request: {"request": request},
        validation_error_response=_serializer_error_response,
    )
    def post(self, request):
        workspace = require_request_workspace(request)
        simulator_agent = request.validated_serializer.save(
            organization=workspace.organization,
            workspace=workspace,
        )
        return Response(
            SimulatorAgentSerializer(simulator_agent).data,
            status=status.HTTP_201_CREATED,
        )


class SimulatorAgentDetailView(APIView):
    """Get details of a specific simulator agent"""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: SimulatorAgentSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def get(self, request, agent_id):
        simulator_agent = get_object_or_404(
            simulator_agent_queryset(request),
            id=agent_id,
        )

        serializer = SimulatorAgentSerializer(simulator_agent)
        return Response(serializer.data)


class EditSimulatorAgentView(APIView):
    """Edit an existing simulator agent"""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=SimulatorAgentSerializer,
        responses={
            200: SimulatorAgentSerializer,
            400: SimulatorAgentValidationErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        partial_request_validation=True,
        serializer_context=lambda request: {"request": request},
        validation_error_response=_serializer_error_response,
    )
    def put(self, request, agent_id):
        simulator_agent = get_object_or_404(
            simulator_agent_queryset(request),
            id=agent_id,
        )

        serializer = SimulatorAgentSerializer(
            simulator_agent,
            data=request.validated_data,
            partial=True,
            context={"request": request},
        )

        if serializer.is_valid():
            updated_agent = serializer.save()
            return Response(
                SimulatorAgentSerializer(updated_agent).data, status=status.HTTP_200_OK
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class DeleteSimulatorAgentView(APIView):
    """Soft delete a simulator agent"""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: SimulatorAgentDeleteResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def delete(self, request, agent_id):
        simulator_agent = get_object_or_404(
            simulator_agent_queryset(request),
            id=agent_id,
        )

        simulator_agent.delete()

        return Response(
            {"message": "Simulator agent deleted successfully"},
            status=status.HTTP_200_OK,
        )
