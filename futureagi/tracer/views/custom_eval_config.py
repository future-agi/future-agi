import json
import traceback
from types import SimpleNamespace
from typing import Any, cast

import structlog
from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Q, QuerySet
from django.http import Http404
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from common.utils.data_injection import effective_data_injection
from common.utils.data_injection import normalize as normalize_data_injection
from evaluations.constants import AGENT_EVALUATOR_TYPE_ID
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.serializers.develop_optimisation import EvalTemplateSerializer
from model_hub.utils.eval_validators import format_missing_mapping_keys_error
from tfc.routers import uses_db
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixin
from tfc.utils.general_methods import GeneralMethods
from tracer.db_routing import DATABASE_FOR_CUSTOM_EVAL_CONFIG_LIST
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.observation_span import EvalLogger
from tracer.models.project import ProjectSourceChoices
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
    template_as_run,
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


# The task contexts with which the agent judge runs without its inputs mapped
# (AgentEvaluator's own required-input check).
_AGENT_CONTEXT_FLAGS = ("full_row", "span_context", "trace_context", "session_context")

# Evaluators that also score a row when only a part of their inputs is mapped.
_PARTIAL_INPUT_EVAL_TYPES = frozenset({"CustomCodeEval", "DeterministicEvaluator"})


def _agent_reads_task_context(eval_template, config, project=None) -> bool:
    """Whether the config runs a single agent evaluator with a span, trace or
    session context on: its judge then takes an unmapped input. A decision
    model reads only the mapped inputs, so it does not count.

    Call context counts in a voice project only: there a task's row is a call,
    whose transcript the run hands the judge (``build_call_context``)."""
    from simulate.services.harness_call_context import runs_on_decision_model

    template_config = eval_template.config or {}
    if (
        eval_template.template_type == "composite"
        or template_config.get("eval_type_id") != AGENT_EVALUATOR_TYPE_ID
        or runs_on_decision_model(eval_template, config)
    ):
        return False
    flags = normalize_data_injection(effective_data_injection(template_config, config))
    if flags["call_context"] and (
        getattr(project, "source", None) == ProjectSourceChoices.SIMULATOR.value
    ):
        return True
    return any(flags[flag] for flag in _AGENT_CONTEXT_FLAGS)


def _composite_child_runs_unmapped(eval_template, config, project=None) -> bool:
    """Whether a child of the composite runs with nothing mapped: it requires no
    input, or it reads the span, trace, session or voice call. One child that
    runs gives the composite a score."""
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import resolve_child_binding
    from model_hub.utils.eval_validators import get_required_mapping_keys_for_template

    links = CompositeEvalChild.objects.filter(
        parent_id=eval_template.id, deleted=False
    ).select_related("child", "pinned_version")
    return any(
        not get_required_mapping_keys_for_template(link.child)
        or _agent_reads_task_context(
            link.child, resolve_child_binding(link, config, None)[0], project
        )
        for link in links
    )


def _missing_required_mapping_keys(
    eval_template, mapping, config, project=None
) -> list[str]:
    """The template's required inputs that ``mapping`` leaves unmapped and
    without which the config cannot score anything.

    Runtime resolves only the keys a config maps, so an unmapped required
    input never reaches the evaluator. Same rule as dataset evals: a
    user-built custom eval (unless composite) and a full-row data injection
    are exempt, and optional keys may stay unmapped. An agent evaluator that
    reads the span, trace, session or voice call itself is exempt too, code,
    deterministic and composite evaluators run with a part of their inputs,
    and a composite runs unmapped when one of its children does.
    """
    from model_hub.utils.eval_validators import (
        get_required_mapping_keys_for_template,
        missing_required_mapping_keys,
    )

    config = config if isinstance(config, dict) else {}
    mapping = mapping if isinstance(mapping, dict) else {}
    binding = SimpleNamespace(
        template=eval_template,
        config={
            "mapping": mapping,
            "config": config,
            "run_config": config.get("run_config") or {},
        },
    )
    missing = missing_required_mapping_keys(binding)
    if not missing:
        return []
    if eval_template.template_type == "composite":
        runs_with_a_part = True
        runs_unmapped = _composite_child_runs_unmapped(eval_template, config, project)
    else:
        eval_type_id = (eval_template.config or {}).get("eval_type_id")
        runs_with_a_part = eval_type_id in _PARTIAL_INPUT_EVAL_TYPES
        runs_unmapped = _agent_reads_task_context(eval_template, config, project)
    if runs_unmapped or (
        runs_with_a_part
        and any(
            mapping.get(key)
            for key in get_required_mapping_keys_for_template(eval_template)
        )
    ):
        return []
    return missing


def live_linked_task_ids(config_id, exclude_task_id=None) -> QuerySet:
    qs = (
        EvalTask.evals.through.objects.using("default")
        .filter(
            customevalconfig_id=config_id,
            evaltask__deleted=False,
        )
        .exclude(evaltask__status=EvalTaskStatus.DELETED)
    )
    if exclude_task_id:
        qs = qs.exclude(evaltask_id=exclude_task_id)
    return qs.values_list("evaltask_id", flat=True)


def validated_config_update(
    request, config: CustomEvalConfig, data: Any
) -> tuple[CustomEvalConfigSerializer | None, str | dict | None]:
    payload = data.copy() if hasattr(data, "copy") else dict(data)
    if isinstance(payload.get("config"), dict):
        payload["config"] = dict(payload["config"])

    raw_template = payload.get("eval_template")
    eval_template_id = str(raw_template) if raw_template else None
    eval_template: EvalTemplate | None = None
    if eval_template_id:
        try:
            eval_template = _scoped_eval_template(request, eval_template_id)
        except EvalTemplate.DoesNotExist:
            return (
                None,
                f"Eval template with id {eval_template_id} does not exist.",
            )

        if eval_template.name == "tone" and isinstance(payload.get("config"), dict):
            payload["config"]["choices"] = eval_template.choices

    serializer = CustomEvalConfigSerializer(
        config, data=payload, partial=True, context={"request": request}
    )
    if not serializer.is_valid():
        return None, serializer.errors

    # The evaluator as the saved config will run it: the version this
    # edit pins, else the one already pinned (the serializer drops a
    # pin that belongs to another evaluator).
    pinned_version = (
        serializer.validated_data["pinned_version"]
        if "pinned_version" in serializer.validated_data
        else config.live_pinned_version()
    )
    run_template = template_as_run(
        eval_template if eval_template is not None else config.eval_template,
        pinned_version,
    )
    if "mapping" in serializer.validated_data:
        mapping = dict(serializer.validated_data["mapping"])
        optional_keys = (run_template.config or {}).get("optional_keys", [])
        for key in optional_keys:
            if key in mapping and (mapping[key] is None or mapping[key] == ""):
                mapping.pop(key)
        serializer.validated_data["mapping"] = mapping

    # Check the mapping the config will run with when this edit
    # changes the mapping, the template or the version. Edits to other
    # fields leave an older config's mapping as it was saved.
    if eval_template_id or serializer.validated_data.keys() & {
        "mapping",
        "pinned_version",
    }:
        saved_template = config.eval_template
        saved_pinned = config.live_pinned_version()
        missing_keys = _missing_required_mapping_keys(
            run_template,
            serializer.validated_data.get("mapping", config.mapping),
            serializer.validated_data.get("config", config.config),
            config.project,
        )
        if (
            missing_keys
            and run_template.id == saved_template.id
            and getattr(pinned_version, "pk", None) == getattr(saved_pinned, "pk", None)
        ):
            # The edit form sends the whole config back. An input that
            # was unmapped before this edit may stay so.
            missing_before = _missing_required_mapping_keys(
                template_as_run(saved_template, saved_pinned),
                config.mapping,
                config.config,
                config.project,
            )
            missing_keys = [key for key in missing_keys if key not in missing_before]
        if missing_keys:
            return None, format_missing_mapping_keys_error(missing_keys)

    return serializer, None


class CustomEvalConfigView(BaseModelViewSetMixin, ModelViewSet):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    serializer_class = CustomEvalConfigSerializer
    _LINKED_TASK_UPDATE_ERROR = (
        "This evaluator is used by an evaluation task. "
        "Change it from the task and save the task."
    )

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
                data["config"] = {
                    **(data.get("config") or {}),
                    "choices": eval_template.choices,
                }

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

            name = serializer.validated_data.get("name")
            existing_id = (
                CustomEvalConfig.objects.using("default")
                .filter(
                    project=serializer.validated_data["project"],
                    name=name,
                    deleted=False,
                )
                .values_list("id", flat=True)
                .first()
                if name is not None
                else None
            )
            if existing_id is not None:
                return self._gm.bad_request(
                    f"This project already has an eval config named '{name}' "
                    f"(ID {existing_id}). Use that one or choose another name."
                )

            mapping = serializer.validated_data.get("mapping", {})

            # A pinned version is mapped and checked by its own inputs.
            run_template = template_as_run(
                eval_template, serializer.validated_data.get("pinned_version")
            )
            optional_keys = run_template.config.get("optional_keys", [])
            if len(optional_keys) > 0:
                for key in optional_keys:
                    if key in mapping and (mapping[key] is None or mapping[key] == ""):
                        mapping.pop(key)

            missing_keys = _missing_required_mapping_keys(
                run_template,
                mapping,
                serializer.validated_data.get("config"),
                serializer.validated_data["project"],
            )
            if missing_keys:
                return self._gm.bad_request(
                    format_missing_mapping_keys_error(missing_keys)
                )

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

    def _lock_config(self, request, config_id) -> CustomEvalConfig:
        return (
            CustomEvalConfig.objects.using("default")
            .select_for_update(of=("self",))
            .get(
                public_eval_config_scope(request),
                id=config_id,
                deleted=False,
            )
        )

    def update(self, request, *args, **kwargs):
        if kwargs.get("partial", False):
            return super().update(request, *args, **kwargs)
        custom_eval_config_id = kwargs.get("pk")
        with transaction.atomic():
            try:
                custom_eval_config = self._lock_config(request, custom_eval_config_id)
            except CustomEvalConfig.DoesNotExist:
                return self._gm.bad_request(
                    f"Custom eval config with id {custom_eval_config_id} does not exist."
                )
            if live_linked_task_ids(custom_eval_config.id).exists():
                return self._gm.bad_request(self._LINKED_TASK_UPDATE_ERROR)
            return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        try:
            custom_eval_config_id = kwargs.get("pk")
            with transaction.atomic():
                try:
                    # Primary: the task panel edits an eval moments after creating
                    # it, and the whole row loaded here is saved back, so a stale
                    # copy would 400 or undo the previous edit.
                    custom_eval_config = self._lock_config(
                        request, custom_eval_config_id
                    )
                except CustomEvalConfig.DoesNotExist:
                    return self._gm.bad_request(
                        f"Custom eval config with id {custom_eval_config_id} "
                        "does not exist."
                    )

                if live_linked_task_ids(custom_eval_config.id).exists():
                    return self._gm.bad_request(self._LINKED_TASK_UPDATE_ERROR)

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
        except (Http404, APIException):
            raise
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
        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in getting custom eval template by id: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error in getting custom eval template by id: {str(e)}"
            )
