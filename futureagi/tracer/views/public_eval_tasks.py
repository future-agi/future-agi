"""Public, API-key routes that read, create, pause and resume a project's eval tasks.

``GET   /tracer/public/v1/projects/<project_id>/eval-tasks/``
``POST  /tracer/public/v1/projects/<project_id>/eval-tasks/``
``GET   /tracer/public/v1/projects/<project_id>/eval-tasks/<task_id>/``
``POST  /tracer/public/v1/projects/<project_id>/eval-tasks/<task_id>/pause/``
``POST  /tracer/public/v1/projects/<project_id>/eval-tasks/<task_id>/resume/``

Reads need the ``observe:read`` scope. Pause and resume are write-scoped like
the other public writes (a workspace Viewer's key is refused by key
authentication) and call the service the app's pause and resume call, so the
transition, the refusal messages and the workflow effects are the app's. A
task of another project, workspace or organization is a 404, like a missing
one. Prompts, model and provider configuration are never returned.

Create is write-scoped the same way and runs the app's create path
(``tracer.views.eval_task.create_eval_task``): the same serializer, the same
check that every eval config belongs to the project, the same messages and
the same workflow start. The app writes no audit row on create, so neither
does this route. A project of another workspace or organization is a 404
before the body is read. Create spends its own budget
(``TRACER_PUBLIC_EVAL_TASK_CREATE_*_THROTTLE_RATE``).
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import structlog
from django.core import signing
from django.db.models import Count, Q, Sum
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.permissions import RefusesSupportSession
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    EmptyRequestSerializer,
)
from tracer.models.eval_task import EvalTask, EvalTaskCost, EvalTaskStatus
from tracer.selectors.eval_tasks.scope import eval_tasks_in_scope
from tracer.serializers.public_eval_tasks import (
    PublicEvalTaskCreateRequestSerializer,
    PublicEvalTaskListQuerySerializer,
    PublicEvalTaskListResponseSerializer,
    PublicEvalTaskSerializer,
    PublicEvalTaskTransitionResponseSerializer,
)
from tracer.services.eval_tasks.gates import spend_gate, week_start
from tracer.services.eval_tasks.sampling.policy import SOURCES, UNITS
from tracer.services.eval_tasks.transitions import (
    TransitionRefused,
    pause_eval_task,
    resume_eval_task,
)
from tracer.views.public_query import (
    PublicApiWriteScope,
    PublicQueryThrottle,
    PublicTraceDeleteThrottle,
    _project_before_validation,
    _PublicQueryView,
)

logger = structlog.get_logger(__name__)

CURSOR_SALT = "tracer.public-eval-tasks-cursor.v1"
CURSOR_MAX_AGE_SECONDS = 24 * 60 * 60

_READ_ERRORS = {
    400: ApiErrorResponseSerializer,
    401: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
}
_WRITE_ERRORS = {**_READ_ERRORS, 403: ApiErrorResponseSerializer}


SAMPLING_MODES = ("closed", "live")

# Default budgets of create. Override with the environment variables (or
# Django settings) of the same name; a blank value keeps the default.
CREATE_ORG_RATE_SETTING = "TRACER_PUBLIC_EVAL_TASK_CREATE_ORG_THROTTLE_RATE"
CREATE_KEY_RATE_SETTING = "TRACER_PUBLIC_EVAL_TASK_CREATE_KEY_THROTTLE_RATE"
DEFAULT_CREATE_ORG_RATE = "30/min"
DEFAULT_CREATE_KEY_RATE = "10/min"
CREATE_THROTTLE_SCOPE = "tracer_public_eval_task_create"


class PublicEvalTaskCreateThrottle(PublicQueryThrottle):
    """Create spends its own budget, apart from reads and other writes.

    Each create saves a task and starts its workflow, so the default is low:
    10 a minute per key and 30 per organization.
    """

    scope_name = CREATE_THROTTLE_SCOPE
    org_rate = (CREATE_ORG_RATE_SETTING, DEFAULT_CREATE_ORG_RATE)
    key_rate = (CREATE_KEY_RATE_SETTING, DEFAULT_CREATE_KEY_RATE)


def _decimal(value):
    """Plain fixed-point text, as the public usage ledger writes money: never
    ``0E-12`` or ``1.00000E-7``, and no trailing zeros."""
    if value is None:
        return None
    text = format(Decimal(value).normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _weekly_spend(task_ids, start):
    """``recorded_spend`` of every task in one grouped query, by task id.

    Same rows as the gate: the primary, ``[start, start + 7 days)``. A task
    with no charge has spent 0; one with any unknown charge has None.
    """
    spend: dict[str, Decimal | None] = {
        str(task_id): Decimal("0") for task_id in task_ids
    }
    if not spend:
        return spend
    rows = (
        EvalTaskCost.objects.using("default")
        .filter(
            task_id__in=list(spend),
            incurred_at__gte=start,
            incurred_at__lt=start + timedelta(days=7),
        )
        .order_by()
        .values("task_id")
        .annotate(total=Sum("cost"), unknown=Count("id", filter=Q(cost__isnull=True)))
    )
    for row in rows:
        known = row["total"] if row["total"] is not None else Decimal("0")
        spend[str(row["task_id"])] = None if row["unknown"] else known
    return spend


def _sampling_policy(policy):
    """The stored policy's shape only. Stratum names and predicates, panels
    and cell quotas can carry literal attribute values and are never read;
    a stored value of an unexpected type reads as null (or 0 strata)."""
    if not isinstance(policy, dict):
        return None
    mode = policy.get("mode")
    unit = policy.get("sampling_unit")
    default = policy.get("default")
    rate = default.get("rate") if isinstance(default, dict) else None
    if (
        isinstance(rate, bool)
        or not isinstance(rate, int | float)
        or not math.isfinite(rate)
    ):
        rate = None
    group_by = policy.get("group_by")
    strata = policy.get("strata")
    return {
        "mode": mode if isinstance(mode, str) and mode in SAMPLING_MODES else None,
        "sampling_unit": unit if isinstance(unit, str) and unit in UNITS else None,
        "default_rate": None if rate is None else float(rate),
        "group_by": [
            {"source": item["source"], "key": item["key"]}
            for item in (group_by if isinstance(group_by, list) else [])
            if isinstance(item, dict)
            and item.get("source") in SOURCES
            and isinstance(item.get("key"), str)
        ],
        "strata_count": len(strata) if isinstance(strata, list) else 0,
    }


def _present_all(tasks, *, now):
    """Tasks as the public contract shows them, with this week's spend of
    all of them read at once."""
    spend = _weekly_spend([task.id for task in tasks], week_start(now))
    return [_present(task, now=now, spend=spend[str(task.id)]) for task in tasks]


def _present(task, *, now, spend):
    """One task as the public contract shows it: no eval or provider config.
    ``spend`` is the task's ``_weekly_spend`` at ``now``; the gate decides
    from the same figure."""
    reached = spend_gate(task, now=now, reader=lambda *_: spend) is not None
    return {
        "id": str(task.id),
        "name": task.name,
        "status": task.status,
        "run_type": task.run_type,
        "sampling": {
            "sampling_rate": task.sampling_rate,
            "sampling_policy": _sampling_policy(task.sampling_policy),
        },
        "weekly_spend_limit_usd": _decimal(task.weekly_spend_limit_usd),
        "spend_this_week_usd": _decimal(spend),
        "spend_limit_reached": reached,
        "has_run_condition": bool(task.run_condition),
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def _encode_cursor(project, task):
    return signing.dumps(
        {
            "p": str(project.id),
            "t": task.created_at.astimezone(UTC).isoformat(),
            "i": str(task.id),
        },
        salt=CURSOR_SALT,
        compress=True,
    )


def _decode_cursor(project, token):
    try:
        data = signing.loads(token, salt=CURSOR_SALT, max_age=CURSOR_MAX_AGE_SECONDS)
        if data["p"] != str(project.id):
            return None
        return datetime.fromisoformat(data["t"]), data["i"]
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None


class _PublicEvalTaskView(_PublicQueryView):
    resource = "eval_tasks"

    def _tasks(self, request, project):
        from tfc.utils.base_viewset import reads_every_workspace_of

        queryset = EvalTask.objects.filter(project=project).exclude(
            status=EvalTaskStatus.DELETED
        )
        workspace = getattr(request, "workspace", None)
        reads_all = (
            reads_every_workspace_of(request, project.organization)
            if workspace is None
            else False
        )
        return eval_tasks_in_scope(
            queryset,
            organization=project.organization,
            workspace=workspace,
            reads_every_workspace=reads_all,
        ).defer("failed_spans", "evals_details", "filters")

    def _task(self, request, project, task_id):
        return self._tasks(request, project).filter(id=task_id).first()


class PublicEvalTaskListView(_PublicEvalTaskView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [
                IsAuthenticated(),
                RefusesSupportSession(),
                PublicApiWriteScope(),
            ]
        return super().get_permissions()

    def get_throttles(self):
        if self.request.method == "POST":
            return [PublicEvalTaskCreateThrottle()]
        return super().get_throttles()

    @_project_before_validation
    @validated_request(
        query_serializer=PublicEvalTaskListQuerySerializer,
        responses={200: PublicEvalTaskListResponseSerializer, **_READ_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_eval_tasks_list",
        operation_summary="List a project's eval tasks",
        operation_description=(
            "The project's online eval tasks, newest first, with their status "
            "and this week's recorded spend against the weekly cap. Eval "
            "prompts, models and provider settings are never returned."
        ),
    )
    def get(self, request, project_id):
        project = request.public_project
        data = request.validated_query_data
        limit = data["limit"]
        queryset = self._tasks(request, project)
        if data.get("cursor"):
            decoded = _decode_cursor(project, data["cursor"])
            if decoded is None:
                return self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST,
                    "The continuation cursor is invalid.",
                    code="invalid_cursor",
                )
            created_at, task_id = decoded
            queryset = queryset.filter(
                Q(created_at__lt=created_at) | Q(created_at=created_at, id__lt=task_id)
            )
        rows = list(queryset.order_by("-created_at", "-id")[: limit + 1])
        page = rows[:limit]
        now = datetime.now(UTC)
        return Response(
            {
                "data": _present_all(page, now=now),
                "next_cursor": (
                    _encode_cursor(project, page[-1]) if len(rows) > limit else None
                ),
                "has_more": len(rows) > limit,
            }
        )

    @_project_before_validation
    @validated_request(
        request_serializer=PublicEvalTaskCreateRequestSerializer,
        responses={
            201: PublicEvalTaskSerializer,
            503: ApiErrorResponseSerializer,
            **_WRITE_ERRORS,
        },
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_eval_tasks_create",
        operation_summary="Create an eval task on a project",
        operation_description=(
            "Creates an online eval task exactly as the app does: the same "
            "checks and messages, and the task starts at once. Every eval "
            "config must belong to the project; one that does not answers "
            "400 with the app's message. A historical task needs a row "
            "limit, which this route does not take, so it answers 400 with "
            "the app's message. Answers 201 with the task as the read route "
            "shows it."
        ),
    )
    def post(self, request, project_id):
        import tracer.views.eval_task as _eval_task_views

        EvalTaskView = _eval_task_views.EvalTaskView

        class _FallbackCreateRefused(Exception):
            task = None
            detail: Any = None

        EvalTaskCreateRefused: Any = getattr(
            _eval_task_views, "EvalTaskCreateRefused", _FallbackCreateRefused
        )
        create_eval_task: Any = cast(Any, _eval_task_views).create_eval_task

        project = request.public_project
        body = request.validated_data
        data = {
            "project": str(project.id),
            "name": body["name"],
            "evals": [str(config_id) for config_id in body["eval_config_ids"]],
            "sampling_rate": body["sampling_rate"],
            "run_type": body["run_type"],
        }
        for field in ("filters", "weekly_spend_limit_usd"):
            if field in body:
                data[field] = body[field]
        # The app's view, bound to this request, scopes the project and the
        # eval configs to the caller exactly as the app's create does.
        app_view = EvalTaskView(
            request=request, args=(), kwargs={}, format_kwarg=None, action="create"
        )
        try:
            task = create_eval_task(app_view, data)
        except EvalTaskCreateRefused as refused:
            if refused.task is not None:
                return self._not_started(refused.task)
            detail = refused.detail
            if isinstance(detail, dict) and "evals" in detail:
                # The app's field is this route's ``eval_config_ids``.
                detail = {
                    ("eval_config_ids" if key == "evals" else key): value
                    for key, value in detail.items()
                }
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                detail,
                code="invalid_eval_task",
            )
        logger.info(
            "public_eval_task.created",
            project_id=str(project.id),
            eval_task_id=str(task.id),
        )
        task.refresh_from_db()
        (shown,) = _present_all([task], now=datetime.now(UTC))
        return Response(shown, status=status.HTTP_201_CREATED)

    def _not_started(self, task):
        """The task was saved but its workflow did not start.

        The app answers 400 and leaves the row pending, which the public API
        can neither start nor remove, so a retrying client would pile up
        copies. Here the row is marked failed, which the resume route accepts,
        and the answer names it: resume it rather than create it again.
        """
        # Only while still pending: a start that did reach the workflow
        # service may already have moved it on.
        EvalTask.objects.filter(pk=task.pk, status=EvalTaskStatus.PENDING).update(
            status=EvalTaskStatus.FAILED, failure_reason=None
        )
        logger.warning(
            "public_eval_task.start_failed",
            project_id=str(task.project_id),
            eval_task_id=str(task.id),
        )
        return self._gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The eval task was saved but did not start. Resume it with "
            f"POST .../eval-tasks/{task.id}/resume/ instead of creating it again.",
            code="eval_task_not_started",
        )


class PublicEvalTaskDetailView(_PublicEvalTaskView):
    @_project_before_validation
    @validated_request(
        responses={200: PublicEvalTaskSerializer, **_READ_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_eval_tasks_read",
        operation_summary="Read one eval task of a project",
    )
    def get(self, request, project_id, task_id):
        task = self._task(request, request.public_project, task_id)
        if task is None:
            return self._not_found("Eval task")
        return Response(_present_all([task], now=datetime.now(UTC))[0])


class _PublicEvalTaskTransitionView(_PublicEvalTaskView):
    permission_classes = [
        IsAuthenticated,
        RefusesSupportSession,
        PublicApiWriteScope,
    ]
    # Shared with the other public writes on purpose: one budget for them.
    throttle_classes = [PublicTraceDeleteThrottle]

    def _transition(self, request, task_id, *, run, success, failure):
        task = self._task(request, request.public_project, task_id)
        if task is None:
            return self._not_found("Eval task")
        try:
            run(task)
        except TransitionRefused as refused:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                refused.message,
                code="invalid_transition",
            )
        except Exception as exc:  # noqa: BLE001 - mapped to the app's message
            logger.exception(
                "public_eval_task.transition_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, failure, code="invalid_transition"
            )
        task.refresh_from_db()
        (shown,) = _present_all([task], now=datetime.now(UTC))
        return Response({"message": success, "task": shown})


class PublicEvalTaskPauseView(_PublicEvalTaskTransitionView):
    @_project_before_validation
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: PublicEvalTaskTransitionResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_eval_tasks_pause",
        operation_summary="Pause a running eval task",
        operation_description=(
            "Pauses a running task exactly as the app does. A task in any "
            "other status answers 400 with the app's message."
        ),
    )
    def post(self, request, project_id, task_id):
        from tfc.temporal.eval_tasks import client

        return self._transition(
            request,
            task_id,
            run=lambda task: pause_eval_task(
                task,
                signal_pause=lambda tid: client.signal_pause_eval_task_workflow(tid),
            ),
            success="Eval task paused successfully",
            failure="Evaluation task could not be paused",
        )


class PublicEvalTaskResumeView(_PublicEvalTaskTransitionView):
    @_project_before_validation
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: PublicEvalTaskTransitionResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_eval_tasks_resume",
        operation_summary="Resume a paused or failed eval task",
        operation_description=(
            "Resumes a paused or failed task exactly as the app does. A task "
            "in any other status answers 400 with the app's message."
        ),
    )
    def post(self, request, project_id, task_id):
        from tfc.temporal.eval_tasks import client

        return self._transition(
            request,
            task_id,
            run=lambda task: resume_eval_task(
                task,
                start_workflow=lambda t, **kw: client.start_eval_task_workflow_sync(
                    t, **kw
                ),
            ),
            success="Eval task unpaused successfully",
            failure="Evaluation task could not be resumed",
        )
