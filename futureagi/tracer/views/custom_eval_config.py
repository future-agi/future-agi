import json
import traceback

import structlog
from django.db import close_old_connections
from django.db.models import Q
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.serializers.develop_optimisation import EvalTemplateSerializer
from tfc.routers import uses_db
from tfc.utils.base_viewset import BaseModelViewSetMixin
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.tenant_scope import caller_organization, scope_to_caller
from tracer.db_routing import DATABASE_FOR_CUSTOM_EVAL_CONFIG_LIST
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.serializers.custom_eval_config import (
    CustomEvalConfigListQuerySerializer,
    CustomEvalConfigSerializer,
    GetCustomEvalTemplateSerializer,
    RunEvaluationSerializer,
)
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.utils.eval import evaluate_observation_span

logger = structlog.get_logger(__name__)


def _in_caller_workspace(queryset, request):
    """Project-owned rows in the caller's live accessible workspace.

    Missing organization/workspace or revoked access grants no rows.
    """
    return scope_to_caller(
        queryset,
        request,
        organization_field="project__organization",
        workspace_field="project__workspace",
    )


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


class CustomEvalConfigView(BaseModelViewSetMixin, ModelViewSet):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    serializer_class = CustomEvalConfigSerializer

    def get_queryset(self):
        from tracer.views.observation_span import _project_workspace_scope_q

        if getattr(self, "swagger_fake_view", False):
            return CustomEvalConfig.objects.none()

        custom_eval_config_id = self.kwargs.get("pk")
        from tfc.utils.tenant_scope import scope_to_caller

        queryset = scope_to_caller(
            CustomEvalConfig.no_workspace_objects.filter(deleted=False),
            self.request,
            organization_field="project__organization",
            workspace_field="project__workspace",
        )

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

    def _template_queryset(self, request):
        from tracer.serializers.relation_scope import eval_template_queryset

        return eval_template_queryset(request)

    def create(self, request, *args, **kwargs):
        try:
            data = request.data

            eval_template_id = str(data.get("eval_template"))
            try:
                eval_template = self._template_queryset(request).get(
                    id=eval_template_id
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.bad_request(
                    f"Eval template with id {eval_template_id} does not exist."
                )

            if eval_template.name == "tone":
                choices = eval_template.choices
                data["config"]["choices"] = choices

            serializer = self.get_serializer(data=data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            mapping = serializer.validated_data.get("mapping", {})

            optional_keys = eval_template.config.get("optional_keys", [])
            if len(optional_keys) > 0:
                for key in optional_keys:
                    if key in mapping and (mapping[key] is None or mapping[key] == ""):
                        mapping.pop(key)

            serializer.validated_data["mapping"] = mapping
            custom_eval_config = serializer.save()

            return self._gm.success_response({"id": str(custom_eval_config.id)})

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in creating custom eval config: {str(e)}")
            return self._gm.bad_request(
                f"Error in creating custom eval config: {str(e)}"
            )

    def partial_update(self, request, *args, **kwargs):
        from tracer.views.observation_span import _project_workspace_scope_q

        try:
            custom_eval_config_id = kwargs.get("pk")
            try:
                # Primary: the task panel edits an eval moments after creating
                # it, and the whole row loaded here is saved back, so a stale
                # copy would 400 or undo the previous edit.
                custom_eval_config = (
                    self.get_queryset()
                    .using("default")
                    .get(id=custom_eval_config_id, deleted=False)
                )
            except CustomEvalConfig.DoesNotExist:
                return self._gm.bad_request(
                    f"Custom eval config with id {custom_eval_config_id} does not exist."
                )

            data = request.data

            eval_template_id = str(data.get("eval_template", "")) or None
            if eval_template_id:
                try:
                    eval_template = self._template_queryset(request).get(
                        id=eval_template_id
                    )
                except EvalTemplate.DoesNotExist:
                    return self._gm.bad_request(
                        f"Eval template with id {eval_template_id} does not exist."
                    )

                if eval_template.name == "tone" and "config" in data:
                    choices = eval_template.choices
                    data["config"]["choices"] = choices

            serializer = self.get_serializer(
                custom_eval_config, data=data, partial=True
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            if "mapping" in serializer.validated_data:
                mapping = serializer.validated_data["mapping"]
                resolved_template = (
                    eval_template
                    if eval_template_id
                    else custom_eval_config.eval_template
                )
                optional_keys = resolved_template.config.get("optional_keys", [])
                for key in optional_keys:
                    if key in mapping and (mapping[key] is None or mapping[key] == ""):
                        mapping.pop(key)
                serializer.validated_data["mapping"] = mapping

            serializer.save()

            return self._gm.success_response({"id": str(custom_eval_config.id)})

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in updating custom eval config: {str(e)}")
            return self._gm.bad_request(
                f"Error in updating custom eval config: {str(e)}"
            )

    @action(detail=False, methods=["post"])
    def check_exists(self, request, *args, **kwargs):
        try:
            project_name = request.data.get("project_name")
            project_type = request.data.get("project_type", "experiment")
            eval_tags = request.data.get("eval_tags")

            if not project_name or not eval_tags:
                return self._gm.bad_request(
                    "Both project_name and eval_tags are required"
                )

            if not isinstance(eval_tags, list):
                return self._gm.bad_request("eval_tags must be a list")

            organization = caller_organization(request)
            # No organization: no project is the caller's, so the answer is
            # the one an unknown project gets.
            projects = (
                Project.objects.filter(organization=organization)
                if organization is not None
                else Project.objects.none()
            )
            try:
                projects.get(name=project_name, trace_type=project_type)

            except Project.DoesNotExist:
                return self._gm.success_response(
                    {
                        "exists": False,
                        "message": f"Project {project_name} does not exist",  # this means that it is a new project which is not created yet
                    }
                )

            query = Q()
            for eval_tag in eval_tags:
                try:
                    custom_eval_name = eval_tag.get("custom_eval_name")
                    eval_name = eval_tag.get("eval_name")
                    mapping_data = eval_tag.get("mapping", {})
                    mapping_normalized = json.dumps(mapping_data, sort_keys=True)
                    json_mapping = json.loads(mapping_normalized)

                    eval_query = Q(
                        project__name=project_name,
                        project__organization=organization,
                        name=custom_eval_name,
                    ) & (
                        ~Q(mapping__exact=json_mapping)
                        | ~Q(eval_template__name=eval_name)
                    )

                    query |= eval_query

                except json.JSONDecodeError as e:
                    return self._gm.bad_request(
                        f"Invalid JSON in eval_tag configuration: {str(e)}"
                    )

            # Primary: a config created moments ago must count as a conflict,
            # or ingestion would quietly reuse it with the old mapping.
            conflicting_config = (
                CustomEvalConfig.objects.using("default")
                .filter(query & Q(deleted=False))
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

    @action(detail=False, methods=["get"])
    @uses_db(
        DATABASE_FOR_CUSTOM_EVAL_CONFIG_LIST,
        feature_key="feature:custom_eval_config_list",
    )
    def list_custom_eval_configs(self, request, *args, **kwargs):
        """
        List CustomEvalConfigs filtered by canonical query parameters.
        """
        try:
            query_serializer = CustomEvalConfigListQuerySerializer(
                data=request.query_params
            )
            if not query_serializer.is_valid():
                return self._gm.bad_request(query_serializer.errors)
            query_data = query_serializer.validated_data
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
            # Only the request's live, accessible workspace, fresh or not.
            # CustomEvalConfig has no workspace of its own, so the scope joins
            # on the project's workspace, which works on either alias and keeps
            # configs on simulation and soft-deleted projects.
            queryset = _in_caller_workspace(
                manager.filter(deleted=False),
                request,
            )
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
                custom_eval_config = _in_caller_workspace(
                    CustomEvalConfig.objects.using("default").all(), request
                ).get(id=serializer.validated_data.get("custom_eval_config_id"))
            except CustomEvalConfig.DoesNotExist:
                return self._gm.not_found(
                    f"Custom eval config with id {serializer.validated_data.get('custom_eval_config_id')} does not exist"
                )

            try:
                project_version = _in_caller_workspace(
                    ProjectVersion.objects.all(), request
                ).get(id=serializer.validated_data.get("project_version_id"))
            except ProjectVersion.DoesNotExist:
                return self._gm.not_found(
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

            req_eval_tag = next(
                (
                    eval_tag
                    for eval_tag in eval_tags
                    if str(eval_tag.get("custom_eval_config_id"))
                    == str(custom_eval_config.id)
                ),
                None,
            )

            if req_eval_tag is None:
                return self._gm.bad_request(
                    f"Custom eval config with id {custom_eval_config.id} not found in the project version"
                )

            # Check usage before any span is read, any earlier result is
            # retired or any evaluation is queued: an organization the check
            # refuses keeps its results, no span is evaluated or charged, and
            # the response gives the check's sentence. Each queued evaluation
            # checks again when it runs.
            from tracer.services.eval_tasks.run_entry import _usage_refusal

            refusal = _usage_refusal(custom_eval_config, project_version.project)
            if refusal is not None:
                return self._gm.bad_request(refusal)

            # Fetch spans from CH 25.3 — was ObservationSpan.objects.filter(
            # project_version_id=, observation_type=, project__organization=).
            # Org-tenant scope is already guaranteed: ``project_version`` was
            # fetched above within the request's organization and workspace,
            # so its ``project_id`` is in the caller's org. CHSpanReader's
            # ``list_by_project`` ANDs ``is_deleted=0`` already.
            from tracer.services.clickhouse.v2 import get_reader

            with get_reader() as reader:
                ch_spans = reader.list_by_project(
                    str(project_version.project_id),
                    project_version_id=str(project_version.id),
                    observation_type=req_eval_tag.get("value").lower(),
                )

            if not ch_spans:
                return self._gm.bad_request(
                    f"No observation spans found for the custom eval config with id {custom_eval_config.id}"
                )

            span_ids = [span.id for span in ch_spans]

            # Mark all previous eval_logger as deleted. Was
            # ``EvalLogger.objects.filter(observation_span__in=<qs>)`` which
            # joined on the FK; substitute the PK ``__in`` form using the
            # collected CH span ids (EvalLogger.observation_span_id is the
            # underlying column the FK resolves to).
            soft_delete_eval_results(
                EvalLogger.objects.filter(
                    observation_span_id__in=span_ids,
                    custom_eval_config=custom_eval_config,
                )
            )

            # The spans were listed in the version's project; the worker reads
            # each one there (a span id can exist in another project).
            for span_id in span_ids:
                evaluate_observation_span.delay(
                    span_id,
                    custom_eval_config.id,
                    project_id=str(project_version.project_id),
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
            not_found = {"is_user_eval_template": False, "eval_template": None}

            # A user template always belongs to an organization: a caller with
            # none has no user templates (organization=None would match the
            # templates that have no organization).
            organization = caller_organization(request)
            if organization is None:
                return self._gm.success_response(not_found)

            try:
                eval_template = EvalTemplate.objects.get(
                    name=eval_template_name,
                    organization=organization,
                    owner=OwnerChoices.USER.value,
                )
                serializer = EvalTemplateSerializer(eval_template)

            except EvalTemplate.DoesNotExist:
                return self._gm.success_response(not_found)

            result = {"is_user_eval_template": True, "eval_template": serializer.data}
            return self._gm.success_response(result)
        except Exception as e:
            logger.exception(f"Error in getting custom eval template by id: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error in getting custom eval template by id: {str(e)}"
            )
