from datetime import UTC

from django.db.models import TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, NullIf, Trim
from django.http import JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import CursorPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.permissions import RefusesMcpKey
from accounts.utils import get_user_organization
from agentcc.mcp_features import (
    tool_call_download_enabled,
    tool_call_explorer_enabled,
)
from agentcc.models import AgentccToolCall
from agentcc.permissions import may_change_gateway
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.mcp_tool_calls import (
    AgentccToolCallDetailResponseSerializer,
    AgentccToolCallDetailSerializer,
    AgentccToolCallExportResponseSerializer,
    AgentccToolCallListResponseSerializer,
    AgentccToolCallSerializer,
)
from agentcc.services import mcp_tool_call_export as export
from agentcc.services import siem_redactor
from agentcc.services.mcp_tool_call_outcomes import approvals_for
from tfc.permissions.rbac import _is_workspace_bound_key
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods

# Postgres integer: the latency columns' upper bound.
_MAX_LATENCY_MS = 2**31 - 1


class MCPToolCallCursorPagination(CursorPagination):
    page_size = 50
    page_size_query_param = "limit"
    max_page_size = 100
    ordering = ("-started_at", "-id")


_TOOL_CALL_ERRORS = {
    400: AgentccErrorResponseSerializer,
    403: AgentccErrorResponseSerializer,
    404: AgentccErrorResponseSerializer,
    503: AgentccErrorResponseSerializer,
}


def tool_call_unavailable(*, download: bool = False):
    if not tool_call_explorer_enabled():
        code = "mcp_tool_calls_disabled"
        message = "MCP tool-call logs are off on this deployment."
    elif download and not tool_call_download_enabled():
        code = "mcp_tool_call_downloads_disabled"
        message = "MCP tool-call downloads are off on this deployment."
    else:
        return None
    response = JsonResponse(
        build_error_envelope(message, status_code=404, code=code), status=404
    )
    response["Cache-Control"] = "no-store"
    return response


class _MCPToolCallView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @staticmethod
    def _organization(request):
        organization = getattr(request, "organization", None)
        user = getattr(request, "user", None)
        if organization is not None and user is not None:
            if user.get_membership_level(organization) is None:
                raise PermissionDenied("Organization membership is required.")
            return organization
        if organization is None and hasattr(request, "organization"):
            return None
        return get_user_organization(user)

    def _approval_organization(self, request):
        # Approval status and times come only to a caller the approvals API
        # itself would answer: a person signed in to the console, as a member
        # (views/mcp_approvals.ApprovalView). Anyone else gets the stored
        # reference alone.
        if getattr(request, "org_api_key", None) is not None:
            return None
        organization = getattr(request, "organization", None)
        user = getattr(request, "user", None)
        if organization is None or user is None:
            return None
        level = user.get_membership_level(organization)
        return organization if level is not None and level >= 1 else None

    def _base_queryset(self, request):
        organization = self._organization(request)
        if organization is None:
            return AgentccToolCall.objects.none()
        queryset = AgentccToolCall.objects.filter(organization=organization)
        # A row can hold a call's arguments and result, so only an Owner or Admin
        # reads other people's. A workspace-bound key never acts with that role.
        if _is_workspace_bound_key(request) or not may_change_gateway(
            request.user, organization
        ):
            queryset = queryset.filter(user_id=str(request.user.pk))
        return queryset

    def _filtered_queryset(self, request):
        params = request.query_params
        queryset = self._base_queryset(request)
        filters = {
            "run_id": "agent_run_id",
            "agent_id": "agent_id",
            "api_key_id": "api_key_id",
            "server_id": "server_id",
            "connector_id": "server_id",
            "tool": "tool",
            "outcome": "outcome",
        }
        for parameter, field in filters.items():
            value = params.get(parameter)
            if value:
                values = [part.strip() for part in value.split(",") if part.strip()]
                if len(values) == 1:
                    queryset = queryset.filter(**{field: values[0]})
                elif values:
                    queryset = queryset.filter(**{f"{field}__in": values})

        user_filter = params.get("user_id")
        if user_filter:
            values = [part.strip() for part in user_filter.split(",") if part.strip()]
            if values:
                queryset = queryset.annotate(
                    _eff_user_id=Coalesce(
                        NullIf(Trim("user_id"), Value("", output_field=TextField())),
                        Trim(KeyTextTransform("end_user", "evidence")),
                        output_field=TextField(),
                    )
                )
                if len(values) == 1:
                    queryset = queryset.filter(_eff_user_id=values[0])
                else:
                    queryset = queryset.filter(_eff_user_id__in=values)

        if "billing_mode" in params:
            billing_mode = params.get("billing_mode", "").strip()
            if billing_mode not in {"byok", "managed"}:
                raise ValueError("billing_mode must be byok or managed")
            queryset = queryset.filter(billing_mode=billing_mode)

        if "scope" in params:
            scope = params.get("scope", "").strip().lower()
            if scope:
                from agentcc.views.mcp_analytics import filter_tool_calls_by_scope

                queryset = filter_tool_calls_by_scope(
                    queryset, self._organization(request), scope
                )

        for parameter, lookup in (
            ("min_latency_ms", "latency_ms__gte"),
            ("max_latency_ms", "latency_ms__lte"),
        ):
            raw = params.get(parameter)
            if raw is None or raw == "":
                continue
            if not (raw.isascii() and raw.isdigit()) or int(raw) > _MAX_LATENCY_MS:
                raise ValueError(f"{parameter} must be a whole number of milliseconds")
            queryset = queryset.filter(**{lookup: int(raw)})

        for parameter, lookup in (
            ("from", "started_at__gte"),
            ("to", "started_at__lte"),
        ):
            raw = params.get(parameter)
            if not raw:
                continue
            parsed = parse_datetime(raw)
            if parsed is None:
                raise ValueError(f"{parameter} must be an ISO-8601 datetime")
            if timezone.is_naive(parsed):
                parsed = timezone.make_aware(parsed, timezone=UTC)
            queryset = queryset.filter(**{lookup: parsed})

        return queryset.order_by(*MCPToolCallCursorPagination.ordering)


class MCPToolCallListView(_MCPToolCallView):
    @validated_request(
        responses={200: AgentccToolCallListResponseSerializer, **_TOOL_CALL_ERRORS},
        request_methods=["GET"],
    )
    def get(self, request):
        refusal = tool_call_unavailable()
        if refusal is not None:
            return refusal
        try:
            queryset = self._filtered_queryset(request)
        except ValueError as exc:
            return self._gm.bad_request(str(exc))

        paginator = MCPToolCallCursorPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        approvals = approvals_for(self._approval_organization(request), page or [])
        serializer = AgentccToolCallSerializer(
            page, many=True, context={"approvals": approvals}
        )
        return paginator.get_paginated_response(serializer.data)


class MCPToolCallDetailView(_MCPToolCallView):
    @validated_request(
        responses={200: AgentccToolCallDetailResponseSerializer, **_TOOL_CALL_ERRORS},
        request_methods=["GET"],
    )
    def get(self, request, pk):
        refusal = tool_call_unavailable()
        if refusal is not None:
            return refusal
        row = self._base_queryset(request).filter(pk=pk).first()
        if row is None:
            return self._gm.not_found("Tool call not found")
        approvals = approvals_for(self._approval_organization(request), [row])
        serializer = AgentccToolCallDetailSerializer(
            row, context={"approvals": approvals}
        )
        return self._gm.success_response(serializer.data)


class MCPToolCallExportView(_MCPToolCallView):
    """The filtered view as CSV or NDJSON, at most MAX_EXPORT_ROWS rows.

    The filters are the list's. Its columns are closed metadata
    (mcp_tool_call_export); an empty view answers 400 export_empty, a larger
    one export_too_large unless max_rows asks for the newest rows. The
    download is audited before it streams.
    """

    permission_classes = [IsAuthenticated, RefusesMcpKey]

    @validated_request(
        responses={200: AgentccToolCallExportResponseSerializer, **_TOOL_CALL_ERRORS},
        request_methods=["GET"],
    )
    def get(self, request):
        refusal = tool_call_unavailable(download=True)
        if refusal is not None:
            return refusal
        export_format = request.query_params.get("export_format", "csv").lower()
        if export_format not in ("csv", "json"):
            return self._gm.bad_request("export_format must be csv or json")
        organization = self._organization(request)
        if organization is None:
            return self._gm.bad_request("Organization context is required.")
        try:
            queryset = self._filtered_queryset(request)
        except ValueError as exc:
            return self._gm.bad_request(str(exc))
        count = queryset.count()
        if count == 0:
            return self._gm.custom_error_response(
                400,
                "No tool calls match these filters, so there is nothing to export.",
                code="export_empty",
            )
        max_rows = request.query_params.get("max_rows", "")
        if max_rows:
            if not (max_rows.isascii() and max_rows.isdigit()) or int(max_rows) < 1:
                return self._gm.bad_request("max_rows must be a positive whole number")
            limit = min(int(max_rows), export.MAX_EXPORT_ROWS)
            queryset, count = queryset[:limit], min(count, limit)
        elif count > export.MAX_EXPORT_ROWS:
            return self._gm.custom_error_response(
                400,
                f"An export holds at most {export.MAX_EXPORT_ROWS:,} calls and these "
                f"filters match {count:,}. Narrow the filters to export them.",
                code="export_too_large",
            )
        try:
            export.record_export(
                self._organization(request),
                request.user,
                export_format,
                export.applied_filters(request.query_params),
                count,
            )
        except export.ExportAuditUnavailable:
            return self._gm.custom_error_response(
                503,
                "The export was not made because its audit record could not be written.",
                code="audit_unavailable",
            )
        # The org's privacy redactor applies to every exported value, as the
        # gateway applies it to its span scalars.
        redactor = siem_redactor.org_redactor(self._organization(request).id)
        if export_format == "json":
            response = StreamingHttpResponse(
                export.ndjson_lines(queryset, redactor),
                content_type="application/x-ndjson",
            )
            extension = "ndjson"
        else:
            response = StreamingHttpResponse(
                export.csv_lines(queryset, redactor), content_type="text/csv"
            )
            extension = "csv"
        response["Content-Disposition"] = (
            f'attachment; filename="mcp-tool-calls.{extension}"'
        )
        return response
