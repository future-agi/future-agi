from typing import TYPE_CHECKING, Protocol, cast
from uuid import UUID

from django.db.models import Manager, QuerySet
from rest_framework.decorators import action

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.eval_task import EvalTask
from tracer.models.project import Project
from tracer.serializers.eval_sampling import (
    SamplingAuditQuerySerializer,
    SamplingAuditResponseSerializer,
    SamplingPreviewRequestSerializer,
    SamplingPreviewResponseSerializer,
)
from tracer.services.eval_tasks.sampling.audit import (
    SamplingAuditIncomplete,
    SamplingAuditNotFound,
    SamplingAuditTooLarge,
    sampling_audit,
)
from tracer.services.eval_tasks.sampling.policy import (
    InvalidSamplingPolicy,
    policy_task_filters,
    population_changed,
)
from tracer.services.eval_tasks.sampling.preview_guard import (
    PreviewGuardUnavailable,
    PreviewThrottled,
    preview_slot,
)
from tracer.services.eval_tasks.sampling.semantics import (
    resolve_attribute_semantics,
    scoped_edit_filters,
)
from tracer.services.eval_tasks.sampling.service import (
    SamplingPreviewTooLarge,
    preview_policy,
)
from tracer.services.filter_principal_context import (
    FilterPrincipalContextError,
    bind_request_my_annotations_principal,
)

_UNAVAILABLE = (
    "Sampling preview exceeded its read budget or is unavailable. "
    "Narrow the window and retry."
)


# TOO_MANY_SIMULTANEOUS_QUERIES, NO_FREE_CONNECTION, SOCKET_TIMEOUT,
# NETWORK_ERROR, ALL_CONNECTION_TRIES_FAILED: the server or its replicas are
# reachable only in part. Any other server error is a defect, not an outage.
_UNAVAILABLE_SERVER_CODES = frozenset({202, 203, 209, 210, 279})


def _dependency_unavailable(exc: Exception) -> bool:
    """Only genuine read pressure or an unreachable dependency is a 503."""

    from tracer.selectors.eval_tasks.row_resolver import EvalTaskReadBudgetExceeded

    # OSError covers refused/reset connections and socket timeouts; the native
    # driver raises EOFError when the server drops the connection mid-read.
    if isinstance(exc, EvalTaskReadBudgetExceeded | OSError | EOFError):
        return True
    try:
        from clickhouse_driver import errors as driver_errors
    except ImportError:  # pragma: no cover - the driver is a runtime dependency
        return False
    if isinstance(exc, driver_errors.NetworkError | driver_errors.SocketTimeoutError):
        return True
    return (
        isinstance(exc, driver_errors.ServerException)
        and getattr(exc, "code", None) in _UNAVAILABLE_SERVER_CODES
    )


def _error(message: str, status_code: int, **headers):
    from rest_framework.response import Response

    return Response(
        build_error_envelope(message, status_code=status_code),
        status=status_code,
        headers=headers or None,
    )


class _ReadQueryPostMarker(Protocol):
    _read_query_post: bool


class SamplingPreviewMixin:
    _gm: GeneralMethods

    if TYPE_CHECKING:

        def _scope_project_queryset(
            self, queryset: QuerySet[Project]
        ) -> QuerySet[Project]: ...

        def _scope_eval_task_queryset(
            self, queryset: Manager[EvalTask] | QuerySet[EvalTask]
        ) -> QuerySet[EvalTask]: ...

        def _invalid_eval_ids_for_project(
            self, eval_ids: list[UUID], project_id: UUID
        ) -> list[str]: ...

    def perform_update(self, serializer):
        # Generic PATCH/PUT is also a public edit path. A policy scope change
        # must not inherit the arrival watermark of a different population.
        current = serializer.instance.sampling_policy
        incoming = serializer.validated_data
        if population_changed(serializer.instance, incoming):
            from rest_framework.exceptions import ValidationError

            from tracer.models.observation_span import EvalLogger

            if (
                EvalLogger.objects.filter(
                    eval_task_id=str(serializer.instance.id)
                ).exists()
                or serializer.instance.sampling_cohorts.exists()
            ):
                raise ValidationError(
                    {
                        "sampling_policy": "Sampling population changes require Delete & rerun through update_eval_task, or duplicate the task to preserve prior results."
                    }
                )
        if (current is not None or incoming.get("sampling_policy") is not None) and any(
            field in incoming
            for field in ("sampling_policy", "filters", "project", "row_type")
        ):
            serializer.save(continuous_cursor=None)
            return
        # The concrete view supplies UpdateModelMixin later in its MRO;
        # mypy cannot resolve super() from this standalone mixin.
        super().perform_update(serializer)  # type: ignore[misc]

    @action(detail=False, methods=["post"], url_path="sampling_preview")
    @validated_request(
        request_serializer=SamplingPreviewRequestSerializer,
        responses={
            200: SamplingPreviewResponseSerializer,
            400: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    def sampling_preview(self, request, *args, **kwargs):
        serializer = SamplingPreviewRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        project = (
            self._scope_project_queryset(Project.objects.all())
            .filter(id=data["project"])
            .first()
        )
        if project is None:
            return self._gm.bad_request("Project not found")
        eval_ids = list(dict.fromkeys(data["evals"]))
        if self._invalid_eval_ids_for_project(eval_ids, project.id):
            return self._gm.bad_request(
                "Evaluators must belong to the selected project."
            )
        try:
            filters = bind_request_my_annotations_principal(
                request, data.get("filters") or {}
            )
            # The policy window is the population's only event-time range.
            filters = policy_task_filters(filters)
        except (FilterPrincipalContextError, InvalidSamplingPolicy) as exc:
            return self._gm.bad_request(str(exc))
        stored = None
        if "task" in data:
            stored = (
                self._scope_eval_task_queryset(EvalTask.objects)
                .filter(pk=data["task"], project_id=project.id)
                .select_related("project")
                .first()
            )
            if stored is None:
                return self._gm.bad_request("Eval task not found in this project.")
            if data.get("filters") is None:
                # On a named edit, omission (like PATCH) keeps exact DB values.
                # Never run a user-relative preview under someone else's binding.
                try:
                    original = policy_task_filters(stored.filters)
                    filters = bind_request_my_annotations_principal(request, original)
                except (FilterPrincipalContextError, InvalidSamplingPolicy) as exc:
                    return self._gm.bad_request(str(exc))
                if filters != original:
                    return self._gm.bad_request(
                        "Re-select the annotation filter for the current user."
                    )
            if str(filters.get("project_id", project.id)) != str(project.id):
                return self._gm.bad_request(
                    "Filters must belong to the selected project."
                )
            filters = scoped_edit_filters(stored, project.id, filters)
        else:
            filters["project_id"] = str(project.id)
        try:
            policy = resolve_attribute_semantics(
                data["sampling_policy"],
                stored=stored,
                project=project,
                row_type=data["row_type"],
                filters=filters,
            )
        except InvalidSamplingPolicy as exc:
            return self._gm.bad_request(str(exc))
        task = EvalTask(
            project=project,
            row_type=data["row_type"],
            run_type="continuous"
            if data["sampling_policy"]["mode"] == "live"
            else "historical",
            filters=filters,
            sampling_policy=policy,
        )
        from tracer.selectors.eval_tasks.row_resolver import (
            EvalTaskSelectionRejected,
        )
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        actor = f"{project.organization_id}:{getattr(request.user, 'pk', '')}"
        try:
            with preview_slot(actor):
                result = preview_policy(task, evaluator_count=len(eval_ids))
        except PreviewThrottled as exc:
            return _error(str(exc), 429, **{"Retry-After": str(exc.retry_after)})
        except PreviewGuardUnavailable:
            return _error(_UNAVAILABLE, 503)
        except (
            InvalidSamplingPolicy,
            SamplingPreviewTooLarge,
            EvalTaskSelectionRejected,
        ) as exc:
            # Validation, unsupported filters, oversized identities and read
            # ceilings are deterministic for this request: fix the request.
            return self._gm.bad_request(str(exc))
        except TrajectoryHydrationUnavailable:
            # A refused or unreadable trajectory read is the typed 503 from
            # custom_exception_handler, never a 500 or a preview.
            raise
        except Exception as exc:
            import logging

            logging.getLogger(__name__).exception("sampling.preview_failed")
            if _dependency_unavailable(exc):
                return _error(_UNAVAILABLE, 503)
            return _error("Sampling preview failed unexpectedly.", 500)
        return self._gm.success_response(result)

    # Preview does not save a task. DRF's @action returns the function itself,
    # so auth can read this application-specific marker on the routed handler.
    cast(_ReadQueryPostMarker, sampling_preview)._read_query_post = True

    @action(
        detail=False,
        methods=["get"],
        url_path="sampling_audit",
        pagination_class=None,
    )
    @validated_request(
        query_serializer=SamplingAuditQuerySerializer,
        responses={
            200: SamplingAuditResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            409: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    def sampling_audit(self, request, *args, **kwargs):
        """Per-stratum design, realized sample, weights, Kish and balance."""

        from tracer.models.eval_task import EvalTask
        from tracer.selectors.eval_tasks.row_resolver import (
            EvalTaskSelectionRejected,
        )
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        query = request.validated_query_data
        # A project FK join does not apply Project's simulation-excluding
        # manager. Recheck it even for an inconsistent preexisting task row.
        visible_projects = self._scope_project_queryset(Project.objects.all())
        task = (
            self._scope_eval_task_queryset(EvalTask.objects)
            .select_related("project")
            .filter(
                id=query["eval_task_id"],
                project_id__in=visible_projects.values("id"),
            )
            .first()
        )
        if task is None:
            return _error("Evaluation task not found.", 404)
        actor = f"{task.project.organization_id}:{getattr(request.user, 'pk', '')}"
        try:
            # Guard all audits: an explicitly requested archived cohort may
            # be closed even when the task's current policy is live.
            with preview_slot(actor):
                result = sampling_audit(task, cohort_id=query.get("cohort_id"))
        except PreviewThrottled as exc:
            return _error(str(exc), 429, **{"Retry-After": str(exc.retry_after)})
        except PreviewGuardUnavailable:
            return _error(_UNAVAILABLE, 503)
        except SamplingAuditNotFound as exc:
            return _error(str(exc), 404)
        except SamplingAuditIncomplete as exc:
            return _error(str(exc), 409)
        except (
            InvalidSamplingPolicy,
            SamplingAuditTooLarge,
            SamplingPreviewTooLarge,
            EvalTaskSelectionRejected,
        ) as exc:
            return self._gm.bad_request(str(exc))
        except TrajectoryHydrationUnavailable:
            raise
        except Exception as exc:
            import logging

            logging.getLogger(__name__).exception("sampling.audit_failed")
            if _dependency_unavailable(exc):
                return _error(_UNAVAILABLE, 503)
            return _error("Sampling audit failed unexpectedly.", 500)
        return self._gm.success_response(result)
