import math
import operator
import uuid
from datetime import datetime, timedelta
from enum import Enum
from functools import reduce

from django.db.models import Exists, FloatField, OuterRef, Q, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Round
from django.utils.dateparse import parse_datetime as django_parse_datetime

from tracer.models.observability_provider import ProviderChoices
from tracer.services.simulator_phones import SIMULATOR_PHONE_NUMBERS
from tracer.utils.helper import extract_date
from tracer.utils.input_output_search import (
    INPUT_OUTPUT_SEARCH_COLUMN,
    validate_input_output_search,
)
from tracer.utils.score_filter import SCORE_FILTER_TYPE


def _finite_float(value):
    """Return ``value`` as a finite float.

    Raises ``ValueError``, ``TypeError`` or ``OverflowError`` for text that is
    not a number, an integer too large for a float, or inf/nan.
    """
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("number must be finite")
    return result


_SQL_NUMERIC_COLUMNS = frozenset({"avg_score", "avg_latency", "avg_cost"})
_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1


def _latency_ms_operands(value):
    """Return ``value`` (a float or list of floats) as int milliseconds.

    Returns ``None`` when any operand is not whole or does not fit the
    integer latency column.
    """
    items = value if isinstance(value, list) else [value]
    result = []
    for item in items:
        if not item.is_integer() or not _INT32_MIN <= item <= _INT32_MAX:
            return None
        result.append(int(item))
    return result if isinstance(value, list) else result[0]


def _out_of_range_number(value):
    """True when ``value`` reads as a number that is huge or not finite."""
    if isinstance(value, bool):
        return False
    try:
        return not math.isfinite(float(value))
    except OverflowError:
        return True
    except (TypeError, ValueError):
        return False


def _parse_datetime_value(val):
    """Parse a datetime value from a string or return as-is if already a datetime."""
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        parsed = django_parse_datetime(val)
        if parsed is not None:
            return parsed
        # Fallback: try extracting date via the existing helper
        try:
            extracted = extract_date(val)
            if extracted is not None:
                return datetime.combine(extracted, datetime.min.time())
        except (ValueError, TypeError):
            pass
    return None


# Module-level constant for datetime filter operations
_CREATED_AT_OP_MAP = {
    "between": lambda qs, val: (
        qs.filter(created_at__gte=val[0], created_at__lte=val[1])
        if isinstance(val, (list, tuple)) and len(val) == 2
        else qs
    ),
    "not_between": lambda qs, val: (
        qs.exclude(created_at__gte=val[0], created_at__lte=val[1])
        if isinstance(val, (list, tuple)) and len(val) == 2
        else qs
    ),
    "greater_than": lambda qs, val: qs.filter(created_at__gt=val),
    "less_than": lambda qs, val: qs.filter(created_at__lt=val),
    "greater_than_or_equal": lambda qs, val: qs.filter(created_at__gte=val),
    "less_than_or_equal": lambda qs, val: qs.filter(created_at__lte=val),
    "equals": lambda qs, val: qs.filter(
        created_at__date=val.date() if isinstance(val, datetime) else val
    ),
    "not_equals": lambda qs, val: qs.exclude(
        created_at__date=val.date() if isinstance(val, datetime) else val
    ),
}


def normalize_filter_item(filter_item):
    """Return the canonical snake_case filter payload.

    Filter request bodies are part of the public API contract. Callers must
    send ``column_id`` and ``filter_config`` with snake_case config keys; the
    backend intentionally does not guess camelCase aliases here.
    """
    if not isinstance(filter_item, dict) or not filter_item:
        return {"column_id": None, "filter_config": {}}

    raw_config = filter_item.get("filter_config") or {}
    return {
        "column_id": filter_item.get("column_id"),
        "filter_config": dict(raw_config) if isinstance(raw_config, dict) else {},
    }


def apply_created_at_filters(qs, filters):
    """
    Apply created_at datetime filters to a queryset.
    Returns (filtered_qs, remaining_filters).
    """
    applied = set()
    for i, f in enumerate(filters):
        cfg = normalize_filter_item(f)["filter_config"]
        if cfg.get("filter_type") != "datetime":
            continue
        op = cfg.get("filter_op")
        val = cfg.get("filter_value")
        if val is None:
            continue

        # Parse datetime values
        if isinstance(val, (list, tuple)):
            parsed = [_parse_datetime_value(v) for v in val]
            if any(p is None for p in parsed):
                continue
            val = parsed
        else:
            parsed = _parse_datetime_value(val)
            if parsed is None:
                continue
            val = parsed
        handler = _CREATED_AT_OP_MAP.get(op)
        if handler:
            qs = handler(qs, val)
            applied.add(i)
    remaining = [f for i, f in enumerate(filters) if i not in applied]
    return qs, remaining


class ColType(Enum):
    EVAL_METRIC = "EVAL_METRIC"
    SYSTEM_METRIC = "SYSTEM_METRIC"
    NORMAL = "NORMAL"
    ANNOTATION = "ANNOTATION"
    ANNOTATION_RUNS = "ANNOTATION_RUNS"
    VOICE_ANNOTATION = "VOICE_ANNOTATION"
    SPAN_ATTRIBUTE = "SPAN_ATTRIBUTE"
    PROMPT_METRIC = "PROMPT_METRIC"
    PROMPT_METRIC_RUNS = "PROMPT_METRIC_RUNS"


class FilterEngine:
    DEFAULT_FIELD_MAP = {
        "avg_cost": "row_avg_cost",
        "cost": "row_avg_cost",
        "avg_latency": "row_avg_latency_ms",
        "latency": "row_avg_latency_ms",
        "latency_ms": "row_avg_latency_ms",
        "tokens": "total_tokens",
        "total_tokens": "total_tokens",
        "input_tokens": "avg_input_tokens",
        "prompt_tokens": "avg_input_tokens",
        "output_tokens": "avg_output_tokens",
        "completion_tokens": "avg_output_tokens",
        "node_type": "node_type",
        "trace_id": "trace_id",
        "span_id": "id",
        "created_at": "created_at",
        "name": "name",
        "run_name": "run_name",
        "span_name": "span_name",
        "trace_name": "trace_name",
        "session_id": "session_id",
        "input": "input",
        "output": "output",
        "prompt_template_version": "prompt_template_version",
        "labels": "labels",
        "unique_traces": "unique_traces",
        "first_used": "first_used",
        "last_used": "last_used",
        "avg_input_tokens": "avg_input_tokens",
        "avg_output_tokens": "avg_output_tokens",
        "user_id": "user_id",
        "status": "status",
        "start_time": "start_time",
        "prompt_label_id": "prompt_label_id",
        "prompt_label_name": "prompt_label_name",
    }
    SYSTEM_METRIC_FILTER_IDS = frozenset(DEFAULT_FIELD_MAP) | {
        "avg_score",
        "total_cost",
        "total_traces_count",
        "duration",
        "end_time",
        "first_message",
        "last_message",
        "has_eval",
        "has_annotation",
        INPUT_OUTPUT_SEARCH_COLUMN,
    }

    # Voice system metric IDs that need custom SYSTEM_METRIC handling.
    # These are filtered via JSON extraction from span_attributes rather
    # than direct column lookups.
    VOICE_SYSTEM_METRIC_IDS = {
        "duration",
        "turn_count",
        "agent_talk_percentage",
        "avg_agent_latency_ms",
        "bot_wpm",
        "user_wpm",
        "user_interruption_count",
        "user_interruption_rate",
        "ai_interruption_count",
        "ai_interruption_rate",
        # Aliases mirroring the CH VOICE_SYSTEM_METRIC_EXPRS so export honors them.
        "talk_ratio",
        "agent_latency",
        "ai_interruptions",
        "user_interruptions",
        "stop_time_after_interruption",
        "llm_cost",
        "stt_cost",
        "tts_cost",
        "total_cost",
        "customer_cost",
        "llm_latency",
        "stt_latency",
        "tts_latency",
        "response_time",
    }

    VOICE_METRIC_DEFINITIONS = {
        "duration": {
            "json_keys": ["call.duration"],
            "annotation": "_voice_duration_seconds",
            "output_field": FloatField(),
            "round": False,
        },
        "turn_count": {
            "json_keys": ["call.total_turns"],
            "annotation": "_voice_turn_count",
            "output_field": FloatField(),
        },
        "agent_talk_percentage": {
            "json_keys": ["call.talk_ratio"],
            "annotation": "_voice_agent_talk_pct",
            "output_field": FloatField(),
            "is_computed_percentage": True,
        },
        "avg_agent_latency_ms": {
            "json_keys": ["avg_agent_latency_ms"],
            "annotation": "_voice_avg_latency",
            "output_field": FloatField(),
        },
        "bot_wpm": {
            "json_keys": ["call.bot_wpm"],
            "annotation": "_voice_bot_wpm",
            "output_field": FloatField(),
        },
        "user_wpm": {
            "json_keys": ["call.user_wpm"],
            "annotation": "_voice_user_wpm",
            "output_field": FloatField(),
        },
        "user_interruption_count": {
            "json_keys": ["user_interruption_count"],
            "annotation": "_voice_user_interruptions",
            "output_field": FloatField(),
        },
        "user_interruption_rate": {
            "json_keys": ["user_interruption_rate"],
            "annotation": "_voice_user_interruption_rate",
            "output_field": FloatField(),
            "round": False,
        },
        "ai_interruption_count": {
            "json_keys": ["ai_interruption_count"],
            "annotation": "_voice_ai_interruptions",
            "output_field": FloatField(),
        },
        "ai_interruption_rate": {
            "json_keys": ["ai_interruption_rate"],
            "annotation": "_voice_ai_interruption_rate",
            "output_field": FloatField(),
            "round": False,
        },
        # Aliases mirroring the CH VOICE_SYSTEM_METRIC_EXPRS.
        "talk_ratio": {
            "json_keys": ["call.talk_ratio"],
            "annotation": "_voice_talk_ratio",
            "output_field": FloatField(),
            "is_computed_percentage": True,
        },
        "agent_latency": {
            "json_keys": ["avg_agent_latency_ms"],
            "annotation": "_voice_agent_latency",
            "output_field": FloatField(),
        },
        "ai_interruptions": {
            "json_keys": ["ai_interruption_count"],
            "annotation": "_voice_ai_interruptions_alias",
            "output_field": FloatField(),
        },
        "user_interruptions": {
            "json_keys": ["user_interruption_count"],
            "annotation": "_voice_user_interruptions_alias",
            "output_field": FloatField(),
        },
        "stop_time_after_interruption": {
            "json_keys": ["avg_stop_time_after_interruption_ms"],
            "annotation": "_voice_stop_time_after_interruption",
            "output_field": FloatField(),
            "round": False,
        },
        "llm_cost": {
            "json_keys": ["cost_breakdown.llm"],
            "annotation": "_voice_llm_cost",
            "output_field": FloatField(),
            "round": False,
        },
        "stt_cost": {
            "json_keys": ["cost_breakdown.stt"],
            "annotation": "_voice_stt_cost",
            "output_field": FloatField(),
            "round": False,
        },
        "tts_cost": {
            "json_keys": ["cost_breakdown.tts"],
            "annotation": "_voice_tts_cost",
            "output_field": FloatField(),
            "round": False,
        },
        "total_cost": {
            "json_keys": ["cost_breakdown.total"],
            "annotation": "_voice_total_cost",
            "output_field": FloatField(),
            "round": False,
        },
        "customer_cost": {
            "json_keys": ["cost_breakdown.total"],
            "annotation": "_voice_customer_cost",
            "output_field": FloatField(),
            "round": False,
        },
        "llm_latency": {
            "json_keys": ["modelLatencyAverage"],
            "annotation": "_voice_llm_latency",
            "output_field": FloatField(),
            "round": False,
        },
        "stt_latency": {
            "json_keys": ["transcriberLatencyAverage"],
            "annotation": "_voice_stt_latency",
            "output_field": FloatField(),
            "round": False,
        },
        "tts_latency": {
            "json_keys": ["voiceLatencyAverage"],
            "annotation": "_voice_tts_latency",
            "output_field": FloatField(),
            "round": False,
        },
        "response_time": {
            "json_keys": ["turnLatencyAverage"],
            "annotation": "_voice_response_time",
            "output_field": FloatField(),
            "round": False,
        },
    }

    def __init__(self, objects):
        self.objects = objects

    @staticmethod
    def _validate_and_convert_filter_value(filter_value, filter_type, filter_op):
        """
        Validate and convert filter values to appropriate types.

        Args:
            filter_value: The raw filter value from request
            filter_type: Type of filter (number, text, boolean, etc.)
            filter_op: Filter operation (equals, between, etc.)

        Returns:
            tuple: (is_valid, converted_value)
        """
        try:
            if filter_type == "number":
                if filter_op in ["between", "not_between"]:
                    if not (isinstance(filter_value, list) and len(filter_value) == 2):
                        return False, None
                    return True, [
                        _finite_float(filter_value[0]),
                        _finite_float(filter_value[1]),
                    ]
                if filter_op in ("is_null", "is_not_null"):
                    return True, None
                return True, _finite_float(filter_value)
            elif filter_type == "boolean":
                if filter_op in ("is_null", "is_not_null"):
                    return True, None
                # Strict native bool only (matches CH builder).
                if isinstance(filter_value, bool):
                    return True, filter_value
                return False, None
            elif filter_type in ["text", "array"]:
                return True, filter_value
            else:
                return True, filter_value
        except (ValueError, TypeError, IndexError, OverflowError):
            return False, None

    @staticmethod
    def _normalize_filter_params(filter_item):
        """
        Read filter parameters from the canonical snake_case API payload.

        Args:
            filter_item: Dictionary containing filter parameters

        Returns:
            tuple: (column_id, filter_config)
        """
        normalized = normalize_filter_item(filter_item)
        config = normalized["filter_config"]
        if config.get("col_type") in {"METRIC_FIELD", "metric"} or str(
            normalized["column_id"] or ""
        ).startswith("metric_field:"):
            raise ValueError(
                "METRIC_FIELD filters require the committed ClickHouse list planner; "
                "the Python FilterEngine does not support metric fields."
            )
        return normalized["column_id"], config

    def apply_filters(self, filters):
        filtered_objects = self.objects

        for filter_item in filters:
            column_id, filter_config = self._normalize_filter_params(filter_item)
            col_type = filter_config.get("col_type", ColType.NORMAL)

            if isinstance(col_type, str):
                col_type = ColType[col_type]

            if not column_id or not filter_config:
                continue

            filter_type = filter_config.get("filter_type")
            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")
            if filter_type == "number":
                filtered_objects = self._filter_number(
                    filtered_objects, column_id, filter_op, filter_value, col_type
                )
            elif filter_type == "array":
                filtered_objects = self._filter_array(
                    filtered_objects, column_id, filter_op, filter_value, col_type
                )
            elif filter_type in ("text", "categorical", "thumbs", "annotator"):
                filtered_objects = self._filter_text(
                    filtered_objects, column_id, filter_op, filter_value, col_type
                )
            elif filter_type == "boolean":
                filtered_objects = self._filter_boolean(
                    filtered_objects, column_id, filter_value, col_type, filter_op
                )
            elif filter_type == "datetime":
                filtered_objects = self._filter_datetime(
                    filtered_objects, column_id, filter_op, filter_value, col_type
                )
            else:
                raise ValueError(f"Invalid filter type: {filter_type}")

        return filtered_objects

    def _filter_number(self, objects, column_id, filter_op, filter_value, col_type):
        if filter_op in ("is_null", "is_not_null"):

            def _missing(obj):
                if col_type == ColType.EVAL_METRIC:
                    return (
                        obj.get("evals_metrics", {}).get(column_id, {}).get("score")
                        is None
                    )
                if col_type == ColType.SYSTEM_METRIC:
                    return obj.get("system_metrics", {}).get(column_id) is None
                return obj.get(column_id) is None

            return [obj for obj in objects if _missing(obj) == (filter_op == "is_null")]

        operator_map = {
            "greater_than": lambda x, y: x > y,
            "less_than": lambda x, y: x < y,
            "equals": lambda x, y: x == y,
            "not_equals": lambda x, y: x != y,
            "greater_than_or_equal": lambda x, y: x >= y,
            "less_than_or_equal": lambda x, y: x <= y,
            "between": lambda x, y: y[0] <= x <= y[1],
            "not_between": lambda x, y: x < y[0] or x > y[1],
        }

        if filter_op not in operator_map:
            raise ValueError(f"Invalid filter operation: {filter_op}")

        result = []
        for obj in objects:
            if col_type == ColType.EVAL_METRIC:
                eval_metric = obj.get("evals_metrics", {})
                eval_metric_obj = eval_metric.get(column_id, {})
                try:
                    eval_metric_value = float(eval_metric_obj.get("score", 0))
                except (ValueError, TypeError):
                    continue  # Skip invalid values instead of crashing
                if operator_map[filter_op](eval_metric_value, filter_value):
                    result.append(obj)
            elif col_type == ColType.SYSTEM_METRIC:
                system_metric = obj.get("system_metrics", {})
                try:
                    system_metric_value = float(system_metric.get(column_id, 0))
                except (ValueError, TypeError):
                    continue  # Skip invalid values instead of crashing
                if operator_map[filter_op](system_metric_value, filter_value):
                    result.append(obj)
            else:
                try:
                    obj_value = float(obj.get(column_id, 0))
                except (ValueError, TypeError):
                    continue  # Skip invalid values instead of crashing
                if operator_map[filter_op](obj_value, filter_value):
                    result.append(obj)
        return result

    def _filter_text(self, objects, column_id, filter_op, filter_value, col_type):
        if filter_op in ("is_null", "is_not_null"):

            def _missing(obj):
                if col_type == ColType.EVAL_METRIC:
                    v = (
                        obj.get("evals_metrics", {})
                        .get(str(column_id), {})
                        .get("score")
                    )
                elif col_type == ColType.SYSTEM_METRIC:
                    v = obj.get("system_metrics", {}).get(column_id)
                else:
                    v = obj.get(column_id)
                return v is None or v == ""

            return [obj for obj in objects if _missing(obj) == (filter_op == "is_null")]

        # Set-membership ops (in/not_in): filter_value is a list of values.
        # Other ops: filter_value is a single string.
        if filter_op in ("in", "not_in"):
            if isinstance(filter_value, list):
                values = [str(v).lower() for v in filter_value]
            else:
                values = [
                    v.strip().lower() for v in str(filter_value).split(",") if v.strip()
                ]
            text_ops = {
                "in": lambda x: x in values,
                "not_in": lambda x: x not in values,
            }
        else:
            fv = (
                filter_value if isinstance(filter_value, str) else str(filter_value)
            ).lower()
            text_ops = {
                "contains": lambda x: fv in x,
                "not_contains": lambda x: fv not in x,
                "equals": lambda x: x == fv,
                "not_equals": lambda x: x != fv,
                "starts_with": lambda x: x.startswith(fv),
                "ends_with": lambda x: x.endswith(fv),
            }

        if filter_op not in text_ops:
            raise ValueError(f"Invalid filter operation: {filter_op}")

        result = []
        for obj in objects:
            if col_type == ColType.EVAL_METRIC:
                eval_metric = obj.get("evals_metrics", {})
                eval_metric_obj = eval_metric.get(str(column_id), {})
                eval_metric_value = str(eval_metric_obj.get("score", "")).lower()
                if text_ops[filter_op](eval_metric_value):
                    result.append(obj)
            elif col_type == ColType.SYSTEM_METRIC:
                system_metric = obj.get("system_metrics", {})
                system_metric_value = str(system_metric.get(column_id, "")).lower()
                if text_ops[filter_op](system_metric_value):
                    result.append(obj)
            else:
                if text_ops[filter_op](str(obj.get(column_id, "")).lower()):
                    result.append(obj)
        return result

    def _filter_boolean(
        self, objects, column_id, filter_value, col_type, filter_op=None
    ):
        filter_op = filter_op or "equals"

        if filter_op in ("is_null", "is_not_null"):
            return [
                obj
                for obj in objects
                if (obj.get(column_id) is None) == (filter_op == "is_null")
            ]

        # Strict native bool only (matches CH builder + serializer validator).
        if not isinstance(filter_value, bool):
            raise ValueError(
                f"Invalid filter value: {filter_value!r} (expected native true/false)"
            )

        matches = (
            (lambda x: x is filter_value)
            if filter_op == "equals"
            else (lambda x: x is not filter_value)
        )
        return [obj for obj in objects if matches(obj.get(column_id))]

    def _filter_datetime(self, objects, column_id, filter_op, filter_value, col_type):
        if filter_op in ("is_null", "is_not_null"):
            return [
                obj
                for obj in objects
                if (obj.get(column_id) is None) == (filter_op == "is_null")
            ]
        if isinstance(filter_value, str):
            filter_value = datetime.strptime((filter_value), "%Y-%m-%dT%H:%M:%S.%fZ")
        elif isinstance(filter_value, list):
            filter_value = [
                datetime.strptime((date_str), "%Y-%m-%dT%H:%M:%S.%fZ")
                for date_str in filter_value
            ]

        operator_map = {
            "equals": lambda x, y: x.date() == y.date(),
            "not_equals": lambda x, y: x.date() != y.date(),
            "greater_than": lambda x, y: x > y,
            "less_than": lambda x, y: x < y,
            "greater_than_or_equal": lambda x, y: x >= y,
            "less_than_or_equal": lambda x, y: x <= y,
            "between": lambda x, y: y[0] <= x <= y[1],
            "not_between": lambda x, y: x < y[0] or x > y[1],
        }

        if filter_op not in operator_map:
            raise ValueError(f"Invalid filter operation: {filter_op}")
        return [
            obj
            for obj in objects
            if obj.get(column_id) is not None
            and operator_map[filter_op](
                datetime.strptime(
                    (_convert_to_datetime_format(str(obj.get(column_id)))),
                    "%Y-%m-%dT%H:%M:%S.%fZ",
                ),
                filter_value,
            )
        ]

    def _filter_array(self, objects, column_id, filter_op, filter_value, col_type):
        expected_values = (
            filter_value if isinstance(filter_value, list) else [filter_value]
        )
        expected_values = [
            value for value in expected_values if value not in (None, "")
        ]
        if filter_op in ("is_null", "is_not_null"):
            return [
                obj
                for obj in objects
                if (not obj.get(column_id)) == (filter_op == "is_null")
            ]

        result = []
        for obj in objects:
            column_value = obj.get(column_id, [])
            if not isinstance(column_value, list):
                continue

            if filter_op == "contains":
                if any(value in column_value for value in expected_values):
                    result.append(obj)
            elif filter_op == "not_contains":
                if all(value not in column_value for value in expected_values):
                    result.append(obj)

        return result

    @classmethod
    def get_sort_conditions_system_metrics(cls, sort_params, field_map=None):
        """
        Convert sort parameters to Django ORM ordering conditions

        Args:
            sort_params (list): List of dicts with column_id and direction
            Example: [{"column_id": "avg_cost", "direction": "asc"}]
            field_map (dict, optional): Custom mapping of column_id to ORM field name.
                When None, uses the default map for system metrics.

        Returns:
            list: List of sort conditions for Django ORM
        """
        if field_map is None:
            field_map = {
                "avg_cost": "row_avg_cost",
                "avg_latency": "row_avg_latency_ms",
                "run_name": "run_name",
            }

        sort_conditions = []

        for param in sort_params:
            column_id = param.get("column_id")
            direction = param.get("direction", "asc")

            if not column_id:
                continue

            field_name = field_map.get(column_id)
            if not field_name:
                continue

            if direction.lower() == "desc":
                field_name = f"-{field_name}"

            sort_conditions.append(field_name)

        return sort_conditions

    @staticmethod
    def _input_output_search_q(filter_type, filter_op, filter_value, field_map):
        """Postgres form of the input/output search leaf: the same literal,
        case-insensitive "contains" the ClickHouse compilers apply."""
        input_field = (field_map or {}).get("input")
        output_field = (field_map or {}).get("output")
        try:
            needle = validate_input_output_search(
                str(filter_type or "").lower(), filter_op, filter_value
            )
        except ValueError:
            return Q(pk__isnull=True)
        if not input_field or not output_field:
            return Q(pk__isnull=True)
        return Q(**{f"{input_field}__icontains": needle}) | Q(
            **{f"{output_field}__icontains": needle}
        )

    @staticmethod
    def get_filter_conditions_for_system_metrics(filters, field_map=None):
        """
        Convert filter conditions into Django Q objects for filtering aggregated fields.

        Expected filter format:
        [
            {
                "column_id": "avg_cost",
                "filter_config": {
                    "filter_op": "equals",
                    "filter_type": "number",
                    "filter_value": 0.5
                }
            }
        ]
        """
        if not filters:
            return Q()

        system_metrics_filter_conditions = []
        for filter_item in filters:
            # Use normalization helper for consistent parameter handling
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )

            if filter_config.get("col_type") == ColType.SPAN_ATTRIBUTE.value:
                continue

            # Skip if not a valid filter
            if column_id in FilterEngine.SYSTEM_METRIC_FILTER_IDS:
                system_metrics_filter_conditions.append(
                    {"column_id": column_id, "filter_config": filter_config}
                )

        # Map of filter operations to Django filter suffixes
        operator_map = {
            "greater_than": "gt",
            "less_than": "lt",
            "equals": "exact",
            "not_equals": "ne",
            "greater_than_or_equal": "gte",
            "less_than_or_equal": "lte",
            "between": "range",
            "not_between": "exclude",
            "contains": "icontains",
            "not_contains": "not_icontains",
            "starts_with": "istartswith",
            "ends_with": "iendswith",
            "in": "in",
            "not_in": "not_in",
            "is_null": "isnull",
            "is_not_null": "isnotnull",
        }

        # Map column IDs to their aggregated field names
        if field_map is None:
            field_map = FilterEngine.DEFAULT_FIELD_MAP

        q_objects = []

        for filter_item in system_metrics_filter_conditions:
            column_id = filter_item.get("column_id")
            filter_config = filter_item.get("filter_config", {})

            if not column_id or not filter_config:
                continue

            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")
            filter_type = filter_config.get("filter_type")

            if column_id == INPUT_OUTPUT_SEARCH_COLUMN:
                # The Observe toolbar search: input OR output contains the
                # literal text. It never silently widens a query: a leaf it
                # cannot apply here matches nothing.
                q_objects.append(
                    FilterEngine._input_output_search_q(
                        filter_type, filter_op, filter_value, field_map
                    )
                )
                continue

            if not filter_op or not filter_type:
                continue
            if filter_value is None and filter_op not in ("is_null", "is_not_null"):
                continue

            if filter_type in ("number", "boolean"):
                is_valid, converted_value = (
                    FilterEngine._validate_and_convert_filter_value(
                        filter_value, filter_type, filter_op
                    )
                )
                if not is_valid:
                    continue
                filter_value = converted_value

            # Get the mapped field name for the aggregated column
            field_name = field_map.get(column_id)
            if not field_name:
                continue

            # Get the Django filter operator
            django_operator = operator_map.get(filter_op)
            if not django_operator:
                continue

            # Handle comma-separated values for equals/not_equals — split into list for __in lookup
            if (
                filter_op in ("equals", "not_equals")
                and isinstance(filter_value, str)
                and "," in filter_value
            ):
                filter_value = [v.strip() for v in filter_value.split(",") if v.strip()]

            # Validate UUID fields
            if column_id in ["trace_id", "session_id"]:
                if isinstance(filter_value, list):
                    try:
                        [uuid.UUID(str(v)) for v in filter_value]
                    except ValueError:
                        return Q(pk__isnull=True)
                else:
                    try:
                        uuid.UUID(str(filter_value))
                    except ValueError:
                        return Q(pk__isnull=True)

            # Handle duration fields — convert numeric seconds to timedelta
            if column_id == "duration" and filter_type == "number":
                try:
                    if isinstance(filter_value, (list, tuple)):
                        filter_value = [
                            timedelta(seconds=_finite_float(v)) for v in filter_value
                        ]
                    else:
                        filter_value = timedelta(seconds=_finite_float(filter_value))
                except (TypeError, ValueError, OverflowError):
                    # Not a number, not finite, or beyond what a timedelta holds.
                    continue

            # Handle datetime filter type - extract only date part
            if filter_type == "datetime":
                # Extract date from filter_value
                if isinstance(filter_value, (list, tuple)):
                    # For between/not_between operations
                    date_values = [extract_date(v) for v in filter_value]
                    if None in date_values:
                        continue  # Skip invalid date values
                    filter_value = date_values
                else:
                    # For single value operations
                    date_value = extract_date(filter_value)
                    if date_value is None:
                        continue  # Skip invalid date value
                    filter_value = date_value

                # Use __date lookup for date-only comparison
                field_name = f"{field_name}__date"

            # Handle special cases for aggregated fields
            if filter_op == "is_null":
                q_objects.append(Q(**{f"{field_name}__isnull": True}))
            elif filter_op == "is_not_null":
                q_objects.append(Q(**{f"{field_name}__isnull": False}))
            elif filter_op == "not_equals":
                q_objects.append(~Q(**{f"{field_name}": filter_value}))
            elif filter_op == "between":
                if isinstance(filter_value, list | tuple) and len(filter_value) == 2:
                    q_objects.append(
                        Q(**{f"{field_name}__gte": filter_value[0]})
                        & Q(**{f"{field_name}__lte": filter_value[1]})
                    )
            elif filter_op == "not_between":
                if isinstance(filter_value, list | tuple) and len(filter_value) == 2:
                    q_objects.append(
                        ~(
                            Q(**{f"{field_name}__gte": filter_value[0]})
                            & Q(**{f"{field_name}__lte": filter_value[1]})
                        )
                    )
            elif filter_op == "contains":
                if isinstance(filter_value, list):
                    # Special handling for array fields like labels
                    if column_id == "labels":
                        # Use __overlap for PostgreSQL array fields to check if arrays share any elements
                        q_objects.append(Q(**{f"{field_name}__overlap": filter_value}))
                    else:
                        # Use __in to match any value in the list for non-array fields
                        q_objects.append(Q(**{f"{field_name}__in": filter_value}))
                else:
                    # Keep existing behavior for single value contains
                    q_objects.append(Q(**{f"{field_name}__icontains": filter_value}))
            elif filter_op == "not_contains":
                q_objects.append(~Q(**{f"{field_name}__icontains": filter_value}))
            elif filter_op == "starts_with":
                q_objects.append(Q(**{f"{field_name}__istartswith": filter_value}))
            elif filter_op == "ends_with":
                q_objects.append(Q(**{f"{field_name}__iendswith": filter_value}))
            elif filter_op == "in":
                values = (
                    filter_value if isinstance(filter_value, list) else [filter_value]
                )
                q_objects.append(Q(**{f"{field_name}__in": values}))
            elif filter_op == "not_in":
                values = (
                    filter_value if isinstance(filter_value, list) else [filter_value]
                )
                q_objects.append(~Q(**{f"{field_name}__in": values}))
            elif isinstance(filter_value, list) and filter_op == "equals":
                q_objects.append(Q(**{f"{field_name}__in": filter_value}))
            elif isinstance(filter_value, list) and filter_op == "not_equals":
                q_objects.append(~Q(**{f"{field_name}__in": filter_value}))
            else:
                filter_param = {f"{field_name}__{django_operator}": filter_value}
                q_objects.append(Q(**filter_param))

        # Combine all Q objects with AND operation
        if q_objects:
            return reduce(operator.and_, q_objects)

        return Q()

    @staticmethod
    def get_filter_conditions_for_voice_system_metrics(
        filters, span_attrs_field="span_attributes"
    ):
        """Build Q objects and annotations for voice system metric filters.

        Voice metrics (agent latency, turn count, etc.) are stored inside the
        ``span_attributes`` JSONField on the root ObservationSpan, which is
        annotated onto the Trace queryset.  This method:

        1. Extracts voice metric filters from the filter list.
        2. Builds ``KeyTextTransform`` + ``Cast`` annotations to expose the
           JSON values as typed columns.
        3. Returns Django Q objects that filter on those annotations.

        Args:
            filters: The full filter list from the request.
            span_attrs_field: Name of the annotated JSON field on the queryset
                (default ``"span_attributes"``).

        Returns:
            A ``(Q_conditions, annotations_dict)`` tuple.  ``annotations_dict``
            should be applied to the queryset via ``.annotate(**annotations_dict)``
            **before** filtering with ``Q_conditions``.
        """
        if not filters:
            return Q(), {}

        operator_map = {
            "greater_than": "gt",
            "less_than": "lt",
            "equals": "exact",
            "not_equals": "ne",
            "greater_than_or_equal": "gte",
            "less_than_or_equal": "lte",
            "between": "range",
            "not_between": "exclude",
            "is_null": "isnull",
            "is_not_null": "isnotnull",
        }

        annotations = {}
        q_objects = []

        for filter_item in filters:
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )
            col_type = filter_config.get("col_type") or ""

            if column_id not in FilterEngine.VOICE_SYSTEM_METRIC_IDS:
                continue
            if col_type != ColType.SYSTEM_METRIC.value:
                continue

            defn = FilterEngine.VOICE_METRIC_DEFINITIONS.get(column_id)
            if not defn:
                continue

            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")
            filter_type = filter_config.get("filter_type")

            if not filter_op or not filter_type:
                continue
            if filter_value is None and filter_op not in ("is_null", "is_not_null"):
                continue

            # Voice system metrics are always numeric — reject non-number filters.
            if filter_type != "number":
                continue

            is_valid, converted_value = FilterEngine._validate_and_convert_filter_value(
                filter_value, filter_type, filter_op
            )
            if not is_valid:
                continue
            filter_value = converted_value

            json_keys = defn["json_keys"]
            expr = KeyTextTransform(json_keys[0], span_attrs_field)
            for key in json_keys[1:]:
                expr = KeyTextTransform(key, expr)

            annotation_name = defn["annotation"]
            cast_expr = Cast(expr, output_field=defn["output_field"])

            if defn.get("is_computed_percentage"):
                annotations[annotation_name] = Round(
                    cast_expr / (cast_expr + Value(1)) * Value(100)
                )
            elif defn.get("round", True) is False:
                annotations[annotation_name] = cast_expr
            else:
                # All other metrics: round to integer.
                annotations[annotation_name] = Round(cast_expr)

            # Build the Q condition
            field_name = annotation_name
            django_op = operator_map.get(filter_op)
            if not django_op:
                continue

            if filter_op == "is_null":
                q_objects.append(Q(**{f"{field_name}__isnull": True}))
            elif filter_op == "is_not_null":
                q_objects.append(Q(**{f"{field_name}__isnull": False}))
            elif filter_op == "not_equals":
                q_objects.append(~Q(**{f"{field_name}": filter_value}))
            elif filter_op == "between":
                if isinstance(filter_value, (list, tuple)) and len(filter_value) == 2:
                    q_objects.append(
                        Q(**{f"{field_name}__gte": filter_value[0]})
                        & Q(**{f"{field_name}__lte": filter_value[1]})
                    )
            elif filter_op == "not_between":
                if isinstance(filter_value, (list, tuple)) and len(filter_value) == 2:
                    q_objects.append(
                        ~(
                            Q(**{f"{field_name}__gte": filter_value[0]})
                            & Q(**{f"{field_name}__lte": filter_value[1]})
                        )
                    )
            else:
                q_objects.append(Q(**{f"{field_name}__{django_op}": filter_value}))

        combined_q = reduce(operator.and_, q_objects) if q_objects else Q()
        return combined_q, annotations

    @staticmethod
    def get_sql_filter_conditions_for_system_metrics(filters, query):
        """
        Converts filter conditions into SQL WHERE conditions for evaluation metrics.

        :param filters: List of filter conditions in the expected format.
        :param query: Base SQL query to which filter conditions should be applied.
        :return: Tuple of (modified SQL query with appended WHERE conditions,
            list of parameters). Filter values are passed as parameters
            (``%s`` placeholders) in the order they appear in the appended
            conditions; columns and operators come only from the fixed maps.
        """

        if not filters:
            return query, []

        # Map filter operations to SQL syntax
        operator_map = {
            "greater_than": ">",
            "less_than": "<",
            "equals": "=",
            "not_equals": "!=",
            "greater_than_or_equal": ">=",
            "less_than_or_equal": "<=",
            "between": "BETWEEN",
            "not_between": "NOT BETWEEN",
            "contains": "ILIKE",
        }

        # Map filterable column names to SQL field names
        field_map = {
            "avg_score": "em.float_score",
            "avg_latency": "os.latency_ms",
            "avg_cost": "os.cost",
            "node_type": "os.observation_type",
            "trace_id": "t.id",
            "span_id": "os.id",
            "created_at": "os.created_at",
            "run_name": "t.run_name",
        }

        conditions = []
        params = []
        for filter_item in filters:
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )

            if not column_id or not filter_config:
                continue

            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")
            filter_type = filter_config.get("filter_type")

            if not all([filter_op, filter_value is not None, filter_type]):
                continue

            sql_column = field_map.get(column_id)
            if not sql_column:
                continue

            if "_id" in column_id:
                try:
                    str(uuid.UUID(column_id))
                except ValueError:
                    continue

            sql_operator = operator_map.get(filter_op)
            if not sql_operator:
                continue

            # Numeric columns are always checked as finite numbers, whatever
            # filter_type the client sent, and bind the converted number.
            bind_number = column_id in _SQL_NUMERIC_COLUMNS and filter_op != "contains"
            if bind_number:
                is_valid, filter_value = (
                    FilterEngine._validate_and_convert_filter_value(
                        filter_value, "number", filter_op
                    )
                )
                if not is_valid:
                    continue
                if column_id == "avg_latency":
                    filter_value = _latency_ms_operands(filter_value)
                    if filter_value is None:
                        continue
            elif filter_type == "number" and filter_op != "contains":
                is_valid, _converted = FilterEngine._validate_and_convert_filter_value(
                    filter_value, filter_type, filter_op
                )
                if not is_valid:
                    continue

            # Other values are passed as parameters bound as text so the
            # database sees the same quoted literal it received before.
            if bind_number:
                if filter_op in ["between", "not_between"]:
                    conditions.append(f"{sql_column} {sql_operator} %s AND %s")
                    params.extend(filter_value)
                else:
                    conditions.append(f"{sql_column} {sql_operator} %s")
                    params.append(filter_value)
            elif filter_op in [
                "equals",
                "greater_than",
                "less_than",
                "greater_than_or_equal",
                "less_than_or_equal",
                "not_equals",
            ]:
                conditions.append(f"{sql_column} {sql_operator} %s")
                params.append(str(filter_value))
            elif (
                filter_op in ["between", "not_between"]
                and isinstance(filter_value, list)
                and len(filter_value) == 2
            ):
                conditions.append(f"{sql_column} {sql_operator} %s AND %s")
                params.extend([str(filter_value[0]), str(filter_value[1])])
            elif filter_op == "contains":
                conditions.append(f"{sql_column} {sql_operator} %s")
                params.append(f"%{filter_value}%")

        if conditions:
            query += " AND " + " AND ".join(conditions)

        return query, params

    @staticmethod
    def get_sql_filter_conditions_for_cte_system_metrics(filters):
        """
        Converts filter conditions into SQL WHERE/HAVING conditions for CTE-based queries.
        Returns WHERE conditions that can be applied to the base CTE.

        :param filters: List of filter conditions.
        :return: Tuple of (SQL string with placeholders, list of parameters) or (None, [])
        """
        if not filters:
            return None, []

        # Map filter operations to SQL syntax
        operator_map = {
            "greater_than": ">",
            "less_than": "<",
            "equals": "=",
            "not_equals": "!=",
            "greater_than_or_equal": ">=",
            "less_than_or_equal": "<=",
            "between": "BETWEEN",
            "not_between": "NOT BETWEEN",
            "contains": "ILIKE",
        }

        # Import cost calculation SQL from shared location
        from model_hub.utils.SQL_queries import MODEL_COST_CALCULATION_SQL

        # Map filterable column names to SQL field names (for base CTE)
        # For HAVING clause, we need to use the actual aggregate expressions, not aliases
        # PostgreSQL doesn't always recognize aliases in HAVING for complex expressions
        field_map = {
            "avg_cost": f"COALESCE(ROUND(AVG({MODEL_COST_CALCULATION_SQL}), 6), 0.0)",
            "avg_latency": "COALESCE(ROUND(AVG(os.latency_ms), 2), 0.0)",
            "avg_input_tokens": "COALESCE(ROUND(AVG(os.prompt_tokens), 2), 0.0)",
            "avg_output_tokens": "COALESCE(ROUND(AVG(os.completion_tokens), 2), 0.0)",
            "unique_traces": "COUNT(DISTINCT os.trace_id)",
            "first_used": "MIN(os.created_at)",
            "last_used": "MAX(os.created_at)",
            "prompt_template_version": "pv.template_version",
            "prompt_label_id": "os.prompt_label_id",
            "prompt_label_name": "pl.name",
        }

        having_conditions = []
        params = []

        for filter_item in filters:
            # Use normalization helper for consistent parameter handling
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )

            if filter_config.get("col_type") == ColType.SPAN_ATTRIBUTE.value:
                continue

            # Skip if not a system metric
            if column_id not in field_map:
                continue

            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")
            filter_type = filter_config.get("filter_type")

            if not all([filter_op, filter_value is not None, filter_type]):
                continue

            # Validate and convert filter values
            is_valid, converted_value = FilterEngine._validate_and_convert_filter_value(
                filter_value, filter_type, filter_op
            )
            if not is_valid:
                continue

            sql_column = field_map.get(column_id)
            sql_operator = operator_map.get(filter_op)

            if not sql_column or not sql_operator:
                continue

            # Use parameterized queries to prevent SQL injection
            if filter_op in [
                "equals",
                "greater_than",
                "less_than",
                "greater_than_or_equal",
                "less_than_or_equal",
                "not_equals",
            ]:
                having_conditions.append(f"{sql_column} {sql_operator} %s")
                params.append(converted_value)
            elif (
                filter_op == "between"
                and isinstance(converted_value, list)
                and len(converted_value) == 2
            ):
                having_conditions.append(f"{sql_column} BETWEEN %s AND %s")
                params.extend(converted_value)
            elif (
                filter_op == "not_between"
                and isinstance(converted_value, list)
                and len(converted_value) == 2
            ):
                having_conditions.append(f"{sql_column} NOT BETWEEN %s AND %s")
                params.extend(converted_value)
            elif filter_op == "contains":
                having_conditions.append(f"{sql_column} {sql_operator} %s")
                params.append(f"%{converted_value}%")

        # Return HAVING clause conditions with parameters
        if having_conditions:
            return " HAVING " + " AND ".join(having_conditions), params
        return None, []

    @staticmethod
    def _parse_cte_eval_metric_column(column_id, *, allowed_column_ids=None):
        """Validate a CTE eval-metric column id as ``UUID`` or ``UUID**choice``.

        Returns ``(sanitized_uuid, choice_or_none)`` where ``sanitized_uuid`` is
        derived solely from a canonical hyphenated UUID (hex digits and
        underscores only). Raises ``ValueError`` when ``column_id`` is missing,
        unlisted in ``allowed_column_ids`` (when provided), or malformed.
        """
        if not isinstance(column_id, str) or not column_id:
            raise ValueError("Invalid eval metric filter column.")
        if allowed_column_ids is not None and column_id not in allowed_column_ids:
            raise ValueError(f"Unsupported eval metric filter column: {column_id}")
        if "**" in column_id:
            config_part, choice_part = column_id.split("**", 1)
            if not choice_part or not FilterEngine._is_canonical_uuid(config_part):
                raise ValueError(f"Invalid eval metric filter column: {column_id}")
            return config_part.lower().replace("-", "_"), choice_part
        if not FilterEngine._is_canonical_uuid(column_id):
            raise ValueError(f"Invalid eval metric filter column: {column_id}")
        return column_id.lower().replace("-", "_"), None

    @staticmethod
    def get_sql_filter_conditions_for_cte_eval_metrics(
        filters, allowed_column_ids=None
    ):
        """
        Converts filter conditions into SQL WHERE conditions for eval metrics in
        final SELECT after LEFT JOINs.

        :param filters: List of filter conditions.
        :param allowed_column_ids: Optional allow-list of permitted eval-metric
            column ids (``UUID`` or ``UUID**choice``).
        :return: Tuple of (SQL string with placeholders, list of parameters) or (None, [])
        """
        if not filters:
            return None, []

        # Map filter operations to SQL syntax
        operator_map = {
            "greater_than": ">",
            "less_than": "<",
            "equals": "=",
            "not_equals": "!=",
            "greater_than_or_equal": ">=",
            "less_than_or_equal": "<=",
            "between": "BETWEEN",
            "not_between": "NOT BETWEEN",
        }

        conditions = []
        params = []

        for filter_item in filters:
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )

            if filter_config.get("col_type") == ColType.SPAN_ATTRIBUTE.value:
                continue

            # Skip if it's a system metric
            if column_id in [
                "avg_cost",
                "avg_latency",
                "avg_input_tokens",
                "avg_output_tokens",
                "unique_traces",
                "first_used",
                "last_used",
                "prompt_template_version",
                "prompt_label_id",
                "prompt_label_name",
                "has_eval",
                "has_annotation",
            ]:
                continue

            # Skip voice system metric filters — handled separately
            if (
                isinstance(column_id, str)
                and column_id in FilterEngine.VOICE_SYSTEM_METRIC_IDS
            ):
                continue

            sanitized_config, choice_part = FilterEngine._parse_cte_eval_metric_column(
                column_id, allowed_column_ids=allowed_column_ids
            )

            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")
            filter_type = filter_config.get("filter_type")

            if not all([filter_op, filter_value is not None, filter_type]):
                continue

            # Validate and convert filter values
            is_valid, converted_value = FilterEngine._validate_and_convert_filter_value(
                filter_value, filter_type, filter_op
            )
            if not is_valid:
                continue

            sql_operator = operator_map.get(filter_op)
            if not sql_operator:
                continue

            if filter_type == "number":
                # For eval metrics, handle both regular and choice-based metrics
                # column_id format: "config_id" or "config_id**choice_name"
                if choice_part is not None:
                    # For choice metrics: metric_xxx->'choice'->>'score'
                    # Use parameterized query for the choice_part as well to prevent injection
                    metric_column = (
                        f"(metric_{sanitized_config}->%s->>'score')::numeric"
                    )

                    if filter_op in [
                        "equals",
                        "greater_than",
                        "less_than",
                        "greater_than_or_equal",
                        "less_than_or_equal",
                        "not_equals",
                    ]:
                        conditions.append(f"{metric_column} {sql_operator} %s")
                        params.extend([choice_part, converted_value])
                    elif (
                        filter_op == "between"
                        and isinstance(converted_value, list)
                        and len(converted_value) == 2
                    ):
                        conditions.append(f"{metric_column} BETWEEN %s AND %s")
                        params.extend([choice_part] + converted_value)
                    elif (
                        filter_op == "not_between"
                        and isinstance(converted_value, list)
                        and len(converted_value) == 2
                    ):
                        conditions.append(f"{metric_column} NOT BETWEEN %s AND %s")
                        params.extend([choice_part] + converted_value)
                else:
                    # For regular metrics: metric_xxx->>'score'
                    metric_column = f"(metric_{sanitized_config}->>'score')::numeric"

                    if filter_op in [
                        "equals",
                        "greater_than",
                        "less_than",
                        "greater_than_or_equal",
                        "less_than_or_equal",
                        "not_equals",
                    ]:
                        conditions.append(f"{metric_column} {sql_operator} %s")
                        params.append(converted_value)
                    elif (
                        filter_op == "between"
                        and isinstance(converted_value, list)
                        and len(converted_value) == 2
                    ):
                        conditions.append(f"{metric_column} BETWEEN %s AND %s")
                        params.extend(converted_value)
                    elif (
                        filter_op == "not_between"
                        and isinstance(converted_value, list)
                        and len(converted_value) == 2
                    ):
                        conditions.append(f"{metric_column} NOT BETWEEN %s AND %s")
                        params.extend(converted_value)

        # Return WHERE clause conditions for final SELECT with parameters
        if conditions:
            return " WHERE " + " AND ".join(conditions), params
        return None, []

    @staticmethod
    def _is_canonical_uuid(value):
        """Return True when ``value`` is a hyphenated UUID string."""
        if not isinstance(value, str):
            return False
        try:
            return str(uuid.UUID(value)) == value.lower()
        except ValueError:
            return False

    @staticmethod
    def _numeric_filter_operands(filter_op, filter_value):
        """Return the numeric operands of a number filter, or None if refused."""
        try:
            if filter_op in ("between", "not_between"):
                if isinstance(filter_value, list | tuple) and len(filter_value) == 2:
                    return [
                        _finite_float(filter_value[0]),
                        _finite_float(filter_value[1]),
                    ]
                return None
            return [_finite_float(filter_value)]
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def get_sql_filter_conditions_for_eval_metrics(filters, query):
        """
        Append eval metric WHERE conditions to ``query`` and build HAVING.

        :return: Tuple of (query, params, having, having_params). ``params``
            match the ``%s`` placeholders appended to ``query``; ``having_params``
            match the placeholders in ``having``, which callers append after
            GROUP BY. Every filter value is passed as a parameter, operators
            come from a fixed map, and a metric column name is only built from
            a canonical UUID column id.
        """
        number_operator_map = {
            "greater_than": ">",
            "less_than": "<",
            "equals": "=",
            "not_equals": "<>",
            "between": "BETWEEN",
            "not_between": "NOT BETWEEN",
        }

        conditions = []
        params = []
        having = None
        having_params = []

        for filter_item in filters or []:
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )

            if (
                not column_id
                or not filter_config
                or column_id
                in [
                    "avg_score",
                    "avg_latency",
                    "avg_cost",
                    "node_type",
                    "trace_id",
                    "span_id",
                    "run_name",
                    "rank",
                    "has_eval",
                    "has_annotation",
                ]
            ):
                continue

            filter_type = filter_config.get("filter_type")
            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")

            if filter_type == "number":
                sql_operator = number_operator_map.get(filter_op)
                operands = FilterEngine._numeric_filter_operands(
                    filter_op, filter_value
                )
                if not sql_operator or operands is None:
                    continue
                if filter_op in ("between", "not_between"):
                    comparison = f"{sql_operator} %s AND %s"
                else:
                    comparison = f"{sql_operator} %s"

                metric_val = None
                avg_filter = column_id.split("_")
                if len(avg_filter) > 1:
                    column_id = avg_filter[0]
                    metric_val = avg_filter[1]

                if metric_val:
                    # The metric key, choice name and comparison values are
                    # passed as parameters, in placeholder order.
                    having = """having COALESCE(
                                (jsonb_extract_path_text(jsonb_object_agg(
                                    'metric_' || COALESCE(em.custom_eval_config_id, sls.custom_eval_config_id),
                                    COALESCE(
                                        CASE
                                            WHEN em.float_score IS NOT NULL THEN jsonb_build_object('score', em.float_score)
                                            WHEN em.bool_score IS NOT NULL THEN jsonb_build_object('score', em.bool_score)
                                            WHEN sls.str_list_score IS NOT NULL THEN sls.str_list_score
                                            ELSE jsonb_build_object('score', 0.0)
                                        END,
                                        jsonb_build_object('score', 0.0)
                                    )
                                ), %s, %s, 'score'))::numeric, 0.0
                            )"""
                    having += f" {comparison};"
                    having_params = [f"metric_{column_id}", metric_val, *operands]
                elif FilterEngine._is_canonical_uuid(column_id):
                    # Column names cannot be bound; only a canonical UUID
                    # (hex digits and hyphens) is accepted here.
                    conditions.append(
                        f"(metric_{column_id}->>'score')::numeric {comparison}"
                    )
                    params.extend(operands)

            elif filter_type == "boolean":
                conditions.append("bool_pass_rate = %s")
                params.append(filter_value)

            elif filter_type == "array":
                conditions.append("str_list_values::text ILIKE %s")
                params.append(f"%{filter_value}%")

        if conditions:
            query += " AND " + " AND ".join(conditions)

        return query, params, having, having_params

    @staticmethod
    def get_filter_conditions_for_non_system_metrics(filters):
        eval_filter_conditions = Q()
        for filter_item in filters:
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )
            col_type = filter_config.get("col_type") or ColType.EVAL_METRIC.value

            if col_type in [
                ColType.SPAN_ATTRIBUTE.value,
                ColType.ANNOTATION.value,
                ColType.SYSTEM_METRIC.value,
            ]:
                continue

            # Skip if not a valid filter
            if (
                not column_id
                or not filter_config
                or column_id in FilterEngine.SYSTEM_METRIC_FILTER_IDS
            ):
                continue

            filter_type = filter_config.get("filter_type")
            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")

            # Replace '*' with '_' in column_id
            column_id = column_id.replace("*", "_")

            metric_column_id = ""

            if col_type == ColType.PROMPT_METRIC.value:
                metric_column_id = f"metric_{column_id}"
            elif col_type == ColType.EVAL_METRIC.value:
                metric_column_id = f"metric_{column_id}"

            def _values(raw_value):
                if isinstance(raw_value, (list, tuple)):
                    return [v for v in raw_value if v not in (None, "")]
                if raw_value in (None, ""):
                    return []
                return [raw_value]

            def _eval_choice_condition(
                raw_value,
                *,
                filter_op=filter_op,
                metric_column_id=metric_column_id,
            ):
                values = _values(raw_value)
                if not values:
                    return (
                        Q()
                        if filter_op in ("not_equals", "not_in", "not_contains")
                        else Q(id__isnull=True)
                    )

                positive = Q()
                for value in values:
                    text_value = str(value).strip()
                    if not text_value:
                        continue
                    normalized = text_value.lower()
                    if normalized in ("passed", "pass", "true", "1"):
                        positive |= Q(**{f"{metric_column_id}__score__gt": 0})
                    elif normalized in ("failed", "fail", "false", "0"):
                        positive |= Q(**{f"{metric_column_id}__score": 0})
                    positive |= Q(**{f"{metric_column_id}__{text_value}__score__gt": 0})

                if filter_op in ("not_equals", "not_in", "not_contains"):
                    return Q(**{f"{metric_column_id}__isnull": False}) & ~positive
                return positive

            if filter_type == "number":
                # Append 'metric_' at the beginning and '__score' at the end of column_id
                if col_type == ColType.ANNOTATION_RUNS.value:
                    metric_column_id = f"annotation_{column_id}__score"
                elif col_type not in [
                    ColType.PROMPT_METRIC.value,
                ]:
                    metric_column_id = f"metric_{column_id}__score"

                # Normalize filter_value: frontend may send ["70", ""] for single-value ops
                _fv = filter_value
                if isinstance(_fv, (list, tuple)):
                    _fv = _fv[0] if len(_fv) > 0 and _fv[0] not in (None, "") else _fv
                if filter_op in ("between", "not_between") and isinstance(
                    filter_value, list | tuple
                ):
                    _operands = list(filter_value[:2])
                else:
                    _operands = [_fv]
                if any(_out_of_range_number(_v) for _v in _operands):
                    continue
                try:
                    _fv = float(_fv) if not isinstance(_fv, (int, float)) else _fv
                except (ValueError, TypeError):
                    pass

                score_condition = None

                # Create score conditions based on the modified column_id
                if filter_op == "greater_than":
                    score_condition = Q(**{f"{metric_column_id}__gt": _fv})
                elif filter_op == "less_than":
                    score_condition = Q(**{f"{metric_column_id}__lt": _fv})
                elif filter_op == "equals":
                    score_condition = Q(**{f"{metric_column_id}": _fv})
                elif filter_op == "not_equals":
                    score_condition = ~Q(**{f"{metric_column_id}": _fv})
                elif (
                    filter_op == "between"
                    and isinstance(filter_value, list | tuple)
                    and len(filter_value) == 2
                ):
                    _lo, _hi = filter_value[0], filter_value[1]
                    try:
                        _lo = float(_lo)
                        _hi = float(_hi)
                    except (ValueError, TypeError):
                        pass
                    score_condition = Q(
                        **{
                            f"{metric_column_id}__gte": _lo,
                            f"{metric_column_id}__lte": _hi,
                        }
                    )
                elif (
                    filter_op == "not_between"
                    and isinstance(filter_value, list | tuple)
                    and len(filter_value) == 2
                ):
                    _lo, _hi = filter_value[0], filter_value[1]
                    try:
                        _lo = float(_lo)
                        _hi = float(_hi)
                    except (ValueError, TypeError):
                        pass
                    score_condition = ~Q(
                        **{
                            f"{metric_column_id}__gte": _lo,
                            f"{metric_column_id}__lte": _hi,
                        }
                    )
                elif filter_op == "greater_than_or_equal":
                    score_condition = Q(**{f"{metric_column_id}__gte": _fv})
                elif filter_op == "less_than_or_equal":
                    score_condition = Q(**{f"{metric_column_id}__lte": _fv})
                if score_condition:
                    eval_filter_conditions &= score_condition

            elif filter_type == "boolean":
                if col_type in [ColType.PROMPT_METRIC.value]:
                    eval_filter_conditions &= Q(**{f"{metric_column_id}": filter_value})
                else:
                    eval_filter_conditions &= Q(bool_pass_rate=filter_value)

            elif filter_type == "array":
                if col_type in [
                    ColType.PROMPT_METRIC.value,
                    ColType.EVAL_METRIC.value,
                ]:
                    if col_type == ColType.EVAL_METRIC.value:
                        eval_filter_conditions &= _eval_choice_condition(filter_value)
                        continue

                    if isinstance(filter_value, list):
                        array_conditions = Q()
                        for value in filter_value:
                            array_conditions &= Q(
                                **{f"{metric_column_id}__icontains": value}
                            )
                        eval_filter_conditions &= array_conditions
                    else:
                        eval_filter_conditions &= Q(
                            **{f"{metric_column_id}__icontains": filter_value}
                        )
            elif filter_type in ("text", "categorical"):
                if col_type == ColType.EVAL_METRIC.value:
                    eval_filter_conditions &= _eval_choice_condition(filter_value)
                    continue

                eval_filter_conditions &= Q(**{f"{metric_column_id}": filter_value})
        return eval_filter_conditions

    @staticmethod
    def get_filter_conditions_for_voice_call_annotations(
        filters, user_id=None, span_filter_kwargs=None, source_q=None
    ):
        """
        Create Django Q objects for filtering voice call traces based on annotations.

        Voice call annotations are stored as JSON objects on the queryset
        (e.g. {"score": 4.0, "annotators": [...]}) unlike list_traces which stores
        scalar values. This method handles three types of annotation filters:

        1. Annotation value filters (col_type=ANNOTATION):
           Filters on annotation score/value within the JSON structure.
        2. Annotator filter (column_id=annotator):
           Filters traces annotated by specific user(s).
        3. My annotations filter (column_id=my_annotations):
           Filters traces annotated by the current user.

        Note: col_type is a top-level field on the filter item, not inside filter_config.

        Expected filter formats:
        [
            {
                "column_id": "<annotation_label_uuid>",
                "col_type": "ANNOTATION",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 3.0
                }
            },
            {
                "column_id": "<annotation_label_uuid>",
                "col_type": "ANNOTATION",
                "filter_config": {
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": "up"   // or "down" — single-value form
                }
            },
            {
                "column_id": "<annotation_label_uuid>",
                "col_type": "ANNOTATION",
                "filter_config": {
                    "filter_type": "thumbs",                   // multi-value form
                    "filter_op": "in",                          // or "not_in"
                    "filter_value": ["Thumbs Up", "Thumbs Down"]  // or ["up","down"]
                }
            },
            {
                "column_id": "<annotation_label_uuid>",
                "col_type": "ANNOTATION",
                "filter_config": {
                    "filter_type": "annotator",
                    "filter_value": "<user_id>"   // or ["id1", "id2"]
                }
            },
            {
                "column_id": "<annotation_label_uuid>**thumbs_up",
                "col_type": "ANNOTATION",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 2
                }
            },
            {
                "column_id": "<annotation_label_uuid>**thumbs_down",
                "col_type": "ANNOTATION",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "between",
                    "filter_value": [1, 5]
                }
            },
            {
                "column_id": "annotator",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "contains",
                    "filter_value": "<user_id>"
                }
            },
            {
                "column_id": "my_annotations",
                "filter_config": {
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": true
                }
            }
        ]

        Args:
            filters: List of filter conditions
            user_id: Current user's ID (needed for my_annotations filter)
            span_filter_kwargs: Equality kwargs matching scores to the outer
                row, e.g. ``{"observation_span_id": OuterRef("id")}`` for
                span-level queries.
            source_q: Prebuilt Q matching scores to the outer row. Takes
                precedence over ``span_filter_kwargs`` (allows OR scopes).

        Returns:
            tuple[Q, dict]: A Django Q object for filtering, and a dict of extra
                annotations that must be applied to the queryset before the Q filter.
        """
        from model_hub.models.score import Score

        if not filters:
            return Q(), {}

        # Default (no source_q / span_filter_kwargs): trace-level — scores
        # on the trace OR on any span of the trace.
        if source_q is None:
            if span_filter_kwargs is not None:
                source_q = Q(**span_filter_kwargs)
            else:
                source_q = Q(trace_id=OuterRef("trace_id")) | Q(
                    observation_span__trace_id=OuterRef("trace_id")
                )

        q_conditions = Q()
        extra_annotations = {}

        for filter_item in filters:
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )

            if not column_id or not filter_config:
                continue

            col_type = filter_config.get("col_type") or ""

            # --- Handle "my_annotations" filter ---
            if column_id == "my_annotations":
                filter_value = filter_config.get("filter_value")
                if isinstance(filter_value, str):
                    filter_value = filter_value.lower() == "true"
                if not user_id:
                    # Fail closed for background/legacy callers that did not
                    # receive a server-bound principal.  This applies to both
                    # true and false; an unbound NOT EXISTS would otherwise
                    # broaden to all rows.
                    q_conditions &= Q(pk__in=[])
                else:
                    user_annotations = Exists(
                        Score.objects.filter(
                            source_q,
                            annotator_id=user_id,
                            deleted=False,
                        )
                    )
                    q_conditions &= (
                        Q(user_annotations) if filter_value else ~Q(user_annotations)
                    )
                continue

            # --- Handle "annotator" filter (across ALL annotation labels) ---
            # Uses DB-level Exists to check if any annotation exists by the user.
            # For per-label annotator filtering, use filter_type="annotator" with
            # col_type=ANNOTATION which checks the annotators JSON map via has_key.
            if column_id == "annotator":
                filter_op = filter_config.get("filter_op")
                filter_value = filter_config.get("filter_value")
                any_annotation = Score.objects.filter(source_q, deleted=False)
                if filter_op == "is_null":
                    q_conditions &= ~Q(Exists(any_annotation))
                elif filter_op == "is_not_null":
                    q_conditions &= Q(
                        Exists(any_annotation.filter(annotator_id__isnull=False))
                    )
                elif filter_value:
                    values = (
                        filter_value
                        if isinstance(filter_value, list)
                        else [filter_value]
                    )
                    matched_annotation = Score.objects.filter(
                        source_q,
                        annotator_id__in=values,
                        deleted=False,
                    )
                    if filter_op in ("not_equals", "not_in"):
                        q_conditions &= Q(Exists(any_annotation)) & ~Q(
                            Exists(matched_annotation)
                        )
                    else:
                        q_conditions &= Q(Exists(matched_annotation))
                continue

            # --- Handle annotation value filters (col_type=ANNOTATION) ---
            if col_type != ColType.ANNOTATION.value:
                continue

            filter_type = filter_config.get("filter_type")
            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")

            # Parse column_id for sub-field separator
            # e.g. "uuid**thumbs_up" → base_column_id=uuid, sub_field=thumbs_up
            sub_field = None
            if "**" in column_id:
                base_column_id, sub_field = column_id.split("**", 1)
                annotation_field = f"annotation_{base_column_id}"
            else:
                annotation_field = f"annotation_{column_id}"

            if filter_op in ("is_null", "is_not_null"):
                q_conditions &= Q(
                    **{f"{annotation_field}__isnull": filter_op == "is_null"}
                )
                continue

            if filter_type == "number":
                is_valid, converted_value = (
                    FilterEngine._validate_and_convert_filter_value(
                        filter_value, filter_type, filter_op
                    )
                )
                if not is_valid:
                    continue
                filter_value = converted_value

                # Use sub_field if present (e.g. thumbs_up/thumbs_down counts)
                # otherwise default to score
                if sub_field:
                    score_field = f"{annotation_field}__{sub_field}"
                else:
                    score_field = f"{annotation_field}__score"
                has_score = Q(**{f"{score_field}__isnull": False})
                score_condition = None

                if filter_op == "greater_than":
                    score_condition = Q(**{f"{score_field}__gt": filter_value})
                elif filter_op == "less_than":
                    score_condition = Q(**{f"{score_field}__lt": filter_value})
                elif filter_op == "equals":
                    score_condition = Q(**{f"{score_field}": filter_value})
                elif filter_op == "not_equals":
                    score_condition = ~Q(**{f"{score_field}": filter_value})
                elif filter_op == "greater_than_or_equal":
                    score_condition = Q(**{f"{score_field}__gte": filter_value})
                elif filter_op == "less_than_or_equal":
                    score_condition = Q(**{f"{score_field}__lte": filter_value})
                elif (
                    filter_op == "between"
                    and isinstance(filter_value, list)
                    and len(filter_value) == 2
                ):
                    score_condition = Q(
                        **{
                            f"{score_field}__gte": filter_value[0],
                            f"{score_field}__lte": filter_value[1],
                        }
                    )
                elif (
                    filter_op == "not_between"
                    and isinstance(filter_value, list)
                    and len(filter_value) == 2
                ):
                    score_condition = ~Q(
                        **{
                            f"{score_field}__gte": filter_value[0],
                            f"{score_field}__lte": filter_value[1],
                        }
                    )

                if score_condition:
                    q_conditions &= has_score & score_condition

            elif filter_type == "boolean":
                # Thumbs up/down annotations: {"thumbs_up": N, "thumbs_down": M, ...}
                # filter_value: "up"/"down", "Thumbs Up"/"Thumbs Down", or bool
                value_condition = None
                if isinstance(filter_value, str):
                    val = filter_value.lower().replace(" ", "_")
                    if val in ("up", "true", "thumbs_up"):
                        value_condition = Q(**{f"{annotation_field}__thumbs_up__gt": 0})
                    elif val in ("down", "thumbs_down"):
                        value_condition = Q(
                            **{f"{annotation_field}__thumbs_down__gt": 0}
                        )
                elif filter_value is True:
                    value_condition = Q(**{f"{annotation_field}__thumbs_up__gt": 0})
                elif filter_value is False:
                    value_condition = Q(**{f"{annotation_field}__thumbs_down__gt": 0})
                if value_condition is not None:
                    if filter_op == "not_equals":
                        q_conditions &= (
                            Q(**{f"{annotation_field}__isnull": False})
                            & ~value_condition
                        )
                    else:
                        q_conditions &= value_condition

            elif filter_type == "thumbs":
                # Dedicated filter type for thumbs_up_down labels — distinct
                # from `categorical` which is reserved for choice annotations.
                # Aggregated annotation field stores {"thumbs_up": N, "thumbs_down": M};
                # match if the count for any selected token is > 0.
                _TOKENS = {
                    "thumbs up": "thumbs_up",
                    "thumbs down": "thumbs_down",
                    "thumbs_up": "thumbs_up",
                    "thumbs_down": "thumbs_down",
                    "up": "thumbs_up",
                    "down": "thumbs_down",
                }
                raw_values = (
                    filter_value if isinstance(filter_value, list) else [filter_value]
                )
                tokens = []
                for v in raw_values:
                    if v is None:
                        continue
                    t = _TOKENS.get(str(v).strip().lower())
                    if t is not None and t not in tokens:
                        tokens.append(t)
                if tokens:
                    negate = filter_op in ("not_in", "not_equals")
                    has_annotation = Q(**{f"{annotation_field}__isnull": False})
                    if negate:
                        q_conditions &= has_annotation
                        for t in tokens:
                            q_conditions &= ~Q(**{f"{annotation_field}__{t}__gt": 0})
                    else:
                        choice_q = Q()
                        for t in tokens:
                            choice_q |= Q(**{f"{annotation_field}__{t}__gt": 0})
                        q_conditions &= choice_q

            elif filter_type == "categorical":
                # Categorical annotations: the pre-annotated JSON has
                # {choice_label: count, ...}. Filter by checking the count
                # for the selected choice(s) is > 0.
                # Thumbs Up/Down annotations use keys "thumbs_up"/"thumbs_down"
                # but the frontend sends display labels "Thumbs Up"/"Thumbs Down".
                _THUMBS_MAP = {"Thumbs Up": "thumbs_up", "Thumbs Down": "thumbs_down"}
                raw_values = (
                    filter_value if isinstance(filter_value, list) else [filter_value]
                )
                values = [_THUMBS_MAP.get(v, v) for v in raw_values]
                has_annotation = Q(**{f"{annotation_field}__isnull": False})

                if filter_op in ("equals", "in", "contains"):
                    choice_q = Q()
                    for val in values:
                        choice_q |= Q(**{f"{annotation_field}__{val}__gt": 0})
                    q_conditions &= choice_q
                elif filter_op in ("not_equals", "not_in", "not_contains"):
                    q_conditions &= has_annotation
                    for val in values:
                        q_conditions &= ~Q(**{f"{annotation_field}__{val}__gt": 0})

            elif filter_type == "text":
                # Text annotations store the raw value in Score.value JSON
                # under the "text" key.  Use Exists subqueries against Score
                # so that starts_with / ends_with operate on the actual text,
                # not on a stringified JSON blob.
                label_id = column_id if not sub_field else base_column_id
                base_text_qs = Score.objects.filter(
                    source_q,
                    label_id=label_id,
                    value__text__isnull=False,
                    deleted=False,
                )
                has_text_annotation = Q(Exists(base_text_qs))
                if filter_op == "contains":
                    q_conditions &= Q(
                        Exists(
                            base_text_qs.filter(
                                value__text__icontains=filter_value,
                            )
                        )
                    )
                elif filter_op == "equals":
                    q_conditions &= Q(
                        Exists(
                            base_text_qs.filter(
                                value__text__iexact=filter_value,
                            )
                        )
                    )
                elif filter_op == "not_contains":
                    q_conditions &= has_text_annotation & ~Q(
                        Exists(
                            base_text_qs.filter(
                                value__text__icontains=filter_value,
                            )
                        )
                    )
                elif filter_op == "not_equals":
                    q_conditions &= has_text_annotation & ~Q(
                        Exists(
                            base_text_qs.filter(
                                value__text__iexact=filter_value,
                            )
                        )
                    )
                elif filter_op == "starts_with":
                    q_conditions &= Q(
                        Exists(
                            base_text_qs.filter(
                                value__text__istartswith=filter_value,
                            )
                        )
                    )
                elif filter_op == "ends_with":
                    q_conditions &= Q(
                        Exists(
                            base_text_qs.filter(
                                value__text__iendswith=filter_value,
                            )
                        )
                    )
                elif filter_op in ("in", "not_in"):
                    values = (
                        filter_value
                        if isinstance(filter_value, list)
                        else [filter_value]
                    )
                    text_match_q = Q()
                    for value in values:
                        if value in (None, ""):
                            continue
                        text_match_q |= Q(
                            Exists(
                                base_text_qs.filter(
                                    value__text__iexact=value,
                                )
                            )
                        )
                    if text_match_q:
                        if filter_op == "not_in":
                            q_conditions &= has_text_annotation & ~text_match_q
                        else:
                            q_conditions &= text_match_q

            elif filter_type == "annotator":
                # Check if a specific user annotated this label
                # annotators is a map keyed by user_id, so use has_key
                annotators_field = f"{annotation_field}__annotators"
                values = (
                    filter_value if isinstance(filter_value, list) else [filter_value]
                )
                values = [str(uid) for uid in values if uid]
                if values:
                    annotator_conditions = Q()
                    for uid in values:
                        annotator_conditions |= Q(
                            **{f"{annotators_field}__has_key": uid}
                        )
                    if filter_op in ("not_equals", "not_in"):
                        q_conditions &= (
                            Q(**{f"{annotation_field}__isnull": False})
                            & ~annotator_conditions
                        )
                    else:
                        q_conditions &= annotator_conditions

            elif filter_type == "array":
                # Categorical annotations: {"choice1": 3, "choice2": 0, ...}
                # Filter traces where the selected choice has count > 0
                values = (
                    filter_value if isinstance(filter_value, list) else [filter_value]
                )
                array_conditions = Q()
                for value in values:
                    array_conditions &= Q(**{f"{annotation_field}__{value}__gt": 0})
                if filter_op == "not_contains":
                    q_conditions &= (
                        Q(**{f"{annotation_field}__isnull": False}) & ~array_conditions
                    )
                else:
                    q_conditions &= array_conditions

            elif filter_type == SCORE_FILTER_TYPE:
                # One score by its value, time, source and author. These lists
                # read per-label roll-ups, which hold none of the last three:
                # match nothing rather than drop the filter and list all rows.
                q_conditions &= Q(pk__in=[])

        return q_conditions, extra_annotations

    @staticmethod
    def get_filter_conditions_for_simulation_calls(remove_simulation_calls=False):
        """
        Creates a Djanog Q object for filtering Future AGI simulation calls

        Expected filter format:
        [
            {
                "column_id": "attribute1",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "value",
                    "filter_value": "value",
                },
            }
        ]

        Return:
            Q: A django object for filtering
        """
        if not remove_simulation_calls or remove_simulation_calls == "false":
            return Q()

        remove_simulation_calls_filters = Q()

        # Handling case for VAPI call logs
        # Use span_attributes (canonical) - eval_attributes is deprecated
        remove_simulation_calls_filters |= Q(provider=ProviderChoices.VAPI) & Q(
            span_attributes__raw_log__customer__number__in=SIMULATOR_PHONE_NUMBERS
        )

        # Handling case for Retell call logs
        remove_simulation_calls_filters |= Q(provider=ProviderChoices.RETELL) & Q(
            span_attributes__raw_log__from_number__in=SIMULATOR_PHONE_NUMBERS
        )

        return remove_simulation_calls_filters

    @staticmethod
    def get_filter_conditions_for_has_eval(filters, observe_type="trace"):
        """
        Create a Django Q object to filter traces/spans that have at least one eval run.

        Expected filter format:
        [
            {
                "column_id": "has_eval",
                "filter_config": {
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": true
                }
            }
        ]

        Args:
            filters: List of filter conditions
            observe_type: "trace" or "span" - determines whether to filter
                          on EvalLogger.trace_id or EvalLogger.observation_span_id

        Returns:
            Q: A Django Q object for filtering
        """
        if not filters:
            return Q()

        for filter_item in filters:
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )
            if column_id != "has_eval":
                continue

            filter_value = filter_config.get("filter_value")
            # Normalize to bool
            if isinstance(filter_value, str):
                filter_value = filter_value.lower() == "true"

            if not filter_value:
                continue

            from tracer.models.observation_span import EvalLogger

            if observe_type == "span":
                return Q(
                    Exists(
                        EvalLogger.objects.filter(
                            observation_span_id=OuterRef("id"),
                        )
                    )
                )
            else:
                return Q(
                    Exists(
                        EvalLogger.objects.filter(
                            trace_id=OuterRef("id"),
                        )
                    )
                )

        return Q()

    @staticmethod
    def get_filter_conditions_for_has_annotation(
        filters, observe_type="trace", annotation_label_ids=None, source_q=None
    ):
        """
        Create a Django Q object to filter traces/spans by annotation completeness.

        "Non annotated" (filter_value=false) means the trace/span is missing
        at least one of the project's configured annotation labels.

        When ``annotation_label_ids`` is provided, checks that ALL labels are
        present (fully annotated).  Without it, falls back to simple existence.

        ``source_q`` (a prebuilt Q) overrides the ``observe_type`` dispatch.
        """
        if not filters:
            return Q()

        for filter_item in filters:
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )
            if column_id != "has_annotation":
                continue

            filter_value = filter_config.get("filter_value")
            if isinstance(filter_value, str):
                filter_value = filter_value.lower() == "true"

            from model_hub.models.score import Score

            label_ids = annotation_label_ids or []

            # Score.trace_id is often NULL (annotations live on spans), so
            # the trace branch checks both trace_id and the span's trace_id.
            if source_q is not None:
                score_filter = source_q
            elif observe_type == "span":
                score_filter = Q(observation_span_id=OuterRef("id"))
            else:
                score_filter = Q(trace_id=OuterRef("id")) | Q(
                    observation_span__trace_id=OuterRef("id")
                )

            if label_ids:
                # Completeness check: fully annotated = has score for ALL labels.
                fully_annotated_q = Q()
                for lid in label_ids:
                    fully_annotated_q &= Q(
                        Exists(Score.objects.filter(score_filter, label_id=lid))
                    )
                return fully_annotated_q if filter_value else ~fully_annotated_q
            else:
                # Fallback: simple existence check
                exists_q = Q(Exists(Score.objects.filter(score_filter)))
                return exists_q if filter_value else ~exists_q

        return Q()

    @staticmethod
    def get_filter_conditions_for_span_attributes(filters):
        """
        Create Django Q objects for filtering observation spans based on their span_attributes field.

        Expected filter format:
        [
            {
                "column_id": "attribute1",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "contains",
                    "filter_value": "value",
                    "col_type": "SPAN_ATTRIBUTE"
                }
            }
        ]

        Returns:
            Q: A Django Q object for filtering
        """
        if not filters:
            return Q()

        # Use span_attributes (canonical) for all filters - eval_attributes is deprecated.
        # Vocabulary mirrors `SPAN_ATTR_ALLOWED_OPS` in `tracer.utils.constants`.
        def _null_q(col):
            return ~Q(span_attributes__has_key=col) | Q(
                span_attributes__contains={col: None}
            )

        def _not_null_q(col):
            return Q(span_attributes__has_key=col) & ~Q(
                span_attributes__contains={col: None}
            )

        text_operator_map = {
            "equals": lambda col, val: Q(span_attributes__contains={col: val}),
            "not_equals": lambda col, val: ~Q(span_attributes__contains={col: val}),
            "in": lambda col, val: Q(
                **{
                    f"span_attributes__{col}__in": val
                    if isinstance(val, list)
                    else [val]
                }
            ),
            "not_in": lambda col, val: (
                ~Q(
                    **{
                        f"span_attributes__{col}__in": val
                        if isinstance(val, list)
                        else [val]
                    }
                )
            ),
            "contains": lambda col, val: Q(
                **{f"span_attributes__{col}__icontains": val}
            ),
            "not_contains": lambda col, val: (
                ~Q(**{f"span_attributes__{col}__icontains": val})
            ),
            "starts_with": lambda col, val: Q(
                **{f"span_attributes__{col}__startswith": val}
            ),
            "ends_with": lambda col, val: Q(
                **{f"span_attributes__{col}__endswith": val}
            ),
            "is_null": lambda col, _: _null_q(col),
            "is_not_null": lambda col, _: _not_null_q(col),
        }

        number_operator_map = {
            "equals": lambda col, val: Q(span_attributes__contains={col: val}),
            "not_equals": lambda col, val: ~Q(span_attributes__contains={col: val}),
            "greater_than": lambda col, val: Q(**{f"span_attributes__{col}__gt": val}),
            "less_than": lambda col, val: Q(**{f"span_attributes__{col}__lt": val}),
            "greater_than_or_equal": lambda col, val: Q(
                **{f"span_attributes__{col}__gte": val}
            ),
            "less_than_or_equal": lambda col, val: Q(
                **{f"span_attributes__{col}__lte": val}
            ),
            "between": lambda col, val: (
                Q(**{f"span_attributes__{col}__gte": val[0]})
                & Q(**{f"span_attributes__{col}__lte": val[1]})
            ),
            "not_between": lambda col, val: (
                ~(
                    Q(**{f"span_attributes__{col}__gte": val[0]})
                    & Q(**{f"span_attributes__{col}__lte": val[1]})
                )
            ),
            "is_null": lambda col, _: _null_q(col),
            "is_not_null": lambda col, _: _not_null_q(col),
        }

        # Strict native bool only (matches CH builder).
        boolean_operator_map = {
            "equals": lambda col, val: Q(span_attributes__contains={col: bool(val)}),
            "not_equals": lambda col, val: (
                ~Q(span_attributes__contains={col: bool(val)})
            ),
            "is_null": lambda col, _: _null_q(col),
            "is_not_null": lambda col, _: _not_null_q(col),
        }

        span_attribute_filter_conditions = Q()

        for filter_item in filters:
            # Use normalization helper for consistent parameter handling
            column_id, filter_config = FilterEngine._normalize_filter_params(
                filter_item
            )
            col_type = filter_config.get("col_type") or ""

            # Skip if not a span attribute filter
            if (
                not column_id
                or not filter_config
                or col_type != ColType.SPAN_ATTRIBUTE.value
            ):
                continue

            filter_type = filter_config.get("filter_type")
            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value", None)

            if filter_op not in ["is_null", "is_not_null"] and filter_value is None:
                continue

            operator_map = None
            if filter_type == "text":
                operator_map = text_operator_map
            elif filter_type == "number":
                # Use helper method for validation and conversion
                (
                    is_valid,
                    converted_value,
                ) = FilterEngine._validate_and_convert_filter_value(
                    filter_value, filter_type, filter_op
                )
                if not is_valid:
                    continue
                filter_value = converted_value
                operator_map = number_operator_map
            elif filter_type == "boolean":
                # Use helper method for validation and conversion
                (
                    is_valid,
                    converted_value,
                ) = FilterEngine._validate_and_convert_filter_value(
                    filter_value, filter_type, filter_op
                )
                if not is_valid:
                    continue
                filter_value = converted_value
                operator_map = boolean_operator_map

            if not operator_map or filter_op not in operator_map:
                continue

            try:
                operation = operator_map[filter_op]
                condition = operation(column_id, filter_value)

                # For all operations except is_null, ensure the attribute exists and span_attributes field is not null
                if filter_op != "is_null" and filter_op != "is_not_null":
                    base_condition = Q(span_attributes__isnull=False) & Q(
                        span_attributes__has_key=column_id
                    )
                    condition = base_condition & condition
                else:
                    # For null checks, still ensure span_attributes field exists
                    base_condition = Q(span_attributes__isnull=False)
                    condition = base_condition & condition

                span_attribute_filter_conditions &= condition
            except (ValueError, TypeError):
                # Skip filters with type conversion errors
                continue

        return span_attribute_filter_conditions


def _convert_to_datetime_format(date_str):
    date_formats = [
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%Y-%m-%d %H:%M:%S.%f%z",
    ]

    for date_format in date_formats:
        try:
            date_obj = datetime.strptime(date_str, date_format)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"Date string '{date_str}' does not match any known format")

    return str(date_obj.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
