"""Public, read-only Observe query API for API-key clients.

``GET /tracer/public/v1/projects/<project_id>/metrics/daily/`` aggregates the
project's traces per UTC day. ``GET .../scores/`` lists the project's scores
of every source over a window. ``GET .../comments/`` lists the comments left
in the project over a window and ``POST`` adds one (a write-scoped key).
``GET .../users/`` lists the project's end users with their aggregates over a
window. ``GET .../{runs,traces,threads}/`` lists spans, traces (root spans) and
threads (sessions) of one project with a LangSmith-style ``filter=``
expression, ``select=``, ``order=`` and an opaque signed ``cursor``;
``.../<id>/`` reads one. Requests authenticate with an
organization API key (``X-Api-Key`` + ``X-Secret-Key``); a project outside the
key's organization/workspace answers 404 exactly like a missing one, and an id
from another project is never visible. Every route is rate limited per
organization and per API key.
"""

from __future__ import annotations

import functools
import hashlib
import os
import uuid
from datetime import timedelta
from functools import wraps
from typing import Any, cast

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from accounts.key_scopes import SCOPE_FULL, SCOPE_OBSERVE_READ, RequiresKeyScope
from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization import Organization
from accounts.omega_rate_window import (
    AtomicRateThrottle,
    Window,
    parse_rate,
    window_key,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.public_query import (
    MAX_TAG_TRACE_IDS,
    PublicCommentCreateRequestSerializer,
    PublicCommentListQuerySerializer,
    PublicCommentListResponseSerializer,
    PublicCommentResponseSerializer,
    PublicDailyMetricsQuerySerializer,
    PublicDailyMetricsResponseSerializer,
    PublicExportRequestSerializer,
    PublicExportStartResponseSerializer,
    PublicExportStatusSerializer,
    PublicMetricsQuerySerializer,
    PublicMetricsResponseSerializer,
    PublicProjectListQuerySerializer,
    PublicProjectListResponseSerializer,
    PublicRunDetailQuerySerializer,
    PublicRunDetailResponseSerializer,
    PublicRunListQuerySerializer,
    PublicRunListResponseSerializer,
    PublicScoreListQuerySerializer,
    PublicScoreListResponseSerializer,
    PublicSessionDeleteRequestSerializer,
    PublicSessionDeleteResponseSerializer,
    PublicThreadDetailQuerySerializer,
    PublicThreadDetailResponseSerializer,
    PublicThreadListQuerySerializer,
    PublicThreadListResponseSerializer,
    PublicTraceBulkDeleteRequestSerializer,
    PublicTraceBulkDeleteResponseSerializer,
    PublicTraceDetailQuerySerializer,
    PublicTraceDetailResponseSerializer,
    PublicTraceListQuerySerializer,
    PublicTraceListResponseSerializer,
    PublicTraceTagsRequestSerializer,
    PublicTraceTagsResponseSerializer,
    PublicUserListQuerySerializer,
    PublicUserListResponseSerializer,
)
from tracer.services.clickhouse.list_cursor import ListCursorError
from tracer.services.clickhouse.read_budget import (
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.saved_tags_writer import InvalidTagsError
from tracer.services.public_query.comments import comment_record, list_comments
from tracer.services.public_query.expression import PublicQueryError
from tracer.services.public_query.fields import RUNS, THREADS, TRACES
from tracer.services.public_query.projects import list_projects, visible_projects
from tracer.services.public_query.scores import list_scores
from tracer.services.public_query.service import (
    daily_metrics,
    get_resource,
    list_resource,
    metrics_query,
)
from tracer.services.public_query.session_traces import (
    CHUNK,
    MAX_SESSION_TRACES,
    live_session_trace_ids,
    live_span_total,
    max_session_spans,
)
from tracer.services.public_query.users import list_users
from tracer.services.trace_delete import (  # noqa: F401 - names kept for callers
    DEFAULT_MAX_DELETE_SPANS,
    MAX_DELETE_SPANS_SETTING,
    SOURCE_PUBLIC_API,
    DeleteTooLarge,
    DeleteUnavailable,
    _retire_ch_only_dependents,
    audit_deletion,
    delete_traces,
    retire_thread_results,
)
from tracer.services.trace_tags import audit_tagging, tag_traces
from tracer.views.observation_span import _project_workspace_scope_q
from tracer.views.observe_comment import (
    CommentMentionNotAllowed,
    CommentTargetNotFound,
    ObserveCommentCreateThrottle,
    create_observe_comment,
)

logger = structlog.get_logger(__name__)

# Default budgets. Override with the environment variables (or Django settings)
# of the same name; a blank value keeps the default.
ORG_RATE_SETTING = "TRACER_PUBLIC_QUERY_ORG_THROTTLE_RATE"
KEY_RATE_SETTING = "TRACER_PUBLIC_QUERY_KEY_THROTTLE_RATE"
DEFAULT_ORG_RATE = "1200/min"
DEFAULT_KEY_RATE = "600/min"
THROTTLE_SCOPE = "tracer_public_query"
MAX_ID_CHARS = 128
DELETE_ORG_RATE_SETTING = "TRACER_PUBLIC_TRACE_DELETE_ORG_THROTTLE_RATE"
DELETE_KEY_RATE_SETTING = "TRACER_PUBLIC_TRACE_DELETE_KEY_THROTTLE_RATE"
DEFAULT_DELETE_ORG_RATE = "120/min"
DEFAULT_DELETE_KEY_RATE = "60/min"
DELETE_THROTTLE_SCOPE = "tracer_public_trace_delete"
EXPORT_ORG_RATE_SETTING = "TRACER_PUBLIC_EXPORT_ORG_THROTTLE_RATE"
EXPORT_KEY_RATE_SETTING = "TRACER_PUBLIC_EXPORT_KEY_THROTTLE_RATE"
DEFAULT_EXPORT_ORG_RATE = "20/min"
DEFAULT_EXPORT_KEY_RATE = "10/min"
EXPORT_THROTTLE_SCOPE = "tracer_public_export"
# OrgApiKey.scope that may delete; "observe:read" keys may not.
# Only a full-access key may delete (row 54 key scopes).
WRITE_KEY_SCOPE = SCOPE_FULL
# A read over too many runs stops at the same limit every time it is retried.
READ_TOO_LONG_MESSAGE = (
    "Observe data could not be read in time. Retry, or use a shorter time range."
)


def _rate(name: str, default: str) -> tuple[int, int]:
    configured = getattr(settings, name, None) or os.getenv(name) or ""
    return cast(tuple[int, int], parse_rate(configured.strip() or default))


def _hashed(value) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:32]


class PublicQueryThrottle(AtomicRateThrottle):
    """One atomic sliding window per organization and one per API key.

    A bearer-token (JWT) caller has no key; its user stands in for it.
    """

    scope_name = THROTTLE_SCOPE
    org_rate = (ORG_RATE_SETTING, DEFAULT_ORG_RATE)
    key_rate = (KEY_RATE_SETTING, DEFAULT_KEY_RATE)

    def windows(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        organization = getattr(request, "organization", None) or getattr(
            user, "organization", None
        )
        api_key = getattr(request, "org_api_key", None)
        if organization is None:
            return None
        # One Redis Cluster slot for all of the organization's windows.
        tag = f"{{o:{_hashed(organization.pk)}}}"
        principal = (
            f"key:{_hashed(api_key.pk)}"
            if api_key is not None
            else f"user:{_hashed(user.pk)}"
        )
        org_limit, org_seconds = _rate(*self.org_rate)
        key_limit, key_seconds = _rate(*self.key_rate)
        scope = self.scope_name
        return [
            Window(window_key(scope, tag, "org"), org_limit, org_seconds),
            Window(window_key(scope, tag, principal), key_limit, key_seconds),
        ]


class PublicApiWriteScope(BasePermission):
    """Refuse API keys whose ``scope`` is not ``full`` (e.g. ``observe:read``).

    Reads ``OrgApiKey.scope``. A base without that attribute has only full
    keys, and a JWT caller has no key, so both pass.
    """

    message = "This API key does not have write access."

    def has_permission(self, request, view):
        api_key = getattr(request, "org_api_key", None)
        scope = getattr(api_key, "scope", None)
        if scope is None:
            return True
        return scope == WRITE_KEY_SCOPE


class PublicTraceDeleteThrottle(PublicQueryThrottle):
    """Deletes spend their own, smaller budget, apart from reads.

    The window counts requests, not ids. One bulk request may carry 1,000
    trace ids, so the default 60 requests a minute allows up to 60,000 trace
    ids a minute per key; the per-request span cap bounds the work of each
    request, not the rate. Lower ``PUBLIC_TRACE_DELETE_KEY_RATE`` (or the org
    rate) to limit it.
    """

    scope_name = DELETE_THROTTLE_SCOPE
    org_rate = (DELETE_ORG_RATE_SETTING, DEFAULT_DELETE_ORG_RATE)
    key_rate = (DELETE_KEY_RATE_SETTING, DEFAULT_DELETE_KEY_RATE)


class PublicExportThrottle(PublicQueryThrottle):
    """Export starts spend their own budget, apart from reads and deletes.

    Each start queues a whole export job, so the default is low: 10 a minute
    per key. Polling an export spends the read budget.
    """

    scope_name = EXPORT_THROTTLE_SCOPE
    org_rate = (EXPORT_ORG_RATE_SETTING, DEFAULT_EXPORT_ORG_RATE)
    key_rate = (EXPORT_KEY_RATE_SETTING, DEFAULT_EXPORT_KEY_RATE)


_LIST_ERRORS = {
    400: ApiErrorResponseSerializer,
    401: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}


class _PublicQueryView(APIView):
    authentication_classes = [APIKeyAuthentication]
    # Full keys and read-only (observe:read) keys both read here.
    permission_classes = [IsAuthenticated, RequiresKeyScope(SCOPE_OBSERVE_READ)]
    throttle_classes = [PublicQueryThrottle]
    pagination_class = None
    resource: str = ""
    _gm = GeneralMethods()

    def _project(self, request, project_id):
        return self._visible_projects(request).filter(id=project_id).first()

    def _visible_projects(self, request):
        """Every project this key may read: the one rule behind the project
        list and each per-project route."""
        return visible_projects(
            request, _project_workspace_scope_q(request, project_prefix="")
        )

    def _not_found(self, what: str = "Project"):
        return self._gm.custom_error_response(
            status.HTTP_404_NOT_FOUND, f"{what} not found.", code="not_found"
        )

    def _error(self, exc: Exception):
        if isinstance(exc, PublicQueryError):
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, exc.message, code=exc.code
            )
        if isinstance(exc, ListCursorError):
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code=exc.code
            )
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        if isinstance(exc, TrajectoryHydrationUnavailable):
            logger.warning(
                "public_query_trajectory_unavailable",
                resource=self.resource,
                error_code=exc.code,
                retryable=exc.retryable,
            )
            if not exc.retryable:
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "This trace content read is not supported in this scope. "
                    "Retrying will not help.",
                    code="trace_content_unsupported",
                )
            response = self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Observe data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
            if exc.retry_after_s is not None:
                response["Retry-After"] = str(exc.retry_after_s)
            return response
        if is_clickhouse_api_read_unavailable_error(exc):
            logger.warning(
                "public_query_read_unavailable",
                resource=self.resource,
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                (
                    READ_TOO_LONG_MESSAGE
                    if isinstance(exc, ReadDeadlineExceeded)
                    else "Observe data is temporarily unavailable. Please retry."
                ),
                code="service_unavailable",
            )
        logger.exception(
            "public_query_failed", resource=self.resource, error_type=type(exc).__name__
        )
        return self._gm.custom_error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Observe data could not be loaded.",
            code="server_error",
        )

    def _list(self, request, project_id):
        project = self._project(request, project_id)
        if project is None:
            return self._not_found()
        data = request.validated_query_data
        try:
            page = list_resource(
                request,
                project,
                self.resource,
                filter_expression=data.get("filter"),
                select=data.get("select"),
                order=data.get("order"),
                limit=data.get("limit"),
                cursor=data.get("cursor"),
                start_time=data.get("start_time"),
                end_time=data.get("end_time"),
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

    def _detail(self, request, project_id, resource_id, what):
        project = self._project(request, project_id)
        if project is None:
            return self._not_found()
        resource_id = str(resource_id)
        if not resource_id or len(resource_id) > MAX_ID_CHARS:
            return self._not_found(what)
        if self.resource == THREADS:
            try:
                resource_id = str(uuid.UUID(resource_id))
            except ValueError:
                return self._not_found(what)
        try:
            record = get_resource(
                project,
                self.resource,
                resource_id,
                select=request.validated_query_data.get("select"),
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._error(exc)
        if record is None:
            return self._not_found(what)
        return Response({"data": record})


class PublicProjectListView(_PublicQueryView):
    """List the projects this key can read, from the helper the project routes
    use, so a listed project always answers there and an unlisted one never
    does."""

    @validated_request(
        query_serializer=PublicProjectListQuerySerializer,
        responses={200: PublicProjectListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_projects_list",
        operation_summary="List the projects an API key can read",
        operation_description=(
            "The projects of the key's organization (and workspace, for a key "
            "pinned to one) that the project routes accept, oldest first by "
            "creation time and then id. Each has `id`, `name`, `trace_type` and "
            "`created_at`. Page with `limit` and the returned `next_cursor`; a "
            "cursor is bound to the key and the page size."
        ),
    )
    def get(self, request):
        data = request.validated_query_data
        try:
            page = list_projects(
                request,
                self._visible_projects(request),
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


class PublicRunListView(_PublicQueryView):
    resource = RUNS

    @validated_request(
        query_serializer=PublicRunListQuerySerializer,
        responses={200: PublicRunListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_runs_list",
        operation_summary="List runs (spans) of a project",
    )
    def get(self, request, project_id):
        return self._list(request, project_id)


class PublicRunDetailView(_PublicQueryView):
    resource = RUNS

    @validated_request(
        query_serializer=PublicRunDetailQuerySerializer,
        responses={200: PublicRunDetailResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_runs_read",
        operation_summary="Get one run (span) of a project",
    )
    def get(self, request, project_id, run_id):
        return self._detail(request, project_id, run_id, "Run")


class PublicTraceListView(_PublicQueryView):
    resource = TRACES

    @validated_request(
        query_serializer=PublicTraceListQuerySerializer,
        responses={200: PublicTraceListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_traces_list",
        operation_summary="List traces of a project",
    )
    def get(self, request, project_id):
        return self._list(request, project_id)


class PublicTraceDetailView(_PublicQueryView):
    resource = TRACES

    @validated_request(
        query_serializer=PublicTraceDetailQuerySerializer,
        responses={200: PublicTraceDetailResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_traces_read",
        operation_summary="Get one trace of a project",
    )
    def get(self, request, project_id, trace_id):
        return self._detail(request, project_id, trace_id, "Trace")


class PublicThreadListView(_PublicQueryView):
    resource = THREADS

    @validated_request(
        query_serializer=PublicThreadListQuerySerializer,
        responses={200: PublicThreadListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_threads_list",
        operation_summary="List threads (sessions) of a project",
    )
    def get(self, request, project_id):
        return self._list(request, project_id)


class PublicThreadDetailView(_PublicQueryView):
    resource = THREADS

    @validated_request(
        query_serializer=PublicThreadDetailQuerySerializer,
        responses={200: PublicThreadDetailResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_threads_read",
        operation_summary="Get one thread (session) of a project",
    )
    def get(self, request, project_id, session_id):
        return self._detail(request, project_id, session_id, "Thread")


class PublicDailyMetricsView(_PublicQueryView):
    resource = "metrics_daily"

    @validated_request(
        query_serializer=PublicDailyMetricsQuerySerializer,
        responses={200: PublicDailyMetricsResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_metrics_daily",
        operation_summary="Daily aggregates over the traces of a project",
        operation_description=(
            "Per UTC day of `[from, to)`, newest first: trace and run counts, "
            "cost, tokens, root-run latency percentiles and usage by model. "
            "A trace is its earliest root run and is counted on that run's "
            "day; filters (`name`, `tags`, `user_id`, `environment`) select "
            "traces over the whole window, so totals do not depend on `limit`."
        ),
    )
    def get(self, request, project_id):
        project = self._project(request, project_id)
        if project is None:
            return self._not_found()
        data = request.validated_query_data
        try:
            page = daily_metrics(
                project,
                start_time=data["from"],
                end_time=data["to"],
                name=data.get("name"),
                user_id=data.get("user_id"),
                tags=data.get("tags"),
                environments=data.get("environment"),
                limit=data["limit"],
                page=data["page"],
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._error(exc)
        return Response(
            {
                "data": page.data,
                "page": page.page,
                "limit": page.limit,
                "total_days": page.total_days,
                "has_more": page.has_more,
            }
        )


def _project_before_validation(handler):
    """Resolve the caller's project before the query is validated.

    A project outside the caller's organization or workspace, or a missing
    one, answers 404 whatever the query says, so a malformed or unknown query
    never tells a caller more than "not found". The project is handed to the
    handler as ``request.public_project``. Wraps the validated handler, so it
    keeps that handler's API documentation.
    """

    @functools.wraps(handler)
    def wrapper(self, request, project_id, *args, **kwargs):
        project = self._project(request, project_id)
        if project is None:
            return self._not_found()
        request.public_project = project
        return handler(self, request, project_id, *args, **kwargs)

    return wrapper


class PublicMetricsView(_PublicQueryView):
    resource = "metrics"

    @_project_before_validation
    @validated_request(
        query_serializer=PublicMetricsQuerySerializer,
        responses={200: PublicMetricsResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_metrics_query",
        operation_summary="Metrics over a window, optionally grouped",
        operation_description=(
            "Counts, cost, tokens, run latency percentiles and error rate over "
            "the runs of the project's traces in `[from, to)`, one series per "
            "group of `group_by` (model, end_user, environment, release or "
            "attribute:<key>), highest total cost first, then by group key. "
            "Points are the hour or day buckets that have runs, oldest first "
            "(`interval=none`: one point with `t` null). A figure no run "
            "reports is null, never 0. `has_more` is true when more groups "
            "exist than `limit`."
        ),
    )
    def get(self, request, project_id):
        project = request.public_project
        data = request.validated_query_data
        try:
            page = metrics_query(
                project,
                start_time=data["from"],
                end_time=data["to"],
                interval=data["interval"],
                group_by=data.get("group_by"),
                metrics=data["metrics"],
                limit=data["limit"],
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._error(exc)
        return Response({"data": page.data, "has_more": page.has_more})


class PublicScoreListView(_PublicQueryView):
    """List a project's scores of every source over a window.

    Human, api, end_user, auto and imported scores, filtered by ``source``.
    Machine evaluation results (eval runs and eval logs) are not scores and
    live in other routes. Scores on archived labels are left out.

    ``window_on=created_at`` (the default) windows and orders live scores on
    their creation time. ``window_on=updated_at`` windows and orders on the
    time a score last changed and lists deleted scores too, marked
    ``deleted: true`` with a null value and comment, so a client can keep a
    copy in sync with edits and deletes. Every item carries ``deleted``.

    Archiving a label removes its scores from both modes, with no deleted
    marker. A write can commit a little after the time it records, so a client
    polling by update time should start each poll a few seconds to minutes
    before the end of the last one and apply items by id and updated_at, so a
    row read twice is harmless.
    """

    resource = "scores"

    @_project_before_validation
    @validated_request(
        query_serializer=PublicScoreListQuerySerializer,
        responses={200: PublicScoreListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_scores_list",
        operation_summary="List the scores given in a project",
        operation_description=(
            "Scores of every source (human, api, end_user, auto, imported) "
            "given on the project's traces, spans and threads in `[from, to)`, "
            "oldest first and then by id; filter by `source`. `window_on` "
            "picks the time: `created_at` (the default) lists live scores by "
            "creation time; `updated_at` lists scores by the time they last "
            "changed, deleted ones included, so a copy kept in sync sees "
            "edits and deletes. Every item carries `deleted`; a deleted score "
            "has `deleted: true` and a null `value` and `comment`. "
            "Machine evaluation results (eval runs and eval logs) are not "
            "scores and live in other routes. Scores on archived labels are "
            "left out: archiving a label removes its scores from both modes, "
            "with no deleted marker. A write can commit a little after the "
            "time it records, so when polling by `updated_at` start each poll "
            "a few seconds to minutes before the end of the last one and "
            "apply items by id and `updated_at`, so a row read twice is "
            "harmless. `value` takes "
            "the shape of the label's `data_type`: a boolean for "
            "thumbs_up_down (true is up), a number for numeric and star, a "
            "list of option names for categorical and a string for text. "
            "Page with `limit` and the returned `next_cursor`; a cursor is "
            "bound to the key, the project and the whole query, `window_on` "
            "included."
        ),
    )
    def get(self, request, project_id):
        project = request.public_project
        data = request.validated_query_data
        try:
            page = list_scores(
                request,
                project,
                start_time=data["from"],
                end_time=data["to"],
                name=data.get("name"),
                source=data.get("source"),
                trace_id=data.get("trace_id"),
                span_id=data.get("span_id"),
                session_id=data.get("session_id"),
                limit=data["limit"],
                cursor=data.get("cursor"),
                window_on=data["window_on"],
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


# ---------------------------------------------------------------------------
# comments
# ---------------------------------------------------------------------------

# Query and body field of each kind of comment target.
_COMMENT_TARGETS = (
    ("trace_id", "trace"),
    ("span_id", "span"),
    ("session_id", "session"),
)


def _comment_target(data) -> tuple[str | None, str | None]:
    """``(target_type, target_id)`` named by validated data, or ``(None, None)``."""
    for field, target_type in _COMMENT_TARGETS:
        value = data.get(field)
        if value is not None:
            return target_type, str(value)
    return None, None


class PublicCommentListView(_PublicQueryView):
    """List a project's comments over a window (GET) or add one (POST).

    POST needs a write-scoped key, and the auth-time workspace write rule
    refuses a Viewer's key or session. It spends the Observe UI's per-person
    comment budget, which caps mention mail, and the key's public query
    budget; never the trace-delete budget, so comments cannot hold up an
    erasure.
    """

    resource = "comments"

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated(), PublicApiWriteScope()]
        return super().get_permissions()

    def get_throttles(self):
        if self.request.method == "POST":
            return [ObserveCommentCreateThrottle(), PublicQueryThrottle()]
        return super().get_throttles()

    def check_throttles(self, request):
        # Stop at the first refusal (DRF asks every throttle), so a comment
        # refused by the per-person budget is not charged to the key's too.
        for throttle in self.get_throttles():
            if not throttle.allow_request(request, self):
                self.throttled(request, throttle.wait())

    @_project_before_validation
    @validated_request(
        query_serializer=PublicCommentListQuerySerializer,
        responses={200: PublicCommentListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_comments_list",
        operation_summary="List the comments left in a project",
        operation_description=(
            "Comments left on the project's traces, spans and threads in "
            "`[from, to)`, oldest first, by creation time and then id; deleted "
            "comments are left out. Narrow to one target with `trace_id`, "
            "`span_id` or `session_id` (at most one); `trace_id` and "
            "`session_id` match the target's canonical lowercase UUID. People "
            "are given by id and name, never email address. Page with `limit` "
            "and the returned `next_cursor`; a cursor is bound to the key, the "
            "project and the whole query."
        ),
    )
    def get(self, request, project_id):
        project = request.public_project
        data = request.validated_query_data
        target_type, target_id = _comment_target(data)
        try:
            page = list_comments(
                request,
                project,
                start_time=data["from"],
                end_time=data["to"],
                target_type=target_type,
                target_id=target_id,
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

    @_project_before_validation
    @validated_request(
        request_serializer=PublicCommentCreateRequestSerializer,
        responses={
            201: PublicCommentResponseSerializer,
            403: ApiErrorResponseSerializer,
            **_LIST_ERRORS,
        },
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_comments_create",
        operation_summary="Add a comment to a trace, span or thread of a project",
        operation_description=(
            "Give exactly one of `trace_id`, `span_id` or `session_id`; a "
            "target that is not live in the project answers 404. People in "
            "`mentioned_user_ids` are emailed and must be able to open the "
            "project's workspace (400 otherwise). Needs a full-access key of "
            "someone who can write to the workspace. Not idempotent: a retry "
            "adds a second comment and sends the mention mail again."
        ),
    )
    def post(self, request, project_id):
        project = request.public_project
        data = request.validated_data
        target_type, target_id = _comment_target(data)
        try:
            comment = create_observe_comment(
                project=project,
                organization=project.organization,
                author=request.user,
                target_type=target_type,
                target_id=target_id,
                body=data["body"],
                mentioned_user_ids=data.get("mentioned_user_ids"),
                audit_source=SOURCE_PUBLIC_API,
                api_key=getattr(request, "org_api_key", None),
            )
        except CommentTargetNotFound:
            return self._not_found("Comment target")
        except CommentMentionNotAllowed as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code="invalid_mention"
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            if is_clickhouse_api_read_unavailable_error(exc):
                # The target lookup could not read Observe data.
                return self._error(exc)
            logger.exception(
                "public_comment_create_failed", error_type=type(exc).__name__
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "The comment could not be saved. Please retry.",
                code="server_error",
            )
        return Response(
            {"data": comment_record(comment)}, status=status.HTTP_201_CREATED
        )


class PublicUserListView(_PublicQueryView):
    """List a project's end users with their aggregates over a window.

    The Observe Users view's rows and metrics, read through the same
    ``UsersListManager``, scoped to the one project.
    """

    resource = "users"

    @_project_before_validation
    @validated_request(
        query_serializer=PublicUserListQuerySerializer,
        responses={200: PublicUserListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_users_list",
        operation_summary="List the end users of a project with their aggregates",
        operation_description=(
            "End users active in the project in `[from, to)`, with the "
            "aggregates the Observe Users view shows: trace, session, error "
            "trace and LLM call counts, guardrails triggered, active days, "
            "cost and its coverage, input, output and total tokens, average "
            "trace latency (ms), average session duration (s) and the boolean "
            "eval pass rate (percent). `first_active` is the user's lifetime "
            "first sighting in the project, so it may be before `from`; "
            "`last_active` is the latest end of the user's runs that started "
            "in the window, so it may be slightly after `to`. Newest last "
            "activity first, then by end-user id. Page with `limit` and the "
            "returned `next_cursor`; a cursor is bound to the key, the project "
            "and the whole query. A page may hold fewer than `limit` users "
            "while `has_more` is true (`degraded` is then true when the read "
            "was cut short); keep following `next_cursor`. A read that runs "
            "out of time answers 503; retry it."
        ),
    )
    def get(self, request, project_id):
        project = request.public_project
        data = request.validated_query_data
        try:
            page = list_users(
                request,
                project,
                start_time=data["from"],
                end_time=data["to"],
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
                "degraded": page.degraded,
            }
        )


# ---------------------------------------------------------------------------
# trace deletion (GDPR erasure)
# ---------------------------------------------------------------------------

_DELETE_ERRORS = {
    401: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    413: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}


def _trace_uuid(value) -> str | None:
    """Canonical UUID string of ``value`` (a trace or project id), or None."""
    value = str(value)
    if not value or len(value) > MAX_ID_CHARS:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _delete_traces(
    request, project, trace_ids: list[str]
) -> tuple[list[str], list[str]]:
    """The public API's call into ``tracer.services.trace_delete.delete_traces``,
    with the request's user and API key as actor and ``public_api`` as source.
    That function documents the delete, its caps, and the audit entries for
    deleted, failed and refused ids. Returns ``(deleted, failed)``."""
    return delete_traces(
        project,
        trace_ids,
        actor=request.user if request.user.is_authenticated else None,
        source=SOURCE_PUBLIC_API,
        api_key=getattr(request, "org_api_key", None),
    )


def _delete_refusal(view, exc: Exception):
    if isinstance(exc, DeleteTooLarge):
        return view._gm.custom_error_response(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            "These traces hold too many spans for one request. "
            "Delete fewer traces per request.",
            code="payload_too_large",
        )
    return view._gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Observe data is temporarily unavailable. Please retry.",
        code="service_unavailable",
    )


@validated_request(
    responses={204: None, **_DELETE_ERRORS},
    operation_id="tracer_public_v1_traces_delete",
    operation_summary="Delete one trace of a project",
)
def _delete_one_trace(self, request, project_id, trace_id):
    """``DELETE /tracer/public/v1/projects/<project_id>/traces/<trace_id>/``.

    Served by the trace detail view (same URL as the read). Not idempotent by
    status: deleting a trace that is absent or already deleted answers 404,
    so a client that lost a 204 should treat 404 on a retry as done.
    """
    project_id = _trace_uuid(project_id)
    project = project_id and self._project(request, project_id)
    if not project:
        return self._not_found()
    trace_uuid = _trace_uuid(trace_id)
    if trace_uuid is None:
        return self._not_found("Trace")
    try:
        deleted, failed = _delete_traces(request, project, [trace_uuid])
    except (DeleteTooLarge, DeleteUnavailable) as exc:
        return _delete_refusal(self, exc)
    if failed:
        return _delete_refusal(self, DeleteUnavailable())
    if not deleted:
        # Absent, already deleted and other-project traces look the same:
        # a repeated delete is a 404, not a 204.
        return self._not_found("Trace")
    return Response(status=status.HTTP_204_NO_CONTENT)


def _detail_permissions(self):
    if self.request.method == "DELETE":
        return [IsAuthenticated(), PublicApiWriteScope()]
    return super(PublicTraceDetailView, self).get_permissions()


def _detail_throttles(self):
    if self.request.method == "DELETE":
        return [PublicTraceDeleteThrottle()]
    return super(PublicTraceDetailView, self).get_throttles()


# DELETE shares the read's URL, so it lives on the same view; it spends the
# delete budget and needs write scope, the read keeps its own.
class PublicTraceDetailNoSlashView(PublicTraceDetailView):
    """The same view for ``.../traces/<id>`` (no trailing slash), so a DELETE
    without the slash is not a 404; kept out of the OpenAPI schema, which
    documents the slash form only."""

    swagger_schema = None


_trace_detail_view: Any = PublicTraceDetailView
_trace_detail_view.delete = _delete_one_trace
_trace_detail_view.get_permissions = _detail_permissions
_trace_detail_view.get_throttles = _detail_throttles


class PublicTraceBulkDeleteView(_PublicQueryView):
    """``POST /tracer/public/v1/projects/<project_id>/traces/delete``.

    Ids that are absent or already deleted come back in ``not_found``.
    """

    resource = TRACES
    permission_classes = [IsAuthenticated, PublicApiWriteScope]
    throttle_classes = [PublicTraceDeleteThrottle]
    _tag_project: Any

    @validated_request(
        request_serializer=PublicTraceBulkDeleteRequestSerializer,
        responses={
            200: PublicTraceBulkDeleteResponseSerializer,
            207: PublicTraceBulkDeleteResponseSerializer,
            400: ApiErrorResponseSerializer,
            **_DELETE_ERRORS,
        },
        reject_unknown_fields=True,
        operation_id="tracer_public_traces_bulk_delete",
        operation_summary="Delete up to 1,000 traces of a project",
    )
    def post(self, request, project_id):
        project_id = _trace_uuid(project_id)
        project = project_id and self._project(request, project_id)
        if not project:
            return self._not_found()
        requested = list(dict.fromkeys(request.validated_data["trace_ids"]))
        canonical = {raw: _trace_uuid(raw) for raw in requested}
        valid = list(dict.fromkeys(v for v in canonical.values() if v))
        try:
            deleted, failed = _delete_traces(request, project, valid)
        except (DeleteTooLarge, DeleteUnavailable) as exc:
            return _delete_refusal(self, exc)
        if failed and not deleted:
            return _delete_refusal(self, DeleteUnavailable())
        done = set(deleted) | set(failed)
        body = {
            "deleted": deleted,
            "not_found": [raw for raw, v in canonical.items() if v not in done],
        }
        if failed:
            # Some traces are gone and the rest could not be tombstoned in
            # ClickHouse: say which, so a retry sends only the failed ids.
            body["failed"] = failed
            return Response(body, status=status.HTTP_207_MULTI_STATUS)
        return Response(body)


# ---------------------------------------------------------------------------
# trace tagging
# ---------------------------------------------------------------------------


def _tag_gate(view_func):
    """Answer 404 for an out-of-scope project before ``validated_request``
    reads the body.

    Who may write is decided before this, exactly as for the trace delete
    routes: ``PublicApiWriteScope`` refuses a read-only key and key
    authentication refuses a caller without write access to the workspace (a
    Workspace Viewer), see test_public_api_viewer_write.py. ``wraps`` keeps
    the drf-yasg metadata of the wrapped handler.
    """

    @wraps(view_func)
    def wrapper(self, request, project_id):
        canonical = _trace_uuid(project_id)
        project = canonical and self._project(request, canonical)
        if not project:
            return self._not_found()
        self._tag_project = project
        return view_func(self, request, project_id=project_id)

    return wrapper


class PublicTraceTagsView(_PublicQueryView):
    """``POST /tracer/public/v1/projects/<project_id>/traces/tags``.

    Adds and removes tags on up to 1,000 traces of the project. Per trace the
    new list is ``(old + add) - remove`` by name, old tags first, so a repeated
    call changes nothing and reports the traces as ``unchanged``. Postgres and
    collector-only traces both go through ``tracer.services.trace_tags``.

    Rate limits: there is no general public write throttle, so this route
    shares the trace delete routes' budget (``PublicTraceDeleteThrottle``,
    ``TRACER_PUBLIC_TRACE_DELETE_*_THROTTLE_RATE``): tags and deletes of one
    organization or key count against the same windows.

    Ids without a Postgres row cost at most three ClickHouse calls per request:
    the live span count the trace delete uses, one read of the ``traces`` rows
    (aborted by the server after 5 s) and one insert; see
    ``tracer.services.trace_tags.tag_traces``. A deleted trace (a deleted
    Postgres row, or a collector trace with no live span) is not found.
    Public tag calls on one project run one after the other (one advisory lock
    per call); the Observe UI's tag edit does not take that lock.
    """

    resource = TRACES
    permission_classes = [IsAuthenticated, PublicApiWriteScope]
    throttle_classes = [PublicTraceDeleteThrottle]
    _tag_project: Any

    @classmethod
    def as_view(cls, **initkwargs):
        # The Postgres edit commits before the ``traces`` rows are touched, and
        # the project lock is held for the ClickHouse edit alone, even where
        # ATOMIC_REQUESTS is on.
        return transaction.non_atomic_requests(super().as_view(**initkwargs))

    @_tag_gate
    @validated_request(
        request_serializer=PublicTraceTagsRequestSerializer,
        responses={
            200: PublicTraceTagsResponseSerializer,
            207: PublicTraceTagsResponseSerializer,
            400: ApiErrorResponseSerializer,
            **_DELETE_ERRORS,
        },
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_traces_tags",
        operation_summary="Add or remove tags on up to 1,000 traces of a project",
    )
    def post(self, request, project_id):
        project = self._tag_project
        data = request.validated_data
        requested = list(dict.fromkeys(data["trace_ids"]))
        if len(requested) > MAX_TAG_TRACE_IDS:
            return self._gm.custom_error_response(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                f"Send at most {MAX_TAG_TRACE_IDS:,} trace ids per request.",
                code="payload_too_large",
            )
        canonical = {raw: _trace_uuid(raw) for raw in requested}
        valid = list(dict.fromkeys(v for v in canonical.values() if v))

        def audit(done):
            # Runs also when a later step raises: committed changes are audited.
            audit_tagging(
                project,
                done.updated,
                actor=request.user if request.user.is_authenticated else None,
                source=SOURCE_PUBLIC_API,
                add=data["add"],
                remove=data["remove"],
                api_key=getattr(request, "org_api_key", None),
            )

        try:
            result = tag_traces(
                project,
                valid,
                add=data["add"],
                remove=data["remove"],
                on_done=audit,
                updated_by=getattr(request.user, "id", None),
            )
        except InvalidTagsError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code="invalid"
            )
        done = {*result.updated, *result.unchanged, *result.failed}
        body = {
            "updated": result.updated,
            "unchanged": result.unchanged,
            "not_found": [raw for raw, v in canonical.items() if v not in done],
        }
        if result.failed and not (result.updated or result.unchanged):
            # As the bulk delete: nothing was done, so the call is a retry.
            return _delete_refusal(self, DeleteUnavailable())
        if result.failed:
            # The other ids are done; a retry sends only the failed ones.
            body["failed"] = result.failed
            return Response(body, status=status.HTTP_207_MULTI_STATUS)
        return Response(body)


# ---------------------------------------------------------------------------
# bulk trace export (start and poll)
# ---------------------------------------------------------------------------

# Queued or running one-shot exports to the default storage (started here or in
# the app) that one project, and one organization across all its projects, may
# have at once.
MAX_CONCURRENT_EXPORTS = 3
MAX_ORG_CONCURRENT_EXPORTS = 10
EXPORT_CAP_MESSAGE = (
    "This project already has the most exports running at once. Wait for one to finish."
)
EXPORT_ORG_CAP_MESSAGE = (
    "This organization already has the most exports running at once. "
    "Wait for one to finish."
)
EXPORT_FAILED_MESSAGE = "Export could not be completed. Please retry."
EXPORT_UNAVAILABLE_MESSAGE = "Export file is unavailable; start a new export."
EXPORT_INVALID_MESSAGE = "The export window could not be applied."

_EXPORT_ERRORS = {
    400: ApiErrorResponseSerializer,
    401: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
}


def _window_filter(start, end) -> dict:
    return {
        "filters": [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [start.isoformat(), end.isoformat()],
                },
            }
        ]
    }


def _default_storage_exports(organization_id):
    """The organization's one-shot exports to the default storage.

    These are the only jobs the public routes read or count. A scheduled job
    or one bound for a customer destination is never one, so a key never
    reaches a customer's bucket or its credentials. One-shot jobs started in
    the app hold the same project's traces on the same storage, so they are
    read and counted too.
    """
    from tracer.models.bulk_export import BulkExportJob

    return BulkExportJob.objects.filter(
        project__organization_id=organization_id,
        schedule__isnull=True,
        destination={},
    )


def _first_message(detail) -> str:
    """The first message of a validation error, without its field names."""
    if isinstance(detail, dict):
        detail = next(iter(detail.values()), "")
    if isinstance(detail, (list, tuple)):
        detail = detail[0] if detail else ""
    if isinstance(detail, (dict, list, tuple)):
        return _first_message(detail)
    return str(detail) or EXPORT_INVALID_MESSAGE


class PublicExportStartView(_PublicQueryView):
    """``POST /tracer/public/v1/projects/<project_id>/exports/``.

    Queues the Observe bulk export (the same job and task) for the traces
    whose root span started in a window; poll the export with the returned id.
    """

    permission_classes = [IsAuthenticated, PublicApiWriteScope]
    throttle_classes = [PublicExportThrottle]

    def _invalid(self, message: str):
        return self._gm.custom_error_response(
            status.HTTP_400_BAD_REQUEST, message, code="invalid"
        )

    @_project_before_validation
    @validated_request(
        request_serializer=PublicExportRequestSerializer,
        responses={202: PublicExportStartResponseSerializer, **_EXPORT_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_exports_create",
        operation_summary="Start a bulk export of a project's traces",
        operation_description=(
            "Exports the traces whose root span started in `[from, to)` (at "
            "most 31 days) as a `csv` or `parquet` file, optionally gzip "
            "compressed. Answers 202 with the export id; poll "
            "`GET .../exports/{id}/` until it is `completed` and read "
            "`download_url`. A project may have at most 3 one-shot exports "
            "queued or running, started here or in the app, and an "
            "organization at most 10; more answer 429. Scheduled exports do "
            "not count. Starts have their own rate limit, apart from reads "
            "and deletes."
        ),
    )
    def post(self, request, project_id):
        from tracer.models.bulk_export import BulkExportJob
        from tracer.serializers.bulk_export import (
            validate_export_fields,
            validate_export_query,
        )
        from tracer.services.bulk_export import (
            JOB_TIMEOUT_SECONDS,
            QUEUED_JOB_TIMEOUT_SECONDS,
            expire_queued_export,
            fail_export,
        )
        from tracer.tasks.bulk_export import process_bulk_export

        project = request.public_project
        data = request.validated_data
        filters = _window_filter(data["from"], data["to"])
        # The standard 400 body, with no internal field names in it.
        try:
            query = validate_export_query("traces", filters, project.id)
        except ValidationError:
            return self._invalid(EXPORT_INVALID_MESSAGE)
        try:
            validate_export_fields(data["fields"], "traces", project.id, query)
        except ValidationError as exc:
            return self._invalid(_first_message(exc.detail))
        organization_id = project.organization_id
        with transaction.atomic():
            # One count-and-create at a time per organization, so the
            # project and the organization caps hold under concurrent starts.
            Organization.objects.select_for_update(no_key=True).only("pk").get(
                pk=organization_id
            )
            now = timezone.now()
            horizon = now - timedelta(
                seconds=JOB_TIMEOUT_SECONDS + QUEUED_JOB_TIMEOUT_SECONDS
            )
            jobs = _default_storage_exports(organization_id)
            recent = jobs.filter(created_at__gte=horizon)
            # A queued job past its queue wait is failed first, as a poll
            # would, so a lost enqueue does not hold the cap.
            stale = recent.filter(
                status="queued",
                created_at__lte=now - timedelta(seconds=QUEUED_JOB_TIMEOUT_SECONDS),
            )
            for job_id in stale.values_list("pk", flat=True):
                expire_queued_export(job_id, now=now)
            running = recent.filter(status__in=("queued", "running"))
            active = list(running.values_list("project_id", flat=True))
            if active.count(project.pk) >= MAX_CONCURRENT_EXPORTS:
                return self._gm.custom_error_response(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    EXPORT_CAP_MESSAGE,
                    code="export_limit",
                )
            if len(active) >= MAX_ORG_CONCURRENT_EXPORTS:
                return self._gm.custom_error_response(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    EXPORT_ORG_CAP_MESSAGE,
                    code="export_limit",
                )
            job = BulkExportJob.objects.create(
                project=project,
                created_by=request.user,
                row_type="traces",
                filters=filters,
                format=data["format"],
                fields=data["fields"],
                compression=data["compression"],
            )
            api_key = getattr(request, "org_api_key", None)
            AuditLog.objects.create(
                organization_id=organization_id,
                actor=request.user,
                action=AuditAction.EXPORT_REQUESTED,
                scope=AuditScope.WORKSPACE,
                target_id=project.id,
                metadata={
                    "source": SOURCE_PUBLIC_API,
                    "project_id": str(project.id),
                    "workspace_id": (
                        str(project.workspace_id) if project.workspace_id else None
                    ),
                    "api_key_id": str(api_key.pk) if api_key is not None else None,
                    "export_id": str(job.id),
                    "from": data["from"].isoformat(),
                    "to": data["to"].isoformat(),
                    "format": data["format"],
                },
            )

            def _enqueue(job_id=str(job.id)):
                try:
                    process_bulk_export.delay(job_id)
                except Exception:  # noqa: BLE001 - the job is failed, not lost
                    fail_export(job_id, "Export could not be queued. Please retry.")

            transaction.on_commit(_enqueue)
        return Response(
            {"id": str(job.id), "status": "queued"}, status=status.HTTP_202_ACCEPTED
        )


class PublicExportDetailView(_PublicQueryView):
    """``GET /tracer/public/v1/projects/<project_id>/exports/<export_id>/``.

    Reads only one-shot exports to the default storage: a scheduled export
    or one bound for a customer destination answers 404, and its destination
    is never resolved. Jobs started from the app for this project are visible
    too.
    """

    @_project_before_validation
    @validated_request(
        responses={200: PublicExportStatusSerializer, **_EXPORT_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_exports_read",
        operation_summary="Read a bulk export of a project's traces",
        operation_description=(
            "Reads a one-shot export of the project; a scheduled export or "
            "one sent to your own storage answers 404. Jobs started from the "
            "app for this project are visible too. `download_url` is set "
            "only when the export is `completed` "
            "and is short-lived; poll again for a fresh one. `error` is a "
            "fixed message, set when the export `failed` or when a "
            "`completed` export's file is unavailable (start a new export). "
            "`fields` and `compression` echo what the export was started "
            "with; an empty `fields` means every column."
        ),
    )
    def get(self, request, project_id, export_id):
        from tracer.services.bulk_export import (
            EXPORT_LIMIT_MESSAGES,
            JOB_TIMEOUT_SECONDS,
            expire_queued_export,
            fail_export,
        )
        from tracer.services.export_destination import get_export_destination

        project = request.public_project
        jobs = _default_storage_exports(project.organization_id)
        job = jobs.filter(project=project, pk=export_id).first()
        if job is None:
            return self._not_found("Export")
        # Same bounds as the in-app status: a lost worker cannot hold a job
        # open forever.
        if job.status == "queued":
            expire_queued_export(job.id)
            job.refresh_from_db()
        if (
            job.status == "running"
            and job.started_at
            and timezone.now() - job.started_at
            > timedelta(seconds=JOB_TIMEOUT_SECONDS + 300)
        ):
            fail_export(job.id, "Export timed out. Please retry.")
            job.refresh_from_db()
        download_url = None
        error = None
        if job.status == "failed":
            # A limit's own fixed text says what to change; a retry alone fails.
            error = (
                job.error
                if job.error in EXPORT_LIMIT_MESSAGES
                else EXPORT_FAILED_MESSAGE
            )
        if job.status == "completed":
            if job.file_location:
                try:
                    download_url = (
                        get_export_destination(job).url(job.file_location) or None
                    )
                except Exception:  # noqa: BLE001 - no vendor detail in a status
                    logger.warning("public_export_url_failed", export_id=str(job.id))
            if download_url is None:
                error = EXPORT_UNAVAILABLE_MESSAGE
        return Response(
            {
                "id": str(job.id),
                "status": job.status,
                "created_at": job.created_at,
                "finished_at": job.finished_at,
                "row_count": job.row_count,
                "download_url": download_url,
                "error": error,
                "fields": list(job.fields or []),
                "compression": job.compression,
            },
            status=status.HTTP_200_OK,
        )


def _session_before_validation(handler):
    """Resolve the project and the session's live traces before the body is
    read: an out-of-scope project, an unknown session and a session with no
    live trace all answer 404 whatever the body says. Hands the project and
    the (capped) trace ids to the handler on the request."""

    @functools.wraps(handler)
    def wrapper(self, request, project_id, session_id, *args, **kwargs):
        project_id = _trace_uuid(project_id)
        project = project_id and self._project(request, project_id)
        if not project:
            return self._not_found()
        session_uuid = _trace_uuid(session_id)
        if session_uuid is None:
            return self._not_found("Thread")
        try:
            trace_ids = live_session_trace_ids(
                project, session_uuid, MAX_SESSION_TRACES + 1
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._read_failed(exc)
        if not trace_ids:
            return self._not_found("Thread")
        request.public_project = project
        request.public_session_trace_ids = trace_ids
        return handler(self, request, project_id, session_id, *args, **kwargs)

    return wrapper


def _audit_failed(request, project, trace_ids: list[str]) -> None:
    """A ``TRACES_DELETE_FAILED`` entry for session ids ``delete_traces`` left
    unaudited (a chunk it raised on, other than as unavailable, and the chunks
    never passed to it), through its audit helper, one entry per chunk. Never
    raises: the caller is answering for a partial delete."""
    for start in range(0, len(trace_ids), CHUNK):
        try:
            audit_deletion(
                project,
                trace_ids[start : start + CHUNK],
                actor=request.user if request.user.is_authenticated else None,
                source=SOURCE_PUBLIC_API,
                api_key=getattr(request, "org_api_key", None),
                action=AuditAction.TRACES_DELETE_FAILED,
            )
        except Exception as exc:  # noqa: BLE001 - the answer is never a 500
            logger.error(
                "public_session_delete_failed_audit_not_written",
                error_type=type(exc).__name__,
            )
            return


class PublicSessionDeleteView(_PublicQueryView):
    """``POST /tracer/public/v1/projects/<project_id>/threads/<session_id>/delete/``.

    Deletes every live trace of the session, Postgres-backed and
    collector-only, through ``delete_traces`` (which writes the audit rows),
    in chunks of 1,000 ids. A session with more than 10,000 traces, or more
    live spans than the per-request span cap, is refused with 413 before
    anything is deleted. ``{"confirm": true}`` (a literal JSON true) is
    required.

    When a chunk fails, it and every later chunk are reported in ``failed``
    (207 when an earlier chunk was deleted, else 503; 413 when the first
    chunk is too large), and every one of those ids gets a
    ``TRACES_DELETE_FAILED`` audit entry. A failure is never a 500 after a
    partial delete.
    """

    resource = THREADS
    permission_classes = [IsAuthenticated, PublicApiWriteScope]
    throttle_classes = [PublicTraceDeleteThrottle]

    @_session_before_validation
    @validated_request(
        request_serializer=PublicSessionDeleteRequestSerializer,
        responses={
            200: PublicSessionDeleteResponseSerializer,
            207: PublicSessionDeleteResponseSerializer,
            400: ApiErrorResponseSerializer,
            **_DELETE_ERRORS,
        },
        reject_unknown_fields=True,
        operation_id="tracer_public_session_delete",
        operation_summary="Delete every trace of a session (thread)",
    )
    def post(self, request, project_id, session_id):
        project = request.public_project
        trace_ids = request.public_session_trace_ids
        # A literal JSON true only: the serializer's BooleanField also takes
        # "yes", "1", 1 and "true".
        if request.data.get("confirm") is not True:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                "Set confirm to true to delete the session.",
                code="confirmation_required",
            )
        if len(trace_ids) > MAX_SESSION_TRACES:
            return _delete_refusal(self, DeleteTooLarge())
        try:
            if live_span_total(project, trace_ids) > max_session_spans():
                return _delete_refusal(self, DeleteTooLarge())
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._read_failed(exc)
        deleted = 0
        failed: list[str] = []
        for start in range(0, len(trace_ids), CHUNK):
            part = trace_ids[start : start + CHUNK]
            try:
                done, not_done = _delete_traces(request, project, part)
            except Exception as exc:  # noqa: BLE001 - never a 500 after a delete
                if isinstance(exc, DeleteTooLarge) and not deleted and not failed:
                    # Refused before anything was deleted, as the span cap is.
                    return _delete_refusal(self, exc)
                logger.warning(
                    "public_session_delete_chunk_failed",
                    error_type=type(exc).__name__,
                )
                # This chunk and the rest are reported failed (a retry finds
                # whatever is still live); earlier chunks stay deleted and are
                # counted. ``delete_traces`` audits a chunk it refused as
                # unavailable itself, so only the chunks after it are audited
                # here; any other failure audits this chunk too.
                failed.extend(trace_ids[start:])
                first = start + CHUNK if isinstance(exc, DeleteUnavailable) else start
                _audit_failed(request, project, trace_ids[first:])
                break
            deleted += len(done)
            failed.extend(not_done)
        if failed and not deleted:
            return _delete_refusal(self, DeleteUnavailable())
        body = {"deleted": deleted, "failed": failed}
        if failed:
            return Response(body, status=status.HTTP_207_MULTI_STATUS)
        # The traces' own results went with them.
        retire_thread_results(project, session_id)
        return Response(body)

    def _read_failed(self, exc: Exception):
        logger.warning(
            "public_session_delete_read_failed", error_type=type(exc).__name__
        )
        return self._gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Observe data is temporarily unavailable. Please retry.",
            code="service_unavailable",
        )
