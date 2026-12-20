import json
import uuid
from typing import Any, cast

from django.db.models import Q
from rest_framework import serializers

from model_hub.models.develop_annotations import Annotations
from tfc.utils.base_viewset import withholds_workspace_rows
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.serializers.filters import (
    MetricSortParamListQueryParamField,
    StrictInputSerializer,
    filter_list_query_param_field,
)

_EVAL_TAG_SCOPE_ERROR = (
    "All eval_tags must reference active evaluation configs belonging to this project."
)
_EVAL_TAG_UUID_ERROR = "Each eval tag custom_eval_config_id must be a valid UUID."


def _parse_eval_tag_config_id(raw_id: object) -> uuid.UUID | None:
    if raw_id is None or raw_id == "":
        return None
    if isinstance(raw_id, uuid.UUID):
        return raw_id
    if not isinstance(raw_id, str):
        raise serializers.ValidationError({"eval_tags": _EVAL_TAG_UUID_ERROR})
    try:
        return uuid.UUID(raw_id)
    except ValueError as exc:
        raise serializers.ValidationError({"eval_tags": _EVAL_TAG_UUID_ERROR}) from exc


def _stored_eval_tag_entries(raw_tags: object) -> list[Any]:
    """Normalize persisted eval_tags (list or legacy JSON string) into a list."""
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        try:
            parsed = json.loads(raw_tags)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return list(raw_tags) if isinstance(raw_tags, list) else []


def _stored_eval_tag_config_ids(raw_tags: object) -> set[uuid.UUID]:
    """Extract valid custom_eval_config_id UUIDs already stored on an instance."""
    ids: set[uuid.UUID] = set()
    for entry in _stored_eval_tag_entries(raw_tags):
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("custom_eval_config_id")
        if isinstance(raw_id, uuid.UUID):
            ids.add(raw_id)
        elif isinstance(raw_id, str) and raw_id:
            try:
                ids.add(uuid.UUID(raw_id))
            except ValueError:
                continue
    return ids


class ProjectVersionSerializer(serializers.ModelSerializer):
    project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.all(), many=False
    )

    class Meta:
        model = ProjectVersion
        fields = [
            "id",
            "project",
            "name",
            "metadata",
            "start_time",
            "end_time",
            "error",
            "eval_tags",
            "avg_eval_score",
            "version",
            "annotations",
        ]
        read_only_fields = ["version"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if not request:
            return

        project_field = cast(serializers.PrimaryKeyRelatedField, self.fields["project"])
        annotations_field = cast(
            serializers.PrimaryKeyRelatedField, self.fields["annotations"]
        )
        if hasattr(request, "organization"):
            organization = request.organization
        else:
            user = getattr(request, "user", None)
            if user is not None and getattr(user, "is_authenticated", False):
                from accounts.utils import get_user_organization

                organization = get_user_organization(user)
            else:
                organization = None
        if not organization or withholds_workspace_rows(request):
            project_field.queryset = Project.objects.none()
            annotations_field.queryset = Annotations.objects.none()
            return

        project_scope = Q(organization=organization)
        workspace = getattr(request, "workspace", None)
        if workspace:
            if getattr(workspace, "is_default", False):
                project_scope &= (
                    Q(workspace=workspace)
                    | Q(
                        workspace__is_default=True, workspace__organization=organization
                    )
                    | Q(workspace__isnull=True)
                )
            else:
                project_scope &= Q(workspace=workspace)

        project_manager = getattr(Project, "no_workspace_objects", Project.objects)
        project_field.queryset = project_manager.filter(project_scope, deleted=False)
        # A run may only point at an annotation of the request organization and
        # workspace; annotations use the same field names as projects.
        annotations_field.queryset = Annotations.no_workspace_objects.filter(
            project_scope
        )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        validated = cast(dict[str, Any], super().validate(attrs))
        instance = self.instance if isinstance(self.instance, ProjectVersion) else None
        eval_tags_sent = "eval_tags" in validated

        if eval_tags_sent:
            raw_tags = validated["eval_tags"]
            if raw_tags is None:
                return validated
            if not isinstance(raw_tags, list):
                raise serializers.ValidationError(
                    {"eval_tags": "eval_tags must be a list of tag objects."}
                )
            entries: list[Any] = raw_tags
        elif instance is not None:
            entries = _stored_eval_tag_entries(instance.eval_tags)
        else:
            return validated

        if not entries:
            return validated

        referenced_ids: set[uuid.UUID] = set()
        entry_config_ids: list[tuple[Any, uuid.UUID | None]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                if eval_tags_sent:
                    raise serializers.ValidationError(
                        {"eval_tags": "Each eval_tag entry must be an object."}
                    )
                entry_config_ids.append((entry, None))
                continue
            raw_id = entry.get("custom_eval_config_id")
            try:
                config_id = _parse_eval_tag_config_id(raw_id)
            except serializers.ValidationError:
                if eval_tags_sent:
                    raise
                entry_config_ids.append((entry, None))
                continue
            if config_id is not None:
                referenced_ids.add(config_id)
            entry_config_ids.append((entry, config_id))

        if not referenced_ids:
            return validated

        target_project = validated.get("project")
        target_project_id: uuid.UUID | None = None
        if isinstance(target_project, Project):
            target_project_id = target_project.id
        elif instance is not None:
            target_project_id = instance.project_id

        if target_project_id is None:
            raise serializers.ValidationError({"eval_tags": _EVAL_TAG_SCOPE_ERROR})

        active_in_target: set[uuid.UUID] = set(
            CustomEvalConfig.all_objects.using("default")
            .filter(
                id__in=referenced_ids,
                project_id=target_project_id,
                deleted=False,
            )
            .values_list("id", flat=True)
        )
        missing_ids = referenced_ids - active_in_target
        if not missing_ids:
            return validated

        # Stored tags pointing at an own-project config that was deleted later
        # are pruned so edits and project moves still succeed; newly sent
        # deleted or out-of-project tags remain rejected.
        prunable_deleted_ids: set[uuid.UUID] = set()
        if instance is not None:
            stored_ids = _stored_eval_tag_config_ids(instance.eval_tags)
            carried_missing = missing_ids & stored_ids
            if carried_missing:
                prunable_deleted_ids = set(
                    CustomEvalConfig.all_objects.using("default")
                    .filter(
                        id__in=carried_missing,
                        project_id=instance.project_id,
                        deleted=True,
                    )
                    .values_list("id", flat=True)
                )

        if missing_ids - prunable_deleted_ids:
            raise serializers.ValidationError({"eval_tags": _EVAL_TAG_SCOPE_ERROR})

        if prunable_deleted_ids:
            validated["eval_tags"] = [
                entry
                for entry, config_id in entry_config_ids
                if config_id not in prunable_deleted_ids
            ]
        return validated


class ProjectVersionRunsQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    filters = filter_list_query_param_field(required=False, default=list)
    sort_params = MetricSortParamListQueryParamField(required=False, default=list)
    page_number = serializers.IntegerField(required=False, default=0, min_value=0)
    page_size = serializers.IntegerField(
        required=False, default=30, min_value=1, max_value=500
    )
