from django.db.models import Q
from rest_framework import serializers

from tracer.models.project import Project
from tracer.models.trace_session import TraceSession
from tracer.serializers.cursor_pagination import (
    CURSOR_HELP_TEXT,
    validate_cursor_exclusivity,
)
from tracer.serializers.filters import (
    BOUNDED_PAGE_NUMBER_HELP_TEXT,
    JsonObjectField,
    ObserveGraphDataRequestSerializer,
    SortParamListQueryParamField,
    StrictInputSerializer,
    json_object_query_param_field,
    session_bounded_filter_list_field,
    session_bounded_filter_list_query_param_field,
    session_filter_list_query_param_field,
)
from tracer.serializers.trace import (
    JSONOrCommaSeparatedStringListField,
    validate_attribute_keys,
)
from tracer.serializers.usage_coverage import (
    CaptureCoverageSerializer,
    CostCoverageSerializer,
)


class TraceSessionSerializer(serializers.ModelSerializer):
    project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.all(), many=False
    )

    class Meta:
        model = TraceSession
        fields = ["id", "project", "bookmarked", "name", "created_at"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if not request:
            return

        organization = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        if not organization:
            return

        scope = Q(organization=organization)
        workspace = getattr(request, "workspace", None)
        if workspace:
            if getattr(workspace, "is_default", False):
                scope &= (
                    Q(workspace=workspace)
                    | Q(
                        workspace__is_default=True,
                        workspace__organization=organization,
                    )
                    | Q(workspace__isnull=True)
                )
            else:
                scope &= Q(workspace=workspace)

        project_manager = getattr(Project, "no_workspace_objects", Project.objects)
        self.fields["project"].queryset = project_manager.filter(
            scope,
            deleted=False,
        )


class TraceSessionFilterValuesQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField(required=True)
    column = serializers.ChoiceField(
        choices=["session_id", "user_id", "first_message", "last_message"]
    )
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=512,
    )
    page = serializers.IntegerField(required=False, default=0, min_value=0)
    page_size = serializers.IntegerField(
        required=False, default=50, min_value=1, max_value=500
    )

    def validate_search(self, value):
        """A search is plain text: no control characters, at most 512 bytes."""
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise serializers.ValidationError(
                "Attribute search contains control characters"
            )
        try:
            encoded = value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise serializers.ValidationError(
                "Attribute search must be valid UTF-8"
            ) from exc
        if len(encoded) > 512:
            raise serializers.ValidationError("Attribute search is too long")
        return value


class TraceSessionListQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField(required=False)
    user_id = serializers.CharField(required=False, allow_blank=True)
    bookmarked = serializers.BooleanField(required=False, allow_null=True)
    filters = session_bounded_filter_list_query_param_field(
        required=False, default=list
    )
    sort_params = SortParamListQueryParamField(required=False, default=list)
    page_number = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text=BOUNDED_PAGE_NUMBER_HELP_TEXT,
    )
    page_size = serializers.IntegerField(
        required=False, default=30, min_value=1, max_value=500
    )
    cursor = serializers.CharField(
        required=False, allow_blank=False, max_length=4096, help_text=CURSOR_HELP_TEXT
    )
    cursor_mode = serializers.BooleanField(required=False, default=False)
    interval = serializers.CharField(required=False, allow_blank=True)
    allow_sampled = serializers.BooleanField(
        required=False,
        help_text=(
            "Omit for backward-compatible complete bounded pages, which may "
            "label total_rows as a lower bound. Send false to require an exact "
            "total, or true to opt in explicitly to lower-bound totals."
        ),
    )
    attribute_keys = JSONOrCommaSeparatedStringListField(
        required=False,
        help_text=(
            "JSON-encoded list of custom attribute keys to hydrate. A key no "
            "root span of a session carries resolves to its latest live member "
            "span value by (start_time, span_id)."
        ),
    )

    def validate(self, attrs):
        from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
            SessionPage,
        )

        attrs = super().validate(attrs)
        attrs["attribute_keys"] = validate_attribute_keys(attrs.get("attribute_keys"))
        if any(
            not SessionPage.is_sortable_column(item.get("column_id"))
            for item in attrs.get("sort_params") or []
        ):
            raise serializers.ValidationError(
                {"sort_params": "Sessions can't be sorted by this column."}
            )
        return validate_cursor_exclusivity(self, attrs, page_field="page_number")


class TraceSessionExportQuerySerializer(TraceSessionListQuerySerializer):
    project_id = serializers.UUIDField()


class SessionNavigationContextSerializer(StrictInputSerializer):
    page_request = json_object_query_param_field(required=False)
    previous_page_request = json_object_query_param_field(required=False)
    project_id = serializers.UUIDField(allow_null=True)
    workspace_id = serializers.UUIDField()
    user_id = serializers.CharField(required=False, allow_blank=False)
    filters = session_bounded_filter_list_field()
    sort_params = SortParamListQueryParamField()
    cursor_mode = serializers.BooleanField(default=False)


class TraceSessionRetrieveQuerySerializer(StrictInputSerializer):
    navigation_context = json_object_query_param_field(required=False)
    navigation = serializers.ChoiceField(
        choices=("list", "none", "only"),
        required=False,
        default="list",
        help_text=(
            "What to say of the sessions before and after this one. 'list' "
            "adds them to the first page, 'none' leaves them out and does not "
            "look for them, 'only' returns the two and no traces."
        ),
    )
    user_id = serializers.CharField(required=False, allow_blank=True)
    filters = session_filter_list_query_param_field(required=False, default=list)
    sort_params = SortParamListQueryParamField(required=False, default=list)
    page_number = serializers.IntegerField(required=False, default=0, min_value=0)
    page_size = serializers.IntegerField(
        required=False, default=30, min_value=1, max_value=500
    )


class TraceSessionDetailResultSerializer(serializers.Serializer):
    session_metadata = JsonObjectField(
        help_text=(
            "The facts of the session as a whole. With 'navigation=none' the first "
            "page also has 'total_evals': how many eval results the whole session "
            "has, those of its single traces not counted, or null when they could "
            "not be counted."
        )
    )
    cost_coverage = CostCoverageSerializer(required=False)
    capture_coverage = CaptureCoverageSerializer(required=False)
    response = serializers.ListField(child=JsonObjectField())
    next = serializers.BooleanField()


class TraceSessionDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TraceSessionDetailResultSerializer()


class TraceSessionGraphDataRequestSerializer(ObserveGraphDataRequestSerializer):
    filters = session_bounded_filter_list_field(required=False, default=list)
    # The session list's own ``topic`` (serializers/topics_assignments.py).
    topic = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        help_text=(
            "A topic from Insights › Topics as <lens>:<topic id>: the chart is of "
            "the sessions the session list shows for that topic."
        ),
    )
