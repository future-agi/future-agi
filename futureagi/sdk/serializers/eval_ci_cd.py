from typing import Any

from django.db.models import Q
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.function_eval_params import normalize_eval_runtime_config
from tracer.models.eval_ci_cd import EvaluationRun
from tracer.models.project import Project
from tracer.utils.request_authority import (
    current_request_workspace,
    project_workspace_scope_q,
    reads_without_workspace,
)


def _request_organization(context):
    """The organization authentication resolved for this request.

    These serializers run only under CICDEvaluationsView, whose one
    authentication class, APIKeyAuthentication, sets ``request.organization``
    on every request it lets through outside /accounts/ and refuses the rest.
    The legacy ``User.organization`` FK is not read: it can name an
    organization the user does not work in or was removed from.
    """
    organization = getattr(context.get("request"), "organization", None)
    if organization is None:
        raise serializers.ValidationError("No organization for this request.")
    return organization


def _request_workspace(context):
    """The authorized workspace for this CI evaluation request.

    Refuses workspace-less sessions rather than relying on the optional
    workspace manager filter so a member without workspace access cannot read
    or create runs outside their authorized scope.
    """
    request = context.get("request")
    if request is None or getattr(request, "no_workspace_access", False):
        raise PermissionDenied("Workspace access is required for CI evaluation runs.")
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        raise PermissionDenied("Workspace access is required for CI evaluation runs.")
    user = getattr(request, "user", None)
    if (
        user is not None
        and hasattr(user, "can_access_workspace")
        and not user.can_access_workspace(workspace)
    ):
        raise PermissionDenied("Access denied to this workspace.")
    return workspace


def eval_template_scope_q(organization: Any, workspace: Any) -> Q:
    """Return the EvalTemplate visibility filter for (organization, workspace).

    Matches templates in ``organization`` and ``workspace`` (plus legacy
    null-workspace rows when ``workspace`` is the organization's default or
    when a legacy null-workspace project runs without a selected workspace),
    together with truly global built-in system templates.
    """
    organization_pk: Any = getattr(organization, "pk", None)
    if organization_pk is None:
        return Q(pk__in=[])

    builtin = Q(
        owner=OwnerChoices.SYSTEM.value,
        organization__isnull=True,
        workspace__isnull=True,
    )
    if workspace is None:
        return Q(organization_id=organization_pk, workspace__isnull=True) | builtin

    in_workspace = Q(organization_id=organization_pk, workspace=workspace)
    if getattr(workspace, "is_default", False):
        in_workspace |= Q(
            organization_id=organization_pk,
            workspace__isnull=True,
        )
    return in_workspace | builtin


def _resolve_project_workspace(
    request: Any, organization: Any, project: Project
) -> Workspace | None:
    """Resolve the active, caller-accessible workspace authorized for ``project``."""
    organization_pk: Any = getattr(organization, "pk", None)
    if organization_pk is None:
        raise serializers.ValidationError("No organization for this request.")

    request_workspace = current_request_workspace(request)
    if getattr(request, "workspace", None) is not None:
        if not isinstance(request_workspace, Workspace):
            raise serializers.ValidationError(
                {"project_name": f"Project with name '{project.name}' not found."}
            )
        if project.workspace_id is None:
            if not getattr(request_workspace, "is_default", False):
                msg = f"Project with name '{project.name}' not found."
                raise serializers.ValidationError({"project_name": msg})
            return request_workspace
        if project.workspace_id != request_workspace.pk:
            raise serializers.ValidationError(
                {"project_name": f"Project with name '{project.name}' not found."}
            )
        return request_workspace

    if project.workspace_id is None:
        return None

    workspace = (
        Workspace.no_workspace_objects.select_related("organization")
        .filter(
            pk=project.workspace_id,
            organization_id=organization_pk,
            is_active=True,
        )
        .first()
    )
    actor = getattr(request, "user", None)
    actor_pk: Any = getattr(actor, "pk", None)
    live_user = (
        User.objects.filter(pk=actor_pk, is_active=True).first()
        if actor_pk is not None
        else None
    )
    if (
        workspace is None
        or live_user is None
        or not live_user.can_access_workspace(workspace)
    ):
        raise serializers.ValidationError(
            {"project_name": f"Project with name '{project.name}' not found."}
        )
    return workspace


class CICDEvaluationItemSerializer(serializers.Serializer):
    eval_template = serializers.CharField(required=True, allow_blank=False)
    inputs = serializers.DictField(required=True, allow_empty=False)
    model_name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    config = serializers.DictField(required=False, default={})

    def _get_eval_template(self, eval_template_name, organization, workspace):
        """Fetches and returns the authorized evaluation template."""
        try:
            return EvalTemplate.no_workspace_objects.filter(
                eval_template_scope_q(organization, workspace)
            ).get(name=eval_template_name)
        except EvalTemplate.DoesNotExist:
            msg = f"Evaluation template with name '{eval_template_name}' not found."
            raise serializers.ValidationError({"eval_template": msg}) from None
        except EvalTemplate.MultipleObjectsReturned:
            msg = (
                "More than one evaluation template matches name "
                f"'{eval_template_name}'."
            )
            raise serializers.ValidationError({"eval_template": msg}) from None

    def _check_model(self, eval_template, model_name):
        """Validates the model for system-owned evaluation templates."""
        if eval_template.owner == OwnerChoices.SYSTEM.value:
            if "models" in eval_template.config:
                if not model_name:
                    raise serializers.ValidationError(
                        {"model_name": "Model is required for system evals"}
                    )
                valid_models = eval_template.config.get("models", [])
                if model_name not in valid_models:
                    raise serializers.ValidationError(
                        {
                            "model_name": f"Model name {model_name} is invalid for this template. Please use one of: {', '.join(valid_models)}"
                        }
                    )

    def _check_input_keys(self, eval_template, inputs):
        """Validates the keys provided in the inputs dictionary."""
        if not isinstance(inputs, dict):
            raise serializers.ValidationError(
                {"inputs": "Inputs must be a dictionary."}
            )

        required_keys = eval_template.config.get("required_keys", [])
        optional_keys = eval_template.config.get("optional_keys", [])
        compulsory_keys = set(required_keys) - set(optional_keys)
        is_user_custom_eval = bool(eval_template.config.get("custom_eval", False))

        extra_keys = set(inputs.keys()) - set(required_keys)
        if extra_keys:
            raise serializers.ValidationError(
                {
                    "inputs": f"Unexpected keys provided: {', '.join(extra_keys)}. Accepted keys are: {', '.join(required_keys)}"
                }
            )

        # System evals stay strict at the SDK boundary. Custom evals let
        # missing keys flow through to the shared validator at run time.
        if not is_user_custom_eval:
            missing_keys = [key for key in compulsory_keys if key not in inputs]
            if missing_keys:
                raise serializers.ValidationError(
                    {"inputs": f"Missing required keys: {', '.join(missing_keys)}"}
                )

    def _check_input_values(self, inputs):
        """Validates the types and lengths of values in the inputs dictionary."""
        if not inputs:
            return

        input_values = list(inputs.values())

        if not all(isinstance(val, list) for val in input_values):
            raise serializers.ValidationError(
                {"inputs": "All input values must be lists for batched requests."}
            )

        if len(input_values) > 1:
            first_list_len = len(input_values[0])
            if not all(len(val) == first_list_len for val in input_values):
                raise serializers.ValidationError(
                    {"inputs": "All input lists must have the same length."}
                )

    def validate_for_scope(self, data, organization, workspace):
        eval_template_name = data.get("eval_template")
        model_name = data.get("model_name")
        inputs = data.get("inputs")

        eval_template = self._get_eval_template(
            eval_template_name, organization, workspace
        )
        self._check_model(eval_template, model_name)
        self._check_input_keys(eval_template, inputs)
        self._check_input_values(inputs)

        try:
            data["config"] = normalize_eval_runtime_config(
                eval_template.config, data.get("config", {})
            )
        except ValueError as e:
            raise serializers.ValidationError({"config": str(e)}) from e

        data["eval_template_obj"] = eval_template
        return data

    def validate(self, data):
        self._check_input_values(data.get("inputs"))
        if getattr(self, "parent", None) is not None:
            return data

        organization = _request_organization(self.context)
        request = self.context.get("request")
        workspace = current_request_workspace(request)
        if workspace is None and (
            getattr(request, "workspace", None) is not None
            or not reads_without_workspace(request)
        ):
            name = data.get("eval_template")
            msg = f"Evaluation template with name '{name}' not found."
            raise serializers.ValidationError({"eval_template": msg})
        return self.validate_for_scope(data, organization, workspace)


class CICDJobSerializer(serializers.Serializer):
    project_name = serializers.CharField(required=True)
    version = serializers.CharField(required=True)
    eval_data = CICDEvaluationItemSerializer(
        many=True, required=True, allow_empty=False
    )

    def _validate_project(self, project_name, organization, request):
        """Validates that the project exists in the caller's authorized scope."""
        try:
            return Project.no_workspace_objects.filter(
                project_workspace_scope_q(request, project_prefix="")
            ).get(
                name=project_name,
                organization=organization,
                trace_type="observe",
            )
        except Project.DoesNotExist:
            raise serializers.ValidationError(
                {"project_name": f"Project with name '{project_name}' not found."}
            ) from None
        except Project.MultipleObjectsReturned:
            raise serializers.ValidationError(
                {"project_name": f"Multiple projects match name '{project_name}'."}
            ) from None

    def _validate_version(self, project, version):
        """Validates that the version is unique for the given project."""
        if EvaluationRun.no_workspace_objects.filter(
            project=project, version=version
        ).exists():
            msg = (
                f"An evaluation run for version '{version}' "
                "already exists in this project."
            )
            raise serializers.ValidationError({"version": msg})

    def validate(self, data):
        project_name = data.get("project_name")
        version = data.get("version")
        organization = _request_organization(self.context)
        request = self.context.get("request")

        project = self._validate_project(project_name, organization, request)
        workspace = _resolve_project_workspace(request, organization, project)
        self._validate_version(project, version)

        item_serializer = CICDEvaluationItemSerializer(context=self.context)
        validated_items: list[dict[str, Any]] = []
        item_errors: list[Any] = []
        has_errors = False
        for item in data.get("eval_data", []):
            try:
                validated_item = item_serializer.validate_for_scope(
                    item, organization, workspace
                )
            except serializers.ValidationError as exc:
                has_errors = True
                item_errors.append(exc.detail)
            else:
                validated_items.append(validated_item)
                item_errors.append({})

        if has_errors:
            raise serializers.ValidationError({"eval_data": item_errors})

        data["project"] = project
        data["organization"] = organization
        data["workspace"] = workspace
        data["eval_data"] = validated_items
        return data


class CICDEvaluationRunsQuerySerializer(serializers.Serializer):
    project_name = serializers.CharField(required=True, allow_blank=False)
    versions = serializers.CharField(required=True, allow_blank=False)

    def _parse_versions(self, versions_param):
        """Parse versions from comma-separated string."""
        versions = [v.strip() for v in versions_param.split(",") if v.strip()]
        if not versions:
            raise serializers.ValidationError(
                {
                    "versions": "At least one version must be provided in the 'versions' parameter."
                }
            )
        return versions

    def _validate_evaluation_runs_exist(
        self, project_name, versions, organization, workspace
    ):
        """Validate that evaluation runs exist for all requested versions."""
        # Resolve the active Observe project as POST does. A deleted project
        # keeps its runs, and a new project may reuse its name and versions.
        projects = Project.objects.filter(
            name=project_name,
            organization=organization,
            workspace=workspace,
            trace_type="observe",
        )
        evaluation_runs = EvaluationRun.objects.filter(
            project__in=projects,
            version__in=versions,
            organization=organization,
            workspace=workspace,
        ).select_related("project")

        # Check if all requested versions exist
        found_versions = set(evaluation_runs.values_list("version", flat=True))
        missing_versions = set(versions) - found_versions
        if missing_versions:
            raise serializers.ValidationError(
                {
                    "versions": f"Evaluation runs not found for versions: {', '.join(missing_versions)}"
                }
            )

        return evaluation_runs

    def validate(self, data):
        project_name = data.get("project_name")
        versions_param = data.get("versions")
        organization = _request_organization(self.context)
        workspace = _request_workspace(self.context)

        versions = self._parse_versions(versions_param)

        evaluation_runs = self._validate_evaluation_runs_exist(
            project_name, versions, organization, workspace
        )

        data["parsed_versions"] = versions
        data["evaluation_runs"] = evaluation_runs
        return data
