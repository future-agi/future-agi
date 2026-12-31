import json
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from functools import cached_property
from typing import Any

import structlog
from django.conf import settings
from django.db import connection, transaction
from django.shortcuts import get_object_or_404

from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.queries.prompt.prompt_metrics import (
    PROMPT_SPAN_PAGE_DB_PAYLOAD_BYTES,
    PromptMetricsQueryLimitExceeded,
    _normalize_prompt_eval_output_type,
    _prompt_filter_date,
    _prompt_metric_eval_filter_ids,
    _prompt_span_filter_conditions,
    _validated_prompt_aggregate_filter,
    get_prompt_aggregate_filter_contract,
    get_prompt_span_filter_contract,
)
from model_hub.schema.prompt.prompt_metrics import (
    FetchPromptMetricsRequest,
    FetchPromptSpanMetricsRequest,
)
from model_hub.utils.helpers import (
    get_default_prompt_metrics_config,
    get_default_span_prompt_metrics_config,
)
from model_hub.utils.workspace_scope import request_workspace_filter
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.services.dataset_recordings import without_withheld_recordings
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.span_reader import (
    LIVE_SQL,
    SESSION_REMAP,
    TYPE_SQL,
    TrajectDbSpanReader,
    get_reader,
    to_ns,
)
from tracer.utils.filters import FilterEngine
from tracer.utils.helper import update_column_config_based_on_eval_config
from tracer.utils.prompt_linking import resolve_prompt_version_and_label
from tracer.utils.semantic_conventions import AttributeAliases

logger = structlog.get_logger(__name__)

PROMPT_METRICS_REQUEST_WALL_MS = settings.INTERACTIVE_READ_DEFAULT_WALL_MS
PROMPT_METRICS_MAX_EVAL_COLUMNS = settings.PROMPT_METRICS_MAX_EVAL_COLUMNS
PROMPT_METRICS_MAX_CHOICE_UTF8_BYTES = settings.PROMPT_METRICS_MAX_CHOICE_UTF8_BYTES
PROMPT_METRICS_MAX_TOTAL_CHOICE_UTF8_BYTES = (
    settings.PROMPT_METRICS_MAX_TOTAL_CHOICE_UTF8_BYTES
)
PROMPT_METRICS_MAX_RESPONSE_UNITS = settings.INTERACTIVE_READ_DEFAULT_MAX_RESPONSE_UNITS
PROMPT_METRICS_MAX_OFFSET = settings.PROMPT_METRICS_MAX_OFFSET
PROMPT_METRICS_MAX_PAGE_SIZE = settings.INTERACTIVE_READ_DEFAULT_MAX_PAGE_SIZE


class PromptMetricsReadLimitExceeded(RuntimeError):
    """The requested prompt table is too wide for one interactive read."""


def _publish_prompt_filter_contract(column_config, *, aggregate):
    """Attach the same endpoint-specific contract enforced by the query layer."""

    for column in column_config:
        is_eval = column.get("property_kind") == "eval_config"
        if aggregate:
            contract = get_prompt_aggregate_filter_contract(
                column.get("id"), is_eval=is_eval
            )
        else:
            contract = get_prompt_span_filter_contract(
                column.get("id"),
                eval_output_type=column.get("output_type") if is_eval else None,
            )
        if contract is None:
            continue
        filter_type, supported_filter_ops = contract
        column["filter_type"] = filter_type
        column["supported_filter_ops"] = list(supported_filter_ops)
    return column_config


def _bounded_prompt_metric_configs(queryset):
    configs = list(queryset[: PROMPT_METRICS_MAX_EVAL_COLUMNS + 1])
    if len(configs) > PROMPT_METRICS_MAX_EVAL_COLUMNS:
        raise PromptMetricsReadLimitExceeded(
            f"Prompt metrics support at most {PROMPT_METRICS_MAX_EVAL_COLUMNS} "
            "evaluation columns per request."
        )

    output_columns = 0
    total_choice_bytes = 0
    for config in configs:
        eval_template_config = config.eval_template.config or {}
        choices = config.eval_template.choices or []
        is_choice_metric = (
            bool(choices) and eval_template_config.get("output", "score") == "choices"
        )
        if is_choice_metric:
            if not isinstance(choices, list):
                raise PromptMetricsReadLimitExceeded(
                    "Prompt metric choices must be a string list."
                )
            for choice in choices:
                if not isinstance(choice, str) or not choice:
                    raise PromptMetricsReadLimitExceeded(
                        "Prompt metric choices must be non-empty strings."
                    )
                choice_bytes = len(choice.encode("utf-8"))
                if choice_bytes > PROMPT_METRICS_MAX_CHOICE_UTF8_BYTES:
                    raise PromptMetricsReadLimitExceeded(
                        "A prompt metric choice label exceeds the interactive limit."
                    )
                total_choice_bytes += choice_bytes
            if len(set(choices)) != len(choices):
                raise PromptMetricsReadLimitExceeded(
                    "Prompt metric choices must be unique."
                )
            output_columns += len(choices)
        else:
            output_columns += 1

        if (
            output_columns > PROMPT_METRICS_MAX_EVAL_COLUMNS
            or total_choice_bytes > PROMPT_METRICS_MAX_TOTAL_CHOICE_UTF8_BYTES
        ):
            raise PromptMetricsReadLimitExceeded(
                f"Prompt metrics support at most {PROMPT_METRICS_MAX_EVAL_COLUMNS} "
                "expanded evaluation columns per request."
            )
    return configs


def _validate_prompt_metrics_page(page_number, page_size):
    page_number = int(page_number)
    page_size = int(page_size)
    if page_number < 0 or page_size < 1 or page_size > PROMPT_METRICS_MAX_PAGE_SIZE:
        raise PromptMetricsReadLimitExceeded(
            f"Prompt metrics page_size must be between 1 and "
            f"{PROMPT_METRICS_MAX_PAGE_SIZE}."
        )
    offset = page_number * page_size
    if offset > PROMPT_METRICS_MAX_OFFSET:
        raise PromptMetricsReadLimitExceeded(
            "This prompt metrics page is too deep for an interactive read."
        )
    return offset


def _ensure_prompt_metrics_response_bounded(value):
    """Bound JSON-renderer work without allocating a duplicate encoded body."""

    remaining = PROMPT_METRICS_MAX_RESPONSE_UNITS
    stack = [value]
    while stack:
        item = stack.pop()
        if item is None or isinstance(item, bool):
            remaining -= 4
        elif isinstance(item, str):
            remaining -= 4 * len(item) + 2
        elif isinstance(item, int | float):
            remaining -= 32
        elif isinstance(item, dict):
            remaining -= 2 + 2 * len(item)
            for key, child in item.items():
                remaining -= 4 * len(str(key)) + 2
                stack.append(child)
        elif isinstance(item, list | tuple):
            remaining -= 2 + len(item)
            stack.extend(item)
        else:
            remaining -= 4 * len(str(item)) + 2
        if remaining < 0:
            raise PromptMetricsReadLimitExceeded(
                "Prompt metrics response exceeds the interactive payload limit."
            )


def _execute_prompt_metrics_query_with_deadline(
    deadline, execute, sql, params, many, context
):
    """Shrink PostgreSQL's per-statement timeout to one request wall."""

    remaining_ms = deadline.remaining_ms(floor_ms=1)
    context["cursor"].cursor.execute(
        "SELECT set_config('statement_timeout', %s, true)",
        (f"{remaining_ms}ms",),
    )
    result = execute(sql, params, many, context)
    deadline.remaining_ms(floor_ms=1)
    return result


@contextmanager
def bounded_prompt_metrics_read(deadline):
    """Bound every ORM/raw-SQL phase to the same monotonic request wall."""

    def execute_with_remaining_timeout(execute, sql, params, many, context):
        return _execute_prompt_metrics_query_with_deadline(
            deadline, execute, sql, params, many, context
        )

    with transaction.atomic():
        if connection.vendor != "postgresql":
            yield
            deadline.remaining_ms(floor_ms=1)
            return
        with connection.execute_wrapper(execute_with_remaining_timeout):
            yield


def _get_prompt_template_for_metrics(
    prompt_template_id, organization_id, *, http_request=None
):
    from django.http import Http404

    from model_hub.utils.workspace_scope import _resolve_scope, workspace_filter

    _caller, ctx_org, ctx_workspace, allowed = _resolve_scope(http_request)
    if not allowed or ctx_org is None or str(ctx_org.id) != str(organization_id):
        raise Http404("Prompt template not found")
    queryset = PromptTemplate.no_workspace_objects.filter(
        workspace_filter(ctx_workspace),
        id=prompt_template_id,
        organization=ctx_org,
        deleted=False,
    ).select_related("workspace")
    return get_object_or_404(queryset)


# -- the spans of a prompt, in TrajectDB ----------------------------------------
#
# Spans are stored in TrajectDB only. One the backend ingested names its prompt
# version by id (``prompt_version``, and the label among the attributes). One the
# collector stored names it the way the SDK sent it, by the template's name, version
# and label, and is linked here with the rule ingestion uses
# (``resolve_prompt_version_and_label``). As before, only a span with a live version
# and a live label counts.

# How many different versions and labels, as sent, one template may have.
PROMPT_METRICS_MAX_SENT_NAMES = 1000


def _attribute_text(keys):
    found = ", ".join(f"nullIf(attributes['{key}'], '')" for key in keys)
    return f"coalesce({found}, '')"


_VERSION_ID_SQL = "ifNull(attributes['prompt_version'], '')"
_LABEL_ID_SQL = "ifNull(attributes['prompt_label_id'], '')"
_SENT_NAME_SQL = _attribute_text(AttributeAliases.PROMPT_TEMPLATE_NAME)
_SENT_VERSION_SQL = _attribute_text(AttributeAliases.PROMPT_TEMPLATE_VERSION)
_SENT_LABEL_SQL = _attribute_text(AttributeAliases.PROMPT_TEMPLATE_LABEL)
# What a span says of its version and label, and one text of it to look up.
_BY_ID_SQL = f"{_VERSION_ID_SQL} != ''"
_REFERENCE_SQL = (
    f"if({_BY_ID_SQL}, 'id', 'sent'), "
    f"if({_BY_ID_SQL}, {_VERSION_ID_SQL}, {_SENT_VERSION_SQL}), "
    f"if({_BY_ID_SQL}, {_LABEL_ID_SQL}, {_SENT_LABEL_SQL})"
)
_REFERENCE_KEY_SQL = f"toJSONString([{_REFERENCE_SQL}])"
_TARGET_SQL = (
    "arrayElement({targets:Array(String)}, "
    f"indexOf({{references:Array(String)}}, {_REFERENCE_KEY_SQL}))"
)
_EVAL_CREATED_SQL = (
    "toUnixTimestamp64Nano(parseDateTime64BestEffortOrNull(created_at, 6))"
)
# ``completed_prompt_eval_logs`` on the mirrored table.
_COMPLETED_EVAL_SQL = (
    "target_type = 'span' AND status = 'completed' AND NOT ifNull(deleted, false) "
    "AND NOT ifNull(error, false) AND ifNull(skipped_reason, '') = '' "
    "AND ifNull(output_str, '') != 'ERROR'"
)
_NUMERIC_EVAL_TYPES = {"score", "float", "numeric", "percentage", "reason"}


@dataclass(frozen=True)
class _PromptTarget:
    """One version and label of the template that spans were sent with."""

    version_id: str
    version: str
    version_created_at: datetime
    label_id: str
    label: str


class PromptSpans:
    """The spans of one prompt template in the projects the caller may read."""

    def __init__(self, prompt_template, *, http_request=None, deadline=None):
        self.template = prompt_template
        self.http_request = http_request
        self.reader: TrajectDbSpanReader = get_reader(deadline)

    @cached_property
    def _versions(self):
        return {
            str(row["id"]): (row["template_version"], row["created_at"])
            for row in PromptVersion.objects.filter(
                original_template=self.template, deleted=False
            ).values("id", "template_version", "created_at")
        }

    @cached_property
    def _scope(self) -> tuple[list[str], dict[str, Any]]:
        """The predicates of the template's spans, before they are linked."""
        projects = list(
            Project.no_workspace_objects.filter(
                request_workspace_filter(self.http_request),
                organization_id=self.template.organization_id,
                deleted=False,
            ).values("id", "workspace_id", "workspace__is_default")
        )
        home = self.template.workspace
        # Where a name means this template: ``prompt_template_scope``.
        named = [
            str(project["id"])
            for project in projects
            if (
                project["workspace_id"] == home.id
                if home is not None and not home.is_default
                else project["workspace_id"] is None or project["workspace__is_default"]
            )
        ]
        params = {
            "projects": [str(project["id"]) for project in projects],
            "named": named,
            "versions": list(self._versions),
            "template": self.template.name,
        }
        return [
            LIVE_SQL,
            "project_id IN {projects:Array(String)}",
            f"({_VERSION_ID_SQL} IN {{versions:Array(String)}} OR "
            f"({_VERSION_ID_SQL} = '' AND {TYPE_SQL} = 'llm' "
            f"AND {_SENT_NAME_SQL} = {{template:String}} "
            "AND project_id IN {named:Array(String)}))",
        ], params

    def _resolved(self, kind, version, label):
        """``(version id, label id)`` a span's reference means, or None."""
        if kind == "id":
            return (version, label) if version in self._versions else None
        found, observed = resolve_prompt_version_and_label(
            self.template.organization_id,
            prompt_template_name=self.template.name,
            prompt_template_version=version or None,
            prompt_template_label=label or None,
            workspace=self.template.workspace,
        )
        if found is None or observed is None or str(found.id) not in self._versions:
            return None
        return str(found.id), str(observed.id)

    @cached_property
    def _links(self) -> tuple[list[_PromptTarget], dict[str, int]]:
        """Every target, and ``{reference key: index of its target}``."""
        where, params = self._scope
        if not self._versions or not params["projects"]:
            return [], {}
        rows = self.reader.query(
            f"SELECT DISTINCT {_REFERENCE_KEY_SQL}, {_REFERENCE_SQL} "  # noqa: S608
            f"FROM spans WHERE {' AND '.join(where)} "
            f"LIMIT {PROMPT_METRICS_MAX_SENT_NAMES + 1}",
            params,
        )
        if len(rows) > PROMPT_METRICS_MAX_SENT_NAMES:
            raise PromptMetricsReadLimitExceeded(
                "This prompt was sent with too many different versions and labels "
                "for one interactive read."
            )
        resolved = {
            key: pair for key, *sent in rows if (pair := self._resolved(*sent))
        }
        labels = {}
        ids = {label for _, label in resolved.values() if _is_uuid(label)}
        for label_id, name in PromptLabel.no_workspace_objects.filter(
            id__in=ids, deleted=False
        ).values_list("id", "name"):
            labels[str(label_id)] = name
        pairs = sorted({pair for pair in resolved.values() if pair[1] in labels})
        position = {pair: index for index, pair in enumerate(pairs)}
        targets = [
            _PromptTarget(version, *self._versions[version], label, labels[label])
            for version, label in pairs
        ]
        return targets, {
            key: position[pair] for key, pair in resolved.items() if pair in position
        }

    @property
    def targets(self):
        return self._links[0]

    def linked(self, wanted=None) -> tuple[str, dict[str, Any]]:
        """The WHERE of the spans of these targets (all without ``wanted``).
        ``_TARGET_SQL`` is the index of a span's target, as text."""
        where, params = self._scope
        references = {
            key: str(index)
            for key, index in self._links[1].items()
            if wanted is None or index in wanted
        }
        predicate = f"{_REFERENCE_KEY_SQL} IN {{references:Array(String)}}"
        return " AND ".join([*where, predicate]), {
            **params,
            "references": list(references),
            "targets": list(references.values()),
        }

    @cached_property
    def eval_averages(self) -> dict[tuple[int, str], dict[str, Any]]:
        """``{(target, eval config): averages}`` of the completed span evals."""
        # The eval table holds the runs of every customer: only those of evals in
        # these projects are read.
        configs = self._eval_config_ids if self.targets else []
        if not configs:
            return {}
        where, params = self.linked()
        params["configs"] = configs
        rows = self.reader.query(
            f"SELECT target, config, avg(output_float), "  # noqa: S608 - fixed SQL
            "avg(if(output_bool IS NULL, NULL, if(output_bool, 100.0, 0.0))), "
            f"countIf(output_str_list IS NOT NULL) FROM {self._evals_of(where)} "
            "GROUP BY target, config",
            params,
        )
        return {
            (int(target), str(config)): {
                "float": number,
                "bool": passed,
                "lists": int(lists or 0),
            }
            for target, config, number, passed, lists in rows
        }

    @cached_property
    def _eval_config_ids(self) -> list[str]:
        return [
            str(config_id)
            for config_id in CustomEvalConfig.objects.filter(
                project_id__in=self._scope[1]["projects"], deleted=False
            ).values_list("id", flat=True)
        ]

    @staticmethod
    def _evals_of(where):
        return (
            f"(SELECT span_id AS s, trace_id AS t, {_TARGET_SQL} AS target "
            f"FROM spans WHERE {where}) AS linked INNER JOIN "
            "(SELECT observation_span_id AS es, ifNull(trace_id, '') AS et, "
            "custom_eval_config_id AS config, output_float, output_bool, "
            "output_str_list FROM pg_tracer_eval_logger "
            "WHERE custom_eval_config_id IN {configs:Array(String)} "
            f"AND {_COMPLETED_EVAL_SQL}) AS evals ON evals.es = linked.s "
            # A span id is only unique within its trace.
            "WHERE (et = '' OR et = t)"
        )

    def choice_counts(self, config_ids) -> dict[tuple[int, str, str], int]:
        """``{(target, eval config, choice): evals that chose it}``."""
        if not config_ids or not self.targets:
            return {}
        where, params = self.linked()
        rows = self.reader.query(
            "SELECT target, config, choice, count() FROM ("  # noqa: S608 - fixed SQL
            "SELECT target, config, arrayJoin(arrayDistinct("
            "ifNull(JSONExtract(output_str_list, 'Array(String)'), []))) AS choice "
            f"FROM {self._evals_of(where)}"
            ") AS chosen GROUP BY target, config, choice",
            {**params, "configs": list(config_ids)},
        )
        return {
            (int(target), str(config), str(choice)): int(count)
            for target, config, choice, count in rows
        }

    def usage(self) -> dict[int, dict[str, Any]]:
        """Per target: averages, counts and when its prompt ran first and last."""
        if not self.targets:
            return {}
        where, params = self.linked()
        rows = self.reader.query(
            f"SELECT {_TARGET_SQL} AS target, "  # noqa: S608 - fixed SQL
            "avg(duration_ms), avg(input_tokens), avg(output_tokens), "
            # A price nobody knows is left out of the average, not taken as free.
            "avgIf(cost_usd, ifNull(attributes['fi.cost.kind'], '') != 'unknown'), "
            "count(), uniqExact(trace_id), min(start_ns), max(start_ns) "
            f"FROM spans WHERE {where} GROUP BY target",
            params,
        )
        return {
            int(target): {
                "row_avg_latency_ms": round(latency or 0.0, 2),
                "avg_input_tokens": round(tokens_in or 0.0, 2),
                "avg_output_tokens": round(tokens_out or 0.0, 2),
                "row_avg_cost": round(cost or 0.0, 6),
                "total_spans": int(spans),
                "unique_traces": int(traces),
                "first_used": _utc(first),
                "last_used": _utc(last),
            }
            for target, latency, tokens_in, tokens_out, cost, spans, traces, first, last in rows
        }


def _is_uuid(value):
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def _utc(epoch_ns):
    seconds, nanoseconds = divmod(int(epoch_ns), 10**9)
    return datetime.fromtimestamp(seconds, UTC) + timedelta(
        microseconds=nanoseconds // 1000
    )


def _compare_ordered(value, op, wanted):
    if op in ("between", "not_between"):
        inside = wanted[0] <= value <= wanted[1]
        return inside if op == "between" else not inside
    return {
        "greater_than": value > wanted,
        "less_than": value < wanted,
        "equals": value == wanted,
        "not_equals": value != wanted,
        "greater_than_or_equal": value >= wanted,
        "less_than_or_equal": value <= wanted,
    }[op]


def _compare_text(value, op, wanted):
    value, folded, asked = str(value or ""), str(value or "").casefold(), wanted.casefold()
    listed = _listed_text(wanted)
    return {
        "equals": value in listed,
        "not_equals": value not in listed,
        "contains": asked in folded,
        "not_contains": asked not in folded,
        "starts_with": folded.startswith(asked),
        "ends_with": folded.endswith(asked),
    }[op]


def _listed_text(wanted):
    """The values an equality names: a list of them is sent comma-separated."""
    parts = [part.strip() for part in wanted.split(",") if part.strip()]
    return parts if "," in wanted else [wanted]


def _choice_config_ids(eval_configs):
    return {
        str(config.id)
        for config in eval_configs
        if config.eval_template.choices
        and (config.eval_template.config or {}).get("output", "score") == "choices"
    }


def _aggregate_eval_metrics(spans, eval_configs, chosen, target):
    """``{"metric_<alias>": {"score": …}}``, or one score per choice."""
    choice_configs = _choice_config_ids(eval_configs)
    metrics = {}
    for config in eval_configs:
        config_id = str(config.id)
        averages = spans.eval_averages.get((target, config_id))
        name = f"metric_{config_id.replace('-', '_')}"
        metrics[name] = None
        if averages is None:
            continue
        if config_id in choice_configs:
            total = averages["lists"]
            if total:
                metrics[name] = {
                    choice: {
                        "score": round(
                            100.0 * chosen.get((target, config_id, choice), 0) / total, 2
                        )
                    }
                    for choice in config.eval_template.choices
                }
            continue
        passes = (config.eval_template.config or {}).get("output") == "Pass/Fail"
        value = averages["bool"] if passes else averages["float"]
        if value is not None:
            metrics[name] = {"score": round(value if passes else value * 100, 2)}
    return metrics


def _aggregate_filter_value(row, column_id):
    config_id, _, choice = column_id.partition("**")
    metric = row.get(f"metric_{config_id.replace('-', '_')}")
    if metric is None:
        return None
    return metric["score"] if not choice else metric.get(choice, {}).get("score")


_AGGREGATE_FILTER_FIELDS = {
    "avg_cost": "row_avg_cost",
    "avg_latency": "row_avg_latency_ms",
}


def _aggregate_row_matches(row, filters):
    for column_id, is_eval, op, wanted in filters:
        if is_eval:
            value = _aggregate_filter_value(row, column_id)
            if value is None or not _compare_ordered(value, op, wanted):
                return False
            continue
        value = row[_AGGREGATE_FILTER_FIELDS.get(column_id, column_id)]
        if column_id in ("first_used", "last_used"):
            matches = _compare_ordered(value.date(), op, wanted)
        elif isinstance(value, str):
            matches = (
                wanted.casefold() in value.casefold()
                if op == "contains"
                else (value == wanted) == (op == "equals")
            )
        else:
            matches = _compare_ordered(value, op, wanted)
        if not matches:
            return False
    return True


def fetch_prompt_metrics_query_sql_cte(
    prompt_template,
    eval_configs,
    filters,
    page_number=0,
    page_size=10,
    *,
    http_request=None,
    spans: PromptSpans | None = None,
):
    """One row per version and label of the prompt, and how many there are."""
    spans = spans or PromptSpans(prompt_template, http_request=http_request)
    allowed = _prompt_metric_eval_filter_ids(eval_configs)
    checks = [
        _validated_prompt_aggregate_filter(item, allowed) for item in filters or []
    ]
    usage = spans.usage()
    chosen = spans.choice_counts(sorted(_choice_config_ids(eval_configs)))
    rows = []
    for index, target in enumerate(spans.targets):
        if index not in usage:
            continue
        row = {
            "prompt_version_id": target.version_id,
            "prompt_template_version": target.version,
            "version_created_at": target.version_created_at,
            "prompt_label_id": target.label_id,
            "prompt_label_name": target.label,
            **usage[index],
            **_aggregate_eval_metrics(spans, eval_configs, chosen, index),
        }
        if _aggregate_row_matches(row, checks):
            rows.append(row)
    rows.sort(key=lambda row: (row["prompt_version_id"], row["prompt_label_id"]))
    rows.sort(key=lambda row: row["version_created_at"], reverse=True)
    page = rows[page_number * page_size : (page_number + 1) * page_size]
    return [
        {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in row.items()
        }
        for row in page
    ], len(rows)


_SPAN_TEXT_COLUMNS = {
    "name": "ifNull(name, '')",
    "span_name": "ifNull(name, '')",
    "trace_id": "trace_id",
    "span_id": "span_id",
    "session_id": "ifNull(trace_session_id, '')",
    "input": "ifNull(input, '')",
    "output": "ifNull(output, '')",
}


class _Conditions:
    """Predicates over ``spans`` and the values they bind."""

    def __init__(self, params):
        self.where: list[str] = []
        self.params = dict(params)

    def bind(self, value, kind="String"):
        name = f"value_{len(self.params)}"
        self.params[name] = value
        return f"{{{name}:{kind}}}"

    def text(self, column, op, wanted):
        if op in ("equals", "not_equals"):
            sql = f"{column} IN {self.bind(_listed_text(wanted), 'Array(String)')}"
            return f"NOT ({sql})" if op == "not_equals" else sql
        asked = self.bind(wanted)
        if op in ("contains", "not_contains"):
            found = f"positionCaseInsensitiveUTF8({column}, {asked}) > 0"
            return f"NOT ({found})" if op == "not_contains" else found
        function = {"starts_with": "startsWith", "ends_with": "endsWith"}[op]
        return f"{function}(lowerUTF8({column}), lowerUTF8({asked}))"

    def date(self, op, wanted):
        """``start_ns`` compared by its UTC day."""
        days = [_prompt_filter_date(value) for value in wanted]
        first, last = days[0], days[-1]
        low = self.bind(to_ns(datetime.combine(first, time(), UTC)), "Int64")
        after = self.bind(
            to_ns(datetime.combine(last, time(), UTC) + timedelta(days=1)), "Int64"
        )
        within = f"start_ns >= {low} AND start_ns < {after}"
        return {
            "equals": within,
            "between": within,
            "not_equals": f"NOT ({within})",
            "not_between": f"NOT ({within})",
            "greater_than": f"start_ns >= {after}",
            "greater_than_or_equal": f"start_ns >= {low}",
            "less_than": f"start_ns < {low}",
            "less_than_or_equal": f"start_ns < {after}",
        }[op]

    def number(self, column, op, wanted):
        if op in ("between", "not_between"):
            low, high = (self.bind(float(value), "Float64") for value in wanted)
            within = f"{column} >= {low} AND {column} <= {high}"
            return f"NOT ({within})" if op == "not_between" else within
        sign = {
            "greater_than": ">",
            "less_than": "<",
            "equals": "=",
            "not_equals": "!=",
            "greater_than_or_equal": ">=",
            "less_than_or_equal": "<=",
        }[op]
        return f"{column} {sign} {self.bind(float(wanted), 'Float64')}"

    def newest_eval(self, config, op, filter_type, wanted):
        """Spans whose newest completed run of ``config`` has such an output."""
        kind = _normalize_prompt_eval_output_type(
            (config.eval_template.config or {}).get("output", "score")
        )
        if kind in _NUMERIC_EVAL_TYPES:
            _, wanted = FilterEngine._validate_and_convert_filter_value(
                wanted, filter_type, op
            )
            present = "output_float IS NOT NULL"
            test = self.number("round(output_float * 100, 2)", op, wanted)
        elif kind == "pass_fail":
            present = "output_bool IS NOT NULL"
            test = "output_bool" if wanted == (op == "equals") else "NOT output_bool"
        else:
            values = wanted if isinstance(wanted, list) else [wanted]
            chosen = self.bind([str(value) for value in values], "Array(String)")
            present = "output_str_list IS NOT NULL"
            test = f"hasAny(JSONExtract(output_str_list, 'Array(String)'), {chosen})"
            if op == "not_contains":
                test = f"NOT ({test})"
        return (
            "span_id IN (SELECT observation_span_id FROM ("  # noqa: S608 - fixed SQL
            "SELECT observation_span_id, output_float, output_bool, output_str_list, "
            "row_number() OVER (PARTITION BY observation_span_id, trace_id "
            f"ORDER BY {_EVAL_CREATED_SQL} DESC, id DESC) AS newest "
            f"FROM pg_tracer_eval_logger WHERE {_COMPLETED_EVAL_SQL} "
            f"AND custom_eval_config_id = {self.bind(str(config.id))}) AS runs "
            f"WHERE newest = 1 AND {present} AND {test})"
        )


def _span_conditions(spans, eval_configs, filters, search_term):
    """The span filters as SQL, or None when no span can match them.

    What a filter says about the version or the label is decided on the targets."""
    # Refuses a filter this endpoint does not publish.
    _prompt_span_filter_conditions(filters, eval_configs)
    parsed = [FilterEngine._normalize_filter_params(item) for item in filters or []]
    of_target = {
        "prompt_template_version": lambda target: target.version,
        "prompt_label_name": lambda target: target.label,
    }
    wanted = {
        index
        for index, target in enumerate(spans.targets)
        if all(
            _compare_text(of_target[column](target), config["filter_op"], config["filter_value"])
            for column, config in parsed
            if column in of_target
        )
    }
    if not wanted:
        return None
    where, params = spans.linked(wanted)
    found = _Conditions(params)
    found.where.append(where)
    by_id = {str(config.id): config for config in eval_configs}
    for column, config in parsed:
        op, value = config["filter_op"], config["filter_value"]
        if column in of_target:
            continue
        if column == "created_at":
            found.where.append(found.date(op, value if isinstance(value, list) else [value]))
        elif column in _SPAN_TEXT_COLUMNS:
            if column == "session_id":
                # A merged session is stored under each of its ids.
                _, aliases = spans.reader.resolve_ids(SESSION_REMAP, [value])
                value = ",".join([*aliases, value])
            found.where.append(found.text(_SPAN_TEXT_COLUMNS[column], op, value))
        else:
            found.where.append(
                found.newest_eval(by_id[column], op, config.get("filter_type"), value)
            )
    if search_term:
        versions = [
            key
            for key, index in spans._links[1].items()
            if _compare_text(spans.targets[index].version, "contains", search_term)
        ]
        found.where.append(
            f"({found.text(_SPAN_TEXT_COLUMNS['name'], 'contains', search_term)} OR "
            f"{_REFERENCE_KEY_SQL} IN {found.bind(versions, 'Array(String)')})"
        )
    return found


def _newest_eval_values(spans, eval_configs, rows):
    """``{(trace id, span id): {"metric_<config id>": value}}`` of a page."""
    configs = {str(config.id): config for config in eval_configs}
    if not configs or not rows:
        return {}
    found: dict[tuple[str, str], dict[str, Any]] = {}
    owners: dict[str, list[str]] = {}
    for row in rows:
        owners.setdefault(row["id"], []).append(row["trace_id"])
    for span_id, trace_id, config_id, number, passed, choices in spans.reader.query(
        "SELECT observation_span_id, ifNull(trace_id, ''), "  # noqa: S608 - fixed SQL
        "custom_eval_config_id, output_float, output_bool, output_str_list "
        f"FROM pg_tracer_eval_logger WHERE {_COMPLETED_EVAL_SQL} "
        "AND observation_span_id IN {ids:Array(String)} "
        "AND custom_eval_config_id IN {configs:Array(String)} "
        f"ORDER BY {_EVAL_CREATED_SQL} DESC, id DESC",
        {"ids": list(owners), "configs": list(configs)},
    ):
        kind = _normalize_prompt_eval_output_type(
            (configs[config_id].eval_template.config or {}).get("output", "score")
        )
        value: Any
        if kind in _NUMERIC_EVAL_TYPES:
            value = None if number is None else round(number * 100, 2)
        elif kind == "pass_fail":
            value = passed
        elif kind == "choices":
            value = json.loads(choices) if isinstance(choices, str) else choices
        else:
            continue
        for owner in owners[span_id]:
            if trace_id in ("", owner):
                # The newest run comes first, and it counts also without a value.
                found.setdefault((owner, span_id), {}).setdefault(
                    f"metric_{config_id}", value
                )
    return found


def _content(text):
    """A stored input or output: JSON as the object it is, anything else as text."""
    if not isinstance(text, str) or not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def fetch_prompt_metrics_span_query(
    prompt_template,
    eval_configs,
    filters,
    search_term=None,
    page_number=0,
    page_size=10,
    *,
    http_request=None,
    spans: PromptSpans | None = None,
):
    """One page of the prompt's spans, newest first, and how many there are."""
    spans = spans or PromptSpans(prompt_template, http_request=http_request)
    found = _span_conditions(spans, eval_configs, filters, search_term)
    if found is None:
        return [], 0
    where = " AND ".join(found.where)
    total = int(
        spans.reader.query(f"SELECT count() FROM spans WHERE {where}", found.params)[0][0]  # noqa: S608
    )
    page = spans.reader.query(
        f"SELECT project_id, trace_id, span_id, {_TARGET_SQL}, "  # noqa: S608
        "ifNull(length(input), 0) + ifNull(length(output), 0) "
        f"FROM spans WHERE {where} ORDER BY start_ns DESC, span_id, trace_id "
        f"LIMIT {int(page_size)} OFFSET {int(page_number) * int(page_size)}",
        found.params,
    )
    if sum(int(size or 0) for *_, size in page) > PROMPT_SPAN_PAGE_DB_PAYLOAD_BYTES:
        raise PromptMetricsQueryLimitExceeded(
            "Prompt span page exceeds the interactive payload limit."
        )
    if not page:
        return [], total
    stored = {
        (row["project_id"], row["trace_id"], row["id"]): row
        for row in spans.reader.rows(
            (
                "project_id",
                "trace_id",
                "id",
                "name",
                "observation_type",
                "trace_session_id",
                "start_time",
                "input",
                "output",
            ),
            [
                "project_id IN {page_projects:Array(String)}",
                "trace_id IN {page_traces:Array(String)}",
                "span_id IN {page_spans:Array(String)}",
            ],
            {
                "page_projects": sorted({row[0] for row in page}),
                "page_traces": sorted({row[1] for row in page}),
                "page_spans": sorted({row[2] for row in page}),
            },
        )
    }
    rows = []
    for project_id, trace_id, span_id, target, _ in page:
        span = stored.get((project_id, trace_id, span_id))
        if span is None:
            continue  # Deleted since the page was read.
        linked = spans.targets[int(target)]
        rows.append(
            {
                "id": span_id,
                "trace_id": trace_id,
                "project_id": project_id,
                "prompt_template_version": linked.version,
                "prompt_label_id": linked.label_id,
                "prompt_label_name": linked.label,
                "name": span["name"],
                "observation_type": span["observation_type"],
                "session_id": span["trace_session_id"],
                "created_at": span["start_time"],
                "input": _content(span["input"]),
                "output": _content(span["output"]),
            }
        )
    fields = [(row, field) for row in rows for field in ("input", "output")]
    shown = without_withheld_recordings(
        prompt_template.organization_id,
        [(row["project_id"], row["trace_id"], row[field]) for row, field in fields],
    )
    for (row, field), value in zip(fields, shown, strict=True):
        row[field] = value
    evals = _newest_eval_values(spans, eval_configs, rows)
    for row in rows:
        row.update(evals.get((row["trace_id"], row["id"]), {}))
    return rows, total


def _get_eval_configs_for_prompt(prompt_template, *, http_request=None, spans=None):
    """Get eval configs associated with a prompt template's spans."""
    spans = spans or PromptSpans(prompt_template, http_request=http_request)
    visible_config_ids = {
        config_id for _, config_id in spans.eval_averages if _is_uuid(config_id)
    }
    return _bounded_prompt_metric_configs(
        CustomEvalConfig.objects.filter(
            request_workspace_filter(http_request, field_name="project__workspace"),
            project__organization_id=prompt_template.organization_id,
            project__deleted=False,
            eval_template__deleted=False,
            id__in=visible_config_ids,
            deleted=False,
        )
        .select_related("eval_template")
        .order_by("-created_at", "id")
    )


def fetch_prompt_metrics(
    request: FetchPromptMetricsRequest,
    *,
    deadline: ReadDeadline | None = None,
    http_request=None,
):
    """
    Fetch prompt metrics using validated Pydantic request model.

    Args:
        request (FetchPromptMetricsRequest): Validated request containing prompt_template_id and filters

    Returns:
        Dict containing the prompt metrics data
    """
    try:
        deadline = deadline or ReadDeadline.start(PROMPT_METRICS_REQUEST_WALL_MS)
        deadline.remaining_ms(floor_ms=1)
        prompt_template_id = str(request.prompt_template_id)
        organization_id = str(
            request.organization_id
        )  # Fixed: Using 'organization_id' to match Pydantic model
        filters = request.filters
        page_number = request.page_number if request.page_number else 0
        page_size = request.page_size if request.page_size else 10
        _validate_prompt_metrics_page(page_number, page_size)

        prompt_template = _get_prompt_template_for_metrics(
            prompt_template_id,
            organization_id,
            http_request=http_request,
        )

        spans = PromptSpans(
            prompt_template, http_request=http_request, deadline=deadline
        )
        eval_configs = _get_eval_configs_for_prompt(
            prompt_template, http_request=http_request, spans=spans
        )

        results, total_count = fetch_prompt_metrics_query_sql_cte(
            prompt_template,
            eval_configs,
            filters,
            page_number,
            page_size,
            http_request=http_request,
            spans=spans,
        )
        deadline.remaining_ms(floor_ms=1)
        column_config = get_default_prompt_metrics_config()
        column_config = update_column_config_based_on_eval_config(
            column_config, eval_configs
        )
        column_config = _publish_prompt_filter_contract(column_config, aggregate=True)

        # Process results into final format
        table_data = []

        for result in results:
            deadline.remaining_ms(floor_ms=1)
            version_id = str(result["prompt_version_id"])
            row = {
                "prompt_version_id": version_id,
                "prompt_template_version": result["prompt_template_version"],
                "avg_latency": result["row_avg_latency_ms"],
                "avg_input_tokens": result["avg_input_tokens"],
                "avg_output_tokens": result["avg_output_tokens"],
                "total_spans": result["total_spans"],
                "unique_traces": result["unique_traces"],
                "avg_cost": result["row_avg_cost"],
                "first_used": result["first_used"],
                "last_used": result["last_used"],
                "prompt_label_id": result["prompt_label_id"],
                "prompt_label_name": result["prompt_label_name"],
            }

            # Add eval metrics from annotated fields
            for config in eval_configs:
                config_alias = str(config.id).replace("-", "_").replace(" ", "_")
                data = result.get(f"metric_{config_alias}")
                if data and isinstance(data, dict):
                    if "score" in data:
                        row[str(config.id)] = (
                            round(data["score"], 2)
                            if data["score"] is not None
                            else None
                        )
                    else:
                        # Handle choice-based metrics
                        for key, value in data.items():
                            if isinstance(value, dict) and "score" in value:
                                row[str(config.id) + "**" + key] = (
                                    round(value["score"], 2)
                                    if value["score"] is not None
                                    else None
                                )
                else:
                    row[str(config.id)] = None

            table_data.append(row)

        response = {
            "prompt_template_id": str(prompt_template.id),
            "prompt_template_name": prompt_template.name,
            "table": table_data,
            "config": column_config,
            "metadata": {"total_rows": total_count},
        }

        _ensure_prompt_metrics_response_bounded(response)
        deadline.remaining_ms(floor_ms=1)
        return response

    except Exception as e:
        logger.error(
            f"Error while fetching the prompt-observe metrics manager: {str(e)}"
        )
        raise e


def _format_prompt_span_row(result, eval_configs):
    """Format one strict values-projected span row without model traversal."""

    row = {
        "prompt_template_version": result["prompt_template_version"],
        "span_id": str(result["id"]),
        "prompt_label_id": (
            str(result["prompt_label_id"])
            if result["prompt_label_id"] is not None
            else None
        ),
        "prompt_label_name": result["prompt_label_name"],
        "input": result["input"],
        "output": result["output"],
        "name": result["name"],
        "observation_type": result["observation_type"],
        "session_id": (
            str(result["session_id"]) if result["session_id"] is not None else None
        ),
        "created_at": result["created_at"],
        "trace_id": str(result["trace_id"]),
        "project_id": str(result["project_id"]),
    }

    for config in eval_configs:
        value = result.get(f"metric_{config.id}")
        if value is not None:
            row[str(config.id)] = value
    return row


def fetch_prompt_metrics_span_view(
    request: FetchPromptSpanMetricsRequest,
    *,
    deadline: ReadDeadline | None = None,
    http_request=None,
):
    """
    Fetch prompt metrics using validated Pydantic request model.

    Args:
        request (FetchPromptSpanMetricsRequest): Validated request containing prompt_template_id and filters

    Returns:
        Dict containing the prompt metrics data
    """

    deadline = deadline or ReadDeadline.start(PROMPT_METRICS_REQUEST_WALL_MS)
    deadline.remaining_ms(floor_ms=1)
    prompt_template_id = request.prompt_template_id
    organization_id = request.organization_id
    filters = request.filters
    search_term = request.search_term
    page_number = request.page_number if request.page_number else 0
    page_size = request.page_size if request.page_size else 10
    _validate_prompt_metrics_page(page_number, page_size)

    prompt_template = _get_prompt_template_for_metrics(
        prompt_template_id,
        organization_id,
        http_request=http_request,
    )

    spans = PromptSpans(prompt_template, http_request=http_request, deadline=deadline)
    eval_configs = _get_eval_configs_for_prompt(
        prompt_template, http_request=http_request, spans=spans
    )

    try:
        results, total_count = fetch_prompt_metrics_span_query(
            prompt_template,
            eval_configs,
            filters or {},
            search_term,
            page_number=page_number,
            page_size=page_size,
            http_request=http_request,
            spans=spans,
        )
    except PromptMetricsQueryLimitExceeded as exc:
        raise PromptMetricsReadLimitExceeded(str(exc)) from exc
    deadline.remaining_ms(floor_ms=1)
    # Process results into final format
    table_data = []

    column_config = get_default_span_prompt_metrics_config()
    column_config = update_column_config_based_on_eval_config(
        column_config, eval_configs, skip_choices=True
    )
    column_config = _publish_prompt_filter_contract(column_config, aggregate=False)

    for result in results:
        deadline.remaining_ms(floor_ms=1)
        table_data.append(_format_prompt_span_row(result, eval_configs))

    response = {
        "table": table_data,
        "config": column_config,
        "metadata": {"total_rows": total_count},
    }
    _ensure_prompt_metrics_response_bounded(response)
    deadline.remaining_ms(floor_ms=1)
    return response
