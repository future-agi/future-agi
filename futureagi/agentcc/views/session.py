import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from django.db.models import Avg, Count, Q, Sum
from django.http import Http404
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.utils.urls import remove_query_param, replace_query_param
from rest_framework.viewsets import ModelViewSet

from agentcc.models import AgentccRequestLog
from agentcc.models.session import AgentccSession
from agentcc.permissions import RefusesSupportWritesMixin
from agentcc.serializers.session import AgentccSessionSerializer
from agentcc.services.cost_pricing import (
    PRICED_LOG_Q,
    UNPRICED_LOG_Q,
    priced_total_or_none,
)
from agentcc.services.read_time_limit import limit_read_time
from agentcc.services.session_activity import (
    closed_reason,
    effective_status,
    filter_status,
    with_activity,
)
from agentcc.views.analytics import unseen_traffic_note
from tfc.constants.levels import Level
from tfc.permissions.utils import get_org_membership
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_ORG_SESSION_WRITE_DENIED = (
    "Changing organization-level sessions requires the Member role or above."
)

_STATS_AGGREGATES = {
    "request_count": Count("id"),
    "priced_request_count": Count("id", filter=PRICED_LOG_Q),
    "unpriced_request_count": Count("id", filter=UNPRICED_LOG_Q),
    "total_tokens": Sum("total_tokens"),
    "total_cost": Sum("cost", filter=PRICED_LOG_Q),
    "avg_latency_ms": Avg("latency_ms"),
}


class AgentccSessionViewSet(
    RefusesSupportWritesMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """Session management — create, list, retrieve sessions with stats."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccSessionSerializer
    queryset = AgentccSession.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_queryset(self):
        qs = with_activity(super().get_queryset())
        status = self.request.query_params.get("status")
        if status:
            qs = filter_status(qs, status)
        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(Q(session_id__icontains=search) | Q(name__icontains=search))
        return qs

    def _enrich_session_row(self, row, session, stats):
        row["status"] = effective_status(session)
        row["closed_reason"] = closed_reason(session)
        first_req = getattr(session, "first_request_at", None)
        last_req = getattr(session, "last_request_at", None)
        row["first_request_at"] = first_req.isoformat() if first_req else None
        row["last_request_at"] = last_req.isoformat() if last_req else None
        row["stats"] = stats
        return row

    def _out_of_range_page_response(self, request, queryset):
        total = queryset.count()
        paginator = self.paginator
        page_size = (
            paginator.get_page_size(request)
            if isinstance(paginator, PageNumberPagination)
            else None
        )
        last_page = math.ceil(total / page_size) if (page_size and total > 0) else 0
        previous_url = None
        if isinstance(paginator, PageNumberPagination):
            if last_page > 1:
                previous_url = replace_query_param(
                    request.build_absolute_uri(),
                    paginator.page_query_param,
                    last_page,
                )
            elif last_page == 1:
                previous_url = remove_query_param(
                    request.build_absolute_uri(),
                    paginator.page_query_param,
                )
        return Response(
            {
                "count": total,
                "next": None,
                "previous": previous_url,
                "results": [],
            }
        )

    @limit_read_time
    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            try:
                page = self.paginate_queryset(queryset)
            except NotFound:
                return self._out_of_range_page_response(request, queryset)
            if page is not None:
                serializer = AgentccSessionSerializer(page, many=True)
                data = serializer.data
                stats = self._get_page_stats(page)
                for row, session in zip(data, page, strict=True):
                    self._enrich_session_row(row, session, stats[session.pk])
                response = self.get_paginated_response(data)
                response.data.update(unseen_traffic_note(request, owners_see_it=False))
                return response
            serializer = AgentccSessionSerializer(queryset, many=True)
            data = serializer.data
            stats = self._get_page_stats(queryset)
            for row, session in zip(data, queryset, strict=True):
                self._enrich_session_row(row, session, stats[session.pk])
            return self._gm.success_response(data)
        except Exception:
            logger.exception("session_list_error")
            return self._gm.bad_request("Failed to list sessions.")

    @staticmethod
    def _empty_stats():
        return {
            "request_count": 0,
            "priced_request_count": 0,
            "unpriced_request_count": 0,
            "total_tokens": 0,
            "total_cost": Decimal("0"),
            "avg_latency_ms": 0,
        }

    def _session_logs(self, session):
        if not session or not session.session_id:
            return AgentccRequestLog.no_workspace_objects.none()
        logs = AgentccRequestLog.no_workspace_objects.filter(
            organization=session.organization,
            session_id=session.session_id,
            deleted=False,
        )
        if session.workspace_id:
            logs = logs.filter(workspace_id=session.workspace_id)
        return logs

    def _get_session_stats(self, session):
        if not session or not session.session_id:
            return self._empty_stats()
        return self._stats_from_aggregates(
            self._session_logs(session).aggregate(**_STATS_AGGREGATES)
        )

    @staticmethod
    def _stats_from_aggregates(aggregates: Mapping[str, Any]) -> dict[str, Any]:
        priced_count = aggregates.get("priced_request_count") or 0
        unpriced_count = aggregates.get("unpriced_request_count") or 0
        return {
            "request_count": aggregates.get("request_count") or 0,
            "priced_request_count": priced_count,
            "unpriced_request_count": unpriced_count,
            "total_tokens": aggregates.get("total_tokens") or 0,
            "total_cost": priced_total_or_none(
                aggregates.get("total_cost"), priced_count, unpriced_count
            ),
            "avg_latency_ms": float(aggregates.get("avg_latency_ms") or 0),
        }

    def _get_page_stats(
        self, sessions: Sequence[AgentccSession]
    ) -> dict[UUID, dict[str, Any]]:
        """``_get_session_stats`` of every session, by session pk.

        One query for the sessions with a workspace and one for those without,
        which count the logs of every workspace.
        """
        stats: dict[UUID, dict[str, Any]] = {
            session.pk: self._empty_stats() for session in sessions
        }
        with_id = [session for session in sessions if session.session_id]
        org_scope = ("organization_id", "session_id")
        for scope, scoped in (
            (org_scope, [s for s in with_id if not s.workspace_id]),
            ((*org_scope, "workspace_id"), [s for s in with_id if s.workspace_id]),
        ):
            if not scoped:
                continue
            rows = (
                AgentccRequestLog.no_workspace_objects.filter(
                    deleted=False,
                    **{f"{f}__in": {getattr(s, f) for s in scoped} for f in scope},
                )
                .values(*scope)
                .annotate(**_STATS_AGGREGATES)
            )
            aggregates = {tuple(row[f] for f in scope): row for row in rows}
            for session in scoped:
                key = tuple(getattr(session, f) for f in scope)
                stats[session.pk] = self._stats_from_aggregates(aggregates.get(key, {}))
        return stats

    def _check_org_session_write_permission(self, request, organization):
        """Require an active org-level Member+ membership in ``organization``."""
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated or organization is None:
            return self._gm.forbidden_response(_ORG_SESSION_WRITE_DENIED)
        membership = get_org_membership(user, organization=organization)
        if membership is not None and membership.level_or_legacy >= Level.MEMBER:
            return None
        return self._gm.forbidden_response(_ORG_SESSION_WRITE_DENIED)

    def create(self, request, *args, **kwargs):
        try:
            serializer = AgentccSessionSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            workspace = getattr(request, "workspace", None)
            if workspace is None:
                denied = self._check_org_session_write_permission(request, org)
                if denied is not None:
                    return denied
            session = AgentccSession(
                **serializer.validated_data,
                organization=org,
                workspace=workspace,
            )
            if workspace is None:
                session.disable_auto_workspace_assignment = True
            session.save()
            return self._gm.success_response(AgentccSessionSerializer(session).data)
        except Exception:
            logger.exception("session_create_error")
            return self._gm.bad_request("Failed to create session.")

    @limit_read_time
    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            data = AgentccSessionSerializer(instance).data
            self._enrich_session_row(data, instance, self._get_session_stats(instance))
            return self._gm.success_response(data)
        except Http404:
            return self._gm.not_found("Session not found.")
        except Exception:
            logger.exception("session_retrieve_error")
            return self._gm.bad_request("Failed to retrieve session.")

    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            if instance.workspace_id is None:
                denied = self._check_org_session_write_permission(
                    request, instance.organization
                )
                if denied is not None:
                    return denied
            serializer = AgentccSessionSerializer(
                instance, data=request.data, partial=kwargs.get("partial", False)
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            if instance.workspace_id is None:
                instance.disable_auto_workspace_assignment = True
            session = serializer.save()
            return self._gm.success_response(AgentccSessionSerializer(session).data)
        except Http404:
            return self._gm.not_found("Session not found.")
        except Exception:
            logger.exception("session_update_error")
            return self._gm.bad_request("Failed to update session.")

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            if instance.workspace_id is None:
                denied = self._check_org_session_write_permission(
                    request, instance.organization
                )
                if denied is not None:
                    return denied
                instance.disable_auto_workspace_assignment = True
            instance.deleted = True
            instance.deleted_at = timezone.now()
            instance.save(update_fields=["deleted", "deleted_at", "updated_at"])
            return self._gm.success_response({"deleted": True})
        except Http404:
            return self._gm.not_found("Session not found.")
        except Exception:
            logger.exception("session_delete_error")
            return self._gm.bad_request("Failed to delete session.")

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        """Close a session."""
        try:
            instance = self.get_object()
            if instance.workspace_id is None:
                denied = self._check_org_session_write_permission(
                    request, instance.organization
                )
                if denied is not None:
                    return denied
                instance.disable_auto_workspace_assignment = True
            instance.status = AgentccSession.CLOSED
            instance.save(update_fields=["status", "updated_at"])
            return self._gm.success_response(AgentccSessionSerializer(instance).data)
        except Http404:
            return self._gm.not_found("Session not found.")
        except Exception:
            logger.exception("session_close_error")
            return self._gm.bad_request("Failed to close session.")

    @action(detail=True, methods=["get"])
    @limit_read_time
    def requests(self, request, pk=None):
        """List all request logs for this session."""
        try:
            instance = self.get_object()
            from agentcc.serializers.request_log import AgentccRequestLogSerializer

            logs = self._session_logs(instance).order_by("-started_at")[:100]

            serializer = AgentccRequestLogSerializer(logs, many=True)
            return self._gm.success_response(serializer.data)
        except Http404:
            return self._gm.not_found("Session not found.")
        except Exception:
            logger.exception("session_requests_error")
            return self._gm.bad_request("Failed to retrieve session requests.")
