"""C-RESULTS: one bounded query contract for grid, matrix, full row and IDs."""

import json
import math
import re

from rest_framework import serializers

from model_hub.serializers.results_runs import (
    RunSelectorField,
    StrictQuerySerializer,
    identifier,
)
from model_hub.services.results_csv import MAX_CSV_EXPORT_RUNS
from model_hub.services.results_filter_expression import parse_results_filter
from model_hub.services.results_grid import AT_LEAST_MAX
from model_hub.services.results_selection import MOVEMENT_SHOWS
from tracer.services.public_query.expression import PublicQueryError

OPS = {"eq", "ne", "lt", "lte", "gt", "gte", "=", "!=", "<", "<=", ">", ">="}
PILL_FIELDS = {
    "expression": {"expr"},
    "rows": {"ids", "label"},
    "meta": {"key", "op", "value"},
    "split": {"values"},
    "error": {"run"},
    "flaky": {"run"},
    "score": {"metric", "op", "value", "run"},
    "fails": {"metric", "run"},
    "latency": {"op", "value", "run"},
    "cost": {"op", "value", "run"},
}
SORTS = ("order", "-order", "input", "-input", "regressed")
# A sort by one run's values: <kind>:<metric key>:<run id>:asc|desc for a
# metric, <kind>:<run id> for a value every run has. A metric key may hold
# colons; a run id does not.
METRIC_SORT = re.compile(
    r"(?P<kind>delta|score):(?P<metric>.{1,200}):(?P<run>[^:]{1,36}):(?P<direction>asc|desc)"
)
# How far apart one run's tries of a row are on a metric: variance:<metric
# key>:<run id>, the most variable first.
VARIANCE_SORT = re.compile(r"variance:(?P<metric>.{1,200}):(?P<run>[^:]{1,36})")
# flakiness:<run id> orders by how evenly the run's tries of a row split
# between passing and failing.
RUN_SORT = re.compile(r"(?P<kind>latency|cost|flakiness):(?P<run>[^:]{1,36})")
# The aggregates a column's Aggregate menu can name: the mean, the median, the
# lowest and highest row value, and the per-try aggregates of a run that plays
# more than one try per row (Most common, Best, pass@k, pass^k and at least n
# of the row's tries passing, n from 1 to AT_LEAST_MAX). Each one is listed, so the published contract names
# every value the read answers.
AGGS = (
    "mean",
    "median",
    "lowest",
    "highest",
    "na_rate",
    "mode",
    "max",
    "pass_at_k",
    "pass_hat_k",
    *(f"at_least:{n}" for n in range(1, AT_LEAST_MAX + 1)),
)


def _nonfinite_filter(value):
    raise ValueError(f"Non-finite JSON constant: {value}")


def filters_value(value):
    try:
        pills = (
            json.loads(value, parse_constant=_nonfinite_filter)
            if isinstance(value, str)
            else value
        )
    except (ValueError, TypeError) as exc:
        raise serializers.ValidationError("Filters must be a JSON array.") from exc
    if not isinstance(pills, list) or len(pills) > 20:
        raise serializers.ValidationError("At most 20 filters are supported.")
    for p in pills:
        if (
            not isinstance(p, dict)
            or not isinstance(p.get("type"), str)
            or p["type"] not in PILL_FIELDS
        ):
            raise serializers.ValidationError(
                "Unsupported filter type in this checkpoint."
            )
        kind = p["type"]
        if kind == "expression":
            from model_hub.services.result_column_expressions import parse
            from model_hub.services.results_catalog import ResultsReadError

            try:
                parse(p.get("expr"))
            except ResultsReadError as exc:
                raise serializers.ValidationError(str(exc)) from exc
        if set(p) - ({"type"} | PILL_FIELDS[kind]):
            raise serializers.ValidationError("Unsupported filter field.")
        if "run" in p and p["run"] not in ("any_run", "any_candidate"):
            p["run"] = identifier(p["run"])
        if kind == "rows":
            if not isinstance(p.get("ids"), list) or len(p["ids"]) > 10000:
                raise serializers.ValidationError("Rows requires at most 10000 IDs.")
            p["ids"] = [identifier(v) for v in p["ids"]]
        if kind == "split" and (
            not isinstance(p.get("values"), list)
            or not p["values"]
            or any(not isinstance(v, str) for v in p["values"])
        ):
            raise serializers.ValidationError("Split requires string values.")
        if kind in {"meta", "score", "cost", "latency"}:
            if (
                not isinstance(p.get("op"), str)
                or p["op"] not in OPS
                or "value" not in p
            ):
                raise serializers.ValidationError(
                    "Unsupported comparison operator/value."
                )
        if kind in {"score", "cost", "latency"}:
            if type(p["value"]) not in (int, float) or not math.isfinite(p["value"]):
                raise serializers.ValidationError(
                    "A finite numeric comparison is required."
                )
        if kind == "meta" and (
            not isinstance(p.get("key"), str) or len(p["key"]) > 200
        ):
            raise serializers.ValidationError("Metadata requires a bounded key.")
        if kind in {"score", "fails"}:
            p["metric"] = identifier(p.get("metric"))
    return pills


class DatasetResultsQuerySerializer(StrictQuerySerializer):
    runs = serializers.CharField(max_length=8 * 37)
    baseline = RunSelectorField(required=False, max_length=36)
    filters = serializers.CharField(default="[]", max_length=512000)
    filter = serializers.CharField(
        default="",
        allow_blank=True,
        max_length=65536,
        help_text="Strict expression over the results: an and(...) of op(field, value) "
        "conditions, op one of eq, neq, gt, gte, lt, lte, in, has_substring. "
        "Fields: run_id (eq, in); status (eq, in); eval.<evaluator id> score "
        "and eval.<evaluator id>.passed (eq true/false); vs_baseline.<evaluator "
        "id> (eq, in of worse, better, unchanged; needs a baseline); input and "
        "output (has_substring, case-insensitive, at most 256 characters; "
        "output is any try's output of the run; structured values are read as "
        "JSON text); metadata.<key> (eq, neq, in on the dataset row's top-level "
        "metadata; a missing key reads as null; numbers, text and booleans are "
        "distinct). A row matches when one run satisfies every condition. or "
        "and not are refused. Applies before paging; total counts the matching "
        "rows.",
    )
    show = serializers.ChoiceField(
        choices=["all", "errors", "failed", "flaky", *MOVEMENT_SHOWS], default="all"
    )
    search = serializers.CharField(default="", allow_blank=True, max_length=200)
    sort = serializers.CharField(default="order", max_length=256)
    # Every summary carries each run's mean, median, lowest, highest and
    # per-try aggregates; agg names the one the page shows.
    agg = serializers.ChoiceField(choices=list(AGGS), default="mean")
    mix_versions = serializers.BooleanField(default=False)
    shape = serializers.ChoiceField(choices=["grid", "matrix"], default="grid")
    measure = serializers.CharField(default="pass_at_1", max_length=36)
    page = serializers.IntegerField(default=0, min_value=0, max_value=1000000)
    page_size = serializers.IntegerField(default=1000, min_value=1, max_value=1000)
    example_id = serializers.UUIDField(required=False)
    full = serializers.BooleanField(default=False)
    ids_only = serializers.BooleanField(default=False)
    reasons = serializers.BooleanField(
        default=False,
        help_text="Add each score's evaluator text (explanation, at most 2000 "
        "characters) to the rows of this grid page. Off, a page leaves them out; "
        "full=true always has them whole.",
    )
    export = serializers.ChoiceField(
        choices=["csv"],
        required=False,
        help_text="Export selected results as an RFC-4180 CSV download (at most 8 runs).",
    )

    def validate_runs(self, value):
        ids = [identifier(v) for v in value.split(",")]
        if not 1 <= len(ids) <= 8 or len(ids) != len(set(ids)):
            raise serializers.ValidationError("Select 1-8 distinct runs.")
        return ids

    def validate_filters(self, value):
        return filters_value(value)

    def validate_filter(self, value):
        try:
            return parse_results_filter(value)
        except PublicQueryError as exc:
            raise serializers.ValidationError(exc.message) from exc

    def validate_sort(self, value):
        """A row order, or an order by one run's values.

        Only the shape is checked here. Whether the metric is scored and the
        run is selected is checked where the selection is known.
        """
        if value in SORTS:
            return value
        if value.startswith("custom:"):
            parts = value.split(":")
            if len(parts) == 4 and parts[3] in ("asc", "desc"):
                column = identifier(parts[1])
                target = "row" if parts[2] == "row" else identifier(parts[2])
                return f"custom:{column}:{target}:{parts[3]}"
        match = METRIC_SORT.fullmatch(value)
        if match:
            return (
                f"{match['kind']}:{match['metric']}:"
                f"{identifier(match['run'])}:{match['direction']}"
            )
        match = VARIANCE_SORT.fullmatch(value)
        if match:
            return f"variance:{match['metric']}:{identifier(match['run'])}"
        match = RUN_SORT.fullmatch(value)
        if match:
            return f"{match['kind']}:{identifier(match['run'])}"
        raise serializers.ValidationError("Unsupported sort.")

    def validate_measure(self, value):
        return value if value == "pass_at_1" else identifier(value)

    def validate(self, attrs):
        if attrs["shape"] == "matrix":
            if "page_size" not in self.initial_data:
                attrs["page_size"] = 500
            if attrs["page_size"] > 500:
                raise serializers.ValidationError("Matrix page_size is at most 500.")
        if attrs["full"] != ("example_id" in attrs):
            raise serializers.ValidationError(
                "full=true requires example_id and vice versa."
            )
        if (attrs["full"] and attrs["ids_only"]) or (
            attrs["shape"] == "matrix" and (attrs["full"] or attrs["ids_only"])
        ):
            raise serializers.ValidationError("Incompatible result shape flags.")
        if attrs.get("export") == "csv":
            if len(attrs.get("runs") or ()) > MAX_CSV_EXPORT_RUNS:
                raise serializers.ValidationError(
                    f"CSV export supports at most {MAX_CSV_EXPORT_RUNS} runs."
                )
            if attrs["shape"] == "matrix" or attrs["full"] or attrs["ids_only"]:
                raise serializers.ValidationError(
                    "Incompatible result shape flags for CSV export."
                )
        return attrs


class ResultsPaginationSerializer(serializers.Serializer):
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    total = serializers.IntegerField()
    has_more = serializers.BooleanField()
    next = serializers.IntegerField(allow_null=True)


class ResultsScopeSerializer(serializers.Serializer):
    population = serializers.IntegerField()
    complete = serializers.BooleanField()
    reason = serializers.CharField(required=False, allow_null=True)
    selection_id = serializers.CharField()


class DatasetResultsResultSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    rows = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        help_text="Grid and Matrix rows include captured expected values and "
        "metadata, and group_values: the example's public scalar metadata.",
    )
    example_ids = serializers.ListField(child=serializers.UUIDField(), required=False)
    columns = serializers.DictField(required=False)
    summary = serializers.DictField(
        help_text="Run, metric and aggregate summary. metadata_keys lists the "
        "example metadata keys offered for Group by and filters; "
        "metadata_values maps each to its distinct values (at most 50).",
    )
    vs_baseline = serializers.JSONField(
        required=False,
        read_only=True,
        allow_null=True,
        help_text="Evaluator key to run ID to improved/regressed/unchanged/"
        "not_comparable counts over shared recorded rows in view, before paging. "
        "Null without a baseline.",
    )
    pagination = ResultsPaginationSerializer()
    scope = ResultsScopeSerializer()


class DatasetResultsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetResultsResultSerializer()
