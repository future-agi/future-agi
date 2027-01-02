import json
from copy import deepcopy

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from rest_framework import serializers

from model_hub.services.experiment_schedules import valid_timezone
from tracer.constants.dashboard import (
    DASHBOARD_AGGREGATIONS,
    DASHBOARD_NUMERIC_ONLY_AGGREGATIONS,
    annotation_breakdown_error,
    text_annotation_aggregation_error,
)
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.models.derived_metric import DerivedMetricVersion
from tracer.serializers.derived_metric import DerivedMetricDashboardContextSerializer
from tracer.serializers.filters import (
    FilterItemField,
    JsonValueField,
    StrictInputSerializer,
    skill_filter_list_field,
)
from tracer.serializers.saved_view import SavedViewCreatorSerializer
from tracer.services.clickhouse.query_builders.dashboard import CALENDAR_PRESETS
from tracer.services.clickhouse.query_builders.dataset_dashboard import (
    DATASET_BREAKDOWN_COLUMNS,
    DATASET_DIMENSION_SOURCES,
    DATASET_FILTER_COLUMNS,
)
from tracer.services.clickhouse.query_builders.simulation_dashboard import (
    SIMULATION_BREAKDOWN_COLUMNS,
    SIMULATION_FILTER_COLUMNS,
)
from tracer.services.clickhouse.v2.property_catalog.codec import (
    CUSTOM_ATTRIBUTE_PREFIX,
    MAX_CUSTOM_PROPERTY_ID_BYTES,
    MAX_IDENTITY_COMPONENT_BYTES,
    validate_text,
)
from tracer.services.topics.dashboard_widget import CHART_TYPE as TOPICS_CHART_TYPE
from tracer.services.topics.dashboard_widget import SOURCE as TOPICS_SOURCE
from tracer.utils.property_registry import (
    normalize_custom_attribute_source,
    parse_property_registry_id,
    property_value_transport_source,
    validate_property_metric_binding,
)

DASHBOARD_METRIC_TYPES = (
    "system_metric",
    "eval_metric",
    "annotation_metric",
    "custom_attribute",
    "custom_column",
    "derived_metric",
)
DASHBOARD_METRIC_SOURCES = (
    "traces",
    "datasets",
    "simulation",
    "both",
    "all",
    "derived_metrics",
)

# Cursor-mode discovery publishes logical definition namespaces instead of
# forcing every surface through its physical trace/session transport.  Keep
# the legacy page-number contract narrow below and admit these additional
# values only when ``cursor_mode=true``.
PROPERTY_CATALOG_METRIC_SOURCES = (
    "traces",
    "spans",
    "sessions",
    "users",
    "voice_calls",
    "prompts",
    "datasets",
    "simulation",
    "both",
    "all",
)
DASHBOARD_GRANULARITIES = ("minute", "hour", "day", "week", "month")
DASHBOARD_QUERY_MODES = ("time_series", "distribution")
DISTRIBUTION_CHART_NEEDS_QUERY = (
    "chart_type distribution needs a query_config with query_mode distribution."
)
TOPICS_CHART_NEEDS_QUERY = (
    'chart_type topics needs a query_config with source "topics".'
)
EMPTY_WIDGET_QUERY = "query_config must include time_range and at least one metric."
DASHBOARD_CHART_TYPES = (
    "line",
    "stacked_line",
    "column",
    "stacked_column",
    "bar",
    "stacked_bar",
    "pie",
    "table",
    "metric",
    "distribution",
    TOPICS_CHART_TYPE,
)
# Widget heights are grid rows (legacy) or pixels (UI); the bound only keeps
# them well inside the int4 column.
DASHBOARD_WIDGET_MAX_HEIGHT = 10_000


def chart_query_mismatch(chart_config, query_config) -> str | None:
    chart = chart_config if isinstance(chart_config, dict) else {}
    query = query_config if isinstance(query_config, dict) else {}
    chart_type = chart.get("chart_type")
    if chart_type == "distribution" and query.get("query_mode") != "distribution":
        return DISTRIBUTION_CHART_NEEDS_QUERY
    if chart_type == TOPICS_CHART_TYPE and query.get("source") != TOPICS_SOURCE:
        return TOPICS_CHART_NEEDS_QUERY
    return None


DASHBOARD_TIME_RANGE_PRESETS = (
    "30m",
    "6h",
    "today",
    "yesterday",
    "7D",
    "30D",
    "3M",
    "6M",
    "12M",
)
DASHBOARD_DATA_TYPES = (
    "string",
    "text",
    "number",
    "float",
    "integer",
    "boolean",
    "datetime",
    "date",
)

_DATASET_FILTER_DIMENSIONS = frozenset(DATASET_FILTER_COLUMNS)
_DATASET_BREAKDOWN_DIMENSIONS = frozenset(DATASET_BREAKDOWN_COLUMNS)
_SIMULATION_FILTER_DIMENSIONS = frozenset(SIMULATION_FILTER_COLUMNS)
_SIMULATION_BREAKDOWN_DIMENSIONS = frozenset(SIMULATION_BREAKDOWN_COLUMNS)
_DASHBOARD_CATALOG_MAX_PAGE_SIZE = settings.DASHBOARD_METRICS_CATALOG_MAX_PAGE_SIZE
_DASHBOARD_CATALOG_SEARCH_MAX_CHARS = (
    settings.DASHBOARD_METRICS_CATALOG_SEARCH_MAX_CHARS
)
_PROPERTY_CATALOG_MAX_PAGE_SIZE = settings.PROPERTY_CATALOG_MAX_PAGE_SIZE
_PROPERTY_CATALOG_MAX_SEARCH_BYTES = settings.PROPERTY_CATALOG_MAX_SEARCH_BYTES
_PROPERTY_CATALOG_CURSOR_MAX_BYTES = settings.PROPERTY_CATALOG_CURSOR_MAX_BYTES
_DASHBOARD_FILTER_VALUE_MAX_PAGE_SIZE = settings.DASHBOARD_FILTER_VALUE_MAX_PAGE_SIZE
_FILTER_VALUE_MAX_PAGE_SIZE = min(
    _DASHBOARD_FILTER_VALUE_MAX_PAGE_SIZE,
    _PROPERTY_CATALOG_MAX_PAGE_SIZE,
)


def _validate_property_catalog_project_ids(value):
    uuid_field = serializers.UUIDField()
    validated = []
    seen = set()
    for raw_value in value:
        try:
            project_id = str(uuid_field.run_validation(raw_value))
        except serializers.ValidationError as exc:
            raise serializers.ValidationError(
                f"Invalid project id: {raw_value}"
            ) from exc
        if project_id not in seen:
            seen.add(project_id)
            validated.append(project_id)
    return validated


class DashboardTimeRangeSerializer(StrictInputSerializer):
    preset = serializers.ChoiceField(
        choices=DASHBOARD_TIME_RANGE_PRESETS, required=False
    )
    custom_start = serializers.DateTimeField(required=False)
    custom_end = serializers.DateTimeField(required=False)

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    def validate(self, attrs):
        has_custom_start = "custom_start" in attrs
        has_custom_end = "custom_end" in attrs
        if has_custom_start != has_custom_end:
            raise serializers.ValidationError(
                "custom_start and custom_end must be provided together."
            )
        if has_custom_start and attrs["custom_start"] > attrs["custom_end"]:
            raise serializers.ValidationError(
                "custom_start must not be after custom_end."
            )
        if not attrs.get("preset") and not (has_custom_start and has_custom_end):
            raise serializers.ValidationError(
                "Provide either preset or custom_start/custom_end."
            )
        return attrs


class DashboardReadTimeRangeSerializer(DashboardTimeRangeSerializer):
    """Read-only time range: ``timezone`` picks the viewer's calendar day.

    Never used for saved configs, so no widget stores an author's zone. It
    reuses the ``DashboardTimeRange`` component name, which is safe only while
    the stored time range is never rendered in swagger.
    """

    timezone = serializers.CharField(required=False)

    class Meta(DashboardTimeRangeSerializer.Meta):
        ref_name = "DashboardTimeRange"

    def validate_timezone(self, value: str) -> str:
        if not valid_timezone(value):
            raise serializers.ValidationError("Unknown timezone.")
        return value

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        if "timezone" in attrs and (
            attrs.get("preset") not in CALENDAR_PRESETS or "custom_start" in attrs
        ):
            raise serializers.ValidationError(
                "timezone is allowed only with preset today or yesterday."
            )
        return attrs


class _ExactAttributeCharField(serializers.CharField):
    """JSON attribute keys are opaque UTF-8, not whitespace-normalized names."""

    def get_value(self, dictionary):
        value = super().get_value(dictionary)
        property_id = dictionary.get("property_id", "")
        self._exact_key = (
            isinstance(value, str) and value.startswith(CUSTOM_ATTRIBUTE_PREFIX)
            if self.field_name == "property_id"
            else self.field_name == "attribute_key"
            or dictionary.get("metric_type", dictionary.get("type"))
            == "custom_attribute"
            or isinstance(property_id, str)
            and property_id.startswith(CUSTOM_ATTRIBUTE_PREFIX)
        )
        return value

    def run_validation(self, data=serializers.empty):
        if (
            not getattr(self, "_exact_key", False)
            or data is serializers.empty
            or data is None
        ):
            return super().run_validation(data)
        try:
            return validate_text(
                data,
                field=self.field_name,
                max_bytes=(
                    MAX_CUSTOM_PROPERTY_ID_BYTES
                    if self.field_name == "property_id"
                    else MAX_IDENTITY_COMPONENT_BYTES
                ),
                allow_empty=self.allow_blank,
                allow_controls=True,
            )
        except (TypeError, ValueError) as exc:
            raise serializers.ValidationError(str(exc)) from exc


class _DashboardMetricFilterItemField(FilterItemField):
    def to_internal_value(self, data):
        if isinstance(data, dict) and "source" in data:
            source = data["source"]
            if not isinstance(source, str):
                raise serializers.ValidationError("Filter source must be a string.")
            if source == "dataset":
                data = {**data, "source": "datasets"}
        return super().to_internal_value(data)


class DashboardMetricSerializer(StrictInputSerializer):
    id = serializers.CharField(required=False, allow_blank=True)
    name = _ExactAttributeCharField(required=True, allow_blank=False)
    property_id = _ExactAttributeCharField(required=False, allow_blank=False)
    display_name = serializers.CharField(required=False, allow_blank=True)
    type = serializers.ChoiceField(choices=DASHBOARD_METRIC_TYPES)
    source = serializers.ChoiceField(
        choices=DASHBOARD_METRIC_SOURCES, required=False, default="traces"
    )
    aggregation = serializers.ChoiceField(
        choices=DASHBOARD_AGGREGATIONS, required=False, default="avg"
    )
    unit = serializers.CharField(required=False, allow_blank=True)
    output_type = serializers.CharField(required=False, allow_blank=True)
    eval_key = serializers.CharField(required=False, allow_blank=True)
    config_id = serializers.CharField(required=False, allow_blank=True)
    derived_run_id = serializers.UUIDField(required=False)
    label_id = serializers.CharField(required=False, allow_blank=True)
    attribute_key = _ExactAttributeCharField(required=False, allow_blank=True)
    attribute_type = serializers.ChoiceField(
        choices=DASHBOARD_DATA_TYPES,
        required=False,
    )
    column_id = serializers.CharField(required=False, allow_blank=True)
    data_type = serializers.ChoiceField(
        choices=DASHBOARD_DATA_TYPES,
        required=False,
        default="string",
    )
    filters = skill_filter_list_field(
        child=_DashboardMetricFilterItemField(), required=False, default=list
    )

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    def validate(self, attrs):
        """Infer the value-map type for legacy custom-metric payloads.

        The dashboard metric picker historically omitted ``attribute_type``.
        Defaulting that omission to ``string`` makes every numeric aggregation
        (avg, percentile, sum, and so on) fail before ClickHouse is queried.
        Dashboard Y-axis aggregations are numeric unless the caller explicitly
        requests a text-safe count operation; explicit types always win.
        """

        if attrs.get("type") == "annotation_metric":
            error = text_annotation_aggregation_error(
                attrs.get("output_type", ""), attrs.get("aggregation", "avg")
            )
            if error:
                if getattr(
                    self.root, "legacy_annotation_compatibility", False
                ) and attrs.get("source", "traces") in ("traces", "both", "all", ""):
                    # Base-era widgets served text annotations as counts.
                    attrs["aggregation"] = "count"
                else:
                    raise serializers.ValidationError({"aggregation": error})

        if (
            attrs.get("type") == "derived_metric"
            or attrs.get("source") == "derived_metrics"
        ):
            if (
                attrs.get("type") != "derived_metric"
                or attrs.get("source") != "derived_metrics"
                or not attrs.get("derived_run_id")
            ):
                raise serializers.ValidationError(
                    "Derived metrics require a saved run and the derived_metrics source."
                )
            if attrs.get("aggregation") != "avg" or attrs.get("filters"):
                raise serializers.ValidationError(
                    "A saved metric result cannot be re-aggregated or filtered. Create a new run instead."
                )

        property_id = attrs.get("property_id")
        if property_id:
            metric_type = attrs.get("type")
            metric_identity = {
                "annotation_metric": attrs.get("label_id"),
                "custom_attribute": attrs.get("attribute_key"),
                "custom_column": attrs.get("column_id"),
            }.get(metric_type) or attrs.get("name")
            try:
                validate_property_metric_binding(
                    property_id,
                    metric_name=metric_identity,
                    metric_type=metric_type,
                    source=attrs.get("source"),
                )
            except ValueError as exc:
                raise serializers.ValidationError({"property_id": str(exc)}) from exc

        if not attrs.get("attribute_type"):
            if attrs.get("type") == "custom_attribute":
                attrs["attribute_type"] = (
                    "number"
                    if attrs.get("aggregation", "avg")
                    in DASHBOARD_NUMERIC_ONLY_AGGREGATIONS
                    else "string"
                )
            else:
                # Preserve the historical normalized payload/cache identity for
                # metric kinds that do not consume this field.
                attrs["attribute_type"] = "string"
        return attrs


class DashboardBreakdownSerializer(StrictInputSerializer):
    name = _ExactAttributeCharField(required=True, allow_blank=False)
    property_id = _ExactAttributeCharField(required=False, allow_blank=False)
    display_name = serializers.CharField(required=False, allow_blank=True)
    type = serializers.ChoiceField(
        choices=DASHBOARD_METRIC_TYPES, required=False, default="system_metric"
    )
    source = serializers.ChoiceField(
        choices=DASHBOARD_METRIC_SOURCES, required=False, default="traces"
    )
    output_type = serializers.CharField(required=False, allow_blank=True)
    label_id = serializers.CharField(required=False, allow_blank=True)
    config_id = serializers.CharField(required=False, allow_blank=True)
    eval_key = serializers.CharField(required=False, allow_blank=True)
    attribute_key = _ExactAttributeCharField(required=False, allow_blank=True)
    attribute_type = serializers.ChoiceField(
        choices=DASHBOARD_DATA_TYPES,
        required=False,
        default="string",
    )
    column_id = serializers.CharField(required=False, allow_blank=True)
    data_type = serializers.ChoiceField(
        choices=DASHBOARD_DATA_TYPES,
        required=False,
        default="string",
    )

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    def validate(self, attrs):
        property_id = attrs.get("property_id")
        if not property_id:
            return attrs
        metric_type = attrs.get("type") or "system_metric"
        metric_identity = {
            "annotation_metric": attrs.get("label_id"),
            "custom_attribute": attrs.get("attribute_key"),
            "custom_column": attrs.get("column_id"),
        }.get(metric_type) or attrs.get("name")
        try:
            validate_property_metric_binding(
                property_id,
                metric_name=metric_identity,
                metric_type=metric_type,
                source=attrs.get("source"),
            )
        except ValueError as exc:
            raise serializers.ValidationError({"property_id": str(exc)}) from exc
        return attrs


def stored_dashboard_query_for_read(config):
    """A null metric filter source in storage inherits the workflow."""
    if not isinstance(config, dict) or not isinstance(config.get("metrics"), list):
        return config
    restored = deepcopy(config)
    for metric in restored["metrics"]:
        if not isinstance(metric, dict) or not isinstance(metric.get("filters"), list):
            continue
        for item in metric["filters"]:
            if not isinstance(item, dict):
                continue
            for selection in (item, item.get("canonical_filter")):
                if isinstance(selection, dict) and selection.get("source") is None:
                    selection.pop("source", None)
    return restored


def with_used_aggregations(config: dict) -> dict:
    """The query with the aggregation each metric gets, where it names none.

    A chart of the cost shows the average of a call then. What is stored and answered
    says so, or nobody who reads it knows. ``config`` is valid, and keeps a metric that
    stands in it twice, as the editor writes it.
    """
    used = DashboardMetricSerializer().fields["aggregation"].default
    metrics = [{"aggregation": used, **metric} for metric in config["metrics"]]
    return {**config, "metrics": metrics}


class DashboardWidgetSerializer(serializers.ModelSerializer):
    class Meta:
        model = DashboardWidget
        fields = [
            "id",
            "name",
            "description",
            "position",
            "width",
            "height",
            "query_config",
            "chart_config",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_by", "created_at", "updated_at"]
        extra_kwargs = {
            "height": {"min_value": 1, "max_value": DASHBOARD_WIDGET_MAX_HEIGHT},
            "query_config": {
                "help_text": (
                    "Saved query in the same shape as the dashboard query request: "
                    "time_range and metrics are required once any metric is set, "
                    "with optional workflow, project_ids, granularity, filters, "
                    "and breakdowns."
                ),
            },
            "chart_config": {
                "help_text": (
                    "Chart presentation. chart_type must be one of line, "
                    "stacked_line, column, stacked_column, bar, stacked_bar, pie, "
                    "table, metric, distribution (a score histogram for a "
                    "query_config with query_mode distribution), or topics (for a "
                    "query_config with source topics)."
                ),
            },
        }

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "query_config" in data:
            data["query_config"] = stored_dashboard_query_for_read(data["query_config"])
        shown = self.context.get("sql_widgets") or {}
        if str(instance.id) not in shown:
            from tracer.sql_workbench.service import live_sql_widget_presentation

            shown = live_sql_widget_presentation([instance])
        data["name"], data["chart_config"] = shown[str(instance.id)]
        return data

    def validate_width(self, value):
        if value < 1 or value > 12:
            raise serializers.ValidationError("Width must be between 1 and 12.")
        return value

    def _from_mcp(self) -> bool:
        # The web app saves a widget before its chart is chosen; a model that
        # does so has made a chart that shows nothing.
        return getattr(self.context.get("request"), "mcp_response", False) is True

    def validate_query_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("query_config must be a JSON object.")
        if (
            self._from_mcp()
            and not value.get("metrics")
            and value.get("source") not in ("sql", TOPICS_SOURCE)
        ):
            raise serializers.ValidationError(EMPTY_WIDGET_QUERY)
        if value.get("metrics"):
            serializer = DashboardQuerySerializer(data=value)
            if not serializer.is_valid():
                raise serializers.ValidationError(serializer.errors)
            value = with_used_aggregations(value)
        return value

    def validate_chart_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("chart_config must be a JSON object.")
        if "chart_type" in value and value["chart_type"] not in DASHBOARD_CHART_TYPES:
            raise serializers.ValidationError(
                f"chart_type must be one of: {', '.join(DASHBOARD_CHART_TYPES)}"
            )
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance is None and "query_config" not in attrs and self._from_mcp():
            raise serializers.ValidationError({"query_config": EMPTY_WIDGET_QUERY})
        # Distribution and topics charts require their matching query shapes.
        # A partial update is checked against the stored side.
        if "chart_config" not in attrs and "query_config" not in attrs:
            return attrs
        instance = self.instance
        chart_config = attrs.get(
            "chart_config", getattr(instance, "chart_config", None)
        )
        query_config = attrs.get(
            "query_config", getattr(instance, "query_config", None)
        )
        message = chart_query_mismatch(chart_config, query_config)
        if message is not None:
            raise serializers.ValidationError({"chart_config": message})
        return attrs


class DashboardSerializer(serializers.ModelSerializer):
    created_by = SavedViewCreatorSerializer(read_only=True)
    updated_by = SavedViewCreatorSerializer(read_only=True)
    widget_count = serializers.SerializerMethodField()

    class Meta:
        model = Dashboard
        fields = [
            "id",
            "name",
            "description",
            "workspace",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
            "widget_count",
        ]
        read_only_fields = [
            "id",
            "workspace",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]

    def get_widget_count(self, obj):
        return obj.widgets.filter(deleted=False).count()


class DashboardDetailSerializer(serializers.ModelSerializer):
    created_by = SavedViewCreatorSerializer(read_only=True)
    updated_by = SavedViewCreatorSerializer(read_only=True)
    widgets = serializers.SerializerMethodField()

    class Meta:
        model = Dashboard
        fields = [
            "id",
            "name",
            "description",
            "workspace",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
            "widgets",
        ]
        read_only_fields = [
            "id",
            "workspace",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]

    def get_widgets(self, obj):
        from tracer.sql_workbench.service import live_sql_widget_presentation

        widgets = list(
            obj.widgets.filter(deleted=False).order_by("position", "created_at")
        )
        context = {
            **self.context,
            "sql_widgets": live_sql_widget_presentation(widgets),
        }
        return DashboardWidgetSerializer(widgets, many=True, context=context).data


class DashboardCreateUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Dashboard
        fields = ["name", "description"]

    def validate_name(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Dashboard name cannot be empty.")
        return value.strip()


class DashboardGroupBySerializer(StrictInputSerializer):
    type = serializers.ChoiceField(choices=("attribute", "tag"))
    key = serializers.CharField(trim_whitespace=False, allow_blank=False)
    limit = serializers.IntegerField(min_value=1, max_value=10, default=5)

    def validate_key(self, value):
        try:
            return validate_text(
                value,
                field="key",
                max_bytes=MAX_IDENTITY_COMPONENT_BYTES,
                allow_controls=True,
            )
        except (TypeError, ValueError) as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate(self, attrs):
        if attrs["type"] == "tag" and attrs["key"] != "tag":
            raise serializers.ValidationError(
                {"key": "Use the catalog's tag dimension."}
            )
        return attrs

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


class DashboardQuerySerializer(StrictInputSerializer):
    workflow = serializers.ChoiceField(
        choices=("observability", "dataset", "simulation"),
        required=False,
        default="observability",
    )
    project_ids = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    time_range = DashboardTimeRangeSerializer(required=True)
    granularity = serializers.ChoiceField(
        choices=DASHBOARD_GRANULARITIES, required=False, default="day"
    )
    # No default: an omitted mode keeps existing widgets' cache identity.
    query_mode = serializers.ChoiceField(
        choices=DASHBOARD_QUERY_MODES,
        required=False,
        help_text=(
            "time_series when omitted. distribution returns ten score buckets for "
            "one numeric trace eval plus unscored_count, from the same filters."
        ),
    )
    metrics = DashboardMetricSerializer(many=True)
    filters = skill_filter_list_field(required=False, default=list)
    breakdowns = DashboardBreakdownSerializer(many=True, required=False, default=list)
    group_by = DashboardGroupBySerializer(required=False)
    allow_sampled = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Deprecated compatibility parameter; accepted but ignored. "
            "The response explicitly labels exact, rollup, or unavailable provenance."
        ),
    )

    class Meta:
        # Keep the established OpenAPI component identity explicit. Read
        # subclasses share it and add only ``time_range.timezone``.
        ref_name = "DashboardQuery"
        swagger_schema_fields = {"additionalProperties": False}

    def validate_metrics(self, value):
        if not value:
            raise serializers.ValidationError("At least one metric is required.")
        if len(value) > 5:
            raise serializers.ValidationError("At most 5 metrics are allowed.")
        if len(value) == 1:
            return value
        seen = set()
        unique = []
        for metric in value:
            # Compare every field, including the JSON types of filter operands.
            key = json.dumps(metric, sort_keys=True, cls=DjangoJSONEncoder)
            if key not in seen:
                seen.add(key)
                unique.append(metric)
        return unique

    @staticmethod
    def _validate_dataset_filter(filter_item):
        config = filter_item.get("filter_config") or {}
        if (
            config.get("col_type") != "SYSTEM_METRIC"
            or filter_item.get("column_id") not in _DATASET_FILTER_DIMENSIONS
        ):
            raise serializers.ValidationError(
                "Dataset filters currently support only Dataset, Eval Template, "
                "Column Name, Column Source, and Cell Status dimensions."
            )

    @staticmethod
    def _validate_simulation_filter(filter_item):
        config = filter_item.get("filter_config") or {}
        if (
            config.get("col_type") != "SYSTEM_METRIC"
            or filter_item.get("column_id") not in _SIMULATION_FILTER_DIMENSIONS
        ):
            raise serializers.ValidationError(
                "Simulation filters support only cataloged system dimensions."
            )

    def validate(self, attrs):
        metrics = attrs.get("metrics") or []
        group = attrs.get("group_by")
        if group:
            from tracer.services.clickhouse.query_builders.dashboard import (
                DashboardQueryBuilder,
            )

            # Reject oversized windows before catalog/cache work or bucket
            # materialization, including a saved widget replayed by a worker.
            try:
                DashboardQueryBuilder(attrs)._group_by_row_bound()
            except ValueError as exc:
                raise serializers.ValidationError({"group_by": str(exc)}) from exc
            if (
                attrs.get("workflow", "observability") != "observability"
                or attrs.get("query_mode") == "distribution"
                or any(
                    m.get("type") not in ("system_metric", "custom_attribute")
                    or m.get("source", "traces") != "traces"
                    for m in metrics
                )
            ):
                raise serializers.ValidationError(
                    {
                        "group_by": (
                            "Top values + other supports trace system and attribute metrics."
                        )
                    }
                )
            expected_type = (
                "custom_attribute" if group["type"] == "attribute" else "system_metric"
            )
            dimensions = attrs.get("breakdowns") or []
            if dimensions and (
                len(dimensions) != 1
                or dimensions[0].get("name") != group["key"]
                or dimensions[0].get("type") != expected_type
                or dimensions[0].get("source", "traces") != "traces"
            ):
                raise serializers.ValidationError(
                    {"group_by": "Group by must match the single selected breakdown."}
                )
            if not dimensions:
                attrs["breakdowns"] = [
                    {
                        "name": group["key"],
                        "type": expected_type,
                        "source": "traces",
                        "attribute_type": "string",
                    }
                ]
        annotation_error = annotation_breakdown_error(
            metrics, attrs.get("breakdowns") or []
        )
        if annotation_error and not getattr(
            self, "legacy_annotation_compatibility", False
        ):
            raise serializers.ValidationError({"breakdowns": annotation_error})
        if attrs.get("query_mode") == "distribution":
            only = metrics[0] if len(metrics) == 1 else {}
            output_type = (only.get("output_type") or "SCORE").upper()
            if (
                only.get("type") != "eval_metric"
                or only.get("source", "traces") not in ("traces", "both", "all")
                or output_type not in ("SCORE", "NUMERIC")
                or only.get("aggregation") != "count"
                or attrs.get("breakdowns")
            ):
                raise serializers.ValidationError(
                    {
                        "query_mode": (
                            "distribution needs exactly one numeric trace eval "
                            "metric with count aggregation and no breakdowns."
                        )
                    }
                )
        dataset_metrics = [
            metric for metric in metrics if metric.get("source") == "datasets"
        ]
        simulation_metrics = [
            metric for metric in metrics if metric.get("source") == "simulation"
        ]
        derived = [
            metric for metric in metrics if metric.get("source") == "derived_metrics"
        ]
        if derived:
            if (
                len(derived) != len(metrics)
                or attrs.get("filters")
                or attrs.get("breakdowns")
            ):
                raise serializers.ValidationError(
                    "Saved metric runs cannot be mixed with live sources, filters or breakdowns."
                )
            return attrs

        dataset_workflow = attrs.get("workflow") == "dataset"
        simulation_workflow = attrs.get("workflow") == "simulation"
        if (
            not dataset_metrics
            and not dataset_workflow
            and not simulation_metrics
            and not simulation_workflow
        ):
            return attrs

        for filter_item in attrs.get("filters") or []:
            if (
                dataset_workflow
                or filter_item.get("source") in DATASET_DIMENSION_SOURCES
            ):
                self._validate_dataset_filter(filter_item)

        for metric in dataset_metrics:
            for filter_item in metric.get("filters") or []:
                source = filter_item.get("source")
                if not source or source in DATASET_DIMENSION_SOURCES:
                    self._validate_dataset_filter(filter_item)

        for filter_item in attrs.get("filters") or []:
            source = filter_item.get("source")
            if source == "simulation" or (simulation_workflow and not source):
                self._validate_simulation_filter(filter_item)

        for metric in simulation_metrics:
            for filter_item in metric.get("filters") or []:
                self._validate_simulation_filter(filter_item)

        for breakdown in attrs.get("breakdowns") or []:
            if (
                dataset_workflow or breakdown.get("source") in DATASET_DIMENSION_SOURCES
            ) and (
                breakdown.get("type") != "system_metric"
                or breakdown.get("name") not in _DATASET_BREAKDOWN_DIMENSIONS
            ):
                raise serializers.ValidationError(
                    {
                        "breakdowns": (
                            "Dataset breakdowns currently support only Dataset, "
                            "Eval Template, Column Name, Column Source, and Cell "
                            "Status dimensions."
                        )
                    }
                )
            source = breakdown.get("source")
            if (source == "simulation" or (simulation_workflow and not source)) and (
                breakdown.get("type") != "system_metric"
                or breakdown.get("name") not in _SIMULATION_BREAKDOWN_DIMENSIONS
            ):
                raise serializers.ValidationError(
                    {
                        "breakdowns": (
                            "Simulation breakdowns support only cataloged system "
                            "dimensions."
                        )
                    }
                )
        return attrs


class DashboardReadFilterQuerySerializer(DashboardQuerySerializer):
    """Accept scalar operands for global membership filters on reads only."""

    time_range = DashboardReadTimeRangeSerializer(required=True)

    @staticmethod
    def _normalize_global_filter(item):
        config = item.get("filter_config") if isinstance(item, dict) else None
        if isinstance(config, dict) and config.get("filter_op") in ("in", "not_in"):
            value = config.get("filter_value")
            if isinstance(value, (str, int, float)):
                return {**item, "filter_config": {**config, "filter_value": [value]}}
        return item

    def to_internal_value(self, data):
        if isinstance(data, dict) and isinstance(data.get("filters"), list):
            data = {
                **data,
                "filters": [
                    self._normalize_global_filter(item) for item in data["filters"]
                ],
            }
        return super().to_internal_value(data)


class DashboardPreviewQuerySerializer(StrictInputSerializer):
    query_config = DashboardReadFilterQuerySerializer(required=True)
    allow_sampled = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Deprecated compatibility parameter; accepted but ignored. "
            "The response explicitly labels exact, rollup, or unavailable provenance."
        ),
    )

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


class DashboardSampleOptInSerializer(StrictInputSerializer):
    allow_sampled = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Deprecated compatibility parameter; accepted but ignored. "
            "The response explicitly labels exact, rollup, or unavailable provenance."
        ),
    )

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


class DashboardRefreshQuerySerializer(StrictInputSerializer):
    """Query parameters shared by exact dashboard execution endpoints."""

    refresh = serializers.BooleanField(required=False, default=False)

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


class DashboardQuerySeriesPointSerializer(serializers.Serializer):
    # Distribution points carry bucket bounds instead of a timestamp.
    timestamp = serializers.CharField(required=False)
    bucket_start = serializers.FloatField(required=False)
    bucket_end = serializers.FloatField(required=False)
    value = serializers.FloatField(allow_null=True)
    # Derived-metric points only: the persisted 95% interval of the run's window
    # value. Null bounds mean no interval exists; ci_reason says why.
    ci_low = serializers.FloatField(allow_null=True, required=False)
    ci_high = serializers.FloatField(allow_null=True, required=False)
    ci_reason = serializers.CharField(allow_blank=True, required=False)


class DashboardQuerySeriesSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True)
    data = DashboardQuerySeriesPointSerializer(many=True)
    # Whole-window value of the series (exact trace reads only).
    aggregate_value = serializers.FloatField(allow_null=True, required=False)


class DashboardQueryMetricResultSerializer(serializers.Serializer):
    id = serializers.CharField(allow_blank=True)
    name = serializers.CharField(allow_blank=True)
    aggregation = serializers.ChoiceField(choices=DASHBOARD_AGGREGATIONS)
    unit = serializers.CharField(allow_blank=True)
    series = DashboardQuerySeriesSerializer(many=True)
    # Optional for older responses and ordinary widgets; never supplied by a draft.
    derived_context = DerivedMetricDashboardContextSerializer(
        read_only=True, required=False
    )
    # The formatters set series_total and series_truncated (absent only on a
    # snapshot an older build cached); _execute_ch_query_config sets
    # series_shown on every metric that has series_total, cache hits included.
    series_total = serializers.IntegerField(min_value=0, required=False)
    series_truncated = serializers.BooleanField(required=False)
    series_shown = serializers.IntegerField(min_value=0, required=False)
    # Distribution only: rows from the same filters that carry no numeric score.
    unscored_count = serializers.IntegerField(min_value=0, required=False)
    # Groups left out because their label holds a link that could not be
    # checked for a private call recording. Absent where none was.
    breakdown_values_omitted = serializers.IntegerField(min_value=1, required=False)
    query_complete = serializers.BooleanField(required=False)
    query_sampled = serializers.BooleanField(required=False)
    query_status = serializers.ChoiceField(
        choices=["complete", "degraded"], required=False
    )
    query_error_code = serializers.ChoiceField(
        choices=[
            "sample_limit",
            "read_budget_exceeded",
            "query_failed",
            "bounded_shape_unavailable",
            "invalid_window",
            "malformed_result",
        ],
        required=False,
    )
    query_exact = serializers.BooleanField(required=False)
    query_provenance = serializers.ChoiceField(
        choices=[
            "exact_snapshot",
            "materialized_rollup",
            "authorized_empty_scope",
            "bounded_unavailable",
        ],
        required=False,
    )
    query_sampling_strategy = serializers.CharField(required=False)
    query_sampling_interval_seconds = serializers.IntegerField(
        min_value=1, required=False
    )
    query_sample_limit = serializers.IntegerField(min_value=1, required=False)
    query_sample_per_bucket = serializers.IntegerField(min_value=1, required=False)


class DashboardQueryTimeRangeResultSerializer(serializers.Serializer):
    start = serializers.CharField()
    end = serializers.CharField()


class DashboardQueryResultSerializer(serializers.Serializer):
    metrics = DashboardQueryMetricResultSerializer(many=True)
    time_range = DashboardQueryTimeRangeResultSerializer()
    granularity = serializers.ChoiceField(choices=DASHBOARD_GRANULARITIES)
    query_complete = serializers.BooleanField(required=False)
    query_status = serializers.ChoiceField(
        choices=["complete", "degraded", "pending"], required=False
    )
    query_sampled = serializers.BooleanField(required=False)
    query_exact = serializers.BooleanField(required=False)
    query_provenance = serializers.ChoiceField(
        choices=[
            "exact_snapshot",
            "materialized_rollup",
            "authorized_empty_scope",
            "bounded_unavailable",
        ],
        required=False,
    )
    query_error_code = serializers.ChoiceField(
        choices=[
            "sample_limit",
            "read_budget_exceeded",
            "query_failed",
            "bounded_shape_unavailable",
            "invalid_window",
            "malformed_result",
        ],
        required=False,
    )
    query_sampling_strategy = serializers.CharField(required=False)
    query_count = serializers.IntegerField(min_value=0, max_value=256, required=False)
    query_rows_returned = serializers.IntegerField(min_value=0, required=False)
    query_elapsed_ms = serializers.FloatField(min_value=0, required=False)
    query_completed_at = serializers.DateTimeField(required=False)
    query_cached = serializers.BooleanField(required=False)
    query_refresh_failed = serializers.BooleanField(required=False)
    query_refreshing = serializers.BooleanField(required=False)
    query_queued = serializers.BooleanField(required=False)
    query_snapshot_version_ceiling = serializers.IntegerField(
        min_value=1, required=False
    )
    query_snapshot_capture_count = serializers.IntegerField(min_value=0, required=False)
    query_snapshot_relation_count = serializers.IntegerField(
        min_value=0, required=False
    )


class DashboardQueryApiResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = DashboardQueryResultSerializer()


class DashboardMetricCatalogItemSerializer(serializers.Serializer):
    name = serializers.CharField()
    property_id = serializers.CharField()
    property_kind = serializers.ChoiceField(
        choices=[
            "system_attribute",
            "custom_attribute",
            "eval_config",
            "eval_template",
            "annotation",
            "dataset_column",
            "metric_field",
        ],
    )
    display_name = serializers.CharField(required=False, allow_blank=True)
    category = serializers.CharField(required=False, allow_blank=True)
    source = serializers.CharField(required=False, allow_blank=True)
    sources = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=True
    )
    type = serializers.CharField(required=False, allow_blank=True)
    unit = serializers.CharField(required=False, allow_blank=True)
    output_type = serializers.CharField(required=False, allow_blank=True)
    eval_template_id = serializers.UUIDField(required=False)
    role = serializers.ChoiceField(choices=["metric", "dimension"], required=False)
    choices = serializers.ListField(
        child=JsonValueField(), required=False, allow_empty=True
    )
    choice_options = serializers.ListField(
        child=JsonValueField(), required=False, allow_empty=True
    )
    allowed_aggregations = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=True
    )
    data_type = serializers.CharField(required=False, allow_blank=True)
    attribute_types = serializers.ListField(
        child=serializers.ChoiceField(
            choices=["string", "number", "boolean", "array", "map", "json"]
        ),
        required=False,
        allow_empty=True,
    )
    attribute_types_exact = serializers.BooleanField(required=False)
    # Active-version descriptors, not current metric values. Other property
    # families keep their existing shape and need not supply these fields.
    column_id = serializers.CharField(required=False)
    metric_id = serializers.UUIDField(required=False)
    project_id = serializers.UUIDField(required=False)
    version_id = serializers.UUIDField(required=False)
    version = serializers.IntegerField(min_value=1, required=False)
    kind = serializers.ChoiceField(
        choices=DerivedMetricVersion.Kind.choices, required=False
    )
    level = serializers.ChoiceField(
        choices=DerivedMetricVersion.Level.choices, required=False
    )
    source_level = serializers.ChoiceField(
        choices=DerivedMetricVersion.Level.choices, required=False
    )
    projection = serializers.ChoiceField(
        choices=("", "per_user", "user_metric"), required=False, allow_blank=True
    )
    value_format = serializers.CharField(required=False, allow_blank=True)
    value_labels = serializers.DictField(
        child=serializers.CharField(trim_whitespace=False), required=False
    )
    definition_hash = serializers.RegexField(r"^[0-9a-f]{64}$", required=False)
    group_dims = serializers.ListField(child=serializers.CharField(), required=False)
    operators = serializers.ListField(child=serializers.CharField(), required=False)
    filterable = serializers.BooleanField(required=False)


class DashboardMetricsCatalogResultSerializer(serializers.Serializer):
    metrics = DashboardMetricCatalogItemSerializer(many=True)
    # Optional for the legacy unpaginated response; always present when any
    # catalog filter or pagination query parameter selects the bounded shape.
    total = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    total_is_exact = serializers.BooleanField(required=False)
    category_counts = serializers.DictField(
        child=serializers.IntegerField(min_value=0),
        required=False,
    )
    category_counts_exact = serializers.BooleanField(required=False)
    page = serializers.IntegerField(min_value=1, required=False)
    page_size = serializers.IntegerField(
        min_value=1,
        max_value=_DASHBOARD_CATALOG_MAX_PAGE_SIZE,
        required=False,
    )
    has_more = serializers.BooleanField(required=False)
    next_cursor = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=False,
        max_length=_PROPERTY_CATALOG_CURSOR_MAX_BYTES,
    )
    catalog_epoch = serializers.IntegerField(
        min_value=1, max_value=65_535, required=False
    )
    catalog_revision = serializers.IntegerField(min_value=1, required=False)
    activation_fingerprint = serializers.RegexField(r"^[0-9a-f]{64}$", required=False)
    query_complete = serializers.BooleanField(
        required=False,
        help_text="Whether this page read completed, not whether all source history is indexed.",
    )
    query_exact = serializers.BooleanField(required=False)
    # Retain partial for compatibility with older catalog responses.
    query_status = serializers.ChoiceField(
        choices=["complete", "partial"], required=False
    )
    query_provenance = serializers.ChoiceField(
        choices=["activated_property_catalog", "current_property_catalog"],
        required=False,
    )


class DashboardMetricsCatalogResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = DashboardMetricsCatalogResultSerializer()


class CommaSeparatedListField(serializers.Field):
    """Query-param helper for explicit comma-separated lists."""

    swagger_empty_input_default = ""

    class Meta:
        swagger_schema_fields = {
            "type": "string",
            "default": "",
        }

    def run_validation(self, data=serializers.empty):
        value = super().run_validation(data)
        if data is serializers.empty:
            return self.to_internal_value(value)
        return value

    def to_internal_value(self, data):
        if data in (None, ""):
            return []
        if isinstance(data, (list, tuple)):
            items = data
        else:
            items = str(data).split(",")
        return [str(item).strip() for item in items if str(item).strip()]

    def to_representation(self, value):
        if isinstance(value, str):
            return value
        return value or []


class DashboardMetricsCatalogQuerySerializer(StrictInputSerializer):
    """Strict query contract for the unified dashboard property catalog."""

    workflow = serializers.ChoiceField(
        choices=("observability", "dataset", "simulation"),
        required=False,
    )
    project_ids = CommaSeparatedListField(required=False, default=list)
    agent_definition_id = serializers.UUIDField(required=False)
    per_eval_config = serializers.BooleanField(required=False, default=False)
    exclude_custom_attributes = serializers.BooleanField(
        required=False,
        default=False,
    )
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=_DASHBOARD_CATALOG_SEARCH_MAX_CHARS,
        trim_whitespace=True,
    )
    category = serializers.ChoiceField(
        choices=("", *DASHBOARD_METRIC_TYPES, "metric"),
        required=False,
        allow_blank=True,
        default="",
    )
    # DRF's metaclass pops declared fields, so Field.context stays intact.
    context = serializers.ChoiceField(  # type: ignore[assignment]
        choices=(
            "sessions",
            "spans",
            "traces",
            "users",
            "task_sessions",
            "task_spans",
            "task_traces",
            "task",
            "tasks",
        ),
        required=False,
        help_text=(
            "Unified cursor catalog context. Native user metrics require explicit "
            "users; source=users alone does not admit them. Trace fields stay disabled."
        ),
    )
    level = serializers.ChoiceField(
        choices=DerivedMetricVersion.Level.choices,
        required=False,
        help_text="Filter by the active definition's source grain, before projection.",
    )
    role = serializers.ChoiceField(
        choices=("", "metric", "dimension"),
        required=False,
        allow_blank=True,
        default="",
    )
    # Cursor mode only: serve only sources DASHBOARD_METRIC_SOURCES accepts.
    dashboard_query = serializers.BooleanField(required=False, default=False)
    source = serializers.ChoiceField(
        choices=("", *PROPERTY_CATALOG_METRIC_SOURCES),
        required=False,
        allow_blank=True,
        default="",
    )
    page = serializers.IntegerField(required=False, min_value=1)
    page_size = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=_DASHBOARD_CATALOG_MAX_PAGE_SIZE,
    )
    cursor_mode = serializers.BooleanField(required=False, default=False)
    cursor = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=_PROPERTY_CATALOG_CURSOR_MAX_BYTES,
    )

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    def validate_project_ids(self, value):
        return _validate_property_catalog_project_ids(value)

    def validate_search(self, value):
        if len(value.encode("utf-8")) > _PROPERTY_CATALOG_MAX_SEARCH_BYTES:
            raise serializers.ValidationError(
                f"Search exceeds {_PROPERTY_CATALOG_MAX_SEARCH_BYTES} UTF-8 bytes"
            )
        return value

    def validate(self, attrs):
        cursor = attrs.get("cursor")
        cursor_mode = attrs.get("cursor_mode", False)
        if not cursor_mode:
            errors = {
                field: f"{field} requires cursor_mode=true"
                for field in ("context", "level")
                if field in attrs
            }
            if attrs.get("category") == "metric":
                errors["category"] = "category=metric requires cursor_mode=true"
            if errors:
                raise serializers.ValidationError(errors)
        if cursor and not cursor_mode:
            raise serializers.ValidationError(
                {"cursor_mode": "cursor_mode=true is required with cursor"}
            )
        if cursor_mode and "page_size" not in attrs:
            raise serializers.ValidationError(
                {"page_size": "page_size is required in cursor mode"}
            )
        if cursor_mode and attrs.get("page_size", 0) > _PROPERTY_CATALOG_MAX_PAGE_SIZE:
            raise serializers.ValidationError(
                {
                    "page_size": (
                        "page_size must be at most "
                        f"{_PROPERTY_CATALOG_MAX_PAGE_SIZE} in cursor mode"
                    )
                }
            )
        if cursor_mode and "page" in attrs:
            raise serializers.ValidationError(
                {"page": "page is not supported in cursor mode"}
            )
        if cursor_mode and attrs.get("exclude_custom_attributes"):
            raise serializers.ValidationError(
                {
                    "exclude_custom_attributes": (
                        "cursor mode is the unified all-property catalog"
                    )
                }
            )
        if cursor_mode and attrs.get("workflow"):
            raise serializers.ValidationError(
                {"workflow": "workflow is not supported in unified cursor mode"}
            )
        if (
            cursor_mode
            and attrs.get("category") == "custom_attribute"
            and attrs.get("source")
        ):
            try:
                attrs["source"] = normalize_custom_attribute_source(attrs["source"])
            except ValueError as exc:
                raise serializers.ValidationError({"source": str(exc)}) from exc
        if not cursor_mode and attrs.get("role"):
            raise serializers.ValidationError(
                {"role": "role requires cursor_mode=true"}
            )
        if (
            not cursor_mode
            and attrs.get("source")
            and attrs["source"] not in DASHBOARD_METRIC_SOURCES
        ):
            raise serializers.ValidationError(
                {"source": ("Logical property sources require cursor_mode=true")}
            )
        return attrs


class DashboardFilterValuesQuerySerializer(serializers.Serializer):
    property_id = _ExactAttributeCharField(
        required=False,
        allow_blank=False,
        max_length=MAX_CUSTOM_PROPERTY_ID_BYTES,
        help_text=(
            "Stable namespaced property identity returned by the metrics catalog. "
            "Legacy metric_name/metric_type remain accepted during migration."
        ),
    )
    metric_name = _ExactAttributeCharField(required=False, allow_blank=False)
    metric_type = serializers.ChoiceField(
        choices=[
            "system_metric",
            "eval_metric",
            "annotation_metric",
            "custom_attribute",
            "custom_column",
        ],
        required=False,
    )
    source = serializers.ChoiceField(
        choices=[
            "traces",
            "spans",
            "sessions",
            "users",
            "voice_calls",
            "prompts",
            "datasets",
            "dataset_column",
            "simulation",
            "both",
            "all",
        ],
        required=False,
        default="traces",
    )
    # Keep the established comma-separated query-string/OpenAPI default while
    # ``CommaSeparatedListField.run_validation`` normalizes an omitted value to
    # the runtime list contract consumed by the scoped readers.
    project_ids = CommaSeparatedListField(required=False, default="")
    dataset_id = serializers.UUIDField(required=False)
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        # The selector enforces the same limit in encoded UTF-8 bytes.  This
        # character cap keeps obviously oversized requests out of every
        # source-specific branch before any database work.
        max_length=_PROPERTY_CATALOG_MAX_SEARCH_BYTES,
    )
    page_size = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=_FILTER_VALUE_MAX_PAGE_SIZE,
    )
    cursor = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=_PROPERTY_CATALOG_CURSOR_MAX_BYTES,
    )
    attribute_type = serializers.ChoiceField(
        choices=["string", "number", "boolean", "array", "map", "json"],
        required=False,
    )

    def validate_page_size(self, value):
        max_page_size = min(
            settings.DASHBOARD_FILTER_VALUE_MAX_PAGE_SIZE,
            settings.PROPERTY_CATALOG_MAX_PAGE_SIZE,
        )
        if value > max_page_size:
            raise serializers.ValidationError(
                f"page_size must be at most {max_page_size}"
            )
        return value

    def validate_project_ids(self, value):
        return _validate_property_catalog_project_ids(value)

    def validate(self, attrs):
        property_id = attrs.get("property_id")
        if property_id:
            try:
                decoded = parse_property_registry_id(property_id)
            except ValueError as exc:
                raise serializers.ValidationError({"property_id": str(exc)}) from exc
            supplied_name = attrs.get("metric_name")
            supplied_type = attrs.get("metric_type")
            if supplied_name is not None and supplied_name != decoded["metric_name"]:
                # A persisted filter keeps the native column spelling
                # (``user_id``) beside the one canonical registry identity
                # (``system_attribute:sessions:user``), and
                # ``validate_property_filter_binding`` admits exactly that
                # pair.  The registry owns that alias rule, so ask it before
                # rejecting: comparing the spellings for equality here refused
                # a payload the persisted filter, the catalog manifest and the
                # value picker all treat as one property.  A genuine mismatch
                # still fails, under this same field.
                try:
                    validate_property_metric_binding(
                        property_id,
                        metric_name=supplied_name,
                        metric_type=decoded["metric_type"],
                    )
                except ValueError as exc:
                    raise serializers.ValidationError(
                        {"metric_name": "metric_name does not match property_id"}
                    ) from exc
            if supplied_type is not None and supplied_type != decoded["metric_type"]:
                raise serializers.ValidationError(
                    {"metric_type": "metric_type does not match property_id"}
                )
            try:
                validate_property_metric_binding(
                    property_id,
                    metric_name=decoded["metric_name"],
                    metric_type=decoded["metric_type"],
                    source=attrs.get("source"),
                )
            except ValueError as exc:
                raise serializers.ValidationError({"property_id": str(exc)}) from exc
            attrs["metric_name"] = decoded["metric_name"]
            attrs["metric_type"] = decoded["metric_type"]
            # Keep the decoded definition kind in the internal request
            # contract. Eval config and eval template UUIDs share the same
            # native metric family, so downstream adapters must not guess the
            # definition type from UUID lookup order.
            attrs["_property_kind"] = decoded["property_kind"]
            # Preserve the logical native adapter when the public transport
            # source is normalized (prompt eval UUIDs are not Observe configs).
            attrs["_definition_source"] = attrs.get("source", "traces")
        elif not attrs.get("metric_name"):
            raise serializers.ValidationError(
                {"metric_name": "metric_name or property_id is required"}
            )
        else:
            attrs.setdefault("metric_type", "system_metric")
        if attrs["metric_type"] == "custom_attribute":
            try:
                attrs["source"] = normalize_custom_attribute_source(
                    attrs.get("source", "traces")
                )
            except ValueError as exc:
                raise serializers.ValidationError({"source": str(exc)}) from exc
        else:
            attrs["source"] = property_value_transport_source(
                attrs.get("source", "traces")
            )
        if attrs.get("cursor") and "page_size" not in attrs:
            raise serializers.ValidationError(
                {"page_size": "page_size is required with cursor"}
            )
        return attrs

    def validate_search(self, value):
        # Import lazily so serializer/OpenAPI discovery does not initialize the
        # ClickHouse client package.  The shared validator also catches a
        # 512-character non-ASCII value whose UTF-8 representation exceeds the
        # actual 512-byte query contract.
        from tracer.services.clickhouse.attribute_reads import (
            InvalidAttributeSearch,
            validate_attribute_search,
        )

        try:
            return validate_attribute_search(value)
        except InvalidAttributeSearch as exc:
            raise serializers.ValidationError(str(exc)) from exc


class DashboardFilterValueOptionSerializer(serializers.Serializer):
    """One filter-picker option with optional custom-attribute provenance.

    ``type`` is additive so existing system/eval/annotation/dataset options
    keep their established ``value``/``label`` shape.  Custom-attribute
    options populate it from ``AttributeValueRow.type`` so an overflow-array
    member cannot be mistaken for a typed-Map text value by API consumers.
    """

    value = JsonValueField(allow_null=True)
    label = serializers.CharField()
    type = serializers.ChoiceField(
        choices=["string", "number", "boolean", "array", "map", "json"],
        required=False,
    )
    # Annotator options retain these established optional presentation fields.
    name = serializers.CharField(required=False)
    email = serializers.CharField(required=False)
    description = serializers.CharField(required=False)
    # Additive: the sessions that carried a System field's value over the
    # read's 7-day window (a trace with no session counts as one).
    count = serializers.IntegerField(required=False, min_value=0)


class DashboardFilterValuesResultSerializer(serializers.Serializer):
    query_exact = serializers.BooleanField(required=False)
    values = DashboardFilterValueOptionSerializer(many=True)
    query_complete = serializers.BooleanField(
        required=False,
        help_text="Whether this page read completed, not whether all source history is indexed.",
    )
    # Retain partial for compatibility with older catalog responses. Native
    # readers still report their actual sampling/degraded status.
    query_status = serializers.ChoiceField(
        choices=["complete", "sampled", "degraded", "partial"],
        required=False,
    )
    query_error_code = serializers.ChoiceField(
        choices=["sample_limit", "read_budget_exceeded", "query_failed"],
        required=False,
    )
    query_window_start = serializers.DateTimeField(required=False)
    query_window_end = serializers.DateTimeField(required=False)
    query_window_mode = serializers.ChoiceField(
        choices=["frozen_snapshot"],
        required=False,
    )
    query_count = serializers.IntegerField(required=False, min_value=0)
    has_more = serializers.BooleanField(required=False)
    browse_status = serializers.ChoiceField(
        choices=["continuation", "exhausted", "limit_reached"],
        required=False,
    )
    next_cursor = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=False,
    )
    attribute_type = serializers.ChoiceField(
        choices=["string", "number", "boolean", "array", "map", "json"],
        required=False,
    )
    attribute_types = serializers.ListField(
        child=serializers.ChoiceField(
            choices=["string", "number", "boolean", "array", "map", "json"]
        ),
        required=False,
        allow_empty=True,
    )
    attribute_types_exact = serializers.BooleanField(required=False)
    catalog_epoch = serializers.IntegerField(
        min_value=1, max_value=65_535, required=False
    )
    catalog_revision = serializers.IntegerField(min_value=1, required=False)
    activation_fingerprint = serializers.RegexField(r"^[0-9a-f]{64}$", required=False)
    query_provenance = serializers.ChoiceField(
        choices=["activated_property_catalog", "current_property_catalog"],
        required=False,
    )


class DashboardFilterValuesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = DashboardFilterValuesResultSerializer()


class DashboardResolveWorkspaceSerializer(serializers.Serializer):
    """The workspace that owns a dashboard, used by cross-workspace links."""

    workspace_id = serializers.UUIDField()
    workspace_name = serializers.CharField(allow_blank=True)


class DashboardResolveWorkspaceResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = DashboardResolveWorkspaceSerializer()


DASHBOARD_EXPORT_SCHEMA_VERSION = 1
DASHBOARD_IMPORT_MAX_WIDGETS = 100


class DashboardWidgetExportSerializer(StrictInputSerializer):
    """Portable widget definition used by dashboard JSON export/import."""

    name = serializers.CharField(max_length=255, allow_blank=False)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    position = serializers.IntegerField(required=False, default=0, min_value=0)
    width = serializers.IntegerField(
        required=False, default=12, min_value=1, max_value=12
    )
    height = serializers.IntegerField(
        required=False,
        default=4,
        min_value=1,
        max_value=DASHBOARD_WIDGET_MAX_HEIGHT,
    )
    query_config = serializers.JSONField(required=False, default=dict)
    chart_config = serializers.JSONField(required=False, default=dict)

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    def validate_name(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Widget name cannot be empty.")
        return value.strip()

    def validate_query_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("query_config must be a JSON object.")
        if value.get("metrics"):
            serializer = DashboardQuerySerializer(data=value)
            if not serializer.is_valid():
                raise serializers.ValidationError(serializer.errors)
        return value

    def validate_chart_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("chart_config must be a JSON object.")
        if "chart_type" in value and value["chart_type"] not in DASHBOARD_CHART_TYPES:
            raise serializers.ValidationError(
                f"chart_type must be one of: {', '.join(DASHBOARD_CHART_TYPES)}"
            )
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        message = chart_query_mismatch(
            attrs.get("chart_config"), attrs.get("query_config")
        )
        if message is not None:
            raise serializers.ValidationError({"chart_config": message})
        return attrs


class DashboardExportDashboardSerializer(StrictInputSerializer):
    """Portable dashboard body inside a versioned export/import envelope."""

    name = serializers.CharField(max_length=255, allow_blank=False)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    widgets = DashboardWidgetExportSerializer(many=True, required=False, default=list)

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    def validate_name(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Dashboard name cannot be empty.")
        return value.strip()

    def validate_widgets(self, value):
        if len(value) > DASHBOARD_IMPORT_MAX_WIDGETS:
            raise serializers.ValidationError(
                f"A dashboard import may contain at most "
                f"{DASHBOARD_IMPORT_MAX_WIDGETS} widgets."
            )
        return value


class DashboardExportPayloadSerializer(StrictInputSerializer):
    """Versioned JSON envelope for exporting and importing a dashboard."""

    schema_version = serializers.IntegerField()
    exported_at = serializers.DateTimeField(required=False, allow_null=True)
    dashboard = DashboardExportDashboardSerializer()

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}

    def validate_schema_version(self, value):
        if value != DASHBOARD_EXPORT_SCHEMA_VERSION:
            raise serializers.ValidationError(
                f"Unsupported schema_version: {value}. "
                f"Supported version: {DASHBOARD_EXPORT_SCHEMA_VERSION}."
            )
        return value


class DashboardExportResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = DashboardExportPayloadSerializer()


class DashboardDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = DashboardDetailSerializer()
