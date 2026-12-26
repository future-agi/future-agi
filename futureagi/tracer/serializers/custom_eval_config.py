from typing import cast

from django.db.models import Q
from rest_framework import serializers

from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.utils.eval_mapping import non_path_mapping_keys
from model_hub.utils.function_eval_params import (
    normalize_eval_runtime_config,
    valid_binding_config_shape,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.why import RESCORE_CONFIG_KEY
from tracer.serializers.filters import StrictInputSerializer
from tracer.services.insights_hub import gate as insights_hub_gate
from tracer.utils.workspace_scope import project_workspace_scope_q

# One answer for every version that cannot be pinned, so it never tells whether
# another organization's version exists.
PINNED_VERSION_UNUSABLE = (
    "This version can't be used here. Choose a saved version of this evaluator, "
    "or its default version."
)


def template_as_run(eval_template, version):
    """The evaluator as a run with ``version`` pinned sees it: its inputs and
    settings are the version's. No pin runs the evaluator as it is."""
    if version is None:
        return eval_template
    from evaluations.engine.instance import with_version_config

    return with_version_config(eval_template, version)


class CustomEvalConfigSerializer(serializers.ModelSerializer):
    eval_template = serializers.PrimaryKeyRelatedField(
        queryset=EvalTemplate.objects.all(), many=False
    )
    project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.all(), many=False
    )
    kb_id = serializers.PrimaryKeyRelatedField(
        queryset=KnowledgeBaseFile.objects.all(),
        many=False,
        required=False,
        allow_null=True,
    )

    eval_group = serializers.SerializerMethodField()
    pinned_version = serializers.PrimaryKeyRelatedField(
        queryset=EvalTemplateVersion.objects.all(),
        many=False,
        required=False,
        allow_null=True,
        error_messages={"does_not_exist": PINNED_VERSION_UNUSABLE},
        help_text=(
            "The saved version of the evaluator every run uses. Null runs the "
            "evaluator's default version."
        ),
    )

    class Meta:
        model = CustomEvalConfig
        fields = [
            "id",
            "eval_template",
            "name",
            "config",
            "mapping",
            "project",
            "filters",
            "error_localizer",
            "kb_id",
            "model",
            "eval_group",
            "pinned_version",
        ]

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request is None:
            return fields

        # The class-level querysets are built once at import, with no request
        # context. Narrow each related row to what the caller can see.
        organization = getattr(request, "organization", None)
        if organization is None:
            organization = getattr(getattr(request, "user", None), "organization", None)
        related = {
            name: cast(serializers.PrimaryKeyRelatedField, fields[name])
            for name in ("project", "eval_template", "kb_id", "pinned_version")
        }
        if organization is None:
            related["project"].queryset = Project.objects.none()
            related["eval_template"].queryset = EvalTemplate.objects.none()
            related["kb_id"].queryset = KnowledgeBaseFile.objects.none()
            related["pinned_version"].queryset = EvalTemplateVersion.objects.none()
            return fields

        # Imported here: model_hub.services.eval_group imports this module.
        from model_hub.services.eval_group import (
            filter_eval_templates_for_group_scope,
        )

        workspace = getattr(request, "workspace", None)
        workspace_scope = project_workspace_scope_q(request, project_prefix="")
        related["project"].queryset = Project.no_workspace_objects.filter(
            workspace_scope
        )
        related["eval_template"].queryset = filter_eval_templates_for_group_scope(
            EvalTemplate.no_workspace_objects.all(), organization, workspace
        )
        related["kb_id"].queryset = KnowledgeBaseFile.no_workspace_objects.filter(
            workspace_scope
        )
        # Primary: a version is often saved a moment before it is chosen.
        related["pinned_version"].queryset = (
            EvalTemplateVersion.objects.using("default")
            .filter(deleted=False)
            .filter(Q(organization__isnull=True) | Q(organization=organization))
        )
        return fields

    def get_eval_group(self, obj):
        if obj.eval_group:
            return obj.eval_group.name
        return None

    def validate_mapping(self, value):
        if value is None:
            return value
        if not isinstance(value, dict):
            raise serializers.ValidationError("Mapping must be an object.")
        bad = non_path_mapping_keys(value)
        if bad:
            raise serializers.ValidationError(
                "Mapping values must be attribute path strings. "
                f"Non-string values for: {', '.join(bad)}."
            )
        return value

    def validate_config(self, value):
        # The re-score marker is written by the service only, whatever else
        # the config holds.
        if isinstance(value, dict) and RESCORE_CONFIG_KEY in value:
            raise serializers.ValidationError("This setting is managed by the service.")
        # Instant eval's saved question: an object whose question is text.
        # A bare true or false only marks a config as Instant eval's.
        if not isinstance(value, dict):
            return value
        meta = value.get("instant_eval")
        if meta is None or isinstance(meta, bool):
            return value
        # An edit that sends the saved settings back unchanged is kept.
        saved = getattr(self.instance, "config", None)
        if isinstance(saved, dict) and saved.get("instant_eval") == meta:
            return value
        question = meta.get("question") if isinstance(meta, dict) else None
        if isinstance(question, str) and question.strip():
            return value
        # Refused only while the Insights hub is on for the caller's
        # organization; otherwise the settings are saved as they always were.
        request = self.context.get("request")
        if request is None or not insights_hub_gate.insights_hub_enabled(request):
            return value
        raise serializers.ValidationError(
            "Instant eval settings need a question written as text."
        )

    def validate(self, attrs):
        if self.instance is not None and "project" in attrs:
            current_project_id = getattr(self.instance, "project_id", None)
            new_project = attrs.get("project")
            if (
                current_project_id is not None
                and new_project is not None
                and new_project.pk != current_project_id
            ):
                raise serializers.ValidationError(
                    {"project": "Project cannot be changed for an existing config."}
                )
        eval_template = attrs.get("eval_template") or getattr(
            self.instance, "eval_template", None
        )
        if eval_template:
            config = attrs.get("config", getattr(self.instance, "config", {}))
            if not valid_binding_config_shape(config):
                raise serializers.ValidationError(
                    {"config": "The configuration and run_config must be objects."}
                )
            version = self._resolve_pinned_version(attrs, eval_template)
            attrs["config"] = normalize_eval_runtime_config(
                template_as_run(eval_template, version).config, config
            )
        return attrs

    def _resolve_pinned_version(self, attrs, eval_template):
        """The version the saved config runs, or None for the default version.

        A pin is accepted only when a run would use it: the check is the run's
        own rule (``CustomEvalConfig.live_pinned_version``). An edit that does
        not name a version keeps the stored one, unless it moves the config to
        another evaluator, whose runs that version does not belong to.
        """
        if "pinned_version" not in attrs:
            if self.instance is None:
                return None
            if eval_template.pk != self.instance.eval_template_id:
                attrs["pinned_version"] = None
                return None
            return self.instance.live_pinned_version()
        version = attrs["pinned_version"]
        if version is None:
            return None
        project = attrs.get("project") or getattr(self.instance, "project", None)
        if (
            project is None
            or CustomEvalConfig(
                eval_template=eval_template, project=project, pinned_version=version
            ).live_pinned_version()
            is None
        ):
            raise serializers.ValidationError(
                {"pinned_version": PINNED_VERSION_UNUSABLE}
            )
        return version


class RunEvaluationSerializer(serializers.Serializer):
    custom_eval_config_id = serializers.UUIDField(required=True)
    project_version_id = serializers.UUIDField(required=True)


class GetCustomEvalTemplateSerializer(serializers.Serializer):
    eval_template_name = serializers.CharField(required=True)


class CustomEvalConfigListQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField(required=False)
    task_id = serializers.UUIDField(required=False)
    # Read the list from the primary. For a caller that decides from the list
    # what to create next (the Ask page reuses an evaluator or picks a unique
    # name), so a config it created moments ago must be in it.
    fresh = serializers.BooleanField(required=False, default=False)


class CustomEvalTagCheckSerializer(serializers.Serializer):
    custom_eval_name = serializers.CharField(required=True)
    eval_name = serializers.CharField(required=True)
    mapping = serializers.DictField(required=False, default=dict)


class CustomEvalConfigCheckExistsRequestSerializer(serializers.Serializer):
    project_name = serializers.CharField(required=True)
    project_type = serializers.CharField(required=False, default="experiment")
    eval_tags = CustomEvalTagCheckSerializer(
        many=True, required=True, allow_empty=False
    )


class CustomEvalConfigCheckExistsResultSerializer(serializers.Serializer):
    exists = serializers.BooleanField()
    message = serializers.CharField()


class CustomEvalConfigCheckExistsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = CustomEvalConfigCheckExistsResultSerializer()


class CustomEvalConfigListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = CustomEvalConfigSerializer(many=True)
