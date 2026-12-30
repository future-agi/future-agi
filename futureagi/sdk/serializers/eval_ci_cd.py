import math
from typing import Any

from django.db.models import Q
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.function_eval_params import normalize_eval_runtime_config
from sdk.utils.cicd_verdict import METRIC_BY_THRESHOLD_FIELD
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


def observe_projects_named(request: Any, organization: Any, name: Any) -> list[Any]:
    """The observe projects of this name that ``request`` may run evaluations on.

    The one lookup for starting a run and for reading it back. The default
    workspace also has the older projects stored without a workspace; its own
    project of that name wins over one of those.
    """
    found = list(
        Project.no_workspace_objects.filter(
            project_workspace_scope_q(request, project_prefix=""),
            name=name,
            organization=organization,
            trace_type="observe",
        )
    )
    if getattr(request, "workspace", None) is None:
        return found
    return [project for project in found if project.workspace_id is not None] or found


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

    def _eval_templates_of_other_workspaces(self, eval_template_name, organization):
        """The organization's templates with this name in workspaces the caller
        can open, and the ones saved without a workspace."""
        user = getattr(self.context.get("request"), "user", None)
        if user is None:
            return []
        templates = EvalTemplate.no_workspace_objects.filter(
            name=eval_template_name, organization_id=organization.pk
        ).select_related("workspace__organization")
        return [
            template
            for template in templates
            if template.workspace is None
            or (
                template.workspace.is_active
                and user.can_access_workspace(template.workspace)
            )
        ]

    def _get_eval_template(self, eval_template_name, organization, workspace):
        """Fetches and returns the authorized evaluation template.

        A template of the run's workspace comes first. A pipeline may also name
        one of another workspace the caller can open, or one the organization
        saved without a workspace.
        """
        templates = list(
            EvalTemplate.no_workspace_objects.filter(
                eval_template_scope_q(organization, workspace),
                name=eval_template_name,
            )[:2]
        ) or self._eval_templates_of_other_workspaces(eval_template_name, organization)
        if len(templates) == 1:
            return templates[0]
        if templates:
            msg = (
                "More than one evaluation template matches name "
                f"'{eval_template_name}'."
            )
        else:
            msg = f"Evaluation template with name '{eval_template_name}' not found."
        raise serializers.ValidationError({"eval_template": msg})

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

        if not input_values[0]:
            raise serializers.ValidationError(
                {"inputs": "Input lists must contain at least one item."}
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


# Output types the run summary reports as one number on a 0-100 scale, mapped
# to the threshold field that gates them.
GATE_METRIC_BY_OUTPUT_TYPE = {
    "Pass/Fail": "min_pass_rate",
    "score": "min_average_score",
}


class CICDThresholdSerializer(serializers.Serializer):
    """A pass condition for one eval, on the 0-100 scale of results_summary."""

    eval_template = serializers.CharField(required=True, allow_blank=False)
    min_pass_rate = serializers.FloatField(required=False, min_value=0, max_value=100)
    min_average_score = serializers.FloatField(required=False, min_value=0)
    max_regression = serializers.FloatField(required=False, min_value=0)

    def to_internal_value(self, data):
        # A misspelt metric would otherwise be dropped and weaken the gate.
        if isinstance(data, dict):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    {key: ["Unknown field."] for key in unknown}
                )
        return super().to_internal_value(data)

    def validate(self, data):
        for key in ("min_pass_rate", "min_average_score", "max_regression"):
            if key in data and not math.isfinite(data[key]):
                raise serializers.ValidationError({key: "Must be a finite number."})
        if not any(
            key in data
            for key in ("min_pass_rate", "min_average_score", "max_regression")
        ):
            raise serializers.ValidationError(
                "Set min_pass_rate, min_average_score or max_regression."
            )
        if "min_pass_rate" in data and "min_average_score" in data:
            raise serializers.ValidationError(
                "Set either min_pass_rate or min_average_score, not both."
            )
        return data


class CICDJobSerializer(serializers.Serializer):
    project_name = serializers.CharField(required=True)
    version = serializers.CharField(required=True)
    eval_data = CICDEvaluationItemSerializer(
        many=True, required=True, allow_empty=False
    )
    thresholds = CICDThresholdSerializer(many=True, required=False, allow_empty=False)
    baseline_version = serializers.CharField(required=False, allow_blank=False)

    def _validate_project(self, project_name, organization, request):
        """Validates that the project exists in the caller's authorized scope."""
        projects = observe_projects_named(request, organization, project_name)
        if not projects:
            raise serializers.ValidationError(
                {"project_name": f"Project with name '{project_name}' not found."}
            )
        if len(projects) > 1:
            raise serializers.ValidationError(
                {"project_name": f"Multiple projects match name '{project_name}'."}
            )
        return projects[0]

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

    def _validate_baseline(self, version, baseline_version):
        """The baseline must differ from the run's own version.

        Whether the baseline run exists is checked by the view, which answers
        404 for a version that is missing or belongs to another organization.
        """
        if baseline_version == version:
            raise serializers.ValidationError(
                {"baseline_version": "The baseline must differ from version."}
            )

    def _validate_thresholds(
        self, thresholds, eval_data, organization, baseline, workspace=None
    ):
        """Each threshold names one submitted eval with a metric it reports."""
        submitted_templates = {
            item["eval_template"]: item.get("eval_template_obj") for item in eval_data
        }
        seen = set()
        for threshold in thresholds:
            name = threshold["eval_template"]
            if name not in submitted_templates:
                raise serializers.ValidationError(
                    {"thresholds": f"'{name}' is not one of the evals in eval_data."}
                )
            if name in seen:
                raise serializers.ValidationError(
                    {"thresholds": f"'{name}' has more than one threshold."}
                )
            seen.add(name)
            if "max_regression" in threshold and not baseline:
                raise serializers.ValidationError(
                    {"thresholds": "max_regression needs a baseline_version."}
                )

            template = submitted_templates.get(name)
            if template is None:
                template = (
                    EvalTemplate.no_workspace_objects.filter(
                        eval_template_scope_q(organization, workspace),
                        name=name,
                        deleted=False,
                    )
                    .order_by("id")
                    .first()
                )
            output_type = ((template.config if template else None) or {}).get(
                "output", "score"
            )
            metric = GATE_METRIC_BY_OUTPUT_TYPE.get(output_type)
            if metric is None:
                raise serializers.ValidationError(
                    {
                        "thresholds": (
                            f"'{name}' reports '{output_type}' results, which "
                            "cannot be gated. Thresholds support Pass/Fail "
                            "and score evals."
                        )
                    }
                )
            for other in GATE_METRIC_BY_OUTPUT_TYPE.values():
                if other != metric and other in threshold:
                    raise serializers.ValidationError(
                        {
                            "thresholds": (
                                f"'{name}' is a {output_type} eval; "
                                f"use {metric} instead of {other}."
                            )
                        }
                    )
            threshold["metric"] = METRIC_BY_THRESHOLD_FIELD[metric]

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

        baseline_version = data.get("baseline_version")
        if baseline_version is not None:
            self._validate_baseline(version, baseline_version)
        thresholds = data.get("thresholds")
        if thresholds:
            self._validate_thresholds(
                thresholds,
                validated_items,
                organization,
                baseline_version,
                workspace=workspace,
            )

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

    def validate(self, data):
        from sdk.utils.cicd_evaluations import find_evaluation_runs

        organization = _request_organization(self.context)
        workspace = _request_workspace(self.context)
        versions = self._parse_versions(data.get("versions"))
        evaluation_runs, missing_versions = find_evaluation_runs(
            observe_projects_named(
                self.context.get("request"), organization, data.get("project_name")
            ),
            versions,
            organization,
            workspace,
        )
        # The view turns missing/other-org versions into 404 rather than 400.
        data["parsed_versions"] = versions
        data["evaluation_runs"] = evaluation_runs
        data["missing_versions"] = missing_versions
        return data
