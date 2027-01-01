"""Public, API-key Observe monitors: list, read, mute and unmute.

``GET /tracer/public/v1/projects/<project_id>/monitors/`` lists a project's
monitors and ``GET .../<monitor_id>/`` reads one with its latest alert events;
both take an ``observe:read`` or full key. ``POST .../<monitor_id>/mute/`` and
``.../unmute/`` switch the monitor off and on (``is_mute``, as the app's bulk
mute does) and need a full key of someone who can write to the workspace: key
authentication refuses a Workspace Viewer. A monitor of another project or
organization answers 404 exactly like a missing one. Delivery channels are
named by kind; no address, URL or key is ever returned.
"""

from __future__ import annotations

import functools

import structlog
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.permissions import RefusesSupportSession
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.serializers.public_monitors import (
    PublicMonitorDetailQuerySerializer,
    PublicMonitorDetailResponseSerializer,
    PublicMonitorListQuerySerializer,
    PublicMonitorListResponseSerializer,
    PublicMonitorMuteRequestSerializer,
    PublicMonitorResponseSerializer,
    PublicMonitorUnmuteRequestSerializer,
)
from tracer.services.public_query.monitors import (
    get_monitor,
    list_monitors,
    monitor_detail,
    monitor_record,
    set_muted,
)
from tracer.views.public_query import (
    _LIST_ERRORS,
    PublicApiWriteScope,
    PublicQueryThrottle,
    _PublicQueryView,
)

logger = structlog.get_logger(__name__)

_WRITE_ERRORS = {403: ApiErrorResponseSerializer, **_LIST_ERRORS}


def _monitor_before_validation(handler):
    """Answer 404 for an out-of-scope project or monitor before the request is
    validated, so a malformed request never tells a caller more than "not
    found". The project is ``request.public_project``."""

    @functools.wraps(handler)
    def wrapper(self, request, project_id, monitor_id, *args, **kwargs):
        project = self._project(request, project_id)
        if project is None or get_monitor(project, monitor_id) is None:
            return self._not_found("Monitor" if project else "Project")
        request.public_project = project
        return handler(self, request, project_id, monitor_id, *args, **kwargs)

    return wrapper


def _project_before_validation(handler):
    @functools.wraps(handler)
    def wrapper(self, request, project_id, *args, **kwargs):
        project = self._project(request, project_id)
        if project is None:
            return self._not_found()
        request.public_project = project
        return handler(self, request, project_id, *args, **kwargs)

    return wrapper


class PublicMonitorListView(_PublicQueryView):
    resource = "monitors"

    @_project_before_validation
    @validated_request(
        query_serializer=PublicMonitorListQuerySerializer,
        responses={200: PublicMonitorListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_monitors_list",
        operation_summary="List the monitors of a project",
        operation_description=(
            "The project's Observe monitors, oldest first. Delivery channels "
            "are named by kind (`email`, `slack`, `webhook`, `pagerduty`, "
            "`dynatrace`); addresses, URLs and keys are never returned. Page "
            "with `limit` and the returned `next_cursor`."
        ),
    )
    def get(self, request, project_id):
        data = request.validated_query_data
        try:
            page = list_monitors(
                request,
                request.public_project,
                limit=data["limit"],
                cursor=data.get("cursor"),
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._error(exc)
        return Response(
            {
                "data": page.data,
                "next_cursor": page.next_cursor,
                "has_more": page.has_more,
            }
        )


class PublicMonitorDetailView(_PublicQueryView):
    resource = "monitors"

    @_monitor_before_validation
    @validated_request(
        query_serializer=PublicMonitorDetailQuerySerializer,
        responses={200: PublicMonitorDetailResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_monitors_detail",
        operation_summary="Read one monitor of a project",
        operation_description=(
            "One monitor with its latest 20 alert events, newest first."
        ),
    )
    def get(self, request, project_id, monitor_id):
        monitor = get_monitor(request.public_project, monitor_id)
        if monitor is None:
            return self._not_found("Monitor")
        return Response({"data": monitor_detail(monitor)})


class _PublicMonitorMuteBase(_PublicQueryView):
    """A write: full-key scope, and key authentication refuses a Viewer.

    Shares the public query budget; muting is one single-row update."""

    resource = "monitors"
    permission_classes = [
        IsAuthenticated,
        RefusesSupportSession,
        PublicApiWriteScope,
    ]
    throttle_classes = [PublicQueryThrottle]
    muted: bool = True

    @classmethod
    def as_view(cls, **initkwargs):
        return transaction.non_atomic_requests(super().as_view(**initkwargs))

    def _set(self, request, monitor_id):
        try:
            monitor = set_muted(request.public_project, monitor_id, self.muted)
        except DjangoValidationError as exc:
            logger.info(
                "public_monitor_unmute_refused",
                monitor_id=str(monitor_id),
                project_id=str(request.public_project.id),
                reason="invalid_slack_destination",
            )
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                " ".join(exc.messages),
                code="invalid_slack_destination",
            )
        if monitor is None:
            return self._not_found("Monitor")
        api_key = getattr(request, "org_api_key", None)
        logger.info(
            "public_monitor_mute_set",
            monitor_id=str(monitor.id),
            project_id=str(request.public_project.id),
            muted=self.muted,
            api_key_id=str(api_key.pk) if api_key is not None else None,
            user_id=str(request.user.pk),
        )
        return Response({"data": monitor_record(monitor)})


class PublicMonitorMuteView(_PublicMonitorMuteBase):
    muted = True

    @_monitor_before_validation
    @validated_request(
        request_serializer=PublicMonitorMuteRequestSerializer,
        responses={200: PublicMonitorResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_monitors_mute",
        operation_summary="Mute a monitor",
        operation_description=(
            "Switches the monitor off: it is not checked and sends nothing "
            "until it is unmuted. Takes no body. Idempotent. Needs a "
            "full-access key of someone who can write to the workspace."
        ),
    )
    def post(self, request, project_id, monitor_id):
        return self._set(request, monitor_id)


class PublicMonitorUnmuteView(_PublicMonitorMuteBase):
    muted = False

    @_monitor_before_validation
    @validated_request(
        request_serializer=PublicMonitorUnmuteRequestSerializer,
        responses={200: PublicMonitorResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_monitors_unmute",
        operation_summary="Unmute a monitor",
        operation_description=(
            "Switches the monitor back on. Takes no body. Idempotent. Needs a "
            "full-access key of someone who can write to the workspace."
        ),
    )
    def post(self, request, project_id, monitor_id):
        return self._set(request, monitor_id)
