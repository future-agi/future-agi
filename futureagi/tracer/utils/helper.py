import json
from collections.abc import MutableMapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypedDict

import pandas as pd
from rest_framework import serializers

from model_hub.models.choices import AnnotationTypeChoices, DataTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from tracer.models.custom_eval_config import CustomEvalConfig, EvalOutputType
from tracer.models.why import RESCORE_CONFIG_KEY
from tracer.utils.constants import (
    LIST_OPS,
    NO_VALUE_OPS,
    RANGE_OPS,
    SPAN_ATTR_ALLOWED_OPS,
)
from tracer.utils.filter_operators import FILTER_TYPE_ALLOWED_OPS


@dataclass
class FieldConfig:
    id: str
    name: str
    is_visible: bool
    group_by: str | None = None
    output_type: str | None = None
    reverse_output: bool | None = None
    annotation_label_type: AnnotationTypeChoices | None = None
    choices: list[str] | None = (None,)
    settings: dict | None = None
    choices_map: dict | None = None
    eval_template_id: str | None = None
    # Eval rows can target a span or a trace.  The Observe count tile uses this
    # as presentation metadata only; unknown/session targets intentionally
    # remain null so the UI does not invent a glyph.
    target_type: str | None = None
    annotators: dict | None = None
    # When set, this column renders a sub-field (e.g. "reason") of a parent
    # eval column identified by parent_eval_id. Lets the frontend pull the
    # value from eval_outputs without parsing the id.
    source_field: str | None = None
    parent_eval_id: str | None = None


def _attach_system_property_identity(
    config: list[dict], *, definition_source: str, property_source: str = "traces"
) -> list[dict]:
    """Stamp list-column definitions with their stable registry identity."""

    # Import locally: this helper is imported while Django app modules are
    # initializing, whereas the registry itself is deliberately framework-free.
    from tracer.utils.property_registry import canonical_system_attribute_name

    for item in config:
        field_id = str(item.get("id") or "")
        if not field_id:
            continue
        if item.get("property_id"):
            continue
        canonical_name = canonical_system_attribute_name(definition_source, field_id)
        item["property_id"] = f"system_attribute:{definition_source}:{canonical_name}"
        item["property_kind"] = "system_attribute"
        # The logical namespace remains in the ID while property_source names
        # the physical value/filter transport (for example spans use traces).
        item["property_source"] = property_source
    return config


def get_sort_query(sort_by, sort_order="desc"):
    """
    Returns sort query based on sort_by parameter and sort order
    Args:
        sort_by (str): Field to sort by
        sort_order (str): Sort order ('asc' or 'desc'), defaults to 'desc'
    Returns:
        str: Sort query string with appropriate prefix
    """
    prefix = "" if sort_order == "asc" else "-"

    match sort_by:
        case "created_at":
            return f"{prefix}created_at"
        case "updated_at":
            return f"{prefix}updated_at"
        case "name":
            return f"{prefix}name"
        case _:
            return f"{prefix}created_at"  # Default sort by created_at


def get_default_trace_config():
    """Default columns for trace list — ordered by usefulness.

    Priority logic:
    1. Identity — what is this trace?
    2. Status — did it work?
    3. Performance — how long, how much?
    4. Content — what went in/out?
    5. Context — who, when, tags
    """
    config = [
        FieldConfig(id="trace_name", name="Trace Name", is_visible=True, group_by=None),
        FieldConfig(id="input", name="Input", is_visible=True, group_by=None),
        FieldConfig(id="output", name="Output", is_visible=True, group_by=None),
        FieldConfig(id="start_time", name="Timestamp", is_visible=True, group_by=None),
        FieldConfig(id="status", name="Status", is_visible=True, group_by=None),
        FieldConfig(id="issues", name="Issues", is_visible=True, group_by=None),
        FieldConfig(id="latency", name="Latency", is_visible=True, group_by=None),
        FieldConfig(id="total_tokens", name="Tokens", is_visible=True, group_by=None),
        FieldConfig(id="cost", name="Total Cost", is_visible=True, group_by=None),
        FieldConfig(id="model", name="Model", is_visible=True, group_by=None),
        FieldConfig(id="tags", name="Tags", is_visible=True, group_by=None),
        FieldConfig(id="user_id", name="User Id", is_visible=True, group_by=None),
        # Hidden by default — available via Display > View columns
        FieldConfig(id="trace_id", name="Trace Id", is_visible=False, group_by=None),
        FieldConfig(
            id="prompt_tokens", name="Prompt Tokens", is_visible=False, group_by=None
        ),
        FieldConfig(
            id="completion_tokens",
            name="Completion Tokens",
            is_visible=False,
            group_by=None,
        ),
        FieldConfig(id="provider", name="Provider", is_visible=False, group_by=None),
        FieldConfig(
            id="session_id", name="Session Id", is_visible=False, group_by=None
        ),
    ]

    parsed_config = list(map(asdict, config))
    return _attach_system_property_identity(parsed_config, definition_source="traces")


def get_default_span_config(*, include_user_fields: bool = False):
    config = [
        FieldConfig(id="span_name", name="Span Name", is_visible=True, group_by=None),
        FieldConfig(id="status", name="Status", is_visible=True, group_by=None),
        FieldConfig(id="input", name="Input", is_visible=True, group_by=None),
        FieldConfig(id="output", name="Output", is_visible=True, group_by=None),
        FieldConfig(id="latency_ms", name="Duration", is_visible=True, group_by=None),
        FieldConfig(id="total_tokens", name="Tokens", is_visible=True, group_by=None),
        FieldConfig(id="cost", name="Total Cost", is_visible=True, group_by=None),
        FieldConfig(id="model", name="Model", is_visible=True, group_by=None),
        FieldConfig(id="start_time", name="Timestamp", is_visible=True, group_by=None),
        # Hidden by default
        FieldConfig(id="span_id", name="Span Id", is_visible=False, group_by=None),
        FieldConfig(id="trace_id", name="Trace Id", is_visible=False, group_by=None),
        FieldConfig(
            id="prompt_tokens", name="Prompt Tokens", is_visible=False, group_by=None
        ),
        FieldConfig(
            id="completion_tokens",
            name="Completion Tokens",
            is_visible=False,
            group_by=None,
        ),
        FieldConfig(id="provider", name="Provider", is_visible=False, group_by=None),
    ]

    if include_user_fields:
        config.extend(
            [
                FieldConfig(
                    id="user_id", name="User Id", is_visible=True, group_by=None
                ),
                FieldConfig(
                    id="user_id_type",
                    name="User Id Type",
                    is_visible=False,
                    group_by=None,
                ),
                FieldConfig(
                    id="user_id_hash",
                    name="User Id Hash",
                    is_visible=False,
                    group_by=None,
                ),
            ]
        )

    parsed_config = list(map(asdict, config))
    return _attach_system_property_identity(parsed_config, definition_source="spans")


def get_default_project_version_config():
    config = [
        FieldConfig(id="run_name", name="Run Name", is_visible=True, group_by=None),
        FieldConfig(
            id="avg_cost", name="Avg. Cost", is_visible=True, group_by="System Metrics"
        ),
        FieldConfig(
            id="avg_latency",
            name="Avg. Latency",
            is_visible=True,
            group_by="System Metrics",
        ),
        FieldConfig(id="rank", name="Rank", is_visible=False, group_by=None),
    ]

    parsed_config = list(map(asdict, config))
    return parsed_config


def get_default_project_session_config():
    config = [
        FieldConfig(id="session_id", name="Session Id", is_visible=True, group_by=None),
        FieldConfig(
            id="first_message", name="First Message", is_visible=True, group_by=None
        ),
        FieldConfig(
            id="last_message", name="Last Message", is_visible=True, group_by=None
        ),
        FieldConfig(id="duration", name="Duration", is_visible=True, group_by=None),
        FieldConfig(id="total_cost", name="Total Cost", is_visible=True, group_by=None),
        FieldConfig(
            id="total_traces_count", name="Total Traces", is_visible=True, group_by=None
        ),
        FieldConfig(id="start_time", name="Start Time", is_visible=True, group_by=None),
        FieldConfig(id="end_time", name="End Time", is_visible=True, group_by=None),
        FieldConfig(id="user_id", name="User Id", is_visible=True, group_by=None),
        FieldConfig(
            id="user_id_type", name="User Id Type", is_visible=False, group_by=None
        ),
        FieldConfig(
            id="user_id_hash", name="User Id Hash", is_visible=False, group_by=None
        ),
        FieldConfig(
            id="total_tokens", name="Total Tokens", is_visible=False, group_by=None
        ),
    ]

    parsed_config = list(map(asdict, config))
    return _attach_system_property_identity(
        parsed_config,
        definition_source="sessions",
        property_source="sessions",
    )


def ensure_project_session_property_identities(config: list[dict]) -> list[dict]:
    """Return a response-safe copy of saved session columns with stable IDs.

    Existing projects may still carry session configs written before registry
    identities were added. Preserve any explicit non-system identity and stamp
    only legacy entries that do not have one.
    """
    # The builder the list is read with, so a header offers what the read can do.
    from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
        SessionPage,
    )

    copied_config = [
        {
            **item,
            "sortable": SessionPage.is_sortable_column(item.get("id")),
        }
        for item in config
    ]
    return _attach_system_property_identity(
        copied_config,
        definition_source="sessions",
        property_source="sessions",
    )


def update_column_config_based_on_metric_fields(
    column_config: list[dict], metric_fields: list[dict], *, context: str
) -> list[dict]:
    """Merge scoped B08 catalog descriptors without reading any metric values.

    Callers supply the complete descriptors for this authorized list/context
    from the property catalog, not one partial catalog page. Cell hydration is
    a separate, deferred page request. Saved visibility/order survive active-version
    edits; stale metric metadata does not.
    Existing non-metric columns and the caller's objects are left unchanged.
    """
    levels = {
        "sessions": {"conversation"},
        "spans": {"span"},
        "traces": set(),  # M12 remains closed.
        "users": {"user"},
    }
    if context not in levels:
        raise ValueError("Unknown metric column list context.")
    from tracer.services.derived_metrics.predicates import decode_metric_field_id

    descriptors = {}
    for item in metric_fields:
        if (
            item.get("property_kind") != "metric_field"
            or item.get("source") != context
            or item.get("level") not in levels[context]
        ):
            continue
        identity = item["property_id"]
        decode_metric_field_id(identity)
        if context == "users" and item.get("projection") not in {
            "per_user",
            "user_metric",
        }:
            continue
        value_type = item["type"]
        if item.get("projection") == "per_user" and value_type != "number":
            raise ValueError("Users projections must be numeric.")
        present = asdict(
            FieldConfig(
                id=identity,
                name=item["display_name"],
                is_visible=False,
                group_by="Metrics",
                output_type=value_type,
            )
        )
        present.update(
            property_id=identity,
            property_kind="metric_field",
            property_source=context,
            value_type=value_type,
            value_labels=dict(item.get("value_labels", {}))
            if value_type == "boolean"
            else {},
            unit=item["unit"],
            format=item["value_format"],
            projection=item["projection"],
            level=item["level"],
            source_level=item["source_level"],
            version=item["version"],
            version_id=item["version_id"],
            filterable=item["filterable"],
            hydration="deferred",
        )
        descriptors[identity] = present
    merged = []
    for saved in column_config or ():
        identity = saved.get("property_id") or saved.get("id", "")
        if identity.startswith("metric_field:"):
            current = descriptors.pop(identity, None)
            if current is not None:
                current["is_visible"] = saved.get("is_visible", False)
                merged.append(current)
        else:
            merged.append(dict(saved))
    return [*merged, *descriptors.values()]


def get_default_eval_task_config(is_project_name_visible=True):
    config = [
        FieldConfig(id="name", name="Task Name", is_visible=True, group_by=None),
        FieldConfig(
            id="filters_applied", name="Filters Applied", is_visible=True, group_by=None
        ),
        FieldConfig(
            id="created_at", name="Date Created", is_visible=True, group_by=None
        ),
        FieldConfig(
            id="evals_applied", name="Evals Applied", is_visible=True, group_by=None
        ),
        FieldConfig(
            id="sampling_rate", name="Sampling Rate", is_visible=True, group_by=None
        ),
        FieldConfig(id="last_run", name="Last Run", is_visible=True, group_by=None),
        FieldConfig(id="status", name="Status", is_visible=True, group_by=None),
    ]

    if is_project_name_visible:
        config.insert(
            1,
            FieldConfig(
                id="project_name", name="Project Name", is_visible=True, group_by=None
            ),
        )

    parsed_config = list(map(asdict, config))
    return parsed_config


def is_json(value: str) -> bool:
    try:
        json.loads(value)
        return True
    except json.JSONDecodeError:
        return False


def is_datetime(value: str) -> bool:
    try:
        pd.to_datetime(value)
        return True
    except (ValueError, TypeError):
        return False


def is_image(value: str) -> bool:
    return value.startswith(("data:image", "iVBORw0KGgo"))


def determine_value_type(value):
    # Determine data type based on value
    if isinstance(value, bool):
        return DataTypeChoices.BOOLEAN.value
    elif isinstance(value, int):
        return DataTypeChoices.INTEGER.value
    elif isinstance(value, float):
        return DataTypeChoices.FLOAT.value
    elif isinstance(value, list | tuple):
        return DataTypeChoices.ARRAY.value
    elif isinstance(value, dict):
        return DataTypeChoices.JSON.value
    elif isinstance(value, datetime):
        return DataTypeChoices.DATETIME.value
    elif isinstance(value, str):
        if is_json(value):
            return DataTypeChoices.JSON.value
        elif is_datetime(value):
            return DataTypeChoices.DATETIME.value
        elif is_image(value):
            return DataTypeChoices.IMAGE.value
        return DataTypeChoices.TEXT.value
    else:
        return DataTypeChoices.OTHERS.value


def update_column_config_based_on_eval_config(
    column_config: list[FieldConfig],
    custom_eval_configs: list[CustomEvalConfig],
    skip_choices: bool | None = False,
    is_simulator: bool = False,
    property_source: str | None = None,
    target_types: dict[str, str | None] | None = None,
    observed_choice_labels: dict[str, list[str]] | None = None,
    count_mode: bool = False,
):
    if not column_config:
        column_config = []

    resolved_property_source = property_source or (
        "simulation" if is_simulator else "traces"
    )
    target_types = target_types or {}
    observed_choice_labels = observed_choice_labels or {}

    for item in custom_eval_configs:
        eval_template_config = item.eval_template.config or {}
        output_type = eval_template_config.get("output", "score")
        choices = item.eval_template.choices if item.eval_template.choices else None
        choices_map = dict(item.eval_template.config.get("choices_map", {}) or {})
        config_id = str(item.id)
        target_type = target_types.get(config_id)
        if target_type not in {"span", "trace"}:
            target_type = None
        # Count-mode tiles have one column per config rather than one per
        # choice. Preserve declared labels, and give observed undeclared labels
        # a neutral tone so an old result never disappears or inherits a
        # misleading semantic color.
        if skip_choices:
            for label in observed_choice_labels.get(config_id, []):
                if label not in (None, ""):
                    choices_map.setdefault(str(label), "neutral")
            if choices and output_type == EvalOutputType.CHOICES.value:
                choices = list(
                    dict.fromkeys(
                        [*choices, *observed_choice_labels.get(config_id, [])]
                    )
                )

        # For simulator projects, don't add "Avg." prefix. Observe count tiles
        # show Pass/Fail and choice evals as counts, not averages.
        is_count_column = count_mode and output_type in (
            EvalOutputType.PASS_FAIL.value,
            EvalOutputType.CHOICES.value,
        )
        name_prefix = "" if is_simulator or is_count_column else "Avg. "

        eval_template_id = str(item.eval_template.id)

        if choices and output_type == EvalOutputType.CHOICES.value and not skip_choices:
            for choice in choices:
                present_config = FieldConfig(
                    id=str(item.id) + "**" + choice,
                    name=f"{name_prefix}{choice} ({item.name})",
                    group_by="Evaluation Metrics",
                    is_visible=True,
                    output_type=output_type,
                    reverse_output=item.eval_template.config.get(
                        "reverse_output", False
                    ),
                    choices_map=choices_map,
                    eval_template_id=eval_template_id,
                    target_type=target_type,
                )
                present_config = asdict(present_config)
                present_config.update(
                    {
                        "property_id": f"eval_config:{item.id}",
                        "property_kind": "eval_config",
                        "property_source": resolved_property_source,
                    }
                )
                if not any(
                    config["id"] == present_config["id"] for config in column_config
                ):
                    column_config.append(present_config)
        else:
            present_config = FieldConfig(
                id=str(item.id),
                name=f"{name_prefix}{item.name}",
                group_by="Evaluation Metrics",
                is_visible=True,
                output_type=output_type,
                reverse_output=item.eval_template.config.get("reverse_output", False),
                choices_map=choices_map,
                choices=choices,
                eval_template_id=eval_template_id,
                target_type=target_type,
            )
            present_config = asdict(present_config)
            present_config.update(
                {
                    "property_id": f"eval_config:{item.id}",
                    "property_kind": "eval_config",
                    "property_source": resolved_property_source,
                }
            )
            if not any(
                config["id"] == present_config["id"] for config in column_config
            ):
                column_config.append(present_config)

    return column_config


def _normalize_eval_output_type(output_type: str | None) -> str:
    """Normalize an eval ``output`` type for comparison (``Pass/Fail`` → ``PASS_FAIL``)."""
    return (output_type or "").replace("/", "_").replace(" ", "_").upper()


class EvalErrorScore(TypedDict):
    """All eval rows for a ``(trace, config)`` pair errored."""

    error: bool


class EvalChoicesScore(TypedDict):
    """CHOICES eval — ``{choice: percentage}`` across non-errored rows."""

    per_choice: dict[str, float]


class EvalMarkerScore(TypedDict, total=False):
    """Non-terminal / skipped lifecycle marker (no completed score, no error)."""

    status: str
    skipped_reason: str


class EvalNumericScore(TypedDict):
    """Completed numeric score — ``avg_score``/``pass_rate`` pre-scaled ×100."""

    avg_score: float | None
    pass_rate: float | None
    count: int


# Closed set of shapes emitted by ``pivot_eval_results`` per (trace, config).
PivotEvalScore = EvalErrorScore | EvalChoicesScore | EvalMarkerScore | EvalNumericScore


def flatten_eval_score_into_entry(
    entry: dict,
    config_id: str,
    scores: PivotEvalScore | Any,
    output_type: str | None,
) -> None:
    """Flatten one pivoted ``(trace, config)`` eval score onto a list-grid row.

    ``scores`` is the per-``(trace, config)`` value from
    ``TraceListQueryBuilder.pivot_eval_results`` — already averaged across the
    trace's spans (SQL ``avgIf``/``groupArray`` grouped by
    ``trace_id, custom_eval_config_id``). The list grids bind eval columns to
    flat row keys, so spread it:

    * CHOICES   → ``{config_id}**{choice}`` = per-choice percentage.
    * PASS_FAIL → ``{config_id}`` = pass rate (avg of ``output_bool``).
    * SCORE     → ``{config_id}`` = numeric avg (avg of ``output_float`` × 100).

    PASS_FAIL must use the pass rate, never the score: an eval that also wrote an
    ``output_float`` (e.g. deterministic evaluators) would otherwise surface the
    score field — frequently inverted vs the real pass/fail result. Non-dict /
    error / non-terminal markers are passed through under ``{config_id}`` so the
    grid can render an error/loading state.
    """
    if not isinstance(scores, dict):
        entry[config_id] = scores
        return
    if scores.get("per_choice"):
        for choice, pct in scores["per_choice"].items():
            entry[f"{config_id}**{choice}"] = pct
        return
    if "avg_score" in scores or "pass_rate" in scores:
        entry[config_id] = select_eval_score(scores, output_type)
        return
    entry[config_id] = scores


def select_eval_score(
    scores: EvalNumericScore, output_type: str | None
) -> float | None:
    """Pick the output-type-aware scalar from a pivoted score dict.

    PASS_FAIL → ``pass_rate`` (rate), everything else → ``avg_score``. Returns
    the value as-is (may be ``0.0``); ``None`` only when the field is absent.
    """
    if _normalize_eval_output_type(output_type) == "PASS_FAIL":
        return scores.get("pass_rate")
    return scores.get("avg_score")


def eval_output_type_for_config(config: CustomEvalConfig) -> str | None:
    """Read an eval config's configured ``output`` type from its template."""
    template = getattr(config, "eval_template", None)
    if template is None:
        return None
    return (getattr(template, "config", None) or {}).get("output")


def get_project_eval_configs(
    project_id,
) -> tuple[list[CustomEvalConfig], list[str]]:
    """Non-deleted eval configs for a project, read from PG (no ClickHouse).
    A Why re-score's own pinned copies (configs holding the re-score key) are
    left out.

    Replaces the CH ``dictGet('trace_dict',...)`` discovery scan on the voice
    endpoints. Uses the ``(project, created_at)`` index. Returns
    ``(eval_configs, eval_config_ids)``.
    """
    from django.db.models import Q

    qs = CustomEvalConfig.objects.filter(
        Q(config__isnull=True) | ~Q(config__has_key=RESCORE_CONFIG_KEY),
        project_id=project_id,
        deleted=False,
    ).select_related("eval_template")
    configs = list(qs)
    return configs, [str(c.id) for c in configs]


def _validate_span_attribute_filter(column_id, filter_config):
    """Enforce the SPAN_ATTRIBUTE type/op/value contract; raise on mismatch."""
    ftype = (filter_config.get("filter_type") or "").lower()
    fop = filter_config.get("filter_op")
    fval = filter_config.get("filter_value")

    if ftype not in SPAN_ATTR_ALLOWED_OPS:
        raise serializers.ValidationError(
            f"Filter {column_id!r}: unsupported filter_type {ftype!r} "
            f"for SPAN_ATTRIBUTE (expected one of {sorted(SPAN_ATTR_ALLOWED_OPS)})."
        )

    allowed = SPAN_ATTR_ALLOWED_OPS[ftype]
    if fop not in allowed:
        raise serializers.ValidationError(
            f"Filter {column_id!r}: filter_op {fop!r} is not valid for "
            f"filter_type {ftype!r}. Allowed: {sorted(allowed)}."
        )

    if fop in NO_VALUE_OPS:
        return

    if fop in RANGE_OPS:
        if not isinstance(fval, list) or len(fval) != 2:
            raise serializers.ValidationError(
                f"Filter {column_id!r}: {fop!r} requires a 2-element list, "
                f"got {fval!r}."
            )
        values_to_check = fval
    elif fop in LIST_OPS:
        if not isinstance(fval, list) or not fval:
            raise serializers.ValidationError(
                f"Filter {column_id!r}: {fop!r} requires a non-empty list, "
                f"got {fval!r}."
            )
        values_to_check = fval
    else:
        if fval is None:
            raise serializers.ValidationError(
                f"Filter {column_id!r}: {fop!r} requires a value."
            )
        values_to_check = [fval]

    if ftype == "number":
        for v in values_to_check:
            try:
                float(v)
            except (TypeError, ValueError):
                raise serializers.ValidationError(
                    f"Filter {column_id!r}: numeric filter_value must be "
                    f"coercible to float, got {v!r}."
                ) from None
    elif ftype == "boolean":
        # Strict native bool only.
        for v in values_to_check:
            if not isinstance(v, bool):
                raise serializers.ValidationError(
                    f"Filter {column_id!r}: boolean filter_value must be a "
                    f"native true/false, got {v!r}."
                )


def validate_filters_helper(value):
    if not value:
        return []

    REQUIRED_FILTER_KEYS = ["column_id", "filter_config"]
    VALID_FILTER_KEYS = {"column_id", "display_name", "filter_config"}
    REQUIRED_CONFIG_KEYS = ["filter_type", "filter_op"]
    VALID_CONFIG_KEYS = {"filter_type", "filter_op", "filter_value", "col_type"}

    for filter_item in value:
        if not isinstance(filter_item, dict):
            raise serializers.ValidationError("Each filter must be a dictionary.")

        missing_keys = [key for key in REQUIRED_FILTER_KEYS if key not in filter_item]
        if missing_keys:
            raise serializers.ValidationError(
                f"Missing required filter keys: {', '.join(missing_keys)}"
            )
        extra_keys = sorted(set(filter_item) - VALID_FILTER_KEYS)
        if extra_keys:
            raise serializers.ValidationError(
                f"Unknown filter keys: {', '.join(extra_keys)}"
            )

        filter_config = filter_item.get("filter_config")
        if not isinstance(filter_config, dict):
            raise serializers.ValidationError("Filter config must be a dictionary.")

        missing_keys = [key for key in REQUIRED_CONFIG_KEYS if key not in filter_config]
        if missing_keys:
            raise serializers.ValidationError(
                f"Missing required filter config keys: {', '.join(missing_keys)}"
            )
        extra_config_keys = sorted(set(filter_config) - VALID_CONFIG_KEYS)
        if extra_config_keys:
            raise serializers.ValidationError(
                f"Unknown filter config keys: {', '.join(extra_config_keys)}"
            )

        filter_type = filter_config.get("filter_type")
        filter_op = filter_config.get("filter_op")
        allowed_ops = FILTER_TYPE_ALLOWED_OPS.get(filter_type)
        if allowed_ops is None:
            raise serializers.ValidationError(
                f"Unsupported filter_type {filter_type!r}."
            )
        if filter_op not in allowed_ops:
            raise serializers.ValidationError(
                f"Unsupported filter_op {filter_op!r} for filter_type {filter_type!r}."
            )
        if filter_op in RANGE_OPS:
            filter_value = filter_config.get("filter_value")
            if not isinstance(filter_value, list) or len(filter_value) != 2:
                raise serializers.ValidationError(
                    f"Filter {filter_item.get('column_id')!r}: {filter_op!r} "
                    "requires a 2-element filter_value list."
                )
        elif filter_op in LIST_OPS:
            filter_value = filter_config.get("filter_value")
            if not isinstance(filter_value, list) or not filter_value:
                raise serializers.ValidationError(
                    f"Filter {filter_item.get('column_id')!r}: {filter_op!r} "
                    "requires a non-empty filter_value list."
                )
        elif filter_op not in NO_VALUE_OPS and "filter_value" not in filter_config:
            raise serializers.ValidationError(
                f"Filter {filter_item.get('column_id')!r}: {filter_op!r} requires filter_value."
            )

        col_type = filter_config.get("col_type")
        if col_type == "SPAN_ATTRIBUTE":
            _validate_span_attribute_filter(filter_item.get("column_id"), filter_config)

    return value


def validate_sort_params_helper(value):
    """Validate that each sort parameter has the required keys."""
    REQUIRED_SORT_KEYS = ["column_id", "direction"]
    VALID_DIRECTIONS = ["asc", "desc"]

    if not value:
        return []

    for sort_item in value:
        if not isinstance(sort_item, dict):
            raise serializers.ValidationError(
                "Each sort parameter must be a dictionary."
            )

        missing_keys = [key for key in REQUIRED_SORT_KEYS if key not in sort_item]
        if missing_keys:
            raise serializers.ValidationError(
                f"Missing required sort keys: {', '.join(missing_keys)}"
            )

        if "direction" in sort_item and sort_item["direction"] not in VALID_DIRECTIONS:
            raise serializers.ValidationError(
                f"Sort direction must be one of {VALID_DIRECTIONS}, got {sort_item['direction']}"
            )

    return value


def get_annotation_labels_for_project(project_id, organization=None, project_ids=None):
    """Find annotation labels that have at least one Score in a project.

    Labels may not have a direct ``project`` FK set (e.g. org-wide centralized
    labels), so we also look for labels referenced by Score records in the project.

    Pass ``project_ids`` (a list) instead of ``project_id`` to scope across
    multiple projects (org-scoped span listing).

    The score→project lookup is pinned to the direct-write-safe project source.
    It scopes on ``Score.tracer_project_id`` and never joins the removed legacy
    Postgres trace/span tables, regardless of rollout routing flags.
    """
    from django.db.models import Q

    from tracer.services.annotation_label_source import AnnotationLabelScoresProjectPG

    source = AnnotationLabelScoresProjectPG()
    if project_ids is not None:
        score_label_ids = set()
        for pid in project_ids:
            score_label_ids.update(source.label_ids_for_project(pid))
        owner_q = Q(project_id__in=project_ids)
    else:
        score_label_ids = source.label_ids_for_project(project_id)
        owner_q = Q(project_id=project_id)

    return AnnotationsLabels.objects.filter(
        owner_q | Q(id__in=score_label_ids),
        deleted=False,
    ).distinct()


def get_session_annotation_labels_for_project(project_id, *, label_model=None):
    """Find annotation labels that belong to a project's session grid.

    A label belongs to a project's session grid when it has the project FK,
    or it has at least one live Score on a session of that project
    (``trace_session_id`` not null and ``tracer_project_id`` = *project_id*).
    """
    import inspect

    from django.db.models import Q

    from tracer.services.annotation_label_source import AnnotationLabelScoresProjectPG

    model = AnnotationsLabels if label_model is None else label_model
    label_filter = model.objects.filter
    if not inspect.ismethod(label_filter):
        return label_filter(project_id=project_id, deleted=False)

    source = AnnotationLabelScoresProjectPG()
    score_label_ids = source.label_ids_for_project_sessions(project_id)
    return label_filter(
        Q(project_id=project_id) | Q(id__in=score_label_ids),
        deleted=False,
    ).distinct()


def get_annotation_labels_by_project(
    project_ids: list[str], organization=None
) -> dict[str, list[AnnotationsLabels]]:
    """Resolve annotation labels independently for each authorized project.

    Trace/span ids are tenant-local and annotation completeness is a
    per-project contract.  Returning a project-keyed mapping prevents org
    readers from treating the union of disjoint label sets as though every
    project required every label.  The Score relation is fetched once for the
    finite authorized project list; label metadata is fetched once and remains
    organization-scoped when the caller supplies the request organization.
    """

    from django.db.models import Q

    from tracer.services.annotation_label_source import AnnotationLabelScoresProjectPG

    normalized = tuple(dict.fromkeys(str(value) for value in project_ids if value))
    result: dict[str, list[AnnotationsLabels]] = {
        project_id: [] for project_id in normalized
    }
    if not normalized or organization is None:
        return result

    score_label_ids = AnnotationLabelScoresProjectPG().label_ids_by_project(
        list(normalized)
    )
    referenced_ids = {
        label_id for values in score_label_ids.values() for label_id in values
    }
    label_query = AnnotationsLabels.objects.filter(
        Q(project_id__in=normalized) | Q(id__in=referenced_ids),
        deleted=False,
    )
    label_query = label_query.filter(organization=organization)
    labels = list(label_query.distinct())
    labels_by_id = {str(label.id): label for label in labels}

    for label in labels:
        owner_project_id = str(label.project_id) if label.project_id else None
        if owner_project_id in result:
            result[owner_project_id].append(label)
    for project_id, label_ids in score_label_ids.items():
        seen = {str(label.id) for label in result[project_id]}
        for label_id in label_ids:
            label = labels_by_id.get(str(label_id))
            if label is not None and str(label.id) not in seen:
                result[project_id].append(label)
                seen.add(str(label.id))
    return result


def update_span_column_config_based_on_annotations(
    column_config: list[FieldConfig],
    annotation_labels: list[AnnotationsLabels],
    *,
    project_id=None,
    project_ids=None,
):
    from django.db.models import Q

    from model_hub.models.score import Score

    if not column_config:
        column_config = []

    # Batch-fetch distinct annotators for all labels in one query.
    # Scope to the requested tracer project(s) and trace/span scores so
    # org-level labels never leak annotators from other projects or datasets.
    label_ids = [label.id for label in annotation_labels]
    label_annotators_map: dict[str, dict] = {}
    if label_ids:
        score_qs = Score.no_workspace_objects.filter(
            label_id__in=label_ids,
            annotator_id__isnull=False,
        )
        if project_id is not None:
            score_qs = score_qs.filter(
                Q(trace_id__isnull=False) | Q(observation_span_id__isnull=False),
                tracer_project_id=project_id,
            )
        elif project_ids is not None:
            normalized_project_ids = tuple(
                dict.fromkeys(str(pid) for pid in project_ids if pid)
            )
            if normalized_project_ids:
                score_qs = score_qs.filter(
                    Q(trace_id__isnull=False) | Q(observation_span_id__isnull=False),
                    tracer_project_id__in=normalized_project_ids,
                )
            else:
                score_qs = score_qs.none()

        annotator_rows = (
            score_qs.order_by()
            .values("label_id", "annotator_id", "annotator__name", "annotator__email")
            .distinct()
        )

        # Build a map: label_id -> {user_id: {user_id, user_name}}
        for row in annotator_rows:
            lid = str(row["label_id"])
            uid = str(row["annotator_id"])
            if lid not in label_annotators_map:
                label_annotators_map[lid] = {}
            label_annotators_map[lid][uid] = {
                "user_id": uid,
                "user_name": (
                    row["annotator__name"] or row["annotator__email"] or "Unknown"
                ),
            }

    for label in annotation_labels:
        choices = []
        if label.type == AnnotationTypeChoices.CATEGORICAL.value:
            choices = [option["label"] for option in label.settings["options"]]

        label_type = label.type
        output_type = float

        if label_type == AnnotationTypeChoices.CATEGORICAL.value:
            output_type = "list"
        elif label_type == AnnotationTypeChoices.TEXT.value:
            output_type = "text"
        elif label_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
            output_type = "boolean"
        else:
            output_type = "float"

        present_config = FieldConfig(
            id=str(label.id),
            name=f"{label.name}",
            group_by="Annotation Metrics",
            is_visible=True,
            output_type=output_type,
            reverse_output=False,
            annotation_label_type=label.type,
            choices=choices if len(choices) > 0 else None,
            settings=label.settings,
            annotators=label_annotators_map.get(str(label.id)),
        )
        present_config = asdict(present_config)
        present_config.update(
            {
                "property_id": f"annotation:{label.id}",
                "property_kind": "annotation",
                "property_source": "traces",
            }
        )
        if not any(config["id"] == present_config["id"] for config in column_config):
            column_config.append(present_config)

    return column_config


def update_run_column_config_based_on_annotations(
    column_config: list[FieldConfig], annotation_labels: list[AnnotationsLabels]
):
    if not column_config:
        column_config = []

    for label in annotation_labels:
        choices = []
        if label.type == AnnotationTypeChoices.CATEGORICAL.value:
            choices = [option["label"] for option in label.settings["options"]]

        if choices and len(choices) > 0:
            for choice in choices:
                present_config = FieldConfig(
                    id=str(label.id) + "**" + choice,
                    name=f"Avg. {choice} ({label.name})",
                    group_by="Annotation Metrics",
                    is_visible=True,
                    output_type="float",
                    reverse_output=False,
                    choices=choices,
                    settings=label.settings,
                )
                present_config = asdict(present_config)
                present_config.update(
                    {
                        "property_id": f"annotation:{label.id}",
                        "property_kind": "annotation",
                        "property_source": "traces",
                    }
                )
                if not any(
                    config["id"] == present_config["id"] for config in column_config
                ):
                    column_config.append(present_config)
        else:
            present_config = FieldConfig(
                id=str(label.id),
                name=f"Avg. {label.name}",
                group_by="Annotation Metrics",
                is_visible=True,
                output_type="float",
                reverse_output=False,
                settings=label.settings,
            )
            present_config = asdict(present_config)
            present_config.update(
                {
                    "property_id": f"annotation:{label.id}",
                    "property_kind": "annotation",
                    "property_source": "traces",
                }
            )
            if not any(
                config["id"] == present_config["id"] for config in column_config
            ):
                column_config.append(present_config)

    return column_config


def generate_timestamps(interval, start_date, end_date):
    timestamps = []
    current = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
    while current <= end_date:
        timestamps.append({"timestamp": current, "value": 0})
        if interval == "hour":
            current += timedelta(hours=1)
        elif interval == "day":
            current += timedelta(days=1)
        elif interval == "week":
            current += timedelta(weeks=1)
        elif interval == "month":
            current += timedelta(days=30)
        else:
            break  # Invalid interval, just stop
    return timestamps


def format_datetime_to_iso(val):
    """Convert a single datetime value to an ISO 8601 UTC string with 'Z' suffix."""
    if not val:
        return None
    if getattr(val, "tzinfo", None) is not None:
        val = val.astimezone(UTC)
    # Use strftime to produce a consistent UTC format, avoiding double-offset
    # when val is already timezone-aware (e.g. "2024-01-01T00:00:00+00:00Z").
    return val.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def flatten_dict(
    d: MutableMapping[str, Any],
    prefix: str = "",
    sep: str = ".",
) -> dict[str, Any]:
    """
    Flattens a nested dictionary into a single-level dictionary.

    Args:
        d (MutableMapping[str, Any]): The dictionary to flatten.
        prefix (str): The prefix for the keys in the flattened dictionary.
        sep (str): The separator to use between parent and child keys.

    Returns:
        dict[str, Any]: The flattened dictionary.
    """
    items: list[tuple[str, Any]] = []
    for k, v in d.items():
        new_key = f"{prefix}{sep}{k}" if prefix else k
        if isinstance(v, MutableMapping):
            items.extend(flatten_dict(v, new_key, sep=sep).items())
        else:
            items.append((new_key, v))
    return dict(items)


def format_datetime_fields_to_iso(rows, fields):
    """Convert datetime fields to ISO 8601 strings with 'Z' suffix in-place."""
    for item in rows:
        for field in fields:
            item[field] = format_datetime_to_iso(item.get(field))


# Helper function to extract date from datetime value
def extract_date(value):
    if isinstance(value, datetime):
        return value.date()
    elif isinstance(value, date):
        return value
    elif isinstance(value, str):
        # Try to parse as datetime string
        try:
            # Try ISO format first
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.date()
        except (ValueError, AttributeError):
            try:
                # Try common datetime formats
                dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
                return dt.date()
            except ValueError:
                try:
                    dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
                    return dt.date()
                except ValueError:
                    # If all parsing fails, try date format
                    return datetime.strptime(value, "%Y-%m-%d").date()
    return None
