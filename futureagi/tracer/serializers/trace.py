import json
from collections.abc import Iterable
from datetime import date, datetime

from rest_framework import serializers

from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.serializer_fields import JSON_VALUE_SCHEMA, JsonValueField
from tracer.models.custom_eval_config import EvalOutputType
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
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
    bounded_filter_list_query_param_field,
    filter_list_query_param_field,
    parse_filter_list_payload,
)
from tracer.serializers.project import validate_project_move
from tracer.serializers.usage_coverage import (
    CaptureCoverageSerializer,
    CostCoverageSerializer,
)
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
from tracer.services.simulation_visibility import (
    SIMULATION_FILTER_CHOICES,
    SIMULATION_FILTER_EXCLUDE,
)
from tracer.services.trace_source_navigation import is_span_id
from tracer.services.user_attribute_contract import unsupported_user_attribute_keys
from tracer.services.user_filter_capabilities import validate_users_filter_capabilities
from tracer.utils.filter_operators import load_filter_contract
from tracer.utils.request_authority import project_queryset_for_request
from tracer.utils.skill_files_read import (
    RESERVED_KEY_MESSAGE,
    reserved_keys,
    reserved_value_key,
)

_ATTRIBUTE_KEY_LIMITS = load_filter_contract()["limits"]["attributeKeys"]
MAX_ATTRIBUTE_KEYS = int(_ATTRIBUTE_KEY_LIMITS["maxKeys"])
MAX_ATTRIBUTE_KEY_CHARS = int(_ATTRIBUTE_KEY_LIMITS["maxKeyChars"])
MAX_ATTRIBUTE_KEY_BYTES = int(_ATTRIBUTE_KEY_LIMITS["totalMaxUtf8Bytes"])


def _refuse_attribute_keys_over_budget(keys: tuple[str, ...]) -> None:
    """Reject attribute_keys exceeding the shared list-query contract budget."""
    if len(keys) > MAX_ATTRIBUTE_KEYS or any(
        len(key) > MAX_ATTRIBUTE_KEY_CHARS for key in keys
    ):
        raise serializers.ValidationError(
            {
                "attribute_keys": (
                    f"Request at most {MAX_ATTRIBUTE_KEYS} attribute keys "
                    f"({MAX_ATTRIBUTE_KEY_CHARS} chars each)."
                )
            },
            code=ApiErrorCode.ATTRIBUTE_KEYS_OVER_BUDGET.value,
        )
    if sum(len(key.encode("utf-8")) for key in keys) > MAX_ATTRIBUTE_KEY_BYTES:
        raise serializers.ValidationError(
            {
                "attribute_keys": (
                    "Combined attribute keys must be at most "
                    f"{MAX_ATTRIBUTE_KEY_BYTES} UTF-8 bytes."
                )
            },
            code=ApiErrorCode.ATTRIBUTE_KEYS_OVER_BUDGET.value,
        )


def _refuse_reserved_attribute_keys(keys: Iterable[str]) -> None:
    """Skill file-read evidence is never served under a requested column."""
    if reserved_keys(keys):
        raise serializers.ValidationError({"attribute_keys": RESERVED_KEY_MESSAGE})


def validate_attribute_keys(keys: Iterable[str] | None) -> list[str]:
    """De-duplicate requested attribute keys and refuse an over-budget or
    reserved list."""
    attribute_keys = tuple(dict.fromkeys(keys or ()))
    _refuse_attribute_keys_over_budget(attribute_keys)
    _refuse_reserved_attribute_keys(attribute_keys)
    return list(attribute_keys)


class TraceSerializer(serializers.ModelSerializer):
    project = serializers.PrimaryKeyRelatedField(queryset=Project.objects.none())
    project_version = serializers.PrimaryKeyRelatedField(
        queryset=ProjectVersion.objects.none(),
        many=False,
        required=False,
        allow_null=True,
    )
    session = serializers.PrimaryKeyRelatedField(
        queryset=TraceSession.objects.none(),
        many=False,
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Trace
        fields = [
            "id",
            "project",
            "project_version",
            "name",
            "metadata",
            "input",
            "output",
            "error",
            "session",
            "external_id",
            "tags",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # With FI_SAVED_TAGS_ENABLED on, tags change only through the tags
        # endpoint, which writes the saved tags. Creation still takes them as
        # source data.
        if self.instance is not None and saved_tags_enabled():
            self.fields["tags"].read_only = True
        # References resolve only within the projects the request can read now;
        # without a request they resolve to nothing.
        projects = project_queryset_for_request(self.context.get("request"))
        self.fields["project"].queryset = projects.using("default")
        versions = ProjectVersion.no_workspace_objects.using("default")
        sessions = TraceSession.no_workspace_objects.using("default")
        self.fields["project_version"].queryset = versions.filter(project__in=projects)
        self.fields["session"].queryset = sessions.filter(project__in=projects)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = getattr(self, "instance", None)
        project = attrs.get("project") or getattr(instance, "project", None)
        project_version = attrs.get("project_version")
        if "project_version" not in attrs and instance is not None:
            project_version = instance.project_version
        session = attrs.get("session")
        if "session" not in attrs and instance is not None:
            session = instance.session

        if project_version and project and project_version.project_id != project.id:
            raise serializers.ValidationError(
                {
                    "project_version": "Project version must belong to the selected project."
                }
            )

        if session and project and session.project_id != project.id:
            raise serializers.ValidationError(
                {"session": "Session must belong to the selected project."}
            )

        validate_project_move(instance, attrs.get("project"))
        return attrs


class TraceListPaginatedResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(required=False, allow_null=True)
    previous = serializers.URLField(required=False, allow_null=True)
    results = TraceSerializer(many=True)
    total_pages = serializers.IntegerField(required=False)
    current_page = serializers.IntegerField(required=False)
    recordings_withheld = serializers.BooleanField(
        required=False,
        help_text=(
            "Present and true when the recording-visibility check could not "
            "complete and URLs were withheld from unverified rows in fail-closed "
            "strict mode. Absent on normal responses."
        ),
    )


class CommaSeparatedStringListField(serializers.Field):
    swagger_empty_input_default = ""

    def to_internal_value(self, data):
        if data in (None, ""):
            return []
        if isinstance(data, (list, tuple)):
            items = data
        else:
            items = str(data).split(",")
        return [str(item).strip() for item in items if str(item).strip()]

    def to_representation(self, value):
        return value or []


class JSONOrCommaSeparatedStringListField(CommaSeparatedStringListField):
    """Accept an exact JSON string list, retaining CSV compatibility.

    Attribute paths are user data and may themselves contain commas. New
    callers send a JSON array so those keys round-trip exactly; the historical
    comma-separated shape remains accepted for simple keys.
    """

    def to_internal_value(self, data):
        if data in (None, ""):
            return []
        if isinstance(data, str) and data.lstrip().startswith("["):
            try:
                data = json.loads(data)
            except json.JSONDecodeError as exc:
                raise serializers.ValidationError(
                    "Value must be a JSON string array."
                ) from exc
            if not isinstance(data, list):
                raise serializers.ValidationError("Value must be a JSON string array.")
            if not all(isinstance(item, str) for item in data):
                raise serializers.ValidationError(
                    "Every attribute key must be a string."
                )
        return super().to_internal_value(data)


class TraceListQuerySerializer(StrictInputSerializer):
    project_version_id = serializers.UUIDField(required=True)
    trace_ids = CommaSeparatedStringListField(required=False, default=list)
    filters = bounded_filter_list_query_param_field(required=False, default=list)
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
    allow_sampled = serializers.BooleanField(
        required=False,
        help_text=(
            "Omit for backward-compatible complete bounded pages, which may "
            "label total_rows as a lower bound. Send false to require an exact "
            "total, or true to opt in explicitly to lower-bound totals."
        ),
    )


class TraceObserveListQuerySerializer(StrictInputSerializer):
    include_skill_links = serializers.BooleanField(required=False)
    sort_params = SortParamListQueryParamField(required=False, default=list)
    project_id = serializers.UUIDField(required=False)
    project_version_id = serializers.UUIDField(required=False)
    session_id = serializers.UUIDField(required=False)
    bookmarked = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "true lists only traces bookmarked in the project, false only "
            "non-bookmarked traces; omit for all traces."
        ),
    )
    filters = bounded_filter_list_query_param_field(required=False, default=list)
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
    attribute_keys = JSONOrCommaSeparatedStringListField(
        required=False,
        help_text=(
            "JSON-encoded list of custom attribute keys to hydrate; only "
            "requested keys are returned. Each key resolves to its latest live "
            "span value by (start_time, span_id). Comma-separated simple keys "
            "remain supported."
        ),
    )
    allow_sampled = serializers.BooleanField(
        required=False,
        help_text=(
            "Omit for backward-compatible complete bounded pages, which may "
            "label total_rows as a lower bound. Send false to require an exact "
            "total. Send true to opt in explicitly to lower-bound totals and, "
            "on the first page, a clearly labelled bounded partial result when "
            "the full ordered prefix cannot be proven inside the read budget."
        ),
    )
    interval = serializers.CharField(required=False, allow_blank=True)
    simulation_filter = serializers.ChoiceField(
        choices=SIMULATION_FILTER_CHOICES,
        required=False,
        default=SIMULATION_FILTER_EXCLUDE,
        help_text=(
            "Controls visibility of marked simulated traces: 'exclude' (default) "
            "hides simulated traces from Tracing, 'only' shows only simulated "
            "traces (Simulation view), and 'include' returns both."
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        attrs["attribute_keys"] = validate_attribute_keys(attrs.get("attribute_keys"))
        if attrs.get("sort_params"):
            from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder
            from tracer.services.clickhouse.query_builders.trace_usage import (
                USAGE_COLUMNS,
            )
            from tracer.services.clickhouse.runtime_cohorts import (
                LATENCY_DESC,
                latency_cohort_token,
            )
            from tracer.services.clickhouse.v2.query_builders.observe_usage import (
                usage_column,
            )

            if attrs["sort_params"] == LATENCY_DESC:
                if (
                    not attrs.get("project_id")
                    or any(
                        attrs.get(k)
                        for k in (
                            "project_version_id",
                            "session_id",
                            "cursor",
                            "cursor_mode",
                        )
                    )
                    or parse_filter_list_payload(self.initial_data["sort_params"])
                    != LATENCY_DESC
                    or not latency_cohort_token(attrs["sort_params"], attrs["filters"])
                ):
                    raise serializers.ValidationError(
                        {
                            "sort_params": (
                                "Slowest-first ordering requires a dated Runtime cohort in one project and numbered pages."
                            )
                        }
                    )
                return validate_cursor_exclusivity(
                    self, attrs, page_field="page_number"
                )
            if (
                not attrs.get("project_id")
                or attrs.get("project_version_id")
                or attrs.get("session_id")
                or attrs.get("cursor")
                or attrs.get("cursor_mode")
                or len(attrs["sort_params"]) > len(USAGE_COLUMNS)
                or any(
                    item["column_id"] not in USAGE_COLUMNS
                    for item in attrs["sort_params"]
                )
                or any(
                    not BaseQueryBuilder.is_datetime_filter(item)
                    and not usage_column(item)
                    for item in attrs["filters"]
                )
            ):
                raise serializers.ValidationError(
                    {
                        "sort_params": "Usage sorting requires a project, numbered pages, and only date or usage filters. Clear the sort to use other filters."
                    }
                )
        return validate_cursor_exclusivity(self, attrs, page_field="page_number")


class TraceObserveListMetadataSerializer(serializers.Serializer):
    skill_links_exist = serializers.BooleanField(required=False)
    total_rows = serializers.IntegerField()
    total_rows_exact = serializers.IntegerField(required=False, allow_null=True)
    total_rows_is_lower_bound = serializers.BooleanField(required=False)
    # Set only with a ``bookmarked`` filter: True when the bookmarked-id set
    # was capped, so the list is limited to the most recent bookmarks.
    bookmark_filter_truncated = serializers.BooleanField(required=False)
    has_more = serializers.BooleanField(required=False)
    next_cursor = serializers.CharField(required=False, allow_null=True)
    next_cursor_fingerprint = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False, allow_null=True
    )
    query_complete = serializers.BooleanField(required=False)
    query_status = serializers.ChoiceField(
        choices=("complete", "degraded"), required=False
    )
    query_error_code = serializers.CharField(required=False, allow_null=True)
    query_elapsed_ms = serializers.FloatField(required=False)
    query_count = serializers.IntegerField(required=False, min_value=0)
    query_rows_returned = serializers.IntegerField(required=False, min_value=0)
    query_result_payload_bytes = serializers.IntegerField(required=False, min_value=0)
    query_applied_filter_version = serializers.ChoiceField(
        choices=("canonical-json-sha256-v1",), required=False
    )
    query_applied_filter_sha256 = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False
    )
    query_applied_filter_count = serializers.IntegerField(required=False, min_value=0)
    # Exactness is published on every successful list page, next to the
    # completeness it qualifies; see tracer.services.clickhouse.
    # list_page_contract.
    query_exact = serializers.BooleanField(required=False)
    ordering_exact = serializers.BooleanField(required=False)


class TraceSessionListMetadataSerializer(TraceObserveListMetadataSerializer):
    """Session-list page contract plus its non-exact candidate ordering source."""

    query_provenance = serializers.ChoiceField(
        choices=("spans_per_session_candidate",), required=False
    )


class TraceObserveColumnConfigSerializer(serializers.Serializer):
    """One column-config row — the asdict() shape of tracer.utils.helper.FieldConfig."""

    id = serializers.CharField()
    name = serializers.CharField()
    is_visible = serializers.BooleanField()
    group_by = serializers.CharField(required=False, allow_null=True)
    output_type = serializers.CharField(required=False, allow_null=True)
    reverse_output = serializers.BooleanField(required=False, allow_null=True)
    annotation_label_type = serializers.CharField(required=False, allow_null=True)
    # FieldConfig defaults `choices` to (None,), so serialized rows can carry
    # [None] — the child must allow null.
    choices = serializers.ListField(
        child=serializers.CharField(allow_null=True), required=False, allow_null=True
    )
    settings = JsonValueField(required=False, allow_null=True)
    choices_map = JsonValueField(required=False, allow_null=True)
    eval_template_id = serializers.CharField(required=False, allow_null=True)
    target_type = serializers.ChoiceField(
        choices=("span", "trace"), required=False, allow_null=True
    )
    annotators = JsonValueField(required=False, allow_null=True)
    source_field = serializers.CharField(required=False, allow_null=True)
    parent_eval_id = serializers.CharField(required=False, allow_null=True)
    property_id = serializers.CharField(required=False, allow_null=True)
    property_kind = serializers.CharField(required=False, allow_null=True)
    property_source = serializers.CharField(required=False, allow_null=True)
    sortable = serializers.BooleanField(required=False)


class TraceBookmarkUpdateSerializer(serializers.Serializer):
    bookmarked = serializers.BooleanField()


class TraceBookmarkQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()


class TraceBookmarkResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    project_id = serializers.UUIDField()
    bookmarked = serializers.BooleanField()


class TraceBookmarkResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TraceBookmarkResultSerializer()


class _ExtraSessionCellsMixin:
    """Validate and preserve tenant-defined table cells."""

    def to_internal_value(self, data):
        validated = super().to_internal_value(data)
        dynamic_cell = JsonValueField(allow_null=True)
        for key, value in data.items():
            if key not in self.fields:
                validated[key] = dynamic_cell.run_validation(value)
        return validated

    def to_representation(self, instance):
        representation = super().to_representation(instance)
        if isinstance(instance, dict):
            dynamic_cell = JsonValueField(allow_null=True)
            for key, value in instance.items():
                if key not in self.fields:
                    representation[key] = dynamic_cell.to_representation(value)
        return representation


def _optional_char():
    return serializers.CharField(required=False, allow_null=True, allow_blank=True)


class _TimestampCellField(serializers.CharField):
    """A timestamp cell, a string on the wire.

    List views put ClickHouse ``datetime`` values in rows as they are and the
    JSON renderer writes them as ISO 8601 text, so the response check accepts
    a ``datetime`` or ``date`` as well as a string.
    """

    @staticmethod
    def _iso(value):
        text = value.isoformat()
        return text[:-6] + "Z" if text.endswith("+00:00") else text

    def to_internal_value(self, data):
        if isinstance(data, (datetime, date)):
            data = self._iso(data)
        return super().to_internal_value(data)

    def to_representation(self, value):
        if isinstance(value, (datetime, date)):
            return self._iso(value)
        return super().to_representation(value)


def _optional_timestamp():
    return _TimestampCellField(required=False, allow_null=True, allow_blank=True)


class TraceListTableRowSerializer(_ExtraSessionCellsMixin, serializers.Serializer):
    """Typed core cells for one ``list_traces_of_session`` row.

    ClickHouse ``start_time`` values serialize without a guaranteed timezone
    suffix, so timestamp cells stay strings while tags, eval, annotation,
    metadata, and attribute columns pass through unchanged as JSON.
    """

    trace_id = _optional_char()
    project_id = _optional_char()
    trace_name = _optional_char()
    start_time = _optional_timestamp()
    created_at = _optional_timestamp()
    latency = serializers.FloatField(required=False, allow_null=True)
    status = _optional_char()
    node_type = _optional_char()
    model = _optional_char()
    provider = _optional_char()
    user_id = _optional_char()
    # The session's id; the customer's own name for the session is the
    # ``session.id`` attribute cell.
    session_id = _optional_char()
    cost = serializers.FloatField(required=False, allow_null=True)
    total_tokens = serializers.IntegerField(required=False, allow_null=True)
    prompt_tokens = serializers.IntegerField(required=False, allow_null=True)
    completion_tokens = serializers.IntegerField(required=False, allow_null=True)
    # Tags keep the shape the list returns: the stored JSON text with saved
    # tags off, and with them on a list whose items may be strings,
    # ``{name, color}`` objects or ingested numbers.
    tags = JsonValueField(required=False, allow_null=True)
    input = JsonValueField(required=False, allow_null=True)
    output = JsonValueField(required=False, allow_null=True)

    class Meta:
        swagger_schema_fields = {
            "additionalProperties": {
                **JSON_VALUE_SCHEMA,
                "x-nullable": True,
            }
        }


class TraceObserveListResultSerializer(serializers.Serializer):
    # The dynamic table must retain arbitrary eval/attribute columns. A typed,
    # page-bounded sidecar gives generators a stable coverage contract without
    # changing any existing cell type. Both identity coordinates are required:
    # org-scoped pages can contain the same trace ID in different projects.
    trace_capture_coverage = serializers.DictField(
        child=serializers.DictField(child=CaptureCoverageSerializer()),
        required=False,
        help_text=(
            "Capture coverage for returned rows only, keyed by project ID then trace ID. "
            "Omitted entries retain legacy presentation; never implies complete capture."
        ),
    )
    metadata = TraceObserveListMetadataSerializer()
    # allow_null: real rows carry null cells (cost, latency on error traces).
    table = TraceListTableRowSerializer(
        many=True,
        help_text=(
            "Observe eval bool and choice cells are counts of completed attempts; "
            "a detail eval_rollup separately selects the latest completed row per span. "
            "Rows also include an `issues` list of linked Error Feed issue summaries "
            "(cluster_id, title, severity, status, origin_span_id, symptom_span_id)."
        ),
    )
    config = TraceObserveColumnConfigSerializer(many=True)


class TraceObserveListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TraceObserveListResultSerializer()


class TraceNavigationResultSerializer(serializers.Serializer):
    next_trace_id = serializers.CharField(allow_null=True)
    previous_trace_id = serializers.CharField(allow_null=True)


class TraceNavigationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TraceNavigationResultSerializer()


class TracePropertiesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = serializers.ListField(child=serializers.CharField())


class TraceEvalNamesQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    eval_id = serializers.UUIDField(required=False)
    eval_ref = serializers.UUIDField(
        required=False,
        help_text="A CustomEvalConfig id or an EvalTemplate id.",
    )
    name = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False
    )


class TraceEvalOptionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True, allow_blank=True)
    output_type = serializers.ChoiceField(choices=EvalOutputType.choices)
    choices = serializers.ListField(child=JsonValueField(), allow_null=True)


class TraceEvalNamesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TraceEvalOptionSerializer(many=True)


class TraceSessionTableRowSerializer(_ExtraSessionCellsMixin, serializers.Serializer):
    """Typed core cells for one Observe session row.

    Session rows may also carry dynamic attribute and annotation-label columns.
    Stable API-owned cells remain typed, while dynamic attribute/annotation
    cells are validated as JSON and passed through unchanged.
    """

    # Older/synthetic session projections may expose only dynamic cells. Keep
    # the canonical identity typed when present without narrowing that existing
    # response contract.
    session_id = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    session_name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    project_id = serializers.UUIDField(required=False, allow_null=True)
    start_time = serializers.DateTimeField(required=False, allow_null=True)
    end_time = serializers.DateTimeField(required=False, allow_null=True)
    created_at = serializers.DateTimeField(required=False, allow_null=True)
    duration = serializers.FloatField(required=False, allow_null=True)
    total_cost = serializers.FloatField(required=False, allow_null=True)
    cost_coverage = CostCoverageSerializer(required=False)
    capture_coverage = CaptureCoverageSerializer(required=False)
    total_tokens = serializers.IntegerField(required=False, allow_null=True)
    total_traces_count = serializers.IntegerField(required=False, allow_null=True)
    first_message = JsonValueField(required=False, allow_null=True)
    last_message = JsonValueField(required=False, allow_null=True)
    user_id = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    user_id_type = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    user_id_hash = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )

    class Meta:
        swagger_schema_fields = {
            "additionalProperties": {
                **JSON_VALUE_SCHEMA,
                "x-nullable": True,
            }
        }


class TraceSessionListResultSerializer(TraceObserveListResultSerializer):
    metadata = TraceSessionListMetadataSerializer()
    table = TraceSessionTableRowSerializer(many=True)  # type: ignore[assignment]


class TraceSessionListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TraceSessionListResultSerializer()


class TraceListAggregatesSerializer(serializers.Serializer):
    """Trace-level aggregated cost, token, latency, and count metrics."""

    total_traces = serializers.IntegerField()
    total_cost = serializers.FloatField()
    avg_cost = serializers.FloatField()
    avg_tokens = serializers.FloatField()
    avg_latency = serializers.FloatField()


class TracePrototypeListResultSerializer(serializers.Serializer):
    """Prototype trace list wire shape (uses ``column_config``)."""

    column_config = TraceObserveColumnConfigSerializer(many=True)
    metadata = TraceObserveListMetadataSerializer()
    aggregates = TraceListAggregatesSerializer(required=False, allow_null=True)
    table = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )


class TracePrototypeListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TracePrototypeListResultSerializer()


class TraceExportQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    filters = filter_list_query_param_field(required=False, default=list)
    attribute_keys = JSONOrCommaSeparatedStringListField(
        required=False,
        help_text=(
            "JSON-encoded list of custom attribute keys to include as CSV "
            "columns. Comma-separated simple keys remain supported."
        ),
    )
    bookmarked = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "true lists only traces bookmarked in the project, false only "
            "non-bookmarked traces; omit for all traces."
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        attrs["attribute_keys"] = validate_attribute_keys(attrs.get("attribute_keys"))
        return attrs


class TraceVoiceCallListQuerySerializer(TraceExportQuerySerializer):
    bookmarked = None  # type: ignore[assignment]  # DRF: None drops the inherited field
    page = serializers.IntegerField(
        required=False,
        default=1,
        min_value=1,
        help_text=(
            "One-based numbered page. Pages whose required ordered work exceeds "
            "the finite read contract return HTTP 422 with code "
            "page_depth_exceeded; request an earlier page, use the additive "
            "continuation cursor, or narrow the time range."
        ),
    )
    page_size = serializers.IntegerField(
        required=False, default=30, min_value=1, max_value=500
    )
    remove_simulation_calls = serializers.BooleanField(required=False, default=False)
    simulation_filter = serializers.ChoiceField(
        choices=SIMULATION_FILTER_CHOICES,
        required=False,
        help_text=(
            "Controls visibility of simulated calls ('exclude', 'include', or "
            "'only'). When set, takes precedence over remove_simulation_calls."
        ),
    )
    cursor = serializers.CharField(
        required=False, allow_blank=False, max_length=4096, help_text=CURSOR_HELP_TEXT
    )
    cursor_mode = serializers.BooleanField(required=False, default=False)
    allow_sampled = serializers.BooleanField(
        required=False,
        help_text=(
            "Omit for backward-compatible complete bounded pages, which may "
            "label count as a lower bound. Send false to require an exact "
            "total. Send true to opt in explicitly to lower-bound totals and, "
            "on the first page, a clearly labelled bounded partial result when "
            "the full ordered prefix cannot be proven inside the read budget."
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        return validate_cursor_exclusivity(
            self,
            attrs,
            page_field="page",
            first_page=1,
        )


class TraceVoiceCallRowSerializer(_ExtraSessionCellsMixin, serializers.Serializer):
    """Typed core cells for one voice-call list row.

    Rows are assembled in ``TraceView._list_voice_calls_clickhouse`` from the
    provider call log plus eval, annotation, and span-attribute columns, which
    pass through unchanged as JSON.
    """

    id = _optional_char()
    trace_id = _optional_char()
    project_id = _optional_char()
    call_id = _optional_char()
    phone_number = _optional_char()
    customer_name = _optional_char()
    status = _optional_char()
    call_type = _optional_char()
    ended_reason = _optional_char()
    call_summary = _optional_char()
    started_at = _optional_timestamp()
    created_at = _optional_timestamp()
    ended_at = _optional_timestamp()
    duration_seconds = serializers.FloatField(required=False, allow_null=True)
    cost_cents = serializers.FloatField(required=False, allow_null=True)

    class Meta:
        swagger_schema_fields = {
            "additionalProperties": {
                **JSON_VALUE_SCHEMA,
                "x-nullable": True,
            }
        }


class TraceVoiceCallListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    count_is_lower_bound = serializers.BooleanField()
    total_pages = serializers.IntegerField(min_value=0)
    current_page = serializers.IntegerField(min_value=1)
    next = serializers.IntegerField(min_value=1, allow_null=True)
    previous = serializers.IntegerField(min_value=1, allow_null=True)
    results = TraceVoiceCallRowSerializer(many=True)
    config = TraceObserveColumnConfigSerializer(many=True)
    has_more = serializers.BooleanField()
    next_cursor = serializers.CharField(required=False, allow_null=True)
    next_cursor_fingerprint = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False, allow_null=True
    )
    query_complete = serializers.BooleanField()
    query_status = serializers.ChoiceField(choices=("complete", "degraded"))
    # Additive fields on an already-published envelope: optional in the
    # contract so a client generated from this branch still parses a response
    # from a backend that has not deployed it yet, matching how the same
    # decision is expressed on the other three list endpoints. The view
    # publishes all three on every successful page.
    query_exact = serializers.BooleanField(required=False)
    ordering_exact = serializers.BooleanField(required=False)
    query_error_code = serializers.CharField(required=False)
    query_count = serializers.IntegerField(required=False, min_value=0)
    query_applied_filter_version = serializers.ChoiceField(
        choices=("canonical-json-sha256-v1",), required=False
    )
    query_applied_filter_sha256 = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False
    )
    query_applied_filter_count = serializers.IntegerField(required=False, min_value=0)
    # Only with a ``topic``: the topic the calls are narrowed to, as
    # ``metadata.topic_filter`` (tracer.serializers.topics_assignments).
    metadata = JsonObjectField(required=False)


_DETAIL_PROJECT_ID_HELP = (
    "Project the detail was opened from. The same id can exist in several "
    "projects; when supplied, only that project's copy is read."
)


_RUN_SCOPE_HELP = (
    "A run the caller can read; opens the hidden simulation project of that "
    "run's agent."
)

RUN_SCOPE_KEYS = frozenset({"test_execution_id", "call_execution_id"})


class RunScopeQueryMixin(serializers.Serializer):
    """The two optional run parameters of the by-id reads.

    It subclasses ``Serializer`` because DRF collects declared fields only from
    bases that carry them; a plain mixin would drop both fields.
    """

    test_execution_id = serializers.UUIDField(required=False, help_text=_RUN_SCOPE_HELP)
    call_execution_id = serializers.UUIDField(required=False, help_text=_RUN_SCOPE_HELP)

    @staticmethod
    def reject_both(attrs):
        if RUN_SCOPE_KEYS <= attrs.keys():
            raise serializers.ValidationError(
                {
                    "call_execution_id": (
                        "Send test_execution_id or call_execution_id, not both."
                    )
                }
            )


class TraceDetailQuerySerializer(RunScopeQueryMixin):
    """Optional project pin and run for the trace-detail identity.

    Not strict: trace detail read no query params before the pin, so callers'
    extra params (DRF's ``?format=json`` included) keep being ignored. The run
    parameters are declared, so a malformed value or both at once is a 400.
    """

    project_id = serializers.UUIDField(
        required=False, help_text=_DETAIL_PROJECT_ID_HELP
    )
    cluster_id = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=128,
        help_text=(
            "Optional Error Feed issue cluster ID to focus causal key-path "
            "annotations when a trace has multiple linked issues."
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        self.reject_both(attrs)
        return attrs


class TraceVoiceCallDetailQuerySerializer(RunScopeQueryMixin, StrictInputSerializer):
    """Strict compatibility contract for the voice-call detail identity."""

    trace_id = serializers.UUIDField(
        required=False,
        help_text="Voice-call trace UUID. Supply this or the legacy traceId alias.",
    )
    traceId = serializers.UUIDField(  # noqa: N815 - public compatibility alias
        required=False,
        help_text="Legacy alias for trace_id; when both are supplied they must match.",
    )
    project_id = serializers.UUIDField(
        required=False, help_text=_DETAIL_PROJECT_ID_HELP
    )

    expected_span_id = serializers.CharField(
        required=False,
        max_length=255,
        trim_whitespace=False,
        help_text=(
            "Optional evaluated span. Requires project_id; the response is "
            "409 unless this read proves the span belongs to the call's "
            "single conversation root."
        ),
    )

    def validate_expected_span_id(self, value):
        if not is_span_id(value):
            raise serializers.ValidationError("Invalid span identifier.")
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        self.reject_both(attrs)
        if "expected_span_id" in attrs and (
            "project_id" not in attrs
            or "test_execution_id" in attrs
            or "call_execution_id" in attrs
        ):
            raise serializers.ValidationError(
                {
                    "expected_span_id": "Requires an Observe project_id without run scope."
                }
            )
        trace_id = attrs.get("trace_id")
        legacy_trace_id = attrs.get("traceId")
        if trace_id is None and legacy_trace_id is None:
            raise serializers.ValidationError(
                {"trace_id": "Supply trace_id or the legacy traceId alias."}
            )
        if (
            trace_id is not None
            and legacy_trace_id is not None
            and trace_id != legacy_trace_id
        ):
            raise serializers.ValidationError(
                {"traceId": "traceId must match trace_id when both are supplied."}
            )
        attrs["trace_id"] = trace_id or legacy_trace_id
        attrs.pop("traceId", None)
        return attrs


class EvalRollupSpanSerializer(serializers.Serializer):
    """One selected eval row for a physical span in a detail rollup."""

    span_id = serializers.CharField()
    span_name = serializers.CharField(required=False, allow_blank=True)
    value = JsonValueField(required=False, allow_null=True)
    explanation = serializers.CharField(required=False, allow_null=True)
    error = serializers.BooleanField(required=False)
    status = serializers.CharField(required=False, allow_null=True)
    eval_config_id = serializers.CharField(required=False, allow_blank=True)


class EvalRollupEvalSerializer(serializers.Serializer):
    eval_config_id = serializers.CharField()
    eval_name = serializers.CharField()
    output_type = serializers.CharField(required=False, allow_null=True)
    template_type = serializers.CharField(required=False, allow_null=True)
    target_type = serializers.ChoiceField(
        choices=("span", "trace"), required=False, allow_null=True
    )
    choices_map = JsonValueField(required=False, allow_null=True)
    aggregate = JsonValueField()
    spans = EvalRollupSpanSerializer(many=True)
    error = serializers.BooleanField(required=False)


class EvalRollupSerializer(serializers.Serializer):
    """Additive detail view shared by trace and voice-call responses."""

    scope = serializers.ChoiceField(choices=("trace", "span"))
    evals = EvalRollupEvalSerializer(many=True)
    error = serializers.BooleanField(required=False)


class VoiceEvalRollupSerializer(EvalRollupSerializer):
    # Inline only the wrapper: drf-yasg puts allow_null on the definition, not
    # the reference. Sharing that nullable definition would also make the
    # non-null trace rollup nullable depending on schema traversal order.
    class Meta:
        ref_name = None


class TraceVoiceCallDetailResultSerializer(serializers.Serializer):
    """Stable voice-call detail shape shared by every provider adapter.

    Provider payloads are normalized by ``ObservabilityService`` before this
    response is built.  Keep the normalized fields explicit here: documenting
    the whole result as an arbitrary JSON object made generated clients unable
    to distinguish a valid detail response from any other object.
    """

    id = serializers.CharField()
    trace_id = serializers.CharField()
    project_id = serializers.CharField()
    provider_call_id = serializers.CharField(allow_null=True)

    phone_number = serializers.CharField(required=False, allow_null=True)
    customer_name = serializers.CharField(required=False, allow_null=True)
    call_id = serializers.CharField(required=False, allow_null=True)
    status = serializers.CharField(required=False, allow_null=True)
    started_at = serializers.CharField(required=False, allow_null=True)
    ended_at = serializers.CharField(required=False, allow_null=True)
    created_at = serializers.CharField(required=False, allow_null=True)
    duration_seconds = serializers.IntegerField(required=False, allow_null=True)
    # Provider adapters preserve an explicit empty string when the provider
    # supplied the field but no recording/summary was available.  That is a
    # valid normalized voice-detail value, not response-contract drift.
    recording_url = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    stereo_recording_url = serializers.CharField(required=False, allow_null=True)
    cost_cents = serializers.FloatField(required=False, allow_null=True)
    cost_breakdown = JsonObjectField(required=False, allow_null=True)
    error_message = serializers.CharField(required=False, allow_null=True)
    call_summary = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    ended_reason = serializers.CharField(required=False, allow_null=True)
    overall_score = serializers.FloatField(required=False, allow_null=True)
    response_time_ms = serializers.FloatField(required=False, allow_null=True)
    response_time_seconds = serializers.FloatField(required=False, allow_null=True)
    assistant_id = serializers.CharField(required=False, allow_null=True)
    assistant_phone_number = serializers.CharField(required=False, allow_null=True)
    call_type = serializers.CharField(required=False, allow_null=True)
    message_count = serializers.IntegerField(required=False, allow_null=True)
    transcript_available = serializers.BooleanField(required=False, allow_null=True)

    transcript = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        required=False,
        allow_null=True,
    )
    messages = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        required=False,
        allow_null=True,
    )
    analysis_data = JsonObjectField(required=False, allow_null=True)
    evaluation_data = JsonObjectField(required=False, allow_null=True)

    recording = JsonObjectField()
    recording_available = serializers.BooleanField()
    call_metadata = JsonObjectField()
    observation_span = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )
    eval_outputs = JsonObjectField()
    eval_rollup = VoiceEvalRollupSerializer(required=False, allow_null=True)

    call_execution_id = serializers.CharField(required=False, allow_null=True)
    test_execution_id = serializers.CharField(required=False, allow_null=True)
    scenario_id = serializers.CharField(required=False, allow_null=True)
    scenario_name = serializers.CharField(required=False, allow_null=True)
    scenario_graph_id = serializers.CharField(required=False, allow_null=True)
    scenario_graph = JsonObjectField(required=False)

    turn_count = serializers.IntegerField(allow_null=True)
    talk_ratio = serializers.FloatField(allow_null=True)
    agent_talk_percentage = serializers.FloatField(allow_null=True)
    bot_talk_pct = serializers.IntegerField(allow_null=True)
    user_talk_pct = serializers.IntegerField(allow_null=True)
    avg_agent_latency_ms = serializers.IntegerField(allow_null=True)
    user_wpm = serializers.IntegerField(allow_null=True)
    bot_wpm = serializers.IntegerField(allow_null=True)
    user_interruption_count = serializers.IntegerField(allow_null=True)
    ai_interruption_count = serializers.IntegerField(allow_null=True)


class TraceVoiceCallDetailResponseSerializer(serializers.Serializer):
    """GeneralMethods envelope for one normalized voice-call detail."""

    status = serializers.BooleanField()
    result = TraceVoiceCallDetailResultSerializer()


class TraceIndexQuerySerializer(StrictInputSerializer):
    trace_id = serializers.UUIDField()
    project_version_id = serializers.UUIDField()
    filters = filter_list_query_param_field(required=False, default=list)


class TraceObserveIndexQuerySerializer(StrictInputSerializer):
    trace_id = serializers.UUIDField()
    project_id = serializers.UUIDField()
    filters = filter_list_query_param_field(required=False, default=list)


class TraceGraphDataRequestSerializer(ObserveGraphDataRequestSerializer):
    split_by = serializers.ChoiceField(choices=("skill_version",), required=False)
    observe_type = serializers.ChoiceField(
        choices=["trace", "voice"],
        required=False,
        default="trace",
        help_text=(
            "Population the graph counts: every trace, or only voice calls "
            "(traces whose root span is a conversation), exactly as "
            "list_voice_calls selects them."
        ),
    )
    remove_simulation_calls = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Voice graphs only: exclude calls placed by a simulator phone, "
            "exactly as list_voice_calls' remove_simulation_calls does."
        ),
    )
    simulation_filter = serializers.ChoiceField(
        choices=SIMULATION_FILTER_CHOICES,
        required=False,
        help_text=(
            "Controls visibility of simulated traces/calls in graph counts "
            "('exclude', 'include', or 'only'). Defaults to 'exclude' for "
            "trace/span graphs and 'include' for voice graphs (preserving "
            "remove_simulation_calls). Takes precedence over "
            "remove_simulation_calls when set."
        ),
    )
    # The trace and voice call lists' own ``topic``
    # (serializers/topics_assignments.py).
    topic = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        help_text=(
            "A topic from Insights › Topics as <lens>:<topic id>: the chart is of "
            "every trace of that topic in the window, however many the list shows."
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("split_by"):
            from datetime import timedelta

            from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder
            from tracer.services.clickhouse.query_builders.filters import (
                is_skill_filter,
            )
            from tracer.services.clickhouse.skill_graph import METRICS

            window = BaseQueryBuilder.analyze_bounded_datetime_filters(attrs["filters"])
            if window.end - window.start > timedelta(days=90, microseconds=1):
                raise serializers.ValidationError(
                    {"split_by": "Choose a window of at most 90 days."}
                )
            config = attrs["req_data_config"]
            if (
                attrs.get("observe_type") != "trace"
                or config.get("type") != "SYSTEM_METRIC"
                or str(config.get("id", "")).lower() not in METRICS
                or not any(is_skill_filter(item) for item in attrs["filters"])
            ):
                raise serializers.ValidationError(
                    {
                        "split_by": "Requires a supported trace system metric and SKILL filter."
                    }
                )
        is_voice = attrs.get("observe_type") == "voice"
        if attrs.get("remove_simulation_calls") and not is_voice:
            raise serializers.ValidationError(
                {"remove_simulation_calls": "Requires observe_type 'voice'."}
            )
        return attrs


class TraceAgentGraphQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    filters = filter_list_query_param_field(required=False, default=list)
    refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Recompute and atomically replace the last exact graph snapshot.",
    )
    topic = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        help_text=(
            "A topic from Insights › Topics as <lens>:<topic id>: the graph is of "
            "every trace of that topic in the window."
        ),
    )
    observe_type = serializers.ChoiceField(
        choices=["trace", "span"],
        required=False,
        default="trace",
        help_text=(
            "Grain of the grid the filters come from: trace (Traces tab) or "
            "span (Spans tab)"
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # A topic unit can be a session id only the root carries, so it is
        # never conjoined per span.
        if (
            attrs.get("observe_type") == "span"
            and str(attrs.get("topic") or "").strip()
        ):
            raise serializers.ValidationError(
                {"topic": "Requires observe_type 'trace'."}
            )
        return attrs


class TraceAgentGraphNodeSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    type = serializers.CharField()
    span_count = serializers.IntegerField(min_value=0)
    avg_latency_ms = serializers.FloatField(min_value=0)
    total_tokens = serializers.IntegerField(min_value=0)
    total_cost = serializers.FloatField(min_value=0)
    cost_coverage = CostCoverageSerializer(required=False)
    error_count = serializers.IntegerField(min_value=0)
    trace_count = serializers.IntegerField(min_value=0, allow_null=True)
    trace_count_exact = serializers.BooleanField(required=False)
    is_aggregate = serializers.BooleanField(required=False)
    member_count = serializers.IntegerField(required=False, min_value=0)


class TraceAgentGraphEdgeSerializer(serializers.Serializer):
    source = serializers.CharField()
    target = serializers.CharField()
    transition_count = serializers.IntegerField(min_value=0)
    avg_latency_ms = serializers.FloatField(min_value=0)
    total_tokens = serializers.IntegerField(min_value=0)
    total_cost = serializers.FloatField(min_value=0)
    cost_coverage = CostCoverageSerializer(required=False)
    error_count = serializers.IntegerField(min_value=0)
    trace_count = serializers.IntegerField(min_value=0, allow_null=True)
    trace_count_exact = serializers.BooleanField(required=False)
    is_self_loop = serializers.BooleanField()
    is_aggregate = serializers.BooleanField(required=False)


class TraceAgentGraphPathEdgeSerializer(serializers.Serializer):
    """Observed sibling-order transition; usage metrics stay on ``edges``."""

    source = serializers.CharField()  # type: ignore[assignment]  # the API field is named source, as Field's own
    target = serializers.CharField()
    transition_count = serializers.IntegerField(min_value=0)
    trace_count = serializers.IntegerField(min_value=0, allow_null=True)
    trace_count_exact = serializers.BooleanField(required=False)
    is_self_loop = serializers.BooleanField()
    is_aggregate = serializers.BooleanField(required=False)
    ordering_basis = serializers.ChoiceField(choices=("observed_start_order",))


class TraceAgentGraphResultSerializer(serializers.Serializer):
    nodes = TraceAgentGraphNodeSerializer(many=True)
    edges = TraceAgentGraphEdgeSerializer(many=True)
    path_edges = TraceAgentGraphPathEdgeSerializer(many=True)
    # Absent on the pending envelope, which is never a computed snapshot.
    path_ordering_basis = serializers.ChoiceField(
        choices=("observed_start_order",),
        required=False,
        help_text="How path_edges were ordered; set on every computed graph.",
    )
    graph_collapsed = serializers.BooleanField(required=False)
    graph_node_limit = serializers.IntegerField(required=False, min_value=1)
    omitted_node_count = serializers.IntegerField(required=False, min_value=0)
    query_complete = serializers.BooleanField(required=False)
    query_status = serializers.ChoiceField(
        choices=("complete", "pending"), required=False
    )
    query_sampled = serializers.BooleanField(required=False)
    query_count = serializers.IntegerField(required=False, min_value=0)
    query_rows_returned = serializers.IntegerField(required=False, min_value=0)
    query_elapsed_ms = serializers.FloatField(required=False, min_value=0)
    query_completed_at = serializers.DateTimeField(required=False)
    query_cached = serializers.BooleanField(required=False)
    query_refresh_failed = serializers.BooleanField(required=False)
    query_refreshing = serializers.BooleanField(required=False)


class TraceAgentGraphResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TraceAgentGraphResultSerializer()


class UsersQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField(required=False)
    search = serializers.CharField(required=False, allow_blank=True)
    page_size = serializers.IntegerField(required=False, min_value=1, max_value=500)
    current_page_index = serializers.IntegerField(required=False, min_value=0)
    sort_params = SortParamListQueryParamField(required=False, default=list)
    filters = filter_list_query_param_field(required=False, default=list)
    export = serializers.BooleanField(required=False, default=False)
    cursor = serializers.CharField(
        required=False, allow_blank=False, max_length=4096, help_text=CURSOR_HELP_TEXT
    )
    cursor_mode = serializers.BooleanField(required=False, default=False)
    # Omission retains legacy enrichment; an explicit empty value opts out.
    requested_columns = JSONOrCommaSeparatedStringListField(
        required=False,
        help_text=(
            "JSON-encoded list of visible Users-table fields. Raw-derived "
            "metrics are hydrated only when explicitly requested."
        ),
    )
    attribute_keys = JSONOrCommaSeparatedStringListField(
        required=False,
        default=list,
        help_text=(
            "JSON-encoded list of visible custom user attribute keys. Only "
            "these keys (plus keys required by filters) are hydrated."
        ),
    )

    def validate_filters(self, value):
        return validate_users_filter_capabilities(value)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        requested_columns = tuple(dict.fromkeys(attrs.get("requested_columns") or ()))
        if len(requested_columns) > 100 or any(
            len(column) > 128 for column in requested_columns
        ):
            raise serializers.ValidationError(
                {
                    "requested_columns": (
                        "Request at most 100 Users columns (128 chars each)."
                    )
                }
            )
        attribute_keys = validate_attribute_keys(attrs.get("attribute_keys"))
        unsupported_projection_keys = unsupported_user_attribute_keys(attribute_keys)
        if unsupported_projection_keys:
            raise serializers.ValidationError(
                {
                    "attribute_keys": (
                        "Observe Users does not support payload attribute keys: "
                        + ", ".join(unsupported_projection_keys)
                    )
                }
            )
        unsupported_filter_keys = unsupported_user_attribute_keys(
            item.get("column_id") or item.get("columnId")
            for item in attrs.get("filters", [])
        )
        if unsupported_filter_keys:
            raise serializers.ValidationError(
                {
                    "filters": (
                        "Observe Users does not support payload attribute keys: "
                        + ", ".join(unsupported_filter_keys)
                    )
                }
            )
        # A filter on a key reads it back into the rows like a requested one,
        # and a filter on a container key matches the evidence stored inside it.
        if any(
            reserved_value_key(item.get("column_id") or item.get("columnId"))
            for item in attrs.get("filters", [])
        ):
            raise serializers.ValidationError({"filters": RESERVED_KEY_MESSAGE})
        attrs["requested_columns"] = list(requested_columns)
        attrs["attribute_keys"] = attribute_keys
        return validate_cursor_exclusivity(
            self,
            attrs,
            page_field="current_page_index",
            first_page=0,
        )


class UsersTableRowSerializer(serializers.Serializer):
    user_id = serializers.CharField(required=False, allow_null=True)
    total_cost = serializers.FloatField()
    cost_coverage = CostCoverageSerializer(required=False)
    total_tokens = serializers.IntegerField(required=False, allow_null=True)
    input_tokens = serializers.IntegerField(required=False, allow_null=True)
    output_tokens = serializers.IntegerField(required=False, allow_null=True)
    num_traces = serializers.IntegerField(required=False, allow_null=True)
    num_sessions = serializers.IntegerField(required=False, allow_null=True)
    num_sessions_is_approximate = serializers.BooleanField(required=False)
    avg_session_duration = serializers.FloatField(required=False, allow_null=True)
    avg_trace_latency = serializers.FloatField(required=False, allow_null=True)
    num_llm_calls = serializers.IntegerField(required=False, allow_null=True)
    num_guardrails_triggered = serializers.IntegerField(required=False, allow_null=True)
    activated_at = serializers.DateTimeField(required=False, allow_null=True)
    last_active = serializers.DateTimeField(required=False, allow_null=True)
    num_active_days = serializers.IntegerField(required=False, allow_null=True)
    num_traces_with_errors = serializers.IntegerField(required=False, allow_null=True)
    bool_eval_pass_rate = serializers.FloatField(required=False, allow_null=True)
    avg_output_float = serializers.FloatField(required=False, allow_null=True)
    project_id = serializers.UUIDField(required=False, allow_null=True)
    # Each row is one user within one project; ``project_name`` labels that
    # scope (null when the project is no longer readable).
    project_name = serializers.CharField(required=False, allow_null=True)
    user_id_type = serializers.CharField(required=False, allow_null=True)
    user_id_hash = serializers.CharField(required=False, allow_null=True)
    end_user_id = serializers.UUIDField(required=False, allow_null=True)


class UsersResultSerializer(serializers.Serializer):
    table = UsersTableRowSerializer(many=True)
    total_count = serializers.IntegerField()
    total_pages = serializers.IntegerField()
    count_is_lower_bound = serializers.BooleanField(required=False)
    has_more = serializers.BooleanField(required=False)
    next_cursor = serializers.CharField(required=False, allow_null=True)
    next_cursor_fingerprint = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False, allow_null=True
    )
    query_complete = serializers.BooleanField(required=False)
    query_status = serializers.ChoiceField(
        choices=("complete", "degraded"), required=False
    )
    query_exact = serializers.BooleanField(required=False)
    query_provenance = serializers.ChoiceField(
        choices=(
            "span_user_rollup_end_users_candidate",
            "physical_latest_users",
            "matching_activity_walk",
        ),
        required=False,
    )
    ordering_exact = serializers.BooleanField(required=False)
    # Present only on a page the matching-activity walk serves (a span
    # attribute or native span leaf): rows are ordered by each user's newest
    # live span whose latest value matches the leaf the walk discovers on,
    # newest first. With several such leaves the server chooses that leaf.
    # Unfiltered pages keep their last-activity order and omit it.
    ordering = serializers.ChoiceField(
        choices=("latest_matching_activity",), required=False
    )
    approximate_fields = serializers.ListField(
        child=serializers.ChoiceField(choices=("num_sessions",)),
        required=False,
    )


class UsersResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = UsersResultSerializer()


class UserCodeExampleResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = serializers.CharField()


class TraceDetailSpanSerializer(serializers.Serializer):
    """Document the additive eval rollup without changing the span envelope."""

    observation_span = serializers.JSONField()
    children = serializers.ListField(child=serializers.JSONField(), required=False)
    eval_scores = serializers.ListField(
        child=serializers.JSONField(),
        required=False,
        help_text="Raw eval rows retained for backwards-compatible array consumers.",
    )
    eval_rollup = EvalRollupSerializer(required=False)
    annotations = serializers.ListField(child=serializers.JSONField(), required=False)


class TraceErrorFeedIssueSerializer(serializers.Serializer):
    """Compact Error Feed issue linked to a trace."""

    cluster_id = serializers.CharField()
    title = serializers.CharField()
    severity = serializers.CharField()
    status = serializers.CharField()
    origin_span_id = serializers.CharField(required=False, allow_null=True)
    symptom_span_id = serializers.CharField(required=False, allow_null=True)


class TraceDetailResultSerializer(serializers.Serializer):
    """Envelope payload for the trace-detail endpoint (CH-assembled)."""

    trace = serializers.JSONField()
    observation_spans = TraceDetailSpanSerializer(many=True)
    summary = serializers.JSONField()
    cost_coverage = CostCoverageSerializer(required=False)
    capture_coverage = CaptureCoverageSerializer(required=False)
    spans_truncated = serializers.BooleanField(
        required=False,
        help_text=(
            "True when the trace has more spans than this response can hold. "
            "observation_spans then holds its first 1,000 spans in order of "
            "time, and summary, graph and scores cover only those. Left out "
            "when every span is here."
        ),
    )
    trace_span_count = serializers.IntegerField(
        required=False,
        help_text=(
            "How many spans the trace has. Sent only with spans_truncated; the "
            "span list filtered by the trace ID returns all of them."
        ),
    )
    graph = serializers.JSONField()
    issues = TraceErrorFeedIssueSerializer(many=True, required=False)
    active_cluster_id = serializers.CharField(required=False)


class TraceDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TraceDetailResultSerializer()
