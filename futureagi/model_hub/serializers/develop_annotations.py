import uuid
from collections import defaultdict
from collections.abc import Mapping

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from accounts.models import User
from accounts.utils import get_request_organization
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.utils.base_model import workspace_scope_q
from tfc.utils.base_viewset import no_workspace_q
from tracer.models.project import Project
from tracer.serializers.filters import StrictInputSerializer


class AnnotationTaskListQuerySerializer(StrictInputSerializer):
    page = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(required=False, min_value=1, max_value=500)
    predictive_journey = serializers.UUIDField(required=False)


class AnnotateRowQuerySerializer(StrictInputSerializer):
    row_order = serializers.IntegerField(min_value=0)


class AnnotationLabelsListQuerySerializer(StrictInputSerializer):
    page = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(required=False, min_value=1, max_value=500)
    dataset = serializers.UUIDField(required=False)
    project_id = serializers.UUIDField(required=False)
    type = serializers.ChoiceField(
        choices=[choice.value for choice in AnnotationTypeChoices],
        required=False,
    )
    search = serializers.CharField(required=False, allow_blank=True)
    include_usage_count = serializers.BooleanField(required=False, default=False)
    include_archived = serializers.BooleanField(required=False, default=False)
    archived = serializers.BooleanField(required=False)


class BulkDestroyAnnotationsRequestSerializer(StrictInputSerializer):
    annotation_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
    )


class AnnotationLabelValueUpdateSerializer(StrictInputSerializer):
    row_id = serializers.UUIDField()
    label_id = serializers.UUIDField()
    value = serializers.JSONField()
    description = serializers.CharField(required=False, allow_blank=True, default="")
    column_id = serializers.UUIDField()
    time_taken = serializers.FloatField(required=False, allow_null=True)


class AnnotationResponseFieldUpdateSerializer(StrictInputSerializer):
    row_id = serializers.UUIDField()
    column_id = serializers.UUIDField()
    value = serializers.JSONField()


class UpdateAnnotationCellsRequestSerializer(StrictInputSerializer):
    label_values = AnnotationLabelValueUpdateSerializer(
        many=True, required=False, default=list
    )
    response_field_values = AnnotationResponseFieldUpdateSerializer(
        many=True, required=False, default=list
    )

    def validate(self, attrs):
        if not attrs.get("label_values") and not attrs.get("response_field_values"):
            raise serializers.ValidationError(
                "label_values or response_field_values is required."
            )
        return attrs


class ResetAnnotationsRequestSerializer(StrictInputSerializer):
    row_id = serializers.UUIDField()


class PreviewAnnotationsRequestSerializer(StrictInputSerializer):
    dataset_id = serializers.UUIDField()
    static_column = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )
    response_column = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )

    def validate(self, attrs):
        if not attrs.get("static_column") and not attrs.get("response_column"):
            raise serializers.ValidationError(
                "static_column or response_column is required."
            )
        return attrs


class AnnotationActionMessageResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class AnnotationActionMessageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = AnnotationActionMessageResultSerializer()


class BulkDestroyAnnotationsResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    deleted_count = serializers.IntegerField()
    errors = serializers.ListField(
        child=serializers.CharField(),
        required=False,
    )


class BulkDestroyAnnotationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = BulkDestroyAnnotationsResultSerializer()


class PreviewAnnotationFieldSerializer(serializers.Serializer):
    column_id = serializers.UUIDField()
    column_name = serializers.CharField()
    data_type = serializers.CharField()
    value = serializers.JSONField(allow_null=True)


class PreviewAnnotationDataSerializer(serializers.Serializer):
    static_fields = PreviewAnnotationFieldSerializer(many=True)
    response_fields = PreviewAnnotationFieldSerializer(many=True)


class PreviewAnnotationsResultSerializer(serializers.Serializer):
    row_id = serializers.UUIDField()
    row_number = serializers.IntegerField()
    preview_data = PreviewAnnotationDataSerializer()


class PreviewAnnotationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = PreviewAnnotationsResultSerializer()


class AnnotationsLabelsSerializer(serializers.ModelSerializer):
    project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.all(), many=False, required=False
    )
    trace_annotations_count = serializers.IntegerField(read_only=True, required=False)
    annotation_count = serializers.IntegerField(read_only=True, required=False)
    archived = serializers.BooleanField(source="deleted", read_only=True)

    class Meta:
        model = AnnotationsLabels
        fields = [
            "id",
            "name",
            "type",
            "organization",
            "settings",
            "project",
            "description",
            "allow_notes",
            "created_at",
            "trace_annotations_count",
            "annotation_count",
            "archived",
        ]
        read_only_fields = ["organization"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return
        scoped_projects = self._scoped_projects_queryset()
        project_field = self.fields.get("project")
        if scoped_projects is not None and isinstance(
            project_field, serializers.PrimaryKeyRelatedField
        ):
            project_field.queryset = scoped_projects

    def _scoped_projects_queryset(self):
        request = self.context.get("request")
        if request is None:
            return None
        user = getattr(request, "user", None)
        has_org = getattr(request, "organization", None) is not None
        if not has_org and not getattr(user, "is_authenticated", False):
            return Project.objects.none()
        organization = get_request_organization(request)
        if organization is None:
            return Project.objects.none()
        workspace = getattr(request, "workspace", None)
        workspace_q = (
            no_workspace_q(request)
            if workspace is None
            else workspace_scope_q(Project, workspace)
        )
        return Project.no_workspace_objects.filter(
            workspace_q,
            organization=organization,
            deleted=False,
        )

    def validate(self, attrs):
        """Ensure `name` is unique within the same project and type.

        A label with the same `name` (case-insensitive) and `type` cannot
        coexist inside the same `project`. If `project` is `None` we still
        enforce uniqueness across global labels (projectless).
        """

        # Label type determines the stored Score contract.  Both supported
        # editors already treat it as immutable after creation; reject a
        # crafted API update here as well so existing annotations cannot be
        # reinterpreted under a different schema.
        if (
            self.instance is not None
            and "type" in attrs
            and attrs["type"] != self.instance.type
        ):
            raise serializers.ValidationError(
                {"type": "Annotation label type cannot be changed."}
            )

        # Fetch the incoming / existing values.
        name = attrs.get("name", getattr(self.instance, "name", None))
        label_type = attrs.get("type", getattr(self.instance, "type", None))
        project = attrs.get("project", getattr(self.instance, "project", None))

        if self.instance is None or "settings" in attrs:
            settings_value = attrs.get(
                "settings",
                {} if self.instance is None else getattr(self.instance, "settings", {}),
            )
            # Older labels can be stored without settings. An edit that sends
            # them back as they are must not be refused; one that empties
            # stored settings still is.
            stays_empty = (
                self.instance is not None
                and settings_value == {}
                and not self.instance.settings
            )
            try:
                AnnotationsLabels(
                    type=label_type,
                    settings=settings_value,
                ).validate_settings(require_non_empty=not stays_empty)
            except DjangoValidationError as exc:
                raise serializers.ValidationError({"settings": exc.messages}) from exc

        organization = attrs.get("organization")

        # Attempt to fetch organisation from request context if not supplied
        # directly (typical in API usage).
        if organization is None and "request" in self.context:
            organization = get_request_organization(self.context["request"])

        # Build the queryset to check for duplicates.
        duplicate_qs = AnnotationsLabels.objects.filter(
            name__iexact=name,
            type=label_type,
            deleted=False,
        )

        # We only want to enforce uniqueness within the *same* organisation. If
        # we cannot confidently determine the organisation (e.g. serializer used
        # outside the request cycle) we skip this validation to avoid false
        # positives.
        if organization is not None:
            duplicate_qs = duplicate_qs.filter(organization=organization)

            # Projects: either match the specific project, or look for projectless labels.
            if project is None:
                duplicate_qs = duplicate_qs.filter(project__isnull=True)
            else:
                duplicate_qs = duplicate_qs.filter(project=project)

            # Exclude the current instance during updates
            if self.instance is not None:
                duplicate_qs = duplicate_qs.exclude(pk=self.instance.pk)

            if duplicate_qs.exists():
                raise serializers.ValidationError(
                    "A label with this name and type already exists in the selected project."
                )

        return attrs


class AnnotationLabelRestoreResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = AnnotationsLabelsSerializer()


class AnnotationLabelCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = AnnotationsLabelsSerializer()


class AnnotationsSerializer(serializers.ModelSerializer):
    assigned_users = serializers.SerializerMethodField()
    summary = serializers.SerializerMethodField()
    label_requirements = serializers.SerializerMethodField()
    lowest_unfinished_row = serializers.SerializerMethodField()
    labels = serializers.SerializerMethodField()

    class Meta:
        model = Annotations
        fields = [
            "id",
            "name",
            "assigned_users",
            "organization",
            "labels",
            "columns",
            "static_fields",
            "response_fields",
            "dataset",
            "summary",
            "created_at",
            "responses",
            "lowest_unfinished_row",
            "label_requirements",
        ]
        read_only_fields = ["organization"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return

        scoped_datasets = self._scoped_datasets_queryset()
        dataset_field = self.fields.get("dataset")
        if scoped_datasets is not None and isinstance(
            dataset_field, serializers.PrimaryKeyRelatedField
        ):
            dataset_field.queryset = scoped_datasets

        columns_field = self.fields.get("columns")
        if isinstance(columns_field, serializers.ManyRelatedField):
            child_relation = columns_field.child_relation
            if isinstance(child_relation, serializers.PrimaryKeyRelatedField):
                child_relation.queryset = self._scoped_columns_queryset(scoped_datasets)

    def _scoped_datasets_queryset(self):
        view = self.context.get("view")
        if view is not None and hasattr(view, "_scoped_datasets"):
            return view._scoped_datasets()

        request = self.context.get("request")
        if request is None:
            return None

        user = getattr(request, "user", None)
        has_org = getattr(request, "organization", None) is not None
        if not has_org and not getattr(user, "is_authenticated", False):
            return Dataset.objects.none()

        organization = get_request_organization(request)
        if organization is None:
            return Dataset.objects.none()

        workspace = getattr(request, "workspace", None)
        workspace_q = (
            no_workspace_q(request)
            if workspace is None
            else workspace_scope_q(Dataset, workspace)
        )
        return Dataset.objects.filter(
            workspace_q,
            organization=organization,
            deleted=False,
        )

    def _target_dataset_id(self):
        initial_data = getattr(self, "initial_data", None)
        if isinstance(initial_data, Mapping) and "dataset" in initial_data:
            raw_dataset = initial_data.get("dataset")
            if isinstance(raw_dataset, Dataset):
                return raw_dataset.pk
            if raw_dataset in (None, ""):
                return None
            try:
                return uuid.UUID(str(raw_dataset))
            except (TypeError, ValueError):
                return None

        if isinstance(self.instance, Annotations):
            return self.instance.dataset_id
        return None

    def _scoped_columns_queryset(self, scoped_datasets):
        target_dataset_id = self._target_dataset_id()
        if target_dataset_id is None:
            return Column.objects.none()

        queryset = Column.objects.filter(
            dataset_id=target_dataset_id,
            deleted=False,
        )
        if scoped_datasets is not None:
            queryset = queryset.filter(dataset__in=scoped_datasets)
        return queryset

    def create(self, validated_data):
        labels = self.initial_data.get("labels", [])
        instance = super().create(validated_data)
        if labels:
            instance.labels.set(AnnotationsLabels.objects.filter(id__in=labels))
        return instance

    def update(self, instance, validated_data):
        labels = self.initial_data.get("labels", None)
        instance = super().update(instance, validated_data)
        if labels is not None:
            instance.labels.set(AnnotationsLabels.objects.filter(id__in=labels))
        return instance

    def get_labels(self, obj):
        labels = list(obj.labels.all().values("id", "name"))
        return [{"id": label["id"], "name": label["name"]} for label in labels]

    def preload_cells(self, obj, rows, labels, require_user_id=True):
        source_ids = [f"{obj.id}-sourceid-{label.id}" for label in labels]

        qs = Cell.objects.filter(
            dataset=obj.dataset,
            deleted=False,
            row__in=rows,
            column__source_id__in=source_ids,
            value__regex=r"^(?!\s*$).+",
        )

        if require_user_id:
            qs = qs.filter(feedback_info__annotation__has_key="user_id")

        return qs.select_related("row", "column")

    def get_lowest_unfinished_row(self, obj):
        current_user = self.context["request"].user
        rows = Row.objects.filter(dataset=obj.dataset, deleted=False).order_by("order")
        all_labels = list(obj.labels.all())
        cells_qs = self.preload_cells(obj, rows, all_labels, require_user_id=False)

        # Map from (row_id, label_id) to list of cells
        cells_map = defaultdict(list)
        for cell in list(cells_qs):
            source_id = cell.column.source_id
            prefix = f"{obj.id}-sourceid-"
            if source_id.startswith(prefix):
                label_id = source_id[len(prefix) :]
                # label_id = cell.column.source_id.split('-')[-1]
                cells_map[(cell.row_id, label_id)].append(cell)

        for row in list(rows):
            for label in all_labels:
                key = (row.id, str(label.id))
                related_cells = cells_map.get(key, [])

                user_has_completed = any(
                    cell.feedback_info.get("annotation", {}).get("user_id")
                    == str(current_user.id)
                    for cell in related_cells
                )

                if not user_has_completed:
                    total_cells = sum(
                        "user_id" in cell.feedback_info.get("annotation", {})
                        for cell in related_cells
                    )
                    if total_cells < obj.responses:
                        return row.order

        return rows.first().order if rows else None

    def get_assigned_users(self, obj):
        if isinstance(obj, dict):
            assigned_users = obj.get("assigned_users", [])
        else:
            assigned_users = obj.assigned_users.all()

        return (
            [
                {"id": user.id, "name": user.name, "email": user.email}
                for user in assigned_users
            ]
            if assigned_users
            else []
        )

    def get_summary(self, obj):
        if not isinstance(obj, Annotations):
            return {"completed": 0, "total": 0}

        labels = list(obj.labels.all())
        rows = list(Row.objects.filter(dataset=obj.dataset, deleted=False))
        total_rows = len(rows)

        if not rows or not labels:
            return {"completed": 0, "total": total_rows}

        if obj.summary is None:
            obj.summary = {}

        if "label_requirements" not in obj.summary:
            obj.summary["label_requirements"] = {}
            obj.save()

        cells_qs = self.preload_cells(obj, rows, labels, require_user_id=True)

        # Precompute
        row_label_counts = defaultdict(lambda: defaultdict(int))
        user_row_label_counts = defaultdict(lambda: defaultdict(int))

        user_id = str(self.context["request"].user.id)
        prefix = f"{obj.id}-sourceid-"

        for cell in cells_qs:
            source_id = cell.column.source_id
            if not source_id.startswith(prefix):
                continue
            label_id = source_id[len(prefix) :]
            row_label_counts[cell.row_id][label_id] += 1

            if cell.feedback_info.get("annotation", {}).get("user_id") == user_id:
                user_row_label_counts[cell.row_id][label_id] += 1

        # Precompute "auto-complete" labels
        auto_complete_labels = {
            str(lid)
            for lid, required in obj.summary["label_requirements"].items()
            if not required
        }

        # Counters
        user_completed_rows = 0
        completed_rows = 0

        for row in rows:
            row_counts = row_label_counts.get(row.id, {})
            user_row_counts = user_row_label_counts.get(row.id, {})

            # --- User-specific completion ---
            if all(user_row_counts.get(str(label.id), 0) > 0 for label in labels):
                user_completed_rows += 1

            # --- Global completion ---
            if all(
                str(label.id) in auto_complete_labels
                or row_counts.get(str(label.id), 0) >= obj.responses
                for label in labels
            ):
                completed_rows += 1

        if obj.lowest_unfinished_row != completed_rows:
            obj.lowest_unfinished_row = completed_rows
            obj.save(update_fields=["lowest_unfinished_row"])

        return {
            "completed": user_completed_rows,
            "total": total_rows,
        }

    def get_label_requirements(self, obj):
        if isinstance(obj.summary, dict):
            return obj.summary.get("label_requirements", {})
        return {}


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        ref_name = "DevelopAnnotationsUser"
        fields = ["id", "email", "name", "organization_role", "is_active", "is_staff"]


class AnnotationSummaryHeaderSerializer(serializers.Serializer):
    dataset_coverage = serializers.FloatField(required=False, allow_null=True)
    completion_eta = serializers.FloatField(required=False, allow_null=True)
    overall_agreement = serializers.FloatField(required=False, allow_null=True)


class AnnotationSummaryResultSerializer(serializers.Serializer):
    labels = serializers.ListField(child=serializers.JSONField(), default=list)
    annotators = serializers.ListField(child=serializers.JSONField(), default=list)
    header = AnnotationSummaryHeaderSerializer(required=False)


class AnnotationSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = AnnotationSummaryResultSerializer()


class AnnotationProjectVersionMapperSerializer(serializers.ModelSerializer):
    class Meta:
        model = Annotations
        fields = ["id", "name", "organization", "labels", "created_at"]
        read_only_fields = ["organization"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return
        labels_field = self.fields.get("labels")
        if not isinstance(labels_field, serializers.ManyRelatedField):
            return
        child_relation = labels_field.child_relation
        if not isinstance(child_relation, serializers.PrimaryKeyRelatedField):
            return
        request = self.context.get("request")
        if request is None:
            return
        user = getattr(request, "user", None)
        has_org = getattr(request, "organization", None) is not None
        if not has_org and not getattr(user, "is_authenticated", False):
            child_relation.queryset = AnnotationsLabels.objects.none()
            return
        organization = get_request_organization(request)
        if organization is None:
            child_relation.queryset = AnnotationsLabels.objects.none()
            return
        workspace = getattr(request, "workspace", None)
        workspace_q = (
            no_workspace_q(request)
            if workspace is None
            else workspace_scope_q(AnnotationsLabels, workspace)
        )
        child_relation.queryset = AnnotationsLabels.no_workspace_objects.filter(
            workspace_q,
            organization=organization,
            deleted=False,
        )
