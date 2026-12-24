import json
import traceback
from types import SimpleNamespace
from typing import Any, cast

import structlog
from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.serializers.develop_optimisation import EvalTemplateSerializer
from tfc.routers import uses_db
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixin
from tfc.utils.general_methods import GeneralMethods
from tracer.db_routing import DATABASE_FOR_CUSTOM_EVAL_CONFIG_LIST
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.models.project_version import ProjectVersion
from tracer.queries.projects import projects_for_config_request
from tracer.selectors.eval_tasks.scope import public_eval_config_scope
from tracer.serializers.custom_eval_config import (
    CustomEvalConfigCheckExistsRequestSerializer,
    CustomEvalConfigCheckExistsResponseSerializer,
    CustomEvalConfigListQuerySerializer,
    CustomEvalConfigListResponseSerializer,
    CustomEvalConfigSerializer,
    GetCustomEvalTemplateSerializer,
    RunEvaluationSerializer,
)
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.eval_tasks.dataset_source import (
    SOURCE_TYPE_DATASET,
    resolve_dataset_task_project,
    unique_eval_config_name,
)
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.utils.eval import evaluate_observation_span
from tracer.utils.eval_tags import span_type_eval_tags

logger = structlog.get_logger(__name__)

# run_evaluation lists, soft-deletes and dispatches inside the HTTP request,
# one blocking Temporal start per span, so a version with millions of spans
# would time out mid-run. Above the cap the re-run is refused before anything
# is deleted; settings can override both numbers (the cap from the
# RUN_EVALUATION_MAX_SPANS environment variable). The default keeps re-runs of
# experiment-sized versions (thousands of spans) working, as they did before
# the cap; it is not derived from a measured start latency. This value is the
# fallback when settings define no cap and must match the settings default.
RUN_EVALUATION_MAX_SPANS = 10_000
RUN_EVALUATION_BATCH_SIZE = 500
# Each Temporal start waits at most this long; outside an activity a start
# otherwise has no deadline and could hold the request for ever.
RUN_EVALUATION_DISPATCH_TIMEOUT_SECONDS = 10

RUN_EVALUATION_READ_TIMED_OUT = (
    "Listing the spans of this project version took too long. "
    "No evaluation was started."
)
RUN_EVALUATION_READ_UNAVAILABLE = (
    "The spans of this project version could not be read right now. "
    "No evaluation was started; please retry."
)


def _run_evaluation_limits() -> tuple[int, int]:
    """(max spans, batch size), read at call time so settings and tests apply."""
    max_spans = int(
        getattr(settings, "RUN_EVALUATION_MAX_SPANS", RUN_EVALUATION_MAX_SPANS)
    )
    batch_size = int(
        getattr(settings, "RUN_EVALUATION_BATCH_SIZE", RUN_EVALUATION_BATCH_SIZE)
    )
    return max(max_spans, 1), max(batch_size, 1)


def _run_evaluation_read_cap_ms() -> int:
    """The server cap of the span id read: the interactive analytics wall."""
    return int(cast(Any, settings).INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS)


def _scoped_eval_template(request, eval_template_id):
    """The template with this id if the caller may use it: a system template,
    or one owned by the caller's organization in the request's workspace."""
    from model_hub.services.eval_group import filter_eval_templates_for_group_scope
    from tracer.views.observation_span import _get_request_organization

    templates = filter_eval_templates_for_group_scope(
        EvalTemplate.no_workspace_objects.all(),
        _get_request_organization(request),
        getattr(request, "workspace", None),
    )
    return templates.get(id=eval_template_id)


def _missing_required_mapping_error(eval_template, mapping, config):
    """The error naming the template's required inputs that ``mapping`` leaves
    unmapped, or None when every required input is mapped.

    Runtime resolves only the keys a config maps, so an unmapped required
    input would never reach the evaluator. Same rule as dataset evals: a
    user-built custom eval (unless composite) and a full-row data injection
    are exempt, and optional keys may stay unmapped.
    """
    from model_hub.utils.eval_validators import validate_metric_required_mapping

    config = config if isinstance(config, dict) else {}
    binding = SimpleNamespace(
        template=eval_template,
        config={
            "mapping": mapping if isinstance(mapping, dict) else {},
            "config": config,
            "run_config": config.get("run_config") or {},
        },
    )
    try:
        validate_metric_required_mapping(binding)
    except ValueError as e:
        return str(e)
    return None


LINKED_EVAL_CONFIG_EDIT_ERROR = (
    "This evaluator is used by an evaluation task. "
    "Change it from the task and save the task."
)


def live_linked_task_ids(config_id, exclude_task_id=None):
    """Live EvalTask IDs linked to ``config_id`` via the M2M through table.

    Reads the through table on the primary directly so a request's workspace
    scope on EvalTask's default manager cannot hide a task in another or
    legacy workspace binding.
    """
    from tracer.models.eval_task import EvalTask, EvalTaskStatus

    qs = (
        EvalTask.evals.through.objects.using("default")
        .filter(customevalconfig_id=config_id, evaltask__deleted=False)
        .exclude(evaltask__status=EvalTaskStatus.DELETED)
    )
    if exclude_task_id:
        qs = qs.exclude(evaltask_id=exclude_task_id)
    return qs.values_list("evaltask_id", flat=True)


def validated_config_update(
    request,
    config: CustomEvalConfig,
    data: dict[str, Any],
) -> tuple[CustomEvalConfigSerializer | None, str | dict | None]:
    """Validate a partial update for ``config`` without saving it."""
    payload = dict(data)
    eval_template = None
    eval_template_id = str(payload.get("eval_template", "")) or None
    if eval_template_id:
        try:
            eval_template = _scoped_eval_template(request, eval_template_id)
        except EvalTemplate.DoesNotExist:
            return (
                None,
                f"Eval template with id {eval_template_id} does not exist.",
            )

        if eval_template.name == "tone" and isinstance(payload.get("config"), dict):
            payload["config"] = {
                **payload["config"],
                "choices": eval_template.choices,
            }

    serializer = CustomEvalConfigSerializer(
        config,
        data=payload,
        partial=True,
        context={"request": request},
    )
    if not serializer.is_valid():
        return None, serializer.errors

    resolved_template = eval_template if eval_template_id else config.eval_template
    if "mapping" in serializer.validated_data:
        mapping = dict(serializer.validated_data["mapping"])
        optional_keys = (
            (resolved_template.config or {}).get("optional_keys", [])
            if resolved_template is not None
            else []
        )
        for key in optional_keys:
            if key in mapping and (mapping[key] is None or mapping[key] == ""):
                mapping.pop(key)
        serializer.validated_data["mapping"] = mapping

    # Check the mapping the config will run with when this edit changes the
    # mapping or the template. Edits to other fields leave an older config's
    # mapping as it was saved.
    if "mapping" in serializer.validated_data or eval_template_id:
        missing_error = _missing_required_mapping_error(
            resolved_template,
            serializer.validated_data.get("mapping", config.mapping),
            serializer.validated_data.get("config", config.config),
        )
        if missing_error:
            return None, missing_error

    return serializer, None


class CustomEvalConfigView(BaseModelViewSetMixin, ModelViewSet):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    serializer_class = CustomEvalConfigSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return CustomEvalConfig.objects.none()

        custom_eval_config_id = self.kwargs.get("pk")
        # Get base queryset with automatic filtering from mixin
        queryset = super().get_queryset()
        # CustomEvalConfig has no organization or workspace of its own, so the
        # mixin adds nothing when the request has no workspace. Always keep
        # the caller's organization, and workspace when there is one.
        queryset = queryset.filter(public_eval_config_scope(self.request))

        if custom_eval_config_id:
            # Primary: a config is opened, changed or deleted right after it
            # is created, before a replica has applied it.
            queryset = queryset.using("default").filter(id=custom_eval_config_id)

        eval_template_id = self.request.query_params.get("eval_template_id")
        if eval_template_id:
            queryset = queryset.filter(eval_template_id=eval_template_id)

        name = self.request.query_params.get("name")
        if name:
            queryset = queryset.filter(name__icontains=name)

        project_id = self.request.query_params.get("project_id")
        if project_id:
            queryset = queryset.filter(project_id=project_id)

        return queryset

    def create(self, request, *args, **kwargs):
        try:
            if hasattr(request.data, "copy"):
                data = request.data.copy()
            else:
                data = dict(request.data)

            eval_template_id = str(data.get("eval_template"))
            try:
                eval_template = _scoped_eval_template(request, eval_template_id)
            except EvalTemplate.DoesNotExist:
                return self._gm.bad_request(
                    f"Eval template with id {eval_template_id} does not exist."
                )

            if eval_template.name == "tone":
                choices = eval_template.choices
                data["config"]["choices"] = choices

            dataset_mode = (
                not data.get("project")
                and data.get("source_type") == SOURCE_TYPE_DATASET
            )
            if dataset_mode:
                host = resolve_dataset_task_project(request)
                if host is None:
                    return self._gm.bad_request(
                        "A project in your workspace is required to create "
                        "an eval task."
                    )
                data["project"] = str(host.id)
                data["name"] = unique_eval_config_name(host, data.get("name"))

            serializer = self.get_serializer(data=data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            mapping = serializer.validated_data.get("mapping", {})

            optional_keys = eval_template.config.get("optional_keys", [])
            if len(optional_keys) > 0:
                for key in optional_keys:
                    if key in mapping and (mapping[key] is None or mapping[key] == ""):
                        mapping.pop(key)

            missing_error = _missing_required_mapping_error(
                eval_template, mapping, serializer.validated_data.get("config")
            )
            if missing_error:
                return self._gm.bad_request(missing_error)

            serializer.validated_data["mapping"] = mapping
            custom_eval_config = serializer.save()

            return self._gm.success_response(
                {
                    "id": str(custom_eval_config.id),
                    "name": custom_eval_config.name,
                }
            )

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in creating custom eval config: {str(e)}")
            return self._gm.bad_request(
                f"Error in creating custom eval config: {str(e)}"
            )

    def _locked_config_for_write(self, request, custom_eval_config_id):
        # Lock only the config row on the primary so a concurrent task create
        # or duplicate linking this config waits on FOR KEY SHARE.
        return (
            CustomEvalConfig.objects.using("default")
            .select_for_update(of=("self",))
            .get(
                public_eval_config_scope(request),
                id=custom_eval_config_id,
                deleted=False,
            )
        )

    def update(self, request, *args, **kwargs):
        if kwargs.get("partial", False):
            return super().update(request, *args, **kwargs)
        custom_eval_config_id = kwargs.get("pk")
        with transaction.atomic():
            try:
                custom_eval_config = self._locked_config_for_write(
                    request, custom_eval_config_id
                )
            except CustomEvalConfig.DoesNotExist:
                return self._gm.bad_request(
                    f"Custom eval config with id {custom_eval_config_id} "
                    "does not exist."
                )
            if live_linked_task_ids(custom_eval_config.id).exists():
                return self._gm.bad_request(LINKED_EVAL_CONFIG_EDIT_ERROR)
            return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        try:
            custom_eval_config_id = kwargs.get("pk")
            with transaction.atomic():
                try:
                    custom_eval_config = self._locked_config_for_write(
                        request, custom_eval_config_id
                    )
                except CustomEvalConfig.DoesNotExist:
                    return self._gm.bad_request(
                        f"Custom eval config with id {custom_eval_config_id} "
                        "does not exist."
                    )

                if live_linked_task_ids(custom_eval_config.id).exists():
                    return self._gm.bad_request(LINKED_EVAL_CONFIG_EDIT_ERROR)

                serializer, error = validated_config_update(
                    request, custom_eval_config, request.data
                )
                if error is not None or serializer is None:
                    return self._gm.bad_request(error)

                serializer.save()

            return self._gm.success_response({"id": str(custom_eval_config.id)})

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in updating custom eval config: {str(e)}")
            return self._gm.bad_request(
                f"Error in updating custom eval config: {str(e)}"
            )

    @validated_request(
        request_serializer=CustomEvalConfigCheckExistsRequestSerializer,
        responses={200: CustomEvalConfigCheckExistsResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def check_exists(self, request, *args, **kwargs):
        try:
            request_data = request.validated_data
            project_name = request_data.get("project_name")
            project_type = request_data.get("project_type", "experiment")
            eval_tags = request_data.get("eval_tags")

            if not project_name or not eval_tags:
                return self._gm.bad_request(
                    "Both project_name and eval_tags are required"
                )

            if not isinstance(eval_tags, list):
                return self._gm.bad_request("eval_tags must be a list")

            # Project names are unique per type and workspace, not per org.
            # In the default workspace, prefer the exact workspace match and
            # fall back to a visible legacy no-workspace project only when none
            # exists, so a legacy project cannot trigger a false eval conflict.
            projects = projects_for_config_request(request).filter(
                name=project_name,
                trace_type=project_type,
            )
            workspace = getattr(request, "workspace", None)
            if workspace is not None:
                exact_workspace_projects = projects.filter(workspace=workspace)
                if exact_workspace_projects.exists():
                    projects = exact_workspace_projects
            if not projects.exists():
                return self._gm.success_response(
                    {
                        "exists": False,
                        "message": f"Project {project_name} does not exist",
                    },
                )

            query = Q()
            for eval_tag in eval_tags:
                try:
                    custom_eval_name = eval_tag.get("custom_eval_name")
                    eval_name = eval_tag.get("eval_name")
                    mapping_data = eval_tag.get("mapping", {})
                    mapping_normalized = json.dumps(mapping_data, sort_keys=True)
                    json_mapping = json.loads(mapping_normalized)

                    eval_query = Q(name=custom_eval_name) & (
                        ~Q(mapping__exact=json_mapping)
                        | ~Q(eval_template__name=eval_name)
                    )

                    query |= eval_query

                except json.JSONDecodeError as e:
                    return self._gm.bad_request(
                        f"Invalid JSON in eval_tag configuration: {str(e)}"
                    )

            # Primary: a config created moments ago must count as a conflict,
            # or ingestion would quietly reuse it with the old mapping. Only
            # configs of the named project in the request's scope count. A
            # re-score copy counts too: ingestion finds a config by project
            # and name, so a tag must not bind to a copy with another mapping.
            conflicting_config = (
                CustomEvalConfig.objects.using("default")
                .filter(query, project__in=projects, deleted=False)
                .first()
            )

            if conflicting_config:
                return self._gm.success_response(
                    {
                        "exists": True,
                        "message": f"Custom eval '{conflicting_config.name}' already exists in project '{project_name}' with different configuration or mapping",
                    }
                )

            return self._gm.success_response(
                {"exists": False, "message": "All custom eval configurations are valid"}
            )

        except Exception as e:
            logger.exception(
                f"Error in checking custom eval config existence: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                f"Error in checking custom eval config existence: {str(e)}"
            )

    @validated_request(
        query_serializer=CustomEvalConfigListQuerySerializer,
        responses={200: CustomEvalConfigListResponseSerializer},
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    @uses_db(
        DATABASE_FOR_CUSTOM_EVAL_CONFIG_LIST,
        feature_key="feature:custom_eval_config_list",
    )
    def list_custom_eval_configs(self, request, *args, **kwargs):
        """
        List CustomEvalConfigs filtered by canonical query parameters.
        """
        try:
            query_data = request.validated_query_data
            task_id = query_data.get("task_id")

            # Pure-routing change: only the alias is different from the
            # original query. CustomEvalConfigSerializer.get_eval_group()
            # does `obj.eval_group.name` per row — that per-row FK fetch
            # still goes through the router for EvalGroup (likely landing
            # on `default`) and remains a pre-existing N+1. We do NOT fix
            # that here — fixing the serializer is a separate refactor.
            # `fresh` (the Ask page) reads the primary: it reuses an evaluator
            # or picks a unique name from this list right after creating one.
            # Every other caller keeps the replica-eligible alias.
            manager = (
                CustomEvalConfig.objects.db_manager("default")
                if query_data.get("fresh")
                else CustomEvalConfig.objects.db_manager(
                    DATABASE_FOR_CUSTOM_EVAL_CONFIG_LIST
                )
            )
            queryset = manager.filter(public_eval_config_scope(request), deleted=False)
            project_id = query_data.get("project_id")
            if project_id:
                queryset = queryset.filter(project_id=project_id)

            if task_id:
                queryset = queryset.filter(eval_tasks__id=task_id)
            # for key, value in filters.items():
            #     filter_key = f"filters__{key}"
            #     queryset = queryset.filter(**{filter_key: value})

            serializer = self.get_serializer(queryset, many=True)
            return self._gm.success_response(serializer.data)

        except Exception as e:
            logger.exception(f"Error in listing custom eval configs: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error in listing custom eval configs: {str(e)}"
            )

    @action(detail=False, methods=["post"])
    def run_evaluation(self, request, *args, **kwargs):
        from tracer.views.observation_span import _project_workspace_scope_q

        try:
            serializer = RunEvaluationSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            try:
                # Primary: a re-run can follow the config's creation within the
                # replica's lag.
                custom_eval_config = CustomEvalConfig.objects.using("default").get(
                    public_eval_config_scope(request),
                    id=serializer.validated_data.get("custom_eval_config_id"),
                )
            except CustomEvalConfig.DoesNotExist:
                return self._gm.bad_request(
                    f"Custom eval config with id {serializer.validated_data.get('custom_eval_config_id')} does not exist"
                )

            try:
                project_version = ProjectVersion.objects.get(
                    _project_workspace_scope_q(request),
                    id=serializer.validated_data.get("project_version_id"),
                )
            except ProjectVersion.DoesNotExist:
                return self._gm.bad_request(
                    f"Project version with id {serializer.validated_data.get('project_version_id')} does not exist"
                )

            eval_tags = project_version.eval_tags

            if isinstance(eval_tags, str):
                try:
                    eval_tags = json.loads(eval_tags)
                except json.JSONDecodeError:
                    eval_tags = None
                    logger.warning("eval_tags JSON decode failed, defaulting to None")

            if eval_tags is None or len(eval_tags) == 0:
                return self._gm.bad_request("No eval tags found in the project version")

            # A tag with an unset value names no span type to run on.
            req_eval_tag = next(
                (
                    eval_tag
                    for eval_tag in span_type_eval_tags(eval_tags, require_type=False)
                    if str(eval_tag.get("custom_eval_config_id"))
                    == str(custom_eval_config.id)
                ),
                None,
            )

            if req_eval_tag is None:
                return self._gm.bad_request(
                    f"Custom eval config with id {custom_eval_config.id} not found in the project version"
                )

            # Fetch spans from CH 25.3 — was ObservationSpan.objects.filter(
            # project_version_id=, observation_type=, project__organization=).
            # Org-tenant scope is already guaranteed: ``project_version`` was
            # fetched above within the request's organization and workspace,
            # so its ``project_id`` is in the caller's org. CHSpanReader's
            # ``list_by_project`` ANDs ``is_deleted=0`` already.
            from tracer.services.clickhouse.v2 import (
                get_reader,
                reader_with_server_cap,
            )

            max_spans, batch_size = _run_evaluation_limits()

            # Only the span ids are needed (the worker reads each span
            # itself): an id-only read, with no content and no hydration.
            # One id past the cap is read so an oversized version is detected
            # without holding all of its ids. The LIMIT bounds the rows, not
            # the scan (project_version_id is not in the sort key), so the
            # read also carries a server execution cap; a read it stops is
            # answered before anything is deleted or queued.
            try:
                with reader_with_server_cap(
                    _run_evaluation_read_cap_ms(), get_reader
                ) as reader:
                    span_ids = reader.ids_by_project(
                        str(project_version.project_id),
                        project_version_id=str(project_version.id),
                        observation_type=req_eval_tag.get("value").lower(),
                        limit=max_spans + 1,
                    )
            except Exception as exc:
                timed_out = is_read_budget_error(exc)
                if not (timed_out or is_clickhouse_query_error(exc)):
                    raise
                # The type only: a ClickHouse message can carry the SQL.
                logger.warning(
                    "run_evaluation_span_read_unavailable",
                    project_version_id=str(project_version.id),
                    error_type=type(exc).__name__,
                    over_budget=timed_out,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    (
                        RUN_EVALUATION_READ_TIMED_OUT
                        if timed_out
                        else RUN_EVALUATION_READ_UNAVAILABLE
                    ),
                    code="service_unavailable",
                )

            if not span_ids:
                return self._gm.bad_request(
                    f"No observation spans found for the custom eval config with id {custom_eval_config.id}"
                )

            # Refuse rather than run a subset: a truncated run would report
            # success while leaving most spans unevaluated. Returned before
            # any delete, so the old results stay intact.
            if len(span_ids) > max_spans:
                return self._gm.bad_request(
                    f"This project version has more than {max_spans} "
                    f"{req_eval_tag.get('value')} spans, the most a single "
                    "re-run can evaluate. No evaluation was started."
                )

            # Per batch: soft-delete the previous results, then dispatch the
            # batch. The delete must precede the dispatch for the same ids, or
            # a fast worker's new result could be deleted here after it lands.
            # Batching keeps each row lock to one batch (unless ATOMIC_REQUESTS
            # wraps the whole request), and a failure part-way
            # leaves at most one batch deleted without a re-run queued.
            # Was ``EvalLogger.objects.filter(observation_span__in=<qs>)``
            # which joined on the FK; the PK ``__in`` form uses the CH span
            # ids (EvalLogger.observation_span_id is the FK's column).
            for start in range(0, len(span_ids), batch_size):
                batch = span_ids[start : start + batch_size]
                soft_delete_eval_results(
                    EvalLogger.objects.filter(
                        observation_span_id__in=batch,
                        custom_eval_config=custom_eval_config,
                    )
                )

                # The spans were listed in the version's project; the worker
                # reads each one there (a span id can exist in another
                # project). Each start has a deadline, so one stuck start
                # fails the request instead of holding it open.
                for span_id in batch:
                    evaluate_observation_span.apply_async(
                        args=(span_id, custom_eval_config.id),
                        kwargs={"project_id": str(project_version.project_id)},
                        dispatch_timeout_seconds=(
                            RUN_EVALUATION_DISPATCH_TIMEOUT_SECONDS
                        ),
                    )

            return self._gm.success_response({"message": "Evaluation Ran Successfully"})
        except Exception as e:
            logger.exception(f"Error in running evaluation: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error in running evaluation: {str(e)}"
            )
        finally:
            close_old_connections()

    @action(detail=False, methods=["post"])
    def get_custom_eval_by_name(self, request, *args, **kwargs):
        try:
            serializer = GetCustomEvalTemplateSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            eval_template_name = serializer.validated_data.get("eval_template_name")

            try:
                eval_template = EvalTemplate.objects.get(
                    name=eval_template_name,
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    owner=OwnerChoices.USER.value,
                )
                serializer = EvalTemplateSerializer(eval_template)

            except EvalTemplate.DoesNotExist:
                result = {"is_user_eval_template": False, "eval_template": None}
                return self._gm.success_response(result)

            result = {"is_user_eval_template": True, "eval_template": serializer.data}
            return self._gm.success_response(result)
        except Exception as e:
            logger.exception(f"Error in getting custom eval template by id: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error in getting custom eval template by id: {str(e)}"
            )
