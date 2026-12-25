import math

import structlog
from django.db import models
from django.utils.decorators import method_decorator
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ReadOnlyModelViewSet

from integrations.models import SyncLog
from integrations.serializers.contracts import (
    INTEGRATION_ERROR_RESPONSES,
    SyncLogListQuerySerializer,
    SyncLogListResponseSerializer,
)
from integrations.serializers.sync_log import SyncLogSerializer
from integrations.services.export_failures import exception_fields
from tfc.middleware.workspace_context import no_workspace_access_bound
from tfc.utils import base_viewset as _base_viewset_mod
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.base_viewset import BaseModelViewSetMixin

_UNSET = object()


def _fallback_active_request_organization(request):
    organization = getattr(request, "organization", _UNSET)
    if organization is not _UNSET:
        return organization or None
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    from accounts.utils import get_user_organization

    return get_user_organization(user)


active_request_organization = getattr(
    _base_viewset_mod,
    "active_request_organization",
    _fallback_active_request_organization,
)


def _fallback_request_workspace_q(request, workspace_lookup, model=None):
    no_rows = models.Q(pk__in=[])
    workspace = getattr(request, "workspace", None)
    if no_workspace_access_bound() or getattr(request, "no_workspace_access", False):
        return no_rows
    if workspace is None and getattr(request, "auth_scope", None) is not None:
        return no_rows
    if workspace:
        if getattr(workspace, "is_default", False):
            return (
                models.Q(**{workspace_lookup: workspace})
                | models.Q(
                    **{
                        f"{workspace_lookup}__is_default": True,
                        f"{workspace_lookup}__organization": workspace.organization,
                    }
                )
                | models.Q(**{f"{workspace_lookup}__isnull": True})
            )
        return models.Q(**{workspace_lookup: workspace})
    organization = active_request_organization(request)
    user = getattr(request, "user", None)
    if (
        not organization
        or user is None
        or not getattr(user, "is_authenticated", False)
        or not user.can_access_organization(organization)
    ):
        return no_rows
    if user.has_global_workspace_access(organization):
        return models.Q()
    from accounts.models.workspace import WorkspaceMembership

    workspace_ids, default_is_accessible = [], False
    for workspace_id, is_default in WorkspaceMembership.no_workspace_objects.filter(
        user=user,
        is_active=True,
        workspace__organization=organization,
        workspace__is_active=True,
    ).values_list("workspace_id", "workspace__is_default"):
        workspace_ids.append(workspace_id)
        default_is_accessible = default_is_accessible or is_default
    if not workspace_ids:
        return no_rows
    q = models.Q(**{f"{workspace_lookup}_id__in": workspace_ids})
    if default_is_accessible:
        q |= models.Q(**{f"{workspace_lookup}__isnull": True})
    return q


request_workspace_q = getattr(
    _base_viewset_mod, "request_workspace_q", _fallback_request_workspace_q
)

logger = structlog.get_logger(__name__)

integration_errors = swagger_auto_schema(responses=INTEGRATION_ERROR_RESPONSES)


def _validation_error_response(errors):
    return Response(
        build_error_envelope(errors, status_code=status.HTTP_400_BAD_REQUEST),
        status=status.HTTP_400_BAD_REQUEST,
    )


@method_decorator(name="retrieve", decorator=integration_errors)
class SyncLogViewSet(BaseModelViewSetMixin, ReadOnlyModelViewSet):
    """Read-only viewset for sync logs."""

    serializer_class = SyncLogSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        organization = getattr(self.request, "organization", None)
        if organization is None:
            return SyncLog.objects.none()
        queryset = (
            SyncLog.objects.filter(
                request_workspace_q(self.request, "connection__workspace"),
                connection__organization=organization,
                connection__deleted=False,
                deleted=False,
            )
            .select_related("connection")
            .order_by("-started_at", "-id")
        )

        query_data = getattr(self.request, "validated_query_data", {})
        connection_id = query_data.get(
            "connection_id"
        ) or self.request.query_params.get("connection_id")
        if connection_id:
            queryset = queryset.filter(connection_id=connection_id)
        return queryset

    @validated_request(
        query_serializer=SyncLogListQuerySerializer,
        responses={
            200: SyncLogListResponseSerializer,
            **INTEGRATION_ERROR_RESPONSES,
        },
        validation_error_response=_validation_error_response,
        reject_unknown_fields=True,
    )
    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            total_count = queryset.count()

            page_number = request.validated_query_data.get("page_number", 0)
            page_size = request.validated_query_data.get("page_size", 20)

            start = page_number * page_size
            end = start + page_size

            total_pages = math.ceil(total_count / page_size) if page_size > 0 else 0
            next_page_number = (
                page_number + 1 if (page_number + 1) < total_pages else None
            )

            paginated_queryset = queryset[start:end]
            serializer = self.get_serializer(paginated_queryset, many=True)

            return Response(
                {
                    "status": True,
                    "result": {
                        "metadata": {
                            "total_count": total_count,
                            "current_page": page_number,
                            "page_size": page_size,
                            "total_pages": total_pages,
                            "next_page": next_page_number,
                        },
                        "sync_logs": serializer.data,
                    },
                }
            )
        except Exception as e:  # noqa: BLE001 - HTTP view boundary returns structured error envelope
            logger.warning("Error listing sync logs", **exception_fields(e))
            return Response(
                build_error_envelope(
                    "Failed to list sync logs.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                ),
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
