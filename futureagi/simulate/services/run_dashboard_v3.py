"""Bounded dashboard read models built from recorded simulation evidence."""

from __future__ import annotations

import heapq
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, TypedDict, cast
from uuid import UUID

from django.db.models import (
    Aggregate,
    Avg,
    BooleanField,
    Case,
    Count,
    F,
    FloatField,
    Func,
    JSONField,
    Max,
    Min,
    Q,
    QuerySet,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Extract, Floor, Lower

from simulate.selectors.debug_failures import CONNECTED
from simulate.services.run_dashboard_v3_distributions import (
    csat_distribution,
    response_time_distribution,
)
from simulate.services.run_results_v3_expressions import (
    PercentileCont,
    _json_text,
    _safe_json_float,
)
from simulate.services.run_results_v3_queries import FacetCount, _value_facets
from simulate.utils.processing_outcomes import HARNESS_VERDICT_WITHHELD_KEY

CHART_BUCKETS = 100
NOT_REPORTED = "Not reported"
BREAKDOWN_FIELDS = (
    "dashboard_goal",
    "dashboard_disconnection",
    "dashboard_provider_success",
    "dashboard_sentiment",
)
GOAL_OUTCOMES = (
    "queued",
    "in_progress",
    "passed",
    "failed",
    "error",
    "cancelled",
    "escalated",
    "inconclusive",
    "no_score",
)
# Any call with one of these outcomes keeps "passed" as the goal breakdown's headline.
_OUTRANK_NO_SCORE = ("passed", "failed", "error", "queued", "in_progress")
# Provider-agnostic end reasons (metric list v1 §5.1), first match wins. The hosted ALK
# reasons are listed explicitly: none of them appear in any provider's vocabulary.
END_REASONS = [
    ("Caller hung up", r"(during|before|after).*(warm.?transfer)"),
    ("Error", r"transfer.?(cancel|fail)|warm.?transfer.*(fail|error)"),
    (
        "Error",
        r"error|fail|unavailable|^sip-|twilio|busy|no-answer|did-not-answer|dial|"
        r"invalid|not-connected|not-found|join-timed-out|microphone-permission|"
        r"concurrency|payment|websocket|shutdown|scam|call-timeout|cancel|"
        r"room-deleted|spam|user-declined",
    ),
    ("Voicemail", r"voicemail|ivr|machine"),
    ("Transferred", r"transfer|forward"),
    ("Silence timeout", r"silence|inactivity|idle"),
    (
        "Time or turn limit",
        r"max.?duration|exceeded-max|duration-limit|max.?turns|conversation_timeout",
    ),
    ("Simulator ended", r"^simulator[-_]end(?:ed)?[-_]call$"),
    ("Agent ended", r"^(?:target|assistant)[-_]end(?:ed)?[-_]call$"),
    ("Agent disconnected", r"^target[-_]disconnected$"),
    ("Session closed", r"^(?:session[-_]closed|close[-_]on[-_]disconnect)$"),
    ("Media lost", r"^provider[-_]media[-_]lost$"),
    ("Disconnected", r"^(?:participant|room|provider)[-_]disconnected$"),
    (
        "Caller hung up",
        r"customer|user|caller|persona|client|human-ended|hangup-by-user",
    ),
    ("Agent ended", r"assistant|agent|end-call"),
    (
        "Completed",
        r"complete|done|script-completed|outcome_satisfied|^closing[-_]loop$",
    ),
]


def annotate_goal_outcome(queryset: QuerySet) -> QuerySet:
    """Use the same chart outcome for aggregation and call drill-downs."""
    end_reason = Case(
        # A call the user stopped, by its outcome (a skipped scenario stored cancelled is an error there): not an error.
        When(result_outcome="cancelled", then=Value("Cancelled")),
        *[
            When(ended_reason__iregex=pattern, then=Value(label))
            for label, pattern in END_REASONS
        ],
        When(
            Q(ended_reason__isnull=True) | Q(ended_reason=""),
            then=Value(NOT_REPORTED),
        ),
        default=Value("Unrecognised"),
        output_field=TextField(),
    )
    return queryset.annotate(dashboard_disconnection=end_reason).annotate(
        dashboard_goal=Case(
            When(
                result_outcome__in=["queued", "in_progress"],
                then=F("result_outcome"),
            ),
            When(
                Q(call_metadata__harness_outcome_status__in=["escalated", "handoff"])
                | Q(dashboard_disconnection="Transferred"),
                then=Value("escalated"),
            ),
            default=F("result_outcome"),
            output_field=TextField(),
        )
    )


STAT_KEYS = ("measured", "average", "max", "p50", "p90", "p99")


def _stats_expressions(
    fields: dict[str, str], prefix: str, scope: Q | None = None
) -> dict[str, Aggregate]:
    expressions: dict[str, Aggregate] = {}
    for name, field in fields.items():
        expressions[f"{prefix}{name}_measured"] = Count(field, filter=scope)
        expressions[f"{prefix}{name}_average"] = Avg(field, filter=scope)
        expressions[f"{prefix}{name}_max"] = Max(field, filter=scope)
        for percentile in (50, 90, 99):
            expressions[f"{prefix}{name}_p{percentile}"] = PercentileCont(
                field, percentile / 100, filter=scope
            )
    return expressions


def _stats(
    values: dict[str, Any], fields: dict[str, str], prefix: str
) -> dict[str, dict[str, Any]]:
    return {
        name: {key: values[f"{prefix}{name}_{key}"] for key in STAT_KEYS}
        for name in fields
    }


def _average(values: Sequence[float]) -> float | None:
    """PostgreSQL ``avg(float8)``: a plain running sum in scan order, over N."""
    # Not sum(): Python 3.12+ compensates float sums, which PostgreSQL does not.
    total = 0.0
    for value in values:
        total += value
    return total / len(values) if values else None


def _breakdown(counts: Sequence[FacetCount], key: str, label: str, total: int) -> dict:
    """``counts`` are ``{"value", "count"}`` rows in ``ORDER BY -count, value``."""
    segments: list[dict[str, Any]] = [
        {
            "label": str(row["value"] or NOT_REPORTED),
            "count": row["count"],
            "share": round(row["count"] * 100 / total, 2) if total else 0,
        }
        for row in counts[:12]
    ]
    remainder = sum(row["count"] for row in counts[12:])
    if remainder:
        segments.append(
            {
                "label": "Other",
                "count": remainder,
                "share": round(remainder * 100 / total, 2),
            }
        )
    order = {
        "goal_outcome": GOAL_OUTCOMES,
    }.get(key)
    if order:
        by_label = {segment["label"]: segment for segment in segments}
        segments = [
            by_label.get(value, {"label": value, "count": 0, "share": 0})
            for value in order
            if value != "no_score" or value in by_label
        ]
    if key == "goal_outcome" and order:
        for segment in segments:
            if segment["label"] in order:
                segment["statuses"] = [segment["label"]]
    preferred = {"goal_outcome": "passed"}.get(key)
    if key == "goal_outcome":
        # "Passed 0%" misreads calls that ran with no pass or fail and nothing left to run.
        preferred = _unscored_headline(segments) or preferred
    headline = next(
        (segment for segment in segments if segment["label"] == preferred), None
    )
    headline = headline or (segments[0] if segments else None)
    return {
        "key": key,
        "label": label,
        "total": total,
        "segments": segments,
        "headline": headline,
    }


def _unscored_headline(segments: list[dict[str, Any]]) -> str | None:
    """No score or Cancelled (calls the user stopped), whichever is larger, when none passed, failed, errored or is
    still to run; None otherwise."""
    counts = {segment["label"]: segment["count"] for segment in segments}
    if any(counts.get(label) for label in _OUTRANK_NO_SCORE):
        return None
    label = max(("no_score", "cancelled"), key=lambda one: counts.get(one, 0))
    return label if counts.get(label) else None


def _tool_verdict(tool: dict) -> bool | None:
    """True means failed; an absent verdict remains unmeasured."""
    result = tool.get("result", tool.get("output"))
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (TypeError, ValueError):
            result = None
    result = result if isinstance(result, dict) else {}
    status = str(tool.get("status") or result.get("status") or "").lower()
    if (
        tool.get("error")
        or result.get("error")
        or tool.get("is_error") is True
        or status in {"failed", "error", "timeout"}
    ):
        return True
    if any(
        value is False
        for value in (
            tool.get("success"),
            result.get("success"),
            tool.get("ok"),
            result.get("ok"),
        )
    ):
        return True
    if (
        tool.get("success") is True
        or result.get("success") is True
        or tool.get("ok") is True
        or result.get("ok") is True
        or tool.get("is_error") is False
        or status in {"completed", "success", "succeeded"}
    ):
        return False
    return None


def _tool_verdicts(tools: Any) -> list[tuple[str, bool | None]]:
    """Each named tool call's name and verdict, so its payload can be dropped."""
    verdicts = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        name = tool.get("name") or (
            function.get("name") if isinstance(function, dict) else None
        )
        if name:
            verdicts.append((str(name), _tool_verdict(tool)))
    return verdicts


def _tool_stats(calls: Iterable[list[tuple[str, bool | None]]]) -> dict:
    counts = defaultdict(lambda: {"invocations": 0, "measured": 0, "failures": 0})
    for verdicts in calls:
        for name, verdict in verdicts:
            count = counts[name]
            count["invocations"] += 1
            if verdict is not None:
                count["measured"] += 1
                count["failures"] += int(verdict)
    rows = [
        {
            "name": name,
            **count,
            "failure_rate": (
                round(count["failures"] * 100 / count["measured"], 2)
                if count["measured"]
                else None
            ),
            "failure_label": (
                f"{round(count['failures'] * 100 / count['measured'])}% · {count['failures']}/{count['measured']}"
                if count["measured"]
                else "Not measured"
            ),
        }
        for name, count in counts.items()
    ]
    return {
        "total_invocations": sum(row["invocations"] for row in rows),
        "total_tools": len(rows),
        "volume": sorted(rows, key=lambda row: (-row["invocations"], row["name"]))[:20],
        "failures": sorted(
            rows,
            key=lambda row: (
                row["failure_rate"] is None,
                -(row["failure_rate"] or 0),
                row["name"],
            ),
        )[:20],
    }


class SeriesBounds(TypedDict):
    """The run's earliest and latest call start."""

    first: datetime | None
    last: datetime | None


def _series(
    queryset: QuerySet,
    call_rows: Sequence[DashboardCallRow],
    total: int,
    bounds: SeriesBounds,
) -> list[dict]:
    if total <= CHART_BUCKETS:
        # ORDER BY started_at NULLS LAST, id; uuids compare bytewise, as UUID does.
        rows = sorted(
            call_rows,
            key=lambda row: (
                row["started_at"] is None,
                row["started_at"] or datetime.min,
                row["id"],
            ),
        )
        return [
            {
                "label": str(index + 1),
                "calls": 1,
                "started_at": row["started_at"],
                "latency_ms": (
                    row["result_latency_ms"]
                    if row["result_latency_ms"] is not None
                    and row["result_latency_ms"] >= 0
                    else None
                ),
                "duration_ms": (
                    row["duration_seconds"] * 1000.0
                    if row["duration_seconds"] is not None
                    else None
                ),
                "llm_cents": row["llm_cost_cents"],
                "tts_cents": row["tts_cost_cents"],
                "stt_cents": row["stt_cost_cents"],
                "storage_cents": row["storage_cost_cents"],
            }
            for index, row in enumerate(rows)
        ]
    first, last = bounds["first"], bounds["last"]
    if not first or not last:
        return []
    start = first.timestamp()
    width = max((last.timestamp() - start) / (CHART_BUCKETS - 1), 1)
    rows = (
        queryset.filter(started_at__isnull=False)
        .order_by()
        .annotate(
            bucket=Floor(
                (
                    Extract("started_at", "epoch", output_field=FloatField())
                    - Value(start)
                )
                / Value(width)
            )
        )
        .values("bucket")
        .annotate(
            started_at=Min("started_at"),
            calls=Count("id"),
            latency_ms=Avg("result_latency_ms", filter=Q(result_latency_ms__gte=0)),
            duration_ms=Avg(F("duration_seconds") * 1000.0),
            llm_cents=Sum("llm_cost_cents"),
            tts_cents=Sum("tts_cost_cents"),
            stt_cents=Sum("stt_cost_cents"),
            storage_cents=Sum("storage_cost_cents"),
        )
        .order_by("bucket")
    )
    return [
        {
            "label": str(index + 1),
            **{key: value for key, value in row.items() if key != "bucket"},
        }
        for index, row in enumerate(rows)
    ]


def _tails(
    call_rows: Sequence[DashboardCallRow],
    field: Literal["duration_seconds", "result_cost_cents"],
) -> list[dict]:
    # ORDER BY field DESC, id: PostgreSQL orders uuids bytewise, as UUID.int does.
    rows = heapq.nsmallest(
        8,
        (row for row in call_rows if row[field] is not None),
        key=lambda row: (-cast(float, row[field]), row["id"]),
    )
    return [
        {
            "rank": index + 1,
            "id": str(row["id"]),
            "label": row["result_scenario"] or "Untitled scenario",
            "axis_label": f"#{index + 1} {(row['result_scenario'] or 'Untitled scenario')[:20]}",
            "value": row[field],
            "modality": row["simulation_call_type"],
            "provider": row["result_provider"],
        }
        for index, row in enumerate(rows)
    ]


def annotate_dashboard(queryset: QuerySet) -> QuerySet:
    annotated: QuerySet = (
        annotate_goal_outcome(queryset)
        .annotate(
            # Provider-reported only: the platform does not compute sentiment (v1 D1).
            dashboard_sentiment=Lower(
                Coalesce(
                    _json_text("analysis_data", "user_sentiment"),
                    _json_text(
                        "provider_call_data",
                        "retell",
                        "call_analysis",
                        "user_sentiment",
                    ),
                )
            ),
            dashboard_success_raw=Lower(
                Coalesce(
                    _json_text("analysis_data", "call_successful"),
                    _json_text(
                        "provider_call_data",
                        "retell",
                        "call_analysis",
                        "call_successful",
                    ),
                    _json_text("analysis_data", "successEvaluation"),
                )
            ),
        )
        .annotate(
            dashboard_provider_success=Case(
                When(
                    dashboard_success_raw__in=["true", "false"],
                    then=F("dashboard_success_raw"),
                ),
                default=None,
                output_field=TextField(),
            ),
            dashboard_csat=F("result_csat"),
        )
    )
    return annotated


class DashboardCallRow(TypedDict):
    """One call as the dashboard reads it; ``None`` where the call has no value."""

    id: UUID
    started_at: datetime | None
    result_turn_count: float | None
    result_outcome: str
    result_eval_outcome: str
    dashboard_goal: str | None
    dashboard_disconnection: str
    dashboard_provider_success: str | None
    dashboard_sentiment: str | None
    dashboard_csat: float | None
    result_latency_ms: float | None
    duration_seconds: int | None
    result_cost_cents: float | None
    llm_cost_cents: int | None
    tts_cost_cents: int | None
    stt_cost_cents: int | None
    storage_cost_cents: float | None
    result_scenario: str | None
    simulation_call_type: str | None
    result_provider: str
    status: str | None
    surface_measurement_status: str | None
    result_harness_passed: bool
    result_harness_failed: bool
    result_verdict_withheld: bool
    result_withheld_unmeasured: bool
    # (name, verdict) per named tool call; the call payloads are not kept.
    tool_calls: list[tuple[str, bool | None]]


def dashboard_call_rows(*, queryset: QuerySet) -> list[DashboardCallRow]:
    """Read each call once: its outcome, breakdown and series scalars, and
    the name and verdict of each recorded tool call."""
    from simulate.services.run_results_v3_scoring import (
        HARNESS_FAILED,
        HARNESS_PASSED,
        WITHHELD_UNMEASURED_HARNESS_STATUSES,
    )

    rows = (
        annotate_dashboard(queryset)
        .order_by()
        .annotate(
            # Project only tool evidence, never full transcripts/provider payloads.
            recorded_tools=Func(
                F("provider_call_data"),
                Value("$.*.tool_calls[*]"),
                function="jsonb_path_query_array",
                output_field=JSONField(),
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
        )
        .values(
            "id",
            "started_at",
            "result_turn_count",
            "result_outcome",
            "result_eval_outcome",
            *BREAKDOWN_FIELDS,
            "dashboard_csat",
            "result_latency_ms",
            "duration_seconds",
            "result_cost_cents",
            "llm_cost_cents",
            "tts_cost_cents",
            "stt_cost_cents",
            "storage_cost_cents",
            "result_scenario",
            "simulation_call_type",
            "result_provider",
            "status",
            "surface_measurement_status",
            "result_harness_passed",
            "result_harness_failed",
            "result_verdict_withheld",
            "result_withheld_unmeasured",
            "recorded_tools",
        )
        .iterator(chunk_size=2000)
    )
    call_rows = []
    for row in rows:
        row["tool_calls"] = _tool_verdicts(row.pop("recorded_tools"))
        call_rows.append(cast(DashboardCallRow, row))
    return call_rows


def build_run_dashboard(
    queryset: QuerySet,
    summary: dict,
    evaluations: list,
    risk: list,
    comparison: dict | None = None,
    trials: Mapping[str, Any] | None = None,
    *,
    call_rows: Sequence[DashboardCallRow],
) -> dict[str, Any]:
    """``call_rows`` must be the complete ``dashboard_call_rows()`` result for
    ``queryset``. The SQL aggregates run after it, so row-derived counts and
    averages describe those rows, while SQL totals may include later calls on a
    live run."""
    total = summary["total"]
    # Charts built from the rows take their totals from the same rows.
    row_total = len(call_rows)
    queryset = annotate_dashboard(queryset)
    voice_scope = Q(simulation_call_type="voice")
    latency_scope = Q(result_latency_ms__gte=0)
    script_completed = Q(
        call_metadata__hosted_harness_receipt__call__script_completed=True
    ) | Q(call_metadata__hosted_harness_receipt__call__script_completed=False)
    duration_fields = {
        "duration_seconds": "duration_seconds",
        "tokens": "result_tokens",
        "cost_cents": "result_cost_cents",
        "turns": "result_turn_count",
    }
    # Time to first word is not emitted by any runner today, so it is listed as
    # unavailable instead of shown as an always-empty row.
    slos = {
        "model": "LLM response",
        "voice": "Text-to-speech",
        "transcriber": "Speech recognition",
    }
    cost_fields = {
        "llm": "llm_cost_cents",
        "tts": "tts_cost_cents",
        "stt": "stt_cost_cents",
        "storage": "storage_cost_cents",
    }
    # Every scalar the dashboard reads, in one scan; scopes are FILTER clauses.
    values = queryset.annotate(
        **{
            f"slo_{key}": Coalesce(
                _safe_json_float("customer_latency_metrics", "systemMetrics", key),
                _safe_json_float("customer_latency_metrics", key),
            )
            for key in slos
        }
    ).aggregate(
        voice_calls=Count("id", filter=voice_scope),
        cost_passed=Count(
            "id", filter=Q(result_cost_cents__isnull=False, result_outcome="passed")
        ),
        connected=Count("id", filter=CONNECTED),
        drop_off_measured=Count(
            "id", filter=script_completed & Q(result_outcome__in=["passed", "failed"])
        ),
        drop_off=Count(
            "id",
            filter=Q(
                call_metadata__hosted_harness_receipt__call__script_completed=False,
                dashboard_disconnection__in=["Caller hung up", "Simulator ended"],
                result_outcome="failed",
            ),
        ),
        wpm=Avg("bot_wpm", filter=voice_scope),
        wpm_measured=Count("bot_wpm", filter=voice_scope),
        stop=Avg("avg_stop_time_after_interruption_ms", filter=voice_scope),
        stop_measured=Count("avg_stop_time_after_interruption_ms", filter=voice_scope),
        talk=Avg(
            Case(
                When(
                    talk_ratio__gte=0,
                    then=100.0 * F("talk_ratio") / (1.0 + F("talk_ratio")),
                ),
                output_field=FloatField(),
            ),
            filter=voice_scope,
        ),
        talk_measured=Count("talk_ratio", filter=voice_scope & Q(talk_ratio__gte=0)),
        interruptions=Sum("user_interruption_count", filter=voice_scope),
        interruptions_measured=Count("user_interruption_count", filter=voice_scope),
        **_stats_expressions(duration_fields, "stats_"),
        **_stats_expressions({key: f"slo_{key}" for key in slos}, "slo_", voice_scope),
        latency_measured=Count("id", filter=latency_scope),
        latency_average=Avg("result_latency_ms", filter=latency_scope),
        latency_max=Max("result_latency_ms", filter=latency_scope),
        **{
            f"latency_p{p}": PercentileCont(
                "result_latency_ms", p / 100, filter=latency_scope
            )
            for p in range(101)
        },
        **{
            f"duration_curve_p{p}": PercentileCont("duration_seconds", p / 100)
            for p in range(101)
        },
        **{f"cost_{key}": Sum(field) for key, field in cost_fields.items()},
        series_first=Min("started_at"),
        series_last=Max("started_at"),
    )
    # A run is one modality in practice; a mixed run counts as voice.
    noun = "chat" if total and not values["voice_calls"] else "call"
    metrics = []

    def metric(
        key, label, value, unit="number", measured=None, note="", no_score=False
    ):
        metrics.append(
            {
                "key": key,
                "label": label,
                "value": value,
                "unit": unit,
                "measured": measured,
                "total": total,
                "note": note,
                "no_score": no_score,
            }
        )

    is_voice = noun == "call"
    outcomes = summary["outcomes"]
    metric(
        "pass_rate",
        f"{noun.capitalize()}s passed",
        summary["pass_rate"],
        "percent",
        summary["measured"],
        # pass^1's range belongs to the run header: this rate pools trials, so
        # the range need not bracket it.
        f"Passed every eval, out of {noun}s that passed or failed. An errored"
        f" {noun} counts as failed, except an environment error on its linked"
        " hosted run, which is excluded."
        + (
            f" {outcomes['no_score']} with no score are excluded too."
            if outcomes["no_score"]
            else ""
        ),
        # Nothing was scored and some calls ran with no pass or fail: no score, which is not missing data.
        no_score=summary["pass_rate"] is None and bool(outcomes["no_score"]),
    )
    if trials is not None:
        # The run's trial reliability, as its header reads it; distinct from the calls rate above, which the runs
        # list shows as the run's pass rate. Labelled as reliability so it never reads as a second pass rate.
        left_out = (
            trials["trials_inconclusive"] + trials["trials_excluded_not_comparable"]
        )
        metric(
            "trial_pass",
            "Reliability (errors excluded)",
            trials["trial_pass_rate"],
            "percent",
            trials["trials_evaluated"],
            "Passed, out of trials that passed or failed."
            + (
                f" {trials['trials_inconclusive']} inconclusive or errored by"
                " something other than the agent, and"
                f" {trials['trials_excluded_not_comparable']} not started from the seeded records are left out."
                if left_out
                else ""
            ),
            no_score=trials["trial_pass_rate"] is None and bool(outcomes["no_score"]),
        )
    metric("total", f"Total {noun}s", total, measured=total)
    metric(
        "ran_cleanly",
        f"{noun.capitalize()}s ran cleanly",
        round((total - outcomes["error"]) * 100 / total, 2) if total else None,
        "percent",
        total,
        f"{noun.capitalize()}s that did not error",
    )
    metric(
        "connected_rate",
        f"{noun.capitalize()}s connected (%)",
        round(values["connected"] * 100 / total, 2) if total else None,
        "percent",
        total,
        f"{noun.capitalize()}s with recorded conversation evidence",
    )
    metric(
        "drop_off",
        "Drop-off",
        (
            round(values["drop_off"] * 100 / values["drop_off_measured"], 2)
            if values["drop_off_measured"]
            else None
        ),
        "percent",
        values["drop_off_measured"],
        "Caller ended before script completion and failed evaluation; "
        "calls without completion evidence are unmeasured",
    )
    # Averaged from the rows they count, so a live run never averages unread calls.
    csat_scores = [
        row["dashboard_csat"] for row in call_rows if row["dashboard_csat"] is not None
    ]
    metric(
        "csat",
        "Avg CSAT (0–10)",
        _average(csat_scores),
        measured=len(csat_scores),
        note="Scorer CSAT on a 0–10 scale; a provider success flag is never counted",
    )
    metric(
        "agent_latency",
        "Agent latency" if is_voice else "Agent response time",
        summary["latency"]["average"],
        "ms",
        summary["latency"]["measured"],
    )
    if is_voice:
        metric(
            "wpm",
            "Agent WPM",
            values["wpm"],
            measured=values["wpm_measured"],
        )
        metric(
            "stop",
            "Agent stop latency",
            values["stop"],
            "ms",
            values["stop_measured"],
        )
        metric(
            "talk",
            "Agent share of talk time",
            values["talk"],
            "percent",
            values["talk_measured"],
            "Agent speaking time ÷ (agent + caller) speaking time, averaged over calls",
        )
    metric(
        "duration",
        f"Avg {noun} duration",
        summary["duration"]["average"],
        "seconds",
        summary["duration"]["measured"],
    )
    turn_counts = [
        row["result_turn_count"]
        for row in call_rows
        if row["result_turn_count"] is not None
    ]
    metric(
        "turns",
        f"Avg turns/{noun}",
        _average(turn_counts),
        measured=len(turn_counts),
    )
    duration_stats = _stats(values, duration_fields, "stats_")
    metric(
        "duration_p90",
        f"{noun.capitalize()} duration p90",
        (
            duration_stats["duration_seconds"]["p90"] * 1000
            if duration_stats["duration_seconds"]["p90"] is not None
            else None
        ),
        "ms",
        duration_stats["duration_seconds"]["measured"],
        "End-to-end task wall-clock time",
    )
    cost = summary["cost_cents"]
    metric(
        "cost_per_pass",
        "Cost / pass",
        (
            cost["total_value"] / values["cost_passed"]
            if values["cost_passed"] and cost["total_value"] is not None
            else None
        ),
        "cents",
        cost["measured"],
        (
            "Target-agent provider cost divided by passing calls among calls that reported cost; "
            f"{cost['measured']} of {total} reported"
        ),
    )
    metric("total_cost", "Total cost", cost["total_value"], "cents", cost["measured"])

    slo_stats = _stats(values, slos, "slo_")
    latency = {
        key: values[f"latency_{key}"]
        for key in ("measured", "average", "max", *(f"p{p}" for p in range(101)))
    }
    # Call length under the earlier keys, for frontend builds that still read them.
    duration_curve = {f"p{p}": values[f"duration_curve_p{p}"] for p in range(101)}
    costs = {key: values[f"cost_{key}"] for key in cost_fields}
    component_total = sum(value or 0 for value in costs.values())
    eval_errored = sum(row["errored"] for row in evaluations)
    ran_cleanly = total - outcomes["error"]
    run_health = {
        "show_banner": bool(
            total
            and (
                ran_cleanly * 100 < total * 99
                or values["connected"] * 100 < total * 99
                or outcomes["inconclusive"]
                or eval_errored
            )
        ),
        "attempted": total,
        "ran_cleanly": ran_cleanly,
        "connected": values["connected"],
        "errored": outcomes["error"],
        "not_evaluated": outcomes["inconclusive"],
        "eval_errors": eval_errored,
    }
    breakdown_counts = _value_facets(
        call_rows, {field: field for field in BREAKDOWN_FIELDS}
    )
    reported = {
        field
        for field in ("dashboard_provider_success", "dashboard_sentiment")
        if any(item["value"] is not None for item in breakdown_counts[field])
    }
    return {
        "run_health": run_health,
        "comparison": comparison
        or {
            "available": False,
            "previous_execution_id": None,
            "shared_scenarios": 0,
            "newly_passing": [],
            "newly_failing": [],
        },
        "csat": csat_distribution(call_rows, row_total),
        "agent_response_time": response_time_distribution(
            call_rows, row_total, voice=is_voice
        ),
        "pipeline_cost": [
            {
                "key": key,
                "label": label,
                "total_cents": costs[key],
                "share": (
                    round(costs[key] * 100 / component_total, 2)
                    if costs[key] is not None and component_total
                    else None
                ),
            }
            for key, label in [
                ("llm", "LLM"),
                ("tts", "TTS"),
                ("stt", "STT"),
                ("storage", "Storage"),
            ]
        ],
        "evaluation_summary": {
            "graders": len(evaluations),
            # Call level: a call passes only when every eval that ran on it passed.
            "passed": outcomes["passed"],
            "measured": summary["measured"],
            "pass_rate": summary["pass_rate"],
            "errored_checks": eval_errored,
        },
        "use_case_risk": [
            {
                "scenario": row["scenario"],
                "queued": row["outcomes"]["queued"],
                "in_progress": row["outcomes"]["in_progress"],
                "passed": row["outcomes"]["passed"],
                "failed": row["outcomes"]["failed"],
                "error": row["outcomes"]["error"],
                "cancelled": row["outcomes"]["cancelled"],
                "inconclusive": row["outcomes"]["inconclusive"],
                "no_score": row["outcomes"]["no_score"],
            }
            for row in risk[:7]
        ],
        "goal_count": len(risk),
        "metrics": metrics,
        "breakdowns": [
            _breakdown(
                breakdown_counts["dashboard_goal"],
                "goal_outcome",
                "Goal outcome breakdown",
                row_total,
            ),
            _breakdown(
                breakdown_counts["dashboard_disconnection"],
                "disconnection",
                "How calls ended" if is_voice else "How chats ended",
                row_total,
            ),
            # Provider-only verdicts appear only when some call reports them.
            *[
                _breakdown(breakdown_counts[field], key, label, row_total)
                for field, key, label in [
                    (
                        "dashboard_provider_success",
                        "provider_success",
                        "Provider's own success flag",
                    ),
                    ("dashboard_sentiment", "sentiment", "Provider sentiment"),
                ]
                if field in reported
            ],
        ],
        "voice_slos": [
            {"key": key, "label": label, **slo_stats[key]}
            for key, label in slos.items()
        ],
        "interruptions": {
            "total": values["interruptions"],
            "measured": values["interruptions_measured"],
            "average": (
                values["interruptions"] / values["interruptions_measured"]
                if values["interruptions_measured"]
                else None
            ),
        },
        "series": _series(
            queryset,
            call_rows,
            row_total,
            SeriesBounds(first=values["series_first"], last=values["series_last"]),
        ),
        "series_mode": "calls" if row_total <= CHART_BUCKETS else "time_buckets",
        "series_limit": CHART_BUCKETS,
        "agent_latency_percentiles": [
            {"percentile": p, "value": latency[f"p{p}"]} for p in range(101)
        ],
        "latency_percentiles": [
            {
                "percentile": p,
                "value": (
                    duration_curve[f"p{p}"] * 1000
                    if duration_curve[f"p{p}"] is not None
                    else None
                ),
            }
            for p in range(101)
        ],
        "distributions": [
            {
                "key": "latency_ms",
                **{
                    key: latency[key]
                    for key in ("measured", "average", "max", "p50", "p90", "p99")
                },
            },
            *[{"key": key, **stats} for key, stats in duration_stats.items()],
            {
                "key": "end_to_end_ms",
                **{
                    key: value if key == "measured" or value is None else value * 1000
                    for key, value in duration_stats["duration_seconds"].items()
                },
            },
        ],
        "tools": _tool_stats(row["tool_calls"] for row in call_rows),
        "slowest_tasks": _tails(call_rows, "duration_seconds"),
        "most_expensive_tasks": _tails(call_rows, "result_cost_cents"),
        "unavailable_features": [
            {
                "key": "failure_attribution",
                "reason": "Error Feed failure domains and retry policies are not recorded on simulation calls.",
            },
            {
                "key": "critical_failures",
                "reason": "Error Feed criticality and release-blocker classifications are not recorded on simulation calls.",
            },
            {
                "key": "asr_word_error_rate",
                "reason": "No reference transcription or word-error measurements are recorded.",
            },
            {
                "key": "ttfw",
                "reason": "Time-to-first-word telemetry is not emitted by any runner yet.",
            },
            {
                "key": "transport_cost",
                "reason": "No distinct transport cost component is recorded; storage cost is shown separately.",
            },
        ],
    }
