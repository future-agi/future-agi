"""The v3 calls page, built from one pass over a run's calls.

The verdict and score expressions cost about a millisecond per call, so the
page reads every per-call value it needs in a single query and derives the
summary, the groups and the page slice from those rows in Python. A completed
run's rows are cached until the run or its eval configs change.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import uuid
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, cast

from django.core.cache import cache
from django.db.models import (
    BooleanField,
    Case,
    Count,
    F,
    Func,
    JSONField,
    Max,
    Q,
    QuerySet,
    Value,
    When,
)
from django.db.models.fields.json import KT, KeyTransform

from simulate.constants.run_outcome import SCENARIO_RESULTS
from simulate.models import CallExecution, SimulateEvalConfig, TestExecution
from simulate.services.call_provider import call_agent_provider_expression
from simulate.services.harness_scenarios import level_label
from simulate.services.run_reliability_v3 import (
    rollup_trial_outcome,
    scenario_ref,
    scenario_rollup,
    scenario_trials,
    stopped_skip_expression,
    trial_number,
)
from simulate.services.run_results_v3 import (
    CALL_ROW_FIELDS,
    CALL_ROW_METADATA_KEYS,
    CALL_ROW_SCENARIO_FIELDS,
    OUTCOME_LABELS,
)
from simulate.services.run_results_v3_expressions import _json_text
from simulate.services.run_results_v3_queries import (
    EVALUATED_OUTCOMES,
    GROUP_FIELDS,
    LIST_AXES,
    ORDERING_FIELDS,
    OUTCOMES,
    UNGROUPED,
    _aggregate_expressions,
    _configured_eval_verdict,
    _eval_score,
    _group_keys,
    _summary_from_values,
    apply_run_call_query,
    call_actor_keys,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scan import scan_call_values
from simulate.services.run_results_v3_scoring import (
    HARNESS_FAILED,
    HARNESS_PASSED,
    WITHHELD_UNMEASURED_HARNESS_STATUSES,
    LiveEvals,
    live_eval_specs,
    live_eval_specs_by_run_test,
)
from simulate.services.scoring_status import (
    CALL_SCORING_OPEN_Q,
    SCORING_ROW_FIELDS,
    scoring_values,
)
from simulate.utils.processing_outcomes import HARNESS_VERDICT_WITHHELD_KEY

logger = logging.getLogger(__name__)

CALL_VALUE_FIELDS = (
    "id",
    "duration_seconds",
    "result_latency_ms",
    "result_turn_count",
    "result_tokens",
    "result_cost_cents",
    "result_csat",
    "avg_stop_time_after_interruption_ms",
    "ai_interruption_count",
    "result_goal",
    *dict.fromkeys(GROUP_FIELDS.values()),
    "result_failure_domain",
    "result_environment_error",
    "result_stopped_skip",
    "result_persona_name",
    "result_scenario_name",
    "result_shown_scenario",
    "result_situation",
    # The scenario a call is a trial of, its trial and its actors, for scenario rows.
    "result_scenario_ref",
    "result_trial_index",
    "result_actors",
    "surface_measurement_status",
    "result_harness_passed",
    "result_harness_failed",
    "result_verdict_withheld",
    "result_withheld_unmeasured",
    "result_has_step_trajectory",
)
# What the cached rows hold; a change to CALL_VALUE_FIELDS bumps it.
ROWS_SHAPE = "calls:v17"
GRADING_RULES_VERSION = "v7"
RUN_SUMMARY_SHAPE = f"run-summary:{GRADING_RULES_VERSION}"
RUN_VERDICTS_SHAPE = f"run-verdicts:v4:{GRADING_RULES_VERSION}"
TRIALS_SHAPE = f"trials:v2:{GRADING_RULES_VERSION}"
# scenarios v6: non-hosted-environment errors count as failed in scenario rollups.
SCENARIOS_SHAPE = f"scenarios:v7:{GRADING_RULES_VERSION}"
METRIC_FIELDS = {
    "duration": "duration_seconds",
    "latency": "result_latency_ms",
    "tokens": "result_tokens",
    "cost_cents": "result_cost_cents",
}
# Orderings the scan does not reproduce; the ORM path serves them.
SQL_ORDERED_FIELDS = frozenset(ORDERING_FIELDS) - {"started_at"}
SUBSET_PARAMS = ("search", "filters", "group_by", "group_key", "ordering")
STATUS_FILTERS = ("status", "status_not")
CONFIG_KEY_FIELDS = ("id", "updated_at", "config", "eval_template__updated_at")
# CSAT and other per-call metrics can still land after the run completes
# without moving anything in the cache key, so a cached pass stays short-lived.
CACHE_TIMEOUT = 5 * 60
FACETS_CACHE_TIMEOUT = 60 * 60
# FAILED and CANCELLED runs can still have calls in flight, or finished calls
# still scoring (a runner can fail or stop a run while evals are open, and eval
# writes leave updated_at alone). Once neither is true they are cached like a
# completed run, keyed on a call watermark so a call that settles, starts or
# closes scoring, is added or is removed misses. Running, cancelling and
# evaluating runs are never cached: many writes that feed the page skip
# updated_at, so a watermark cannot prove a live page is current.
WATERMARK_CACHED_STATUSES = frozenset(
    {
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    }
)
ACTIVE_CALL_STATUSES = frozenset(
    {
        CallExecution.CallStatus.PENDING,
        CallExecution.CallStatus.REGISTERED,
        CallExecution.CallStatus.ONGOING,
        CallExecution.CallStatus.ANALYZING,
    }
)


@dataclass(frozen=True)
class CallWatermark:
    """One aggregate over a run's CallExecution rows: counts and latest update.

    ``scoring`` counts completed calls whose evals or CSAT are still open.
    """

    total: int = 0
    active: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0
    scoring: int = 0
    max_updated_at: Any = None

    @property
    def settled(self) -> bool:
        return self.active == 0 and self.scoring == 0

    @property
    def token(self) -> str:
        ts = self.max_updated_at.timestamp() if self.max_updated_at is not None else 0
        return (
            f"{self.total}:{self.active}:{self.completed}:"
            f"{self.failed}:{self.cancelled}:{self.scoring}:{ts}"
        )


def _watermark_aggregates() -> dict[str, Any]:
    return {
        "total": Count("id"),
        "active": Count("id", filter=Q(status__in=ACTIVE_CALL_STATUSES)),
        "completed": Count("id", filter=Q(status=CallExecution.CallStatus.COMPLETED)),
        "failed": Count("id", filter=Q(status=CallExecution.CallStatus.FAILED)),
        "cancelled": Count("id", filter=Q(status=CallExecution.CallStatus.CANCELLED)),
        "scoring": Count(
            "id",
            filter=Q(status=CallExecution.CallStatus.COMPLETED) & CALL_SCORING_OPEN_Q,
        ),
        "max_updated_at": Max("updated_at"),
    }


def _watermark(row: dict[str, Any]) -> CallWatermark:
    return CallWatermark(
        total=row["total"] or 0,
        active=row["active"] or 0,
        completed=row["completed"] or 0,
        failed=row["failed"] or 0,
        cancelled=row["cancelled"] or 0,
        scoring=row["scoring"] or 0,
        max_updated_at=row["max_updated_at"],
    )


def run_call_watermark(execution: TestExecution) -> CallWatermark:
    """Single aggregate query for a run's call counts and latest update timestamp."""
    return _watermark(
        CallExecution.objects.filter(test_execution=execution).aggregate(
            **_watermark_aggregates()
        )
    )


def _run_call_watermarks(executions: list[TestExecution]) -> dict[Any, CallWatermark]:
    if not executions:
        return {}
    rows = (
        CallExecution.objects.filter(
            test_execution_id__in=[execution.id for execution in executions]
        )
        .order_by()
        .values("test_execution_id")
        .annotate(**_watermark_aggregates())
    )
    return {row["test_execution_id"]: _watermark(row) for row in rows}


def _keys_on_watermark(execution: TestExecution) -> bool:
    """Whether the run's cache entries key on its call watermark."""
    return execution.status in WATERMARK_CACHED_STATUSES


def _settled_watermark(
    execution: TestExecution, watermark: CallWatermark | None
) -> CallWatermark | None:
    """The watermark of a settled FAILED/CANCELLED run, else None (not cacheable)."""
    if not _keys_on_watermark(execution):
        return None
    wm = watermark if watermark is not None else run_call_watermark(execution)
    return wm if wm.settled else None


def facets_cache_spec(
    execution: TestExecution,
    *,
    total: int | None = None,
    watermark: CallWatermark | None = None,
) -> tuple[str | None, int]:
    """``(cache_key, timeout)`` for a run's whole-run facets; no key when live."""
    version = execution.completed_at or execution.updated_at
    if execution.status == TestExecution.ExecutionStatus.COMPLETED:
        count = (
            total
            if total is not None
            else CallExecution.objects.filter(test_execution=execution).count()
        )
        # A deleted call moves the run's total and nothing else in this key.
        return (
            f"simulate:v3:facets:outcomes-v8:{GRADING_RULES_VERSION}:{execution.id}"
            f":{version.timestamp()}:{count}",
            FACETS_CACHE_TIMEOUT,
        )
    wm = _settled_watermark(execution, watermark)
    if wm is None:
        return None, FACETS_CACHE_TIMEOUT
    return (
        f"simulate:v3:facets:outcomes-v8:{GRADING_RULES_VERSION}:{execution.id}"
        f":{execution.status}:{version.timestamp()}:{wm.token}",
        CACHE_TIMEOUT,
    )


# Compare's facts derive from a run's whole-run rows and hold the stamp those
# rows were cached with; rows cached again under a new stamp drop them.
COMPARE_FACTS_SHAPE = "compare-facts:v9"


def _score_expressions(
    execution: TestExecution,
    columns: list[dict[str, str]],
    live_evals: LiveEvals | None = None,
) -> dict[str, Any]:
    if columns and live_evals is None:
        live_evals = live_eval_specs(execution.run_test_id)
    expressions = {}
    for index, column in enumerate(columns):
        eval_id = str(column["id"])
        live = live_evals.get(eval_id) if live_evals is not None else None
        expressions[f"score_{index}"] = (
            _configured_eval_verdict(eval_id, live.config, live.spec)[0]
            if live is not None
            else _eval_score(eval_id)
        )
    return expressions


def _call_values(
    queryset: QuerySet, columns: list[dict[str, str]], scores: dict[str, Any]
) -> list[dict[str, Any]]:
    rows = []
    # The same query reads each call's stored scoring state, so the scoring
    # counts cost no second pass. A cached row holds that state, never a status:
    # the scoring clocks move with no write, so each request derives from it.
    fields = [field for field in CALL_VALUE_FIELDS if field != "id"]
    queryset = queryset.annotate(
        **scores,
        result_failure_domain=_json_text(
            "call_metadata", "hosted_harness_receipt", "failure", "domain"
        ),
        result_environment_error=F("result_environment_error"),
        result_stopped_skip=stopped_skip_expression(),
        # Twin: the same fields in run_results_v3_scan; change both.
        result_scenario_ref=scenario_ref(),
        result_trial_index=KT("call_metadata__harness_trial_index"),
        result_actors=KeyTransform(
            "summary", KeyTransform("harness_call_actors", "call_metadata")
        ),
        result_harness_passed=Case(
            When(
                **{f"call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True},
                then=Value(False),
            ),
            When(
                call_metadata__harness_outcome_status__in=list(HARNESS_PASSED),
                then=Value(True),
            ),
            default=Value(False),
            output_field=BooleanField(),
        ),
        result_harness_failed=Case(
            When(
                call_metadata__harness_outcome_status__in=list(HARNESS_FAILED),
                then=Value(True),
            ),
            default=Value(False),
            output_field=BooleanField(),
        ),
        result_verdict_withheld=Case(
            When(
                **{f"call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True},
                then=Value(True),
            ),
            default=Value(False),
            output_field=BooleanField(),
        ),
        result_withheld_unmeasured=Case(
            When(
                **{
                    f"call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True,
                    "call_metadata__harness_outcome_status__in": list(
                        WITHHELD_UNMEASURED_HARNESS_STATUSES
                    ),
                },
                then=Value(True),
            ),
            default=Value(False),
            output_field=BooleanField(),
        ),
        result_has_step_trajectory=Case(
            When(
                call_metadata__alk_visual_artifacts__has_any_keys=(
                    "rlds_trajectory",
                    "timeline",
                ),
                then=Value(True),
            ),
            default=Value(False),
            output_field=BooleanField(),
        ),
    )
    for values in scoring_values(queryset, *fields, *scores):
        row = {field: values[field] for field in CALL_VALUE_FIELDS}
        row["id"] = str(row["id"])
        row["result_trial_index"] = trial_number(row["result_trial_index"])
        row["result_actors"] = call_actor_keys(row["result_actors"])
        row["scores"] = {
            str(column["id"]): values[f"score_{index}"]
            for index, column in enumerate(columns)
        }
        row.update({field: values[field] for field in SCORING_ROW_FIELDS})
        rows.append(row)
    return rows


def _cache_key(
    execution: TestExecution,
    subset: dict[str, Any],
    columns: list[dict[str, str]],
    *,
    configs: list[tuple[Any, ...]] | None = None,
    calls: int | None = None,
    watermark: CallWatermark | None = None,
    shape: str = ROWS_SHAPE,
) -> str | None:
    """Cache key for a finished run's rows, run summary and trial pass.

    Grading writes must reopen the run and settle it again: the settle stamps a new
    ``completed_at``. A write that changes a call's ``eval_outputs`` without that
    leaves the cached rows, summary and trial pass stale.

    Settled FAILED/CANCELLED runs (no call in flight, no finished call still
    scoring) also key on their call watermark. Any other run gets no key and is read fresh on every request.
    """
    is_completed = execution.status == TestExecution.ExecutionStatus.COMPLETED
    wm = None if is_completed else _settled_watermark(execution, watermark)
    if not is_completed and wm is None:
        return None
    version = execution.completed_at or execution.updated_at
    if configs is None:
        # The live configs by content, not by their latest updated_at: a removal
        # drops one from the set, a template edit moves its own stamp, and a
        # save(update_fields=[...]) that skips updated_at still changes the config.
        configs = list(
            SimulateEvalConfig.objects.filter(
                run_test=execution.run_test, deleted=False
            )
            .order_by("id")
            .values_list(*CONFIG_KEY_FIELDS)
        )
    if wm is not None:
        calls = wm.total
    elif calls is None:
        # A call leaves a finished run only by deletion, which moves nothing else here.
        calls = CallExecution.objects.filter(test_execution=execution).count()

    payload: dict[str, Any] = {
        "subset": subset,
        "columns": [str(column["id"]) for column in columns],
        "configs": configs,
        "calls": calls,
    }
    if wm is not None:
        payload["watermark"] = wm.token

    fingerprint = hashlib.sha1(
        json.dumps(
            payload,
            sort_keys=True,
            default=str,
        ).encode()
    ).hexdigest()
    # The shape names what is cached and the outcome rules it was counted under
    # (a worker's own check no longer fails the call; an errored call counts as
    # failed unless it is an environment error on its linked hosted run); any
    # other entry must miss.
    if is_completed:
        return f"simulate:v3:{shape}:{execution.id}:{version.timestamp()}:{fingerprint}"
    return (
        f"simulate:v3:{shape}:{execution.id}:{execution.status}"
        f":{version.timestamp()}:{fingerprint}"
    )


def _run_key_inputs(
    executions: list[TestExecution],
) -> tuple[dict[Any, list[tuple[Any, ...]]], dict[Any, int]]:
    """Each run test's configs and each run's call count, read once for all runs."""
    configs: dict[Any, list[tuple[Any, ...]]] = {}
    for run_test_id, *config in (
        SimulateEvalConfig.objects.filter(
            run_test_id__in={execution.run_test_id for execution in executions},
            deleted=False,
        )
        .order_by("id")
        .values_list("run_test_id", *CONFIG_KEY_FIELDS)
    ):
        configs.setdefault(run_test_id, []).append(tuple(config))
    calls = dict(
        CallExecution.objects.filter(
            test_execution_id__in=[execution.id for execution in executions]
        )
        .order_by()
        .values("test_execution_id")
        .annotate(count=Count("id"))
        .values_list("test_execution_id", "count")
    )
    return configs, calls


def _stamp_key(key: str) -> str:
    """The key of the stamp a run's whole-run rows are cached with."""
    return f"{key}:stamp"


def cached_run_values(
    executions: list[TestExecution],
    read: Callable[[list[TestExecution]], dict[Any, Any]],
    *,
    shape: str,
    columns_by_run: dict[Any, list[dict[str, str]]] | None = None,
    key_inputs: tuple[dict[Any, list[tuple[Any, ...]]], dict[Any, int]] | None = None,
    valid: Callable[[Any, Any], bool] | None = None,
    stamps: dict[Any, str] | None = None,
) -> dict[Any, Any]:
    """Per-run values cached under the page's invalidation inputs, read in one batch.

    ``read`` reads the runs the cache missed and returns their values by run id.
    ``key_inputs`` is ``_run_key_inputs(executions)`` when the caller already has it;
    a cached value ``valid(run_id, value)`` rejects is read again. With ``stamps``,
    each value is cached with a fresh stamp, a value cached without one is read
    again, and each run's stamp goes in ``stamps``.
    """
    configs, calls = key_inputs or _run_key_inputs(executions)
    watermarks = _run_call_watermarks(
        [execution for execution in executions if _keys_on_watermark(execution)]
    )
    keys = {
        execution.id: _cache_key(
            execution,
            {},
            (columns_by_run or {}).get(execution.id, []),
            configs=configs.get(execution.run_test_id, []),
            calls=calls.get(execution.id, 0),
            watermark=watermarks.get(execution.id, CallWatermark()),
            shape=shape,
        )
        for execution in executions
    }
    wanted = [key for key in keys.values() if key]
    if stamps is not None:
        wanted += [_stamp_key(key) for key in wanted]
    try:
        cached = cache.get_many(wanted) if wanted else {}
    except Exception:  # noqa: BLE001 - a cache outage reads every run fresh
        logger.warning("Could not read cached %s", shape, exc_info=True)
        cached = {}
    values = {
        execution_id: cached[key]
        for execution_id, key in keys.items()
        if key is not None
        and key in cached
        and (stamps is None or _stamp_key(key) in cached)
        and (valid is None or valid(execution_id, cached[key]))
    }
    if stamps is not None:
        stamps.update(
            {
                execution_id: cached[_stamp_key(cast(str, keys[execution_id]))]
                for execution_id in values
            }
        )
    missed = [execution for execution in executions if execution.id not in values]
    if missed:
        fresh = read(missed)
        values.update(fresh)
        to_cache = {}
        for execution_id, value in fresh.items():
            if stamps is not None:
                stamps[execution_id] = uuid.uuid4().hex
            if key := keys.get(execution_id):
                to_cache[key] = value
                if stamps is not None:
                    to_cache[_stamp_key(key)] = stamps[execution_id]
        try:
            # django-redis sends set_many as one MULTI/EXEC, so no reader sees new
            # rows under the old stamp; other backends (e.g. LocMem) may tear it.
            cache.set_many(to_cache, timeout=CACHE_TIMEOUT)
        except Exception:
            # The values are already read; a refused write must not fail the page.
            logger.warning(
                "Could not cache %s runs' %s", len(to_cache), shape, exc_info=True
            )
    return values


def cached_execution_rows(
    executions: list[TestExecution],
    columns_by_run: dict[Any, list[dict[str, str]]],
    live_evals: LiveEvals | None = None,
    key_inputs: tuple[dict[Any, list[tuple[Any, ...]]], dict[Any, int]] | None = None,
    stamps: dict[Any, str] | None = None,
) -> dict[Any, list[dict[str, Any]]]:
    """Each run's unfiltered rows, from the entry the default calls page caches.

    Each run's rows stamp goes in ``stamps``.
    """

    return cached_run_values(
        executions,
        lambda missed: {
            execution.id: scan_call_values(
                execution,
                columns_by_run[execution.id],
                "-started_at",
                live_evals=live_evals,
            )
            for execution in missed
        },
        shape=ROWS_SHAPE,
        columns_by_run=columns_by_run,
        key_inputs=key_inputs,
        stamps={} if stamps is None else stamps,
    )


def _cached_call_values(
    execution: TestExecution,
    subset: dict[str, Any],
    columns: list[dict[str, str]],
    read_rows: Callable[[], list[dict[str, Any]]],
    *,
    watermark: CallWatermark | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """The rows, and whether they were read now rather than served from cache."""
    key = _cache_key(execution, subset, columns, watermark=watermark)
    if key:
        try:
            cached = cache.get(key)
        except Exception:  # noqa: BLE001 - a cache outage reads the rows fresh
            logger.warning(
                "Could not read cached calls of run %s", execution.id, exc_info=True
            )
            cached = None
        if cached is not None:
            return cached, False
    rows = read_rows()
    if key:
        try:
            # The whole-run rows carry a new stamp, which compare's facts check.
            # One MULTI/EXEC on django-redis, as above.
            cache.set_many(
                {key: rows, **({} if subset else {_stamp_key(key): uuid.uuid4().hex})},
                timeout=CACHE_TIMEOUT,
            )
        except Exception:
            # The rows are already read; a refused write must not fail the page.
            logger.warning(
                "Could not cache %s calls of run %s",
                len(rows),
                execution.id,
                exc_info=True,
            )
    return rows, True


def _average(values: list[Any]) -> float | None:
    present = [value for value in values if value is not None]
    return sum(present) / len(present) if present else None


def _total(values: list[Any]) -> float | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _aggregate_values(
    rows: list[dict[str, Any]], columns: list[dict[str, str]]
) -> dict[str, Any]:
    outcomes = [row["result_outcome"] for row in rows]
    values: dict[str, Any] = {
        "total": len(rows),
        "measured": sum(outcome in EVALUATED_OUTCOMES for outcome in outcomes),
        "environment_errors": sum(
            1
            for row in rows
            if row["result_outcome"] == "error" and row.get("result_environment_error")
        ),
        "tokens_total_value": _total([row["result_tokens"] for row in rows]),
        "cost_cents_total_value": _total([row["result_cost_cents"] for row in rows]),
        "csat_average": _average([row["result_csat"] for row in rows]),
        "turns_average": _average([row["result_turn_count"] for row in rows]),
        "stop_latency_average": _average(
            [row["avg_stop_time_after_interruption_ms"] for row in rows]
        ),
        "ai_interruptions_average": _average(
            [row["ai_interruption_count"] for row in rows]
        ),
    }
    for outcome in OUTCOMES:
        values[f"outcome_{outcome}"] = outcomes.count(outcome)
    for name, field in METRIC_FIELDS.items():
        measured = [row[field] for row in rows if row[field] is not None]
        values[f"{name}_average"] = _average(measured)
        values[f"{name}_measured"] = len(measured)
    for column in columns:
        eval_id = str(column["id"])
        scored = [
            row["scores"][eval_id]
            for row in rows
            if row["scores"].get(eval_id) is not None
        ]
        values[f"eval_{eval_id}_scored"] = len(scored)
        values[f"eval_{eval_id}_sum"] = sum(scored)
    return values


def summarize_call_values(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return _summary_from_values(_aggregate_values(rows, []))


def run_outcome_summaries(
    executions: list[TestExecution],
    *,
    exclude_call_ids: set[uuid.UUID] | None = None,
) -> dict[Any, dict[str, Any]]:
    """Each run's graded summary, counted as the v3 calls page counts it.

    A completed run's summary, and a settled FAILED/CANCELLED run's, is cached
    under the page's own invalidation inputs.
    """
    cacheable = [
        execution
        for execution in executions
        if (
            execution.status == TestExecution.ExecutionStatus.COMPLETED
            or _keys_on_watermark(execution)
        )
        and not exclude_call_ids
    ]
    keys: dict[Any, str | None] = {}
    if cacheable:
        configs, calls = _run_key_inputs(cacheable)
        watermarks = _run_call_watermarks(
            [execution for execution in cacheable if _keys_on_watermark(execution)]
        )
        keys = {
            execution.id: _cache_key(
                execution,
                {},
                [],
                configs=configs.get(execution.run_test_id, []),
                calls=calls.get(execution.id, 0),
                watermark=watermarks.get(execution.id, CallWatermark()),
                shape=RUN_SUMMARY_SHAPE,
            )
            for execution in cacheable
        }
    cache_keys = [key for key in keys.values() if key]
    try:
        cached = cache.get_many(cache_keys) if cache_keys else {}
    except Exception:  # noqa: BLE001 - a cache outage counts every run fresh
        logger.warning("Could not read cached run summaries", exc_info=True)
        cached = {}
    summaries = {
        execution_id: cached[key]
        for execution_id, key in keys.items()
        if key is not None and key in cached
    }
    missed: dict[Any, list[TestExecution]] = {}
    for execution in executions:
        if execution.id not in summaries:
            missed.setdefault(execution.run_test_id, []).append(execution)
    if missed:
        calls_qs = run_calls_queryset(
            next(iter(missed.values()))[0],
            [execution.id for group in missed.values() for execution in group],
            live_evals_by_run_test=live_eval_specs_by_run_test(missed),
        )
        if exclude_call_ids:
            calls_qs = calls_qs.exclude(pk__in=exclude_call_ids)
        rows = (
            calls_qs.order_by()
            .values("test_execution_id")
            .annotate(**_aggregate_expressions(include_percentiles=False))
        )
        for row in rows:
            summaries[row["test_execution_id"]] = _summary_from_values(row)
    empty = _summary_from_values({})
    fresh = {
        key: summaries.get(execution.id, empty)
        for group in missed.values()
        for execution in group
        if (key := keys.get(execution.id))
    }
    if fresh:
        try:
            cache.set_many(fresh, timeout=CACHE_TIMEOUT)
        except Exception:
            # The summaries are already read; a refused write must not fail the list.
            logger.warning(
                "Could not cache the summaries of %s runs", len(fresh), exc_info=True
            )
    return {
        execution.id: summaries.get(execution.id, empty) for execution in executions
    }


def _in_group(group_by: str, value: Any, key: str) -> bool:
    if group_by not in LIST_AXES:
        return str(value) == key
    if key == UNGROUPED:
        return value == []
    return isinstance(value, list) and any(
        isinstance(item, str) and item == key for item in value
    )


def group_call_values(
    rows: list[dict[str, Any]],
    group_by: str | None,
    page_ids: list[str],
    columns: list[dict[str, str]],
) -> list[dict[str, Any]]:
    if group_by not in GROUP_FIELDS or not page_ids:
        return []
    field = GROUP_FIELDS[group_by]
    by_id = {row["id"]: row for row in rows}
    ids_by_key: dict[str, list[str]] = {}
    for call_id in page_ids:
        if call_id not in by_id:
            continue
        for key in _group_keys(group_by, by_id[call_id][field]):
            ids_by_key.setdefault(key, []).append(call_id)
    groups = [
        group_entry(rows, group_by, key, result_ids, columns)
        for key, result_ids in ids_by_key.items()
    ]
    return sorted(groups, key=lambda group: (-group["total"], group["label"].lower()))


def group_label(group_by: str, key: str) -> str:
    if group_by in {"sub_goal", "attack", "task"} and key != UNGROUPED:
        return level_label(key)
    return OUTCOME_LABELS.get(key, key)


def group_entry(
    rows: list[dict[str, Any]],
    group_by: str,
    key: str,
    result_ids: list[str],
    columns: list[dict[str, str]],
    *,
    members: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One group of the rows: the summary and aggregates of its members.

    ``members`` are the group's rows when the caller already picked them.
    """
    if members is None:
        field = GROUP_FIELDS[group_by]
        members = [row for row in rows if _in_group(group_by, row[field], key)]
    values = _aggregate_values(members, columns)
    summary = _summary_from_values(values)
    return {
        "key": key,
        "label": group_label(group_by, key),
        "result_ids": result_ids,
        "aggregates": {
            "csat": values["csat_average"],
            "turns": values["turns_average"],
            "latency_ms": summary["latency"]["average"],
            "avg_stop_time_after_interruption": values["stop_latency_average"],
            "ai_interruptions": values["ai_interruptions_average"],
            "tokens": summary["tokens"]["total_value"],
            "evaluations": {
                str(column["id"]): {
                    "scored": values[f"eval_{column['id']}_scored"],
                    "score_sum": values[f"eval_{column['id']}_sum"],
                }
                for column in columns
            },
        },
        **summary,
    }


def _scan_ordering(query: dict[str, Any]) -> str | None:
    """The scan's ordering when ``apply_run_call_query`` would only order the run."""
    filters = query.get("filters") or {}
    if str(query.get("search") or "").strip() or any(filters.values()):
        return None
    if query.get("group_by") in GROUP_FIELDS and query.get("group_key") is not None:
        return None
    ordering = str(query.get("ordering") or "-started_at")
    # ``apply_run_call_query`` orders any other field by start time.
    if ordering.lstrip("-") in SQL_ORDERED_FIELDS:
        return None
    return "-started_at" if ordering.startswith("-") else "started_at"


def _subset(query: dict[str, Any]) -> dict[str, Any]:
    if not _has_subset(query) and _scan_ordering(query) == "-started_at":
        # The whole run, newest first: the same entry as ``execution_rows``.
        return {}
    subset = {name: query.get(name) for name in SUBSET_PARAMS}
    if subset["group_key"] is None:
        # A grouping with no key filters nothing, so every grouping reads the same rows.
        subset["group_by"] = None
    return subset


def _has_subset(query: dict[str, Any]) -> bool:
    return bool(
        query.get("search")
        or query.get("filters")
        or query.get("group_key") is not None
    )


def _filter_rows_by_status(
    rows: list[dict[str, Any]],
    filters: dict[str, Any],
) -> list[dict[str, Any]]:
    """Filter scanned call rows by status/status_not matching apply_run_call_query."""
    include = filters.get("status")
    exclude = filters.get("status_not")
    include_set = {str(value).lower() for value in include} if include else None
    exclude_set = {str(value).lower() for value in exclude} if exclude else None
    filtered = []
    for row in rows:
        outcome = row.get("result_outcome")
        if include_set is not None and outcome not in include_set:
            continue
        if exclude_set is not None and outcome is not None and outcome in exclude_set:
            continue
        filtered.append(row)
    return filtered


def _paginate_grouped_rows(
    rows: list[dict[str, Any]],
    group_by: str,
    page: int,
    page_size: int,
) -> tuple[list[str], int]:
    """Pack whole groups into pages so a single group's calls are never split.

    Groups are ordered to match ``group_call_values`` (largest first, then
    label case-insensitively). A group larger than ``page_size`` stays intact
    on its own page rather than continuing onto the next page.
    """
    if not rows:
        return [], 1
    field = GROUP_FIELDS[group_by]
    ids_by_key: dict[str, list[str]] = {}
    for row in rows:
        for key in _group_keys(group_by, row[field]):
            ids_by_key.setdefault(key, []).append(row["id"])
    ordered_groups = sorted(
        ids_by_key.items(),
        key=lambda item: (
            -len(item[1]),
            group_label(group_by, item[0]).lower(),
            item[0],
        ),
    )
    pages: list[list[str]] = []
    current: list[str] = []
    for _key, group_ids in ordered_groups:
        if current and len(current) + len(group_ids) > page_size:
            pages.append(current)
            current = []
        current.extend(group_ids)
        if len(current) >= page_size:
            pages.append(current)
            current = []
    if current:
        pages.append(current)
    total_pages = max(1, len(pages))
    page_ids = pages[page - 1] if 1 <= page <= len(pages) else []
    return page_ids, total_pages


def run_calls_page(
    execution: TestExecution,
    query: dict[str, Any],
    columns: list[dict[str, str]],
    base_queryset: Callable[[], QuerySet],
    live_evals: LiveEvals | None = None,
) -> dict[str, Any]:
    scores = functools.cache(lambda: _score_expressions(execution, columns, live_evals))
    ordering = _scan_ordering(query)
    # One aggregate, shared by every cache key and the facets key of this page.
    watermark = run_call_watermark(execution) if _keys_on_watermark(execution) else None
    filters = query.get("filters") or {}
    has_status_filter = any(filters.get(key) for key in STATUS_FILTERS)
    status_query = (
        {
            **query,
            "filters": {
                key: value
                for key, value in filters.items()
                if key not in STATUS_FILTERS
            },
        }
        if has_status_filter
        else query
    )
    status_only_scan_ordering = (
        _scan_ordering(status_query) if has_status_filter else None
    )

    if status_only_scan_ordering == "-started_at":
        # When the only filter is status/status_not on the newest-first scan
        # (started_at DESC, id ASC), derive the filtered rows in Python from the
        # single whole-run scan instead of scanning the run twice on the same
        # request. Ascending started_at stays on the SQL/started_at scan path so
        # tie-break ordering (started_at ASC, id ASC) matches apply_run_call_query.
        execution_rows, execution_rows_fresh = _cached_call_values(
            execution,
            {},
            columns,
            lambda: scan_call_values(
                execution, columns, "-started_at", live_evals=live_evals
            ),
            watermark=watermark,
        )
        rows = _filter_rows_by_status(execution_rows, filters)
        status_rows = execution_rows
    else:
        rows, rows_fresh = _cached_call_values(
            execution,
            _subset(query),
            columns,
            lambda: (
                scan_call_values(execution, columns, ordering, live_evals=live_evals)
                if ordering
                else _call_values(
                    apply_run_call_query(base_queryset(), query), columns, scores()
                )
            ),
            watermark=watermark,
        )
        has_subset = _has_subset(query)
        execution_rows, execution_rows_fresh = (
            _cached_call_values(
                execution,
                {},
                columns,
                lambda: scan_call_values(
                    execution, columns, "-started_at", live_evals=live_evals
                ),
                watermark=watermark,
            )
            if has_subset
            else (rows, rows_fresh)
        )
        if not has_status_filter:
            status_rows = rows
        else:
            # The status chips count every outcome under the other filters.
            status_rows = (
                _cached_call_values(
                    execution,
                    _subset(status_query),
                    columns,
                    lambda: _call_values(
                        apply_run_call_query(base_queryset(), status_query),
                        columns,
                        scores(),
                    ),
                    watermark=watermark,
                )[0]
                if _has_subset(status_query)
                else execution_rows
            )
    group_by = query.get("group_by")
    if (
        group_by in GROUP_FIELDS
        and group_by not in LIST_AXES
        and query.get("group_key") is None
    ):
        page_ids, total_pages = _paginate_grouped_rows(
            rows, group_by, query["page"], query["page_size"]
        )
    else:
        start = (query["page"] - 1) * query["page_size"]
        page_ids = [row["id"] for row in rows[start : start + query["page_size"]]]
        total_pages = max(1, (len(rows) + query["page_size"] - 1) // query["page_size"])
    return {
        "rows": rows,
        "execution_rows": execution_rows,
        # Read in this request rather than served from the page cache.
        "execution_rows_fresh": execution_rows_fresh,
        "page_ids": page_ids,
        "total_pages": total_pages,
        "summary": summarize_call_values(rows),
        "execution_summary": summarize_call_values(execution_rows),
        "status_counts": summarize_call_values(status_rows)["outcomes"],
        "count": len(rows),
        "watermark": watermark,
    }


class JsonbKeySubset(Func):
    """A JSON object column cut down to ``keys``; other JSON values pass through."""

    output_field = JSONField()

    def __init__(self, expression: Any, keys: tuple[str, ...]) -> None:
        super().__init__(expression)
        self.keys = list(keys)

    def as_sql(
        self, compiler: Any, connection: Any, **extra_context: Any
    ) -> tuple[str, list[Any]]:
        sql, params = compiler.compile(self.source_expressions[0])
        return (
            f"CASE WHEN jsonb_typeof({sql}) = 'object' THEN COALESCE("
            f"(SELECT jsonb_object_agg(e.key, e.value) FROM jsonb_each({sql}) AS e"
            f" WHERE e.key = ANY(%s)), '{{}}'::jsonb) ELSE {sql} END",
            [*params, *params, self.keys, *params],
        )


def load_row_calls(
    call_ids: list[str], executions: dict[Any, TestExecution]
) -> dict[str, CallExecution]:
    """The calls by id, with only what ``build_call_rows`` reads, in one query."""
    # A run's calls are large (prompts in call_metadata, the run's own metadata
    # per joined row), so a page reads only what build_call_rows uses.
    queryset = (
        CallExecution.objects.filter(id__in=call_ids)
        # Callers order by their own ids.
        .order_by()
        .annotate(result_provider=call_agent_provider_expression())
        .select_related("scenario")
        .only(
            *CALL_ROW_FIELDS,
            *(f"scenario__{field}" for field in CALL_ROW_SCENARIO_FIELDS),
        )
        # call_metadata itself stays deferred; build_call_rows reads this subset.
        .annotate(row_metadata=JsonbKeySubset("call_metadata", CALL_ROW_METADATA_KEYS))
    )
    by_id: dict[str, CallExecution] = {}
    for call in queryset:
        if (execution := executions.get(call.test_execution_id)) is not None:
            call.test_execution = execution
        by_id[str(call.id)] = call
    return by_id


def page_calls(page: dict[str, Any], execution: TestExecution) -> list[CallExecution]:
    by_id = load_row_calls(page["page_ids"], {execution.id: execution})
    goals = {row["id"]: row["result_goal"] for row in page["rows"]}
    calls = []
    for call_id in page["page_ids"]:
        if (call := by_id.get(call_id)) is None:
            continue
        call.result_goal = goals[call_id]  # type: ignore[attr-defined]
        calls.append(call)
    return calls


def page_groups(
    execution: TestExecution,
    page: dict[str, Any],
    query: dict[str, Any],
    columns: list[dict[str, str]],
    base_queryset: Callable[[], QuerySet],
    live_evals: LiveEvals | None = None,
) -> list[dict[str, Any]]:
    group_by = query.get("group_by")
    if group_by not in GROUP_FIELDS or not page["page_ids"]:
        return []
    rows = page["rows"]
    # The page rows may add harness columns the catalog had not seen yet; the
    # cached rows predate them too, so re-read the subset whole.
    if any(str(column["id"]) not in rows[0]["scores"] for column in columns):
        rows = _call_values(
            apply_run_call_query(base_queryset(), query),
            columns,
            _score_expressions(execution, columns, live_evals),
        )
    return group_call_values(rows, group_by, page["page_ids"], columns)


# A scenario row holds every trial (up to 20), so its pages hold fewer rows.
SCENARIO_PAGE_SIZE_MAX = 50
# Worst first: the order ``result`` sorts scenarios in.
RESULT_ORDER = {"failed": 0, "flaky": 1, "running": 2, "not_scored": 3, "passed": 4}
SCENARIO_ORDERINGS = frozenset({"result", "trials_passed"})
ACTOR_GROUP = "actor"
SCENARIO_METRICS = {
    "duration_seconds": "duration_seconds",
    "latency_ms": "result_latency_ms",
    "turn_count": "result_turn_count",
    "tokens": "result_tokens",
    "cost_cents": "result_cost_cents",
}


def scenario_calls_query(query: dict[str, Any]) -> dict[str, Any]:
    """The calls query a scenarios page selects its scenarios with: every filter
    but ``result``, newest first, with an actor group's key as an actor filter."""
    filters = {
        key: value
        for key, value in (query.get("filters") or {}).items()
        if key != "result"
    }
    calls_query = {**query, "filters": filters, "ordering": "-started_at"}
    if query.get("group_by") == ACTOR_GROUP:
        if query.get("group_key") is not None:
            filters["actor"] = [str(query["group_key"])]
        calls_query.update(group_by="", group_key=None)
    return calls_query


def _sorted_scenarios(
    scenarios: list[dict[str, Any]], ordering: str
) -> list[dict[str, Any]]:
    """``scenarios``, newest first, in ``ordering``; a missing metric sorts last."""
    field, reverse = ordering.lstrip("-"), ordering.startswith("-")
    if field == "started_at":
        return scenarios if reverse else scenarios[::-1]

    def ratio(one: dict[str, Any]) -> float:
        return one["trials_passed"] / one["trials_total"] if one["trials_total"] else 0

    ordered = sorted(
        scenarios, key=lambda one: (one["scenario"].lower(), one["scenario_key"])
    )
    if field in ("result", "outcome"):
        return sorted(
            ordered,
            key=lambda one: (RESULT_ORDER[one["result"]], ratio(one)),
            reverse=reverse,
        )
    if field == "trials_passed":
        return sorted(ordered, key=ratio, reverse=reverse)
    if field == "goal":
        return sorted(
            ordered, key=lambda one: str(one["goal"] or "").lower(), reverse=reverse
        )
    if field in SCENARIO_METRICS:
        measured = [one for one in ordered if one["metrics"][field] is not None]
        missing = [one for one in ordered if one["metrics"][field] is None]
        return [
            *sorted(measured, key=lambda one: one["metrics"][field], reverse=reverse),
            *missing,
        ]
    return ordered[::-1] if reverse else ordered


def _group_keys_of(group_by: str, row: dict[str, Any]) -> list[str]:
    if group_by == ACTOR_GROUP:
        return list(row["result_actors"])
    return _group_keys(group_by, row[GROUP_FIELDS[group_by]])


def scenario_page(
    page: dict[str, Any],
    query: dict[str, Any],
    columns: list[dict[str, str]],
    *,
    ended: bool = False,
) -> dict[str, Any]:
    """A calls page as scenario rows: each scenario any matching call is a trial
    of, with all of its trials and its result over the whole run.

    ``page`` is ``run_calls_page`` of ``scenario_calls_query(query)``; ``ended``:
    the run has ended, so a trial that never finished is not scored.
    """
    trial_rows: dict[str, list[dict[str, Any]]] = {}
    # Oldest start first, so trials sharing an index keep their start order.
    for row in reversed(page["execution_rows"]):
        trial_rows.setdefault(row["result_scenario_ref"], []).append(row)
    matched: dict[str, list[dict[str, Any]]] = {}
    for row in page["rows"]:
        matched.setdefault(row["result_scenario_ref"], []).append(row)
    scenarios = []
    for ref, matching in matched.items():
        rows = trial_rows.get(ref) or matching[::-1]
        first = rows[0]
        scenarios.append(
            {
                "scenario_key": ref,
                "scenario": first["result_scenario_name"]
                or first["result_goal"]
                or ref,
                "goal": first["result_goal"],
                **scenario_rollup(
                    scenario_trials(
                        (row["id"], row["result_trial_index"], row["result_outcome"])
                        for row in rows
                    ),
                    ended=ended,
                    rollup_outcomes=[
                        rollup_trial_outcome(
                            row["result_outcome"],
                            environment_error=bool(row.get("result_environment_error")),
                            stopped_skip=bool(row.get("result_stopped_skip")),
                        )
                        for row in sorted(
                            rows, key=lambda r: trial_number(r["result_trial_index"])
                        )
                    ],
                ),
                "metrics": {
                    name: _average([row[field] for row in rows])
                    for name, field in SCENARIO_METRICS.items()
                },
            }
        )

    def counted(refs: Collection[str] | None = None) -> dict[str, int]:
        results = Counter(
            one["result"]
            for one in scenarios
            if refs is None or one["scenario_key"] in refs
        )
        return {result: results[result] for result in SCENARIO_RESULTS}

    wanted = set((query.get("filters") or {}).get("result") or [])
    kept = _sorted_scenarios(
        [one for one in scenarios if not wanted or one["result"] in wanted],
        str(query.get("ordering") or "-started_at"),
    )
    page_size = min(query["page_size"], SCENARIO_PAGE_SIZE_MAX)
    start = (query["page"] - 1) * page_size
    shown = kept[start : start + page_size]
    page_ids = [trial["call_execution_id"] for one in shown for trial in one["trials"]]

    groups = []
    group_by = query.get("group_by")
    if (group_by in GROUP_FIELDS or group_by == ACTOR_GROUP) and shown:
        kept_refs = {one["scenario_key"] for one in kept}
        members: dict[str, list[dict[str, Any]]] = {}
        refs: dict[str, set[str]] = {}
        for row in page["rows"]:
            for key in _group_keys_of(group_by, row):
                refs.setdefault(key, set()).add(row["result_scenario_ref"])
                # Like every other filter, the result filter narrows the group.
                if row["result_scenario_ref"] in kept_refs:
                    members.setdefault(key, []).append(row)
        for key, group_refs in refs.items():
            shown_here = [one for one in shown if one["scenario_key"] in group_refs]
            if not shown_here:
                continue
            group_matched = group_refs & kept_refs
            groups.append(
                {
                    **group_entry(
                        page["rows"],
                        group_by,
                        key,
                        [
                            trial["call_execution_id"]
                            for one in shown_here
                            for trial in one["trials"]
                        ],
                        columns,
                        members=members[key],
                    ),
                    # Scenarios, over every page; the rest of the summary counts
                    # their matching calls.
                    "total": len(group_matched),
                    "scenario_keys": [one["scenario_key"] for one in shown_here],
                    # A scenario counts under every group one of its calls is in.
                    # Under every filter but result, as the top-level chips.
                    "result_counts": counted(group_refs),
                    # Under every filter: the group's rows, adding up to total.
                    "matched_result_counts": counted(group_matched),
                }
            )
        groups.sort(key=lambda group: (-group["total"], group["label"].lower()))
    return {
        "scenarios": shown,
        "page_ids": page_ids,
        "page_size": page_size,
        "count": len(kept),
        # Under every filter but ``result``, as ``status_counts`` leaves out status.
        "result_counts": counted(),
        "groups": groups,
    }
