"""Database queries for the v3 simulation run-results surface."""

from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, TypedDict, TypeGuard, cast

from django.core.cache import cache
from django.db import connections, router
from django.db.models import (
    Avg,
    BooleanField,
    Case,
    CharField,
    Count,
    Exists,
    Expression,
    F,
    FloatField,
    Func,
    IntegerField,
    JSONField,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    TextChoices,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import (
    DataContains,
    HasKey,
    KeyTextTransform,
    KeyTransform,
)
from django.db.models.functions import (
    Cast,
    Coalesce,
    Greatest,
    Least,
    Lower,
    NullIf,
    Trim,
)
from django.db.models.lookups import (
    Exact,
    GreaterThan,
    GreaterThanOrEqual,
    In,
    IsNull,
    LessThan,
    LessThanOrEqual,
)
from django.db.models.sql.datastructures import BaseTable

from model_hub.models.develop_dataset import Cell
from simulate.models import (
    CallExecution,
    HarnessSuiteMember,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.models.hosted_harness import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
)
from simulate.selectors.runs import user_executions
from simulate.services.call_provider import call_agent_provider_expression
from simulate.services.harness_eval_suggestions import is_required
from simulate.services.harness_scenarios import GROUP_BY as SCENARIO_GROUP_BY
from simulate.services.harness_scenarios import (
    NO_CALL_ACTOR,
    SIMULATED_USER_ONLY,
    level_label,
)
from simulate.services.hosted_harness_ingestion import (
    UNVERIFIED_KEY,
    graded_sub_goals,
    withheld_sub_goals,
)
from simulate.services.run_call_match import ENUM_FILTERS, TEXT_FILTERS
from simulate.services.run_reliability_v3 import (
    NOT_COMPARABLE,
    build_reliability,
    run_ended,
    trial_outcomes,
    trial_pass_from,
)
from simulate.services.run_results_v3 import OUTCOME_LABELS, build_evaluation_catalog
from simulate.services.run_results_v3_expressions import (
    LABEL_SPACE_CLASS,
    NormalizedEvalNumber,
    PercentileCont,
    _json_text,
    _safe_json_float,
    project_annotation,
)
from simulate.services.run_results_v3_scoring import (
    CANCELLED_CALL_STATUSES,
    DECIDED_HARNESS_STATUSES,
    DIAGNOSTIC_HARNESS_NAME_PREFIXES,
    ERRORED_CALL_STATUSES,
    ERRORED_EVAL_STATUSES,
    HARNESS_ERROR,
    HARNESS_FAILED,
    HARNESS_INCONCLUSIVE,
    HARNESS_NO_SCORE,
    HARNESS_PASSED,
    IN_PROGRESS_CALL_STATUSES,
    NATIVE_FAILED,
    NATIVE_PASSED,
    QUEUED_CALL_STATUSES,
    SKIPPED_EVAL_STATUSES,
    SKIPPED_HARNESS_STATUSES,
    UNMEASURED_EVAL_STATUSES,
    EvalScoringSpec,
    LiveEval,
    LiveEvals,
    judged_by_required_evals,
    live_eval_specs,
    live_eval_specs_by_run_test,
    required_eval_rule_on,
    resolve_eval_scoring_spec,
    score_tokens,
)
from simulate.types import (
    WORKER_SUBJECT_PREFIX,
    CallActorDelivery,
    CallActorFacetValue,
)
from simulate.utils.processing_outcomes import (
    CONCURRENCY_LIMIT_REGEX_PATTERN,
    HARNESS_VERDICT_WITHHELD_KEY,
    REASON_INPUT_MISSING,
)

# Positive match only; never negate directly over JSONB without boolean coercion.
_SILENT_AGENT_SKIP = Q(**{f"call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True})

logger = logging.getLogger(__name__)

OUTCOMES = tuple(OUTCOME_LABELS)


class RunTrialScope(TextChoices):
    FINISHED = "finished", "Finished"


TRIAL_SCOPES = tuple(RunTrialScope.values)
_STOP_CANCEL_FAILURE_CODES = ("user_canceled", "ttl_exceeded")
_COMPLETED_UNSCORABLE_DOMAINS = ("grading", "artifact")


_CLASSIC_FINISHED_CALL_STATUSES = (
    CallExecution.CallStatus.COMPLETED,
    CallExecution.CallStatus.FAILED,
)


class _JsonbTypeof(Func):
    function = "jsonb_typeof"
    output_field = TextField()


def _finished_call_ids_for_job(job: HostedHarnessJob) -> set[Any]:
    from simulate.services.hosted_harness import current_receipt_filter

    empty_text = Value("", output_field=TextField())
    receipt_status = Coalesce(
        Lower(Trim(F("status"))), empty_text, output_field=TextField()
    )
    failure_code = Coalesce(
        Lower(Trim(KeyTextTransform("code", KeyTransform("failure", "body")))),
        empty_text,
        output_field=TextField(),
    )
    failure_domain = Coalesce(
        Lower(Trim(KeyTextTransform("domain", KeyTransform("failure", "body")))),
        empty_text,
        output_field=TextField(),
    )
    call_type = Coalesce(
        _JsonbTypeof(KeyTransform("call", "body")),
        empty_text,
        output_field=TextField(),
    )
    is_completed_unscorable_error = (
        Q(_receipt_domain__in=_COMPLETED_UNSCORABLE_DOMAINS)
        & Q(_receipt_call_type="object")
        & ~Q(body__call={})
    )
    is_finished_error = (
        Q(_receipt_status="errored")
        & ~Q(_receipt_code__in=_STOP_CANCEL_FAILURE_CODES)
        & (Q(_receipt_domain="agent") | is_completed_unscorable_error)
    )
    is_finished_non_error = ~Q(_receipt_status__in=("skipped", "errored"))
    rows: Any = (
        HostedHarnessReceipt.no_workspace_objects.filter(current_receipt_filter(job))
        .annotate(
            _receipt_status=receipt_status,
            _receipt_code=failure_code,
            _receipt_domain=failure_domain,
            _receipt_call_type=call_type,
        )
        .annotate(
            _is_finished=Case(
                When(is_finished_non_error | is_finished_error, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .order_by("attempt_number", "created_at", "id")
        .values_list(
            "execution_id",
            "scenario_id",
            "execution__call_execution_id",
            "scenario__call_execution_id",
            "_is_finished",
        )
    )
    by_execution: dict[Any, tuple[Any, bool]] = {}
    by_scenario: dict[Any, tuple[Any, bool]] = {}
    for (
        execution_id,
        scenario_id,
        execution_call_id,
        scenario_call_id,
        is_finished,
    ) in rows:
        call_id = execution_call_id or scenario_call_id
        if execution_id is not None:
            by_execution[execution_id] = (call_id, bool(is_finished))
        elif scenario_id is not None:
            by_scenario[scenario_id] = (scenario_call_id, bool(is_finished))

    finished_call_ids = {
        call_id
        for call_id, is_finished in by_execution.values()
        if call_id is not None and is_finished
    }
    execution_call_ids = {
        call_id for call_id, _ in by_execution.values() if call_id is not None
    }
    for call_id, is_finished in by_scenario.values():
        if call_id is not None and call_id not in execution_call_ids and is_finished:
            finished_call_ids.add(call_id)
    return finished_call_ids


def filter_finished_trial_calls(queryset: QuerySet) -> QuerySet:
    """Restrict call rows to authoritative finished trials (receipt-backed on hosted runs)."""
    execution_ids = list(
        queryset.order_by().values_list("test_execution_id", flat=True).distinct()
    )
    if not execution_ids:
        return queryset.none()

    jobs = list(
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id__in=execution_ids, deleted=False
        )
    )
    if not jobs:
        return queryset.filter(status__in=_CLASSIC_FINISHED_CALL_STATUSES)

    condition = Q(pk__in=[])
    hosted_execution_ids = set()
    for job in jobs:
        hosted_execution_ids.add(job.test_execution_id)
        finished_call_ids = _finished_call_ids_for_job(job)
        if finished_call_ids:
            condition |= Q(
                test_execution_id=job.test_execution_id,
                pk__in=finished_call_ids,
            )

    non_hosted_execution_ids = [
        exec_id for exec_id in execution_ids if exec_id not in hosted_execution_ids
    ]
    if non_hosted_execution_ids:
        condition |= Q(
            test_execution_id__in=non_hosted_execution_ids,
            status__in=_CLASSIC_FINISHED_CALL_STATUSES,
        )
    return queryset.filter(condition)


# Outcomes that judge the agent. Errored and inconclusive calls never ran to a verdict,
# so they are reported as run health rather than counted against the agent.
EVALUATED_OUTCOMES = ("passed", "failed")
# Fewer evaluated calls than this and a slice's pass rate is too noisy to rank.
MIN_RANKED_SLICE = 3
# The Scenarios tab's axes, plus the run's own outcome.
GROUP_FIELDS = {
    **{axis: f"result_{axis}" for axis in SCENARIO_GROUP_BY},
    "status": "result_outcome",
}
UNGROUPED = "Ungrouped"
# The facets a run's call-value rows count.
ROW_FACETS = {"goal": "result_goal", "status": "result_outcome", **ENUM_FILTERS}
LIST_AXES = frozenset({"sub_goal"})
# The ``ordering`` values a run's calls sort by, and the field each one orders on.
ORDERING_FIELDS = {
    "started_at": "started_at",
    "duration_seconds": "duration_seconds",
    "latency_ms": "result_latency_ms",
    "turn_count": "result_turn_count",
    "tokens": "result_tokens",
    "cost_cents": "result_cost_cents",
    "scenario": "scenario__name",
    "goal": "result_goal",
    "outcome": "result_outcome",
}
READ_ONCE_JSON_COLUMNS = frozenset({"call_metadata", "eval_outputs"})


class _RunCallsTable(BaseTable):
    def __init__(self, table_name, alias, execution_ids):
        super().__init__(table_name, alias)
        self.execution_ids = tuple(str(execution_id) for execution_id in execution_ids)

    def as_sql(self, compiler, connection):
        quote = connection.ops.quote_name
        columns = ", ".join(
            (
                f"jsonb_path_query_first({quote(column)}, '$') AS {quote(column)}"
                if column in READ_ONCE_JSON_COLUMNS
                else quote(column)
            )
            for column in (
                field.column for field in CallExecution._meta.concrete_fields
            )
        )
        placeholders = ", ".join(["%s"] * len(self.execution_ids))
        sql = (
            f"(SELECT {columns} FROM {quote(self.table_name)} "
            f"WHERE {quote('test_execution_id')} IN ({placeholders}) OFFSET 0) "
            f"{compiler.quote_name_unless_alias(self.table_alias)}"
        )
        return sql, list(self.execution_ids)

    def relabeled_clone(self, change_map):
        return self.__class__(
            self.table_name,
            change_map.get(self.table_alias, self.table_alias),
            self.execution_ids,
        )

    @property
    def identity(self):
        return (*super().identity, self.execution_ids)


def _read_large_json_once(queryset: QuerySet, execution_ids: list[Any]) -> QuerySet:
    if not execution_ids:
        return queryset
    query = queryset.query
    alias = query.base_table
    query.alias_map[alias] = _RunCallsTable(
        query.alias_map[alias].table_name, alias, execution_ids
    )
    return queryset


def _authored_level(field: str):
    """One authored-scenario value for grouping, read from its JSON document."""
    head, _, tail = field.partition(".")
    return KeyTextTransform(tail, head)


def _member_level(field: str, *, text: bool = True):
    """The same value read from a suite member's ``content`` document."""
    head, _, tail = field.partition(".")
    transform = KeyTextTransform if text else KeyTransform
    if not tail:
        return transform(head, "content")
    return transform(tail, KeyTransform(head, "content"))


def _member_first(
    member: QuerySet | None,
    member_value: Any,
    authored: QuerySet,
    output_field: Any,
    *,
    empty: Any = None,
) -> tuple[Any, ...]:
    """A pinned run's suite member value, else the authored scenario's.

    The member is authoritative: when a pinned run has one, a value it lacks reads
    empty rather than the identity row's newer one. Without pinned runs the member read
    is left out, so the query is unchanged.
    """

    def first(rows: QuerySet) -> Any:
        value = Subquery(rows[:1], output_field=output_field)
        return NullIf(value, empty) if empty is not None else value

    if member is None:
        return (first(authored),)
    return (
        first(member.values(level=member_value)),
        Case(When(~Exists(member), then=first(authored)), output_field=output_field),
    )


def _member_json(field: str):
    """A member ``content`` value as JSON, NULL when it is absent or JSON null."""
    return Case(
        When(
            ~Q(IsNull(_member_level(field), True)),
            then=_member_level(field, text=False),
        ),
        output_field=JSONField(),
    )


def _member_scenario_key():
    """The call's scenario key, else its linked scenario's: the scan's rule too."""
    linked = (
        HostedHarnessScenario.all_objects.filter(
            call_execution_id=OuterRef(OuterRef("pk"))
        )
        .order_by("-created_at")
        .values("scenario_key")[:1]
    )
    return Coalesce(
        NullIf(
            KeyTextTransform("harness_scenario_key", OuterRef("call_metadata")),
            Value(""),
        ),
        Subquery(linked, output_field=CharField()),
        output_field=CharField(),
    )


def _group_q(group_by: str, key: str) -> Q:
    field = GROUP_FIELDS[group_by]
    if group_by not in LIST_AXES:
        return Q(**{field: key})
    if key == UNGROUPED:
        return Q(**{field: []})
    return Q(**{f"{field}__contains": [key]})


def _group_keys(group_by: str, value: Any) -> list[str]:
    if group_by not in LIST_AXES:
        return [str(value)]
    held = value if isinstance(value, list) else []
    keys = [str(one).strip() for one in held if str(one or "").strip()]
    return list(dict.fromkeys(keys)) or [UNGROUPED]


def _json_value(field: str | Expression, *keys: str):
    expression = F(field) if isinstance(field, str) else field
    for key in keys:
        expression = KeyTransform(key, expression)
    return expression


# The rows show the authored scenario's sub-goals when the call carries none of
# its own (see ``build_call_rows``), so the filter and facets read the same way.
_NO_RESULT_SUB_GOALS = (
    Q(call_metadata__hosted_harness_receipt__sub_goals__isnull=True)
    | Q(call_metadata__hosted_harness_receipt__sub_goals=[])
) & (Q(call_metadata__sub_goals__isnull=True) | Q(call_metadata__sub_goals=[]))


def _member_sub_goals() -> Subquery:
    """The sub-goals of a call's scenario in the suite version its run was pinned to.

    Self-contained, so it also works on unannotated call querysets. NULL when the call
    has no member; an empty list when its member lists none.
    """
    pinned_suite = (
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=OuterRef(OuterRef("test_execution_id")),
            suite_version__isnull=False,
        )
        .order_by("-created_at")
        .values("suite_version_id")[:1]
    )
    member = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id=Subquery(pinned_suite),
        scenario_key=_member_scenario_key(),
    ).values(
        level=Coalesce(
            _member_json("sub_goals"),
            Value([], output_field=JSONField()),
            output_field=JSONField(),
        )
    )[:1]
    return Subquery(member, output_field=JSONField())


def _authored_sub_goal_q(value: Any, *, pinned: bool = False) -> Q:
    """Match a call whose linked scenario lists ``value`` as a sub-goal.

    A trial's source scenario wins over a registration, as in the rows. With pinned
    runs in view, the pinned suite's member wins over both.
    """
    execution = "hosted_harness_execution__source_scenario__sub_goals"
    registration = "hosted_registration__sub_goals"
    authored = (
        Q(**{f"{execution}__contains": [value]})
        | Q(**{f"{execution}__contains": [{"name": value}]})
        | (
            Q(hosted_harness_execution__isnull=True)
            & (
                Q(**{f"{registration}__contains": [value]})
                | Q(**{f"{registration}__contains": [{"name": value}]})
            )
        )
    )
    if not pinned:
        return authored
    member = _member_sub_goals()
    return (
        Q(DataContains(member, Value([value], output_field=JSONField())))
        | Q(DataContains(member, Value([{"name": value}], output_field=JSONField())))
        | (Q(IsNull(member, True)) & authored)
    )


def _authored_sub_goals_expression(*, pinned: bool = False):
    empty = Value([], output_field=JSONField())
    return Coalesce(
        *([_member_sub_goals()] if pinned else []),
        NullIf(F("hosted_harness_execution__source_scenario__sub_goals"), empty),
        NullIf(F("hosted_registration__sub_goals"), empty),
        output_field=JSONField(),
    )


def _eval_verdict_q(eval_ids: set[str], values: list[Any]) -> Q:
    verdict = Q(pk__in=[])
    for eval_id in eval_ids:
        output = Lower(Trim(_json_text("eval_outputs", eval_id, "output")))
        verdict |= Q(
            In(output, [str(value).lower() for value in values])
        ) & _eval_measured_q(eval_id)
    return verdict


def _eval_measured_q(eval_id: str, field: str | Expression = "eval_outputs") -> Q:
    status = Coalesce(
        _json_text(field, eval_id, "status"),
        Value(""),
        output_field=TextField(),
    )
    return Q(HasKey(_json_value(field), eval_id)) & ~Q(
        In(Lower(Trim(status)), list(UNMEASURED_EVAL_STATUSES))
    )


def _eval_status_q(eval_id: str, statuses: Collection[str]) -> Q:
    status = Coalesce(
        _json_text("eval_outputs", eval_id, "status"),
        Value(""),
        output_field=TextField(),
    )
    return Q(eval_outputs__has_key=eval_id) & Q(In(Lower(Trim(status)), list(statuses)))


def _eval_errored_q(eval_id: str) -> Q:
    return _eval_status_q(eval_id, ERRORED_EVAL_STATUSES)


def _eval_skipped_q(eval_id: str) -> Q:
    return _eval_status_q(eval_id, SKIPPED_EVAL_STATUSES)


def _eval_input_missing_q(eval_id: str) -> Q:
    return Q(eval_outputs__has_key=eval_id) & Q(
        Exact(_json_text("eval_outputs", eval_id, "reason_code"), REASON_INPUT_MISSING)
    )


def _choice_array_matches(
    eval_id: str, label: str, *, nested: bool, field: str | Expression = "eval_outputs"
) -> Q:
    keys = (eval_id, "output", "choices") if nested else (eval_id, "output")
    pattern = f"^{LABEL_SPACE_CLASS}*{re.escape(label)}{LABEL_SPACE_CLASS}*$"
    path = f'$[*] ? (@ like_regex {json.dumps(pattern)} flag "i")'
    return Q(
        Func(
            _json_value(field, *keys),
            Value(path),
            function="jsonb_path_exists",
            template="%(function)s(%(expressions)s::jsonpath)",
            output_field=BooleanField(),
        )
    )


# Twin: ``_EvalScore`` in run_results_v3_scan; change both. Guarded by
# test_every_stored_entry_shape_scores_like_the_sql_read_model.
def _expanded_eval_score(
    eval_id: str,
    spec: EvalScoringSpec | None = None,
    field: str | Expression = "eval_outputs",
):
    output = _json_value(field, eval_id, "output")
    raw_text = Coalesce(
        *(
            KeyTextTransform(key, output)
            for key in ("score", "result", "output", "choice", "value")
        ),
        KeyTextTransform("output", _json_value(field, eval_id)),
        output_field=TextField(),
    )
    normalized = Lower(Trim(raw_text))
    numeric_score = NormalizedEvalNumber(
        normalized, pass_fail=spec is not None and spec.output_type == "pass_fail"
    )
    choice_scores = (
        spec.choice_scores
        if spec is not None and spec.output_type == "deterministic"
        else {}
    )
    choice_cases = [
        When(
            Q(
                Exact(
                    Lower(Trim(_json_text(field, eval_id, "output"))),
                    Value(label),
                )
            )
            | (
                Q(
                    Exact(
                        Lower(Trim(_json_text(field, eval_id, "output", "choice"))),
                        Value(label),
                    )
                )
                & ~Q(HasKey(output, "choices"))
            ),
            then=Value(min(max(float(score), 0.0), 1.0)),
        )
        for label, score in choice_scores.items()
    ]
    choice_score = None
    if spec is not None and spec.output_type == "deterministic" and choice_scores:
        weighted = [Value(0.0)]
        count = [Value(0.0)]
        for label, weight in choice_scores.items():
            present = _choice_array_matches(
                eval_id, label, nested=False, field=field
            ) | _choice_array_matches(eval_id, label, nested=True, field=field)
            weighted.append(
                Case(
                    When(present, then=Value(weight)),
                    default=Value(0.0),
                    output_field=FloatField(),
                )
            )
            count.append(
                Case(
                    When(present, then=Value(1.0)),
                    default=Value(0.0),
                    output_field=FloatField(),
                )
            )
        weighted_sum = Func(
            *weighted,
            function="",
            template="(%(expressions)s)",
            arg_joiner=" + ",
            output_field=FloatField(),
        )
        count_sum = Func(
            *count,
            function="",
            template="(%(expressions)s)",
            arg_joiner=" + ",
            output_field=FloatField(),
        )
        choice_score = Case(
            When(
                GreaterThan(count_sum, Value(0.0)),
                then=Least(
                    Greatest(weighted_sum / NullIf(count_sum, Value(0.0)), Value(0.0)),
                    Value(1.0),
                ),
            ),
            output_field=FloatField(),
        )
    positive, negative = score_tokens(spec)
    raw_score = Case(
        When(
            In(normalized, positive),
            then=Value(1.0),
        ),
        When(
            In(normalized, negative),
            then=Value(0.0),
        ),
        default=numeric_score,
        output_field=FloatField(),
    )
    selected_score = Case(
        *choice_cases,
        default=(
            Coalesce(choice_score, raw_score, output_field=FloatField())
            if choice_score is not None
            else raw_score
        ),
        output_field=FloatField(),
    )
    if spec is None:
        object_score = _json_value(field, eval_id, "output", "score")
        selected_score = Case(
            When(
                Exact(
                    Func(output, function="jsonb_typeof", output_field=TextField()),
                    Value("object"),
                ),
                then=Case(
                    When(
                        Exact(
                            Func(
                                object_score,
                                function="jsonb_typeof",
                                output_field=TextField(),
                            ),
                            Value("number"),
                        ),
                        then=numeric_score,
                    ),
                    output_field=FloatField(),
                ),
            ),
            default=selected_score,
            output_field=FloatField(),
        )
    return Case(
        When(
            ~_eval_measured_q(eval_id, field),
            then=Value(None, output_field=FloatField()),
        ),
        default=selected_score,
        output_field=FloatField(),
    )


class _EvalScoreExpression(Func):
    """Reuse compiled scoring across clones of a request's expression."""

    output_field = FloatField()

    def __init__(
        self,
        eval_id: str,
        output_type: str | None,
        choices: tuple[tuple[str, float], ...],
    ):
        super().__init__(F("eval_outputs"))
        self._compiled_sql = {}
        self.eval_id = eval_id
        # Threshold and reversal are applied separately by the verdict expression.
        self.spec = (
            None
            if output_type is None
            else EvalScoringSpec(output_type, 0.5, False, dict(choices))
        )

    def as_sql(self, compiler, connection, **extra_context):
        source = self.source_expressions[0]
        key = (
            self.eval_id,
            self.spec.output_type if self.spec else None,
            tuple(self.spec.choice_scores.items()) if self.spec else (),
            source,
        )
        expression_key = (connection.alias, connection.vendor, type(compiler), key)
        if expression_key in self._compiled_sql:
            sql, params = self._compiled_sql[expression_key]
            return sql, list(params)
        cache = getattr(compiler, "_simulation_score_sql", None)
        # SQL only: this cache never survives its compiler or stores query results.
        if cache is None:
            cache = compiler._simulation_score_sql = {}
        if key not in cache:
            expression = _expanded_eval_score(self.eval_id, self.spec, source)
            sql, params = compiler.compile(
                expression.resolve_expression(compiler.query)
            )
            cache[key] = (sql, tuple(params))
        sql, params = cache[key]
        self._compiled_sql[expression_key] = (sql, params)
        return sql, list(params)


def _eval_score(eval_id: str, spec: EvalScoringSpec | None = None):
    return _EvalScoreExpression(
        eval_id,
        spec.output_type if spec else None,
        tuple(spec.choice_scores.items()) if spec else (),
    )


# Twin: ``_ConfiguredVerdict`` in run_results_v3_scan; change both. Guarded by
# test_every_stored_entry_shape_scores_like_the_sql_read_model.
def _configured_eval_verdict(
    eval_id: str, config: SimulateEvalConfig, spec: EvalScoringSpec | None = None
):
    if spec is None:
        spec = resolve_eval_scoring_spec(config)
    raw_score = (
        _eval_score(eval_id, spec)
        if spec.threshold is not None
        else Value(None, output_field=FloatField())
    )
    final_pass = Q(
        Exact(
            Lower(Trim(_json_text("eval_outputs", eval_id, "output"))),
            Value("passed"),
        )
    ) | Q(
        Exact(
            _json_value("eval_outputs", eval_id, "output", "failure"),
            Value(False, output_field=JSONField()),
        )
    )
    final_fail = Q(
        Exact(
            Lower(Trim(_json_text("eval_outputs", eval_id, "output"))),
            Value("failed"),
        )
    ) | Q(
        Exact(
            _json_value("eval_outputs", eval_id, "output", "failure"),
            Value(True, output_field=JSONField()),
        )
    )
    if spec.output_type != "pass_fail":
        stored_verdict = Q(
            In(
                Lower(Trim(_json_text("eval_outputs", eval_id, "output_type"))),
                ["pass/fail", "pass_fail"],
            )
        )
        final_pass &= stored_verdict
        final_fail &= stored_verdict
    measured = _eval_measured_q(eval_id)
    score = Case(
        When(~measured, then=Value(None, output_field=FloatField())),
        When(final_pass, then=Value(1.0)),
        When(final_fail, then=Value(0.0)),
        default=Value(1.0) - raw_score if spec.reverse_output else raw_score,
        output_field=FloatField(),
    )
    if spec.threshold is None:
        return score, measured & final_pass, measured & final_fail
    raw_pass = (
        GreaterThan(raw_score, Value(0.0))
        if spec.output_type == "pass_fail"
        else GreaterThanOrEqual(raw_score, Value(spec.threshold))
    )
    raw_fail = (
        LessThanOrEqual(raw_score, Value(0.0))
        if spec.output_type == "pass_fail"
        else LessThan(raw_score, Value(spec.threshold))
    )
    passed = measured & Q(
        Case(
            When(final_pass, then=Value(True)),
            When(final_fail, then=Value(False)),
            default=raw_fail if spec.reverse_output else raw_pass,
            output_field=BooleanField(),
        )
    )
    failed = measured & Q(
        Case(
            When(final_fail, then=Value(True)),
            When(final_pass, then=Value(False)),
            default=raw_pass if spec.reverse_output else raw_fail,
            output_field=BooleanField(),
        )
    )
    return score, passed, failed


def _sql_texts(values: tuple[str, ...]) -> str:
    """Constant words as SQL string literals."""
    return ", ".join(f"'{value}'" for value in values)


# Twin: ``_native_verdicts`` in run_results_v3_scan; change both. Guarded by
# test_every_stored_entry_shape_scores_like_the_sql_read_model.
class _NativeHarnessVerdict(Func):
    """Judge template-less harness checks using the call-row verdict rules."""

    output_field = BooleanField()

    def __init__(
        self, configured_ids: list[str], verdict: str, *, diagnostic: bool = False
    ):
        super().__init__(
            F("eval_outputs"), Value(configured_ids, output_field=JSONField())
        )
        self.verdict = verdict
        self.diagnostic = diagnostic

    def as_sql(self, compiler, connection, **extra_context):
        source_sql, source_params = compiler.compile(self.source_expressions[0])
        ids_sql, ids_params = compiler.compile(self.source_expressions[1])
        status_sql = "lower(btrim(COALESCE(check_result.value->>'status', '')))"
        name_sql = "lower(btrim(COALESCE(check_result.value->>'name', '')))"
        diagnostic_match = " OR ".join(
            f"left({name_sql}, {len(prefix)}) = '{prefix}'"
            for prefix in DIAGNOSTIC_HARNESS_NAME_PREFIXES
        )
        diagnostic_filter = (
            f"AND ({diagnostic_match}) "
            if self.diagnostic
            else f"AND NOT ({diagnostic_match}) "
        )
        if self.verdict == "error":
            condition = (
                f"({status_sql} IN ({_sql_texts(ERRORED_EVAL_STATUSES)}) "
                "OR COALESCE(check_result.value->>'reason_code', '') = %s)"
            )
            verdict_params = [REASON_INPUT_MISSING]
        elif self.verdict == "skipped":
            condition = (
                f"{status_sql} IN ({_sql_texts(SKIPPED_EVAL_STATUSES)}) "
                "AND COALESCE(check_result.value->>'reason_code', '') <> %s"
            )
            verdict_params = [REASON_INPUT_MISSING]
        else:
            tokens = list(NATIVE_PASSED if self.verdict == "passed" else NATIVE_FAILED)
            condition = (
                f"{status_sql} NOT IN ({_sql_texts(UNMEASURED_EVAL_STATUSES)}) "
                "AND COALESCE(check_result.value->>'reason_code', '') <> %s "
                "AND jsonb_typeof(check_result.value->'output') IN ('string', 'boolean') "
                "AND lower(btrim(check_result.value->>'output')) = ANY(%s)"
            )
            verdict_params = [REASON_INPUT_MISSING, tokens]
        sql = (
            "EXISTS (SELECT 1 FROM jsonb_each("
            f"CASE WHEN jsonb_typeof({source_sql}) = 'object' "
            f"THEN {source_sql} ELSE '{{}}'::jsonb END) AS check_result(key, value) "
            "WHERE jsonb_typeof(check_result.value) = 'object' "
            "AND check_result.value->>'source' = 'harness' "
            # A worker's own check is shown beside the task's verdict, never part of the call's outcome.
            f"AND left(COALESCE(check_result.value->>'subject', ''), {len(WORKER_SUBJECT_PREFIX)}) "
            f"<> '{WORKER_SUBJECT_PREFIX}' "
            f"{diagnostic_filter}"
            f"AND NOT ({ids_sql} ? check_result.key) AND {condition})"
        )
        return sql, [*source_params, *source_params, *ids_params, *verdict_params]


def _completed_outcome_whens(
    failed_eval: Q,
    passed_eval: Q,
    errored_eval: Q,
    failed_required_eval: Q,
    errored_required_eval: Q,
    skipped_required_eval: Q,
    judged: Q,
) -> list[When]:
    harness_failed = When(
        call_metadata__harness_outcome_status__in=list(HARNESS_FAILED),
        then=Value("failed"),
    )
    # "No eval passed" must hold when an eval is undecided too: ~passed_eval
    # is NULL then (NOT NULL), so the no_score branch below would not fire and
    # the call would fall through to inconclusive. The scan reads it as
    # ``passed is not True``.
    eval_passed = Case(
        When(passed_eval, then=Value(True)),
        default=Value(False),
        output_field=BooleanField(),
    )

    def _by_evals(inconclusive: Q) -> list[When]:
        return [
            When(failed_eval, then=Value("failed")),
            When(_SILENT_AGENT_SKIP, then=Value("inconclusive")),
            When(
                Q(call_metadata__harness_outcome_status__in=list(HARNESS_NO_SCORE))
                & Q(Exact(eval_passed, Value(False))),
                then=Value("no_score"),
            ),
            When(inconclusive, then=Value("inconclusive")),
            When(
                call_metadata__harness_outcome_status__in=list(HARNESS_INCONCLUSIVE),
                then=Value("inconclusive"),
            ),
            When(
                call_metadata__harness_outcome_status__in=list(HARNESS_PASSED),
                then=Value("passed"),
            ),
            When(passed_eval, then=Value("passed")),
        ]

    if not required_eval_rule_on():
        return [harness_failed, *_by_evals(errored_eval)]
    return [
        harness_failed,
        When(
            judged
            & Q(
                call_metadata__harness_outcome_status__in=[
                    *HARNESS_NO_SCORE,
                    *HARNESS_INCONCLUSIVE,
                    *HARNESS_PASSED,
                ]
            )
            & failed_required_eval,
            then=Value("failed"),
        ),
        When(
            judged
            & Q(
                call_metadata__harness_outcome_status__in=[
                    *HARNESS_NO_SCORE,
                    *HARNESS_INCONCLUSIVE,
                    *HARNESS_PASSED,
                ]
            )
            & _SILENT_AGENT_SKIP,
            then=Value("inconclusive"),
        ),
        When(
            judged
            & Q(call_metadata__harness_outcome_status__in=list(HARNESS_NO_SCORE)),
            then=Value("no_score"),
        ),
        When(
            judged
            & Q(call_metadata__harness_outcome_status__in=list(HARNESS_INCONCLUSIVE)),
            then=Value("inconclusive"),
        ),
        When(
            judged
            & Q(call_metadata__harness_outcome_status__in=list(HARNESS_PASSED))
            & (errored_required_eval | skipped_required_eval),
            then=Value("inconclusive"),
        ),
        When(
            judged & Q(call_metadata__harness_outcome_status__in=list(HARNESS_PASSED)),
            then=Value("passed"),
        ),
        *_by_evals(errored_eval | (judged & skipped_required_eval)),
    ]


def _eval_verdicts(live_evals: LiveEvals) -> tuple[Q, Q, Q, Q, Q, Q, Q]:
    live_evals.warn_invalid_thresholds()
    failed_eval = Q(pk__in=[])
    passed_eval = Q(pk__in=[])
    errored_eval = Q(pk__in=[])
    failed_required_eval = Q(pk__in=[])
    errored_required_eval = Q(pk__in=[])
    skipped_required_eval = Q(pk__in=[])
    skipped_primary = Q(pk__in=[])
    required_ids = live_evals.required_ids()
    for eval_id, live in live_evals.items():
        _, passed_q, failed_q = _configured_eval_verdict(
            eval_id, live.config, live.spec
        )
        # An eval whose input was empty never ran: the call is not scored without it.
        errored_q = _eval_errored_q(eval_id) | _eval_input_missing_q(eval_id)
        skipped_q = _eval_skipped_q(eval_id)
        failed_eval |= failed_q
        if eval_id in required_ids:
            failed_required_eval |= failed_q
            errored_required_eval |= errored_q
            skipped_required_eval |= skipped_q
        passed_eval |= passed_q
        errored_eval |= errored_q
        skipped_primary |= skipped_q

    configured_ids = list(live_evals)
    failed_primary = failed_eval | Q(
        _NativeHarnessVerdict(configured_ids, "failed", diagnostic=False)
    )
    passed_primary = passed_eval | Q(
        _NativeHarnessVerdict(configured_ids, "passed", diagnostic=False)
    )
    errored_primary = errored_eval | Q(
        _NativeHarnessVerdict(configured_ids, "error", diagnostic=False)
    )
    skipped_primary |= Q(
        _NativeHarnessVerdict(configured_ids, "skipped", diagnostic=False)
    )
    # Diagnostic/advisory breakdowns (`field:*` / `entity:*` / `diagnostic:*`) only decide a call
    # when neither a primary/configured eval nor a harness outcome decided it.
    has_primary_or_harness = Case(
        When(
            failed_primary
            | passed_primary
            | errored_primary
            | skipped_primary
            | Q(
                call_metadata__harness_outcome_status__in=list(DECIDED_HARNESS_STATUSES)
            ),
            then=Value(True),
        ),
        default=Value(False),
        output_field=BooleanField(),
    )
    use_diagnostic = Q(Exact(has_primary_or_harness, Value(False)))
    failed_eval = failed_primary | (
        use_diagnostic
        & Q(_NativeHarnessVerdict(configured_ids, "failed", diagnostic=True))
    )
    passed_eval = passed_primary | (
        use_diagnostic
        & Q(_NativeHarnessVerdict(configured_ids, "passed", diagnostic=True))
    )
    errored_eval = errored_primary | (
        use_diagnostic
        & Q(_NativeHarnessVerdict(configured_ids, "error", diagnostic=True))
    )
    return (
        failed_eval,
        passed_eval,
        errored_eval,
        failed_required_eval,
        errored_required_eval,
        skipped_required_eval,
        Q(pk__isnull=False) if judged_by_required_evals(required_ids) else Q(pk__in=[]),
    )


def _harness_error_conditions() -> tuple[Q, Q]:
    harness_error = Q(call_metadata__harness_outcome_status__in=HARNESS_ERROR)
    agent_harness_error = harness_error & Q(
        call_metadata__hosted_harness_receipt__failure__domain="agent"
    )
    return harness_error, agent_harness_error


# Shared by the Debug KPI and the failure breakdown. The public outcome itself
# remains a health/lifecycle bucket, not a grading decision.
GRADED_FAILURE = Q(
    result_outcome__in=("failed", "error"), result_environment_error=False
)


def _environment_error():
    # Metadata is also present on imported/non-hosted calls. Qualify this exact
    # call against a live registration or trial allocation in its own run.
    membership = {
        "call_execution_id": OuterRef("pk"),
        "job__test_execution_id": OuterRef("test_execution_id"),
        "job__deleted": False,
    }
    hosted = Exists(
        HostedHarnessScenario.no_workspace_objects.filter(**membership)
    ) | Exists(HostedHarnessExecution.no_workspace_objects.filter(**membership))
    harness_error, agent_error = _harness_error_conditions()
    return Case(
        When(agent_error, then=Value(False)),
        When(Q(result_outcome="error") & harness_error & hosted, then=Value(True)),
        default=Value(False),
    )


# Twin: ``_outcome`` in run_results_v3_scan; change both. Guarded by
# test_every_stored_entry_shape_scores_like_the_sql_read_model.
def _call_outcome(
    failed_eval: Q,
    passed_eval: Q,
    errored_eval: Q,
    failed_required_eval: Q,
    errored_required_eval: Q,
    skipped_required_eval: Q,
    judged: Q,
) -> Case:
    harness_error, agent_harness_error = _harness_error_conditions()
    return Case(
        When(status__in=list(QUEUED_CALL_STATUSES), then=Value("queued")),
        When(status__in=list(IN_PROGRESS_CALL_STATUSES), then=Value("in_progress")),
        # A skipped scenario is stored cancelled but nobody stopped it: an error.
        When(
            status__in=list(CANCELLED_CALL_STATUSES),
            call_metadata__harness_outcome_status__in=list(SKIPPED_HARNESS_STATUSES),
            then=Value("error"),
        ),
        When(status__in=list(CANCELLED_CALL_STATUSES), then=Value("cancelled")),
        # The trial ended on the agent's own failure (it stalled, it hung up): the agent failed it.
        When(agent_harness_error, then=Value("failed")),
        When(harness_error, then=Value("error")),
        When(status__in=list(ERRORED_CALL_STATUSES), then=Value("error")),
        When(
            (Q(eval_outputs={}) | Q(eval_outputs__isnull=True))
            & (
                Q(ended_reason__iregex=CONCURRENCY_LIMIT_REGEX_PATTERN)
                | Q(error_message__iregex=CONCURRENCY_LIMIT_REGEX_PATTERN)
            ),
            then=Value("error"),
        ),
        When(~Q(status="completed"), then=Value("inconclusive")),
        *_completed_outcome_whens(
            failed_eval,
            passed_eval,
            errored_eval,
            failed_required_eval,
            errored_required_eval,
            skipped_required_eval,
            judged,
        ),
        default=Value("inconclusive"),
        output_field=CharField(),
    )


def trial_calls_queryset(
    run_ids_by_test: Mapping[Any, list[Any]],
    specs: Mapping[Any, LiveEvals] | None = None,
) -> QuerySet:
    """Just the call verdicts: no scenario, suite-member or job reads for trial counts.
    ``specs`` is ``live_eval_specs_by_run_test`` of these run tests, when read already."""
    if specs is None:
        specs = live_eval_specs_by_run_test(run_ids_by_test)
    run_ids = [run_id for ids in run_ids_by_test.values() for run_id in ids]
    calls = _read_large_json_once(
        CallExecution.objects.filter(test_execution_id__in=run_ids), run_ids
    )
    # Configured checks (and the keys excluded from native harness checks) belong
    # only to their own suite. All suites without configs share the native rules.
    cases = [
        When(test_execution_id__in=ids, then=_call_outcome(*_eval_verdicts(evals)))
        for test_id, ids in run_ids_by_test.items()
        if (evals := specs[test_id])
    ]
    outcome = Case(
        *cases,
        default=_call_outcome(*_eval_verdicts(LiveEvals())),
        output_field=CharField(),
    )
    scored: QuerySet = calls.annotate(result_outcome=outcome).alias(
        result_environment_error=_environment_error()
    )
    return scored


def run_calls_queryset(
    execution: TestExecution,
    execution_ids: list[Any] | None = None,
    *,
    live_evals: LiveEvals | None = None,
    live_evals_by_run_test: dict[Any, LiveEvals] | None = None,
) -> QuerySet[CallExecution]:
    if live_evals_by_run_test is None:
        if live_evals is None:
            live_evals = live_eval_specs(execution.run_test_id)
        (
            failed_eval,
            passed_eval,
            errored_eval,
            failed_required_eval,
            errored_required_eval,
            skipped_required_eval,
            judged,
        ) = _eval_verdicts(live_evals)
    else:
        # Runs of several run tests: each call is graded by its own run test's evals.
        failed_eval = Q(pk__in=[])
        passed_eval = Q(pk__in=[])
        errored_eval = Q(pk__in=[])
        failed_required_eval = Q(pk__in=[])
        errored_required_eval = Q(pk__in=[])
        skipped_required_eval = Q(pk__in=[])
        judged = Q(pk__in=[])
        for run_test_id, evals in live_evals_by_run_test.items():
            own = Q(test_execution__run_test_id=run_test_id)
            (
                failed_q,
                passed_q,
                errored_q,
                failed_required_q,
                errored_required_q,
                skipped_required_q,
                judged_q,
            ) = _eval_verdicts(evals)
            failed_eval |= own & failed_q
            passed_eval |= own & passed_q
            errored_eval |= own & errored_q
            failed_required_eval |= own & failed_required_q
            errored_required_eval |= own & errored_required_q
            skipped_required_eval |= own & skipped_required_q
            judged |= own & judged_q

    # The common hosted-harness fields live in JSONB today. These annotations
    # keep filtering, grouping, ordering and aggregation inside PostgreSQL while
    # the page serializer continues to preserve the richer fallback behavior.
    run_ids = execution_ids if execution_ids is not None else [execution.id]
    execution_filter = (
        Q(test_execution_id__in=execution_ids)
        if execution_ids is not None
        else Q(test_execution=execution)
    )
    dataset_goal = Cell.all_objects.filter(
        row_id=OuterRef("row_id"),
        column__name__in=["use_case", "goal"],
    ).order_by(
        Case(
            When(column__name="use_case", then=Value(0)),
            default=Value(1),
        ),
        "created_at",
    )
    # A hosted call's use case, sub-goals, persona and coverage live on its
    # authored scenario: linked to the call on a direct run, or found by the
    # call's scenario key on the run's own job or its parent environment.
    # The jobs are resolved here, once, so each per-call lookup is a
    # (job, scenario_key) index hit. Keys repeat on every run of an
    # environment, so matching the key first and joining back to the run
    # scanned the job table for every call.
    own_run = Q(pk__in=[])
    own_environment = Q(pk__in=[])
    # A run pinned to a suite version shows that version's scenario content. A run
    # has one job; a deleted one pins nothing, as everywhere else that reads the pin.
    pinned_suites: dict[Any, Any] = {}
    # Oldest first, so the newest pinned job wins.
    run_jobs = (
        HostedHarnessJob.all_objects.filter(test_execution_id__in=run_ids)
        .order_by("created_at", "id")
        .values_list(
            "test_execution_id", "id", "environment_id", "suite_version_id", "deleted"
        )
    )
    for run_id, job_id, environment_id, suite_version_id, deleted in run_jobs:
        this_run = Exact(OuterRef("test_execution_id"), Value(run_id))
        own_run |= Q(this_run, job_id=job_id)
        if environment_id:
            own_environment |= Q(this_run, job_id=environment_id)
        if suite_version_id and not deleted:
            pinned_suites[run_id] = suite_version_id
    pinned_suite = Q(pk__in=[])
    for run_id, suite_version_id in pinned_suites.items():
        pinned_suite |= Q(
            Exact(OuterRef("test_execution_id"), Value(run_id)),
            suite_version_id=suite_version_id,
        )
    authored = (
        HostedHarnessScenario.all_objects.filter(
            Q(call_execution_id=OuterRef("pk"))
            | Q(own_run | own_environment, scenario_key=OuterRef("result_scenario_key"))
        )
        .annotate(
            match_rank=Case(
                When(call_execution_id=OuterRef("pk"), then=Value(0)),
                When(own_run, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        )
        .order_by("match_rank", "-created_at")
    )
    queryset = _read_large_json_once(
        CallExecution.objects.filter(execution_filter), run_ids
    ).annotate(result_scenario_key=_json_text("call_metadata", "harness_scenario_key"))
    member = None
    if pinned_suites:
        queryset = queryset.alias(
            result_pinned_suite=Value(True),
            result_member_key=Coalesce(
                NullIf(F("result_scenario_key"), Value("")),
                Subquery(
                    HostedHarnessScenario.all_objects.filter(
                        call_execution_id=OuterRef("pk")
                    )
                    .order_by("-created_at")
                    .values("scenario_key")[:1],
                    output_field=CharField(),
                ),
                output_field=CharField(),
            ),
        )
        member = HarnessSuiteMember.no_workspace_objects.filter(
            pinned_suite, scenario_key=OuterRef("result_member_key")
        )
    queryset = queryset.annotate(
        **{
            GROUP_FIELDS[axis]: Coalesce(
                *_member_first(
                    member,
                    _member_level(field),
                    authored.values(level=_authored_level(field)),
                    TextField(),
                    empty=Value(""),
                ),
                Value(UNGROUPED),
                output_field=CharField(),
            )
            for axis, field in SCENARIO_GROUP_BY.items()
            if axis != "goal" and axis not in LIST_AXES
        },
        **{
            GROUP_FIELDS[axis]: Coalesce(
                *_member_first(
                    member,
                    _member_json(SCENARIO_GROUP_BY[axis]),
                    authored.values(SCENARIO_GROUP_BY[axis]),
                    JSONField(),
                ),
                Value([], output_field=JSONField()),
                output_field=JSONField(),
            )
            for axis in LIST_AXES
        },
        # Twin: the authored values in run_results_v3_scan; change both.
        result_persona_name=Coalesce(
            *_member_first(
                member,
                _member_level("persona.name"),
                authored.values(level=_authored_level("persona.name")),
                TextField(),
                empty=Value(""),
            ),
            Value(UNGROUPED),
            output_field=CharField(),
        ),
        **{
            field: Coalesce(
                *_member_first(
                    member,
                    _member_level(column),
                    authored.values(column),
                    TextField(),
                    empty=Value(""),
                ),
                Value(""),
                output_field=CharField(),
            )
            for field, column in (
                ("result_scenario_name", "name"),
                ("result_situation", "instruction"),
            )
        },
        result_eval_outcome=Case(
            When(failed_eval, then=Value("failed")),
            When(errored_eval, then=Value("inconclusive")),
            When(passed_eval, then=Value("passed")),
            default=Value("inconclusive"),
            output_field=CharField(),
        ),
        # Twin: the goal fallbacks in run_results_v3_scan.scan_call_values; change both.
        result_goal=Coalesce(
            *_member_first(
                member,
                _member_level("use_case"),
                authored.values("use_case"),
                TextField(),
                empty=Value(""),
            ),
            *(
                (
                    NullIf(
                        Subquery(
                            member.values(level=_member_level("surface_task.category"))[
                                :1
                            ],
                            output_field=TextField(),
                        ),
                        Value(""),
                    ),
                )
                if member is not None
                else ()
            ),
            _json_text("call_metadata", "use_case"),
            _json_text("call_metadata", "surface_task", "category"),
            _json_text("scenario__metadata", "surface_task", "category"),
            Case(
                When(
                    call_metadata__has_key="alk_visual_artifacts",
                    then=(
                        Coalesce(
                            NullIf(
                                Subquery(
                                    member.values(level=_member_level("name"))[:1],
                                    output_field=TextField(),
                                ),
                                Value(""),
                            ),
                            NullIf(F("scenario__name"), Value("")),
                            output_field=TextField(),
                        )
                        if member is not None
                        else NullIf(F("scenario__name"), Value(""))
                    ),
                ),
                default=Value(None, output_field=TextField()),
                output_field=TextField(),
            ),
            _json_text("call_metadata", "goal"),
            _json_text("call_metadata", "row_data", "use_case"),
            _json_text("call_metadata", "row_data", "goal"),
            Subquery(dataset_goal.values("value")[:1], output_field=TextField()),
            _json_text("scenario__metadata", "use_case"),
            _json_text("scenario__metadata", "goal"),
            F("scenario__name"),
            output_field=CharField(),
        ),
        result_outcome=_call_outcome(
            failed_eval,
            passed_eval,
            errored_eval,
            failed_required_eval,
            errored_required_eval,
            skipped_required_eval,
            judged,
        ),
        result_required_rule=Case(
            When(judged, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
        result_latency_ms=Coalesce(
            Cast("avg_agent_latency_ms", FloatField()),
            _safe_json_float("conversation_metrics_data", "avg_latency_ms"),
        ),
        result_turn_count=Coalesce(
            _safe_json_float("conversation_metrics_data", "turn_count"),
            _safe_json_float("conversation_metrics_data", "bot_message_count"),
        ),
        result_tokens=_safe_json_float("conversation_metrics_data", "total_tokens"),
        result_cost_cents=Cast("customer_cost_cents", FloatField()),
        result_provider=call_agent_provider_expression(),
        result_scenario_key=Coalesce(
            _json_text("call_metadata", "harness_scenario_key"),
            _json_text("call_metadata", "hosted_harness_receipt", "scenario_key"),
            Cast("row_id", TextField()),
            Cast("scenario_id", TextField()),
            output_field=CharField(),
        ),
        result_scenario=Coalesce(
            NullIf(F("hosted_registration__name"), Value("")),
            _json_text("call_metadata", "harness_scenario_key"),
            _json_text("call_metadata", "hosted_harness_receipt", "scenario_key"),
            NullIf(F("scenario__name"), Value("")),
            Cast("row_id", TextField()),
            output_field=CharField(),
        ),
        result_csat=Case(
            When(
                Q(
                    GreaterThanOrEqual(
                        _safe_json_float("conversation_metrics_data", "csat_score"),
                        Value(0.0),
                    )
                )
                & Q(
                    LessThanOrEqual(
                        _safe_json_float("conversation_metrics_data", "csat_score"),
                        Value(10.0),
                    )
                ),
                then=_safe_json_float("conversation_metrics_data", "csat_score"),
            ),
            default=None,
            output_field=FloatField(),
        ),
    )
    projected: QuerySet[CallExecution] = project_annotation(
        queryset, "result_outcome"
    ).alias(result_environment_error=_environment_error())
    return projected.select_related("scenario", "test_execution__agent_definition")


def run_call_rows_queryset(queryset: QuerySet) -> QuerySet:
    """Keep SQL verdicts for filtering; call-row serialization judges each row."""
    return queryset.alias(
        result_outcome=F("result_outcome"),
        result_eval_outcome=F("result_eval_outcome"),
    )


def _sub_goal_q(values: list[str], *, pinned: bool = False) -> Q:
    sub_goal_query = Q(pk__in=[])
    for value in values:
        sub_goal_query |= Q(
            call_metadata__hosted_harness_receipt__sub_goals__contains=[{"name": value}]
        )
        sub_goal_query |= Q(call_metadata__sub_goals__contains=[value])
        sub_goal_query |= Q(call_metadata__sub_goals__contains=[{"name": value}])
        sub_goal_query |= _NO_RESULT_SUB_GOALS & _authored_sub_goal_q(
            value, pinned=pinned
        )
    return sub_goal_query


def _json_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def call_actor_delivery(took_part: Mapping[str, Any]) -> CallActorDelivery:
    """How far an actor got in one call, by the same rule `_DELIVERY_SQL` applies in the database, malformed values
    included: only a number above 0 delivers; with no line, a number above 0 of world actions (`acted`) is taking part
    in the world; any other `triggered` than false, null, 0 or "" is a drop. A summary from before `drawn` counts as
    drawn."""
    delivered = took_part.get("delivered")
    if _json_number(delivered) and delivered > 0:
        return "delivered"
    acted = took_part.get("acted")
    if _json_number(acted) and acted > 0:
        return "acted"
    triggered = took_part.get("triggered", None)
    if not (
        triggered is None
        or triggered is False
        or triggered == ""
        or (_json_number(triggered) and triggered == 0)
    ):
        return "dropped"
    if took_part.get("drawn") is False:
        return "not_drawn"
    return "not_triggered"


def _call_actor_planned(call_actor: str | None = None) -> Q:
    """Calls an actor (or this one) was planned for, whether or not any of its lines reached the agent."""
    who = " && @.actor == $who" if call_actor else ""
    path = Value(f"$.harness_call_actors.summary[*] ? (!(@.drawn == false){who})")
    return Q(
        Func(
            F("call_metadata"),
            Func(path, template="%(expressions)s::jsonpath", output_field=TextField()),
            # The id travels as a jsonpath variable, never as path text.
            Value({"who": call_actor}, output_field=JSONField()),
            function="jsonb_path_exists",
            output_field=BooleanField(),
        )
    )


def _call_actor_q(values: list[str]) -> Q:
    """Calls each actor was planned for; ``none`` is a call no actor was planned for."""
    query = Q(pk__in=[])
    for value in values:
        if value == NO_CALL_ACTOR:
            query |= Q(call_metadata__isnull=True) | ~_call_actor_planned()
        else:
            query |= _call_actor_planned(value)
    return query


def apply_run_call_query(queryset: QuerySet, query: dict[str, Any]) -> QuerySet:
    search = str(query.get("search") or "").strip()
    filters = query.get("filters") or {}
    if search:
        queryset = queryset.filter(
            Q(result_goal__icontains=search)
            | Q(scenario__name__icontains=search)
            | Q(ended_reason__icontains=search)
            | Q(error_message__icontains=search)
        )

    if values := filters.get("call_execution_id"):
        queryset = queryset.filter(id__in=values)
    if values := filters.get("trial_scope"):
        if RunTrialScope.FINISHED in values:
            queryset = filter_finished_trial_calls(queryset)
    if values := filters.get("goal"):
        queryset = queryset.filter(result_goal__in=values)
    if values := filters.get("goal_not"):
        queryset = queryset.filter(
            ~Q(result_goal__in=values) | Q(result_goal__isnull=True)
        )
    if values := filters.get("status"):
        queryset = queryset.filter(
            result_outcome__in=[str(value).lower() for value in values]
        )
    if values := filters.get("status_not"):
        queryset = queryset.filter(
            ~Q(result_outcome__in=[str(value).lower() for value in values])
            | Q(result_outcome__isnull=True)
        )
    if values := filters.get("goal_outcome"):
        from simulate.services.run_dashboard_v3 import annotate_goal_outcome

        queryset = annotate_goal_outcome(queryset).filter(dashboard_goal__in=values)
    pinned = "result_pinned_suite" in queryset.query.annotations
    if values := filters.get("sub_goal"):
        queryset = queryset.filter(_sub_goal_q(values, pinned=pinned))
    if values := filters.get("sub_goal_not"):
        # NOT EXISTS, so a call whose sub-goal JSON is NULL still counts as "not".
        queryset = queryset.filter(
            ~Exists(
                CallExecution._base_manager.filter(
                    _sub_goal_q(values, pinned=pinned), pk=OuterRef("pk")
                )
            )
        )
    # Twin: ``run_call_match.matches``; the row fields are never NULL.
    for key, field in ENUM_FILTERS.items():
        if values := filters.get(key):
            queryset = queryset.filter(**{f"{field}__in": values})
        if values := filters.get(f"{key}_not"):
            queryset = queryset.exclude(**{f"{field}__in": values})
    for key, field in TEXT_FILTERS.items():
        if values := filters.get(key):
            contains = Q(pk__in=[])
            for value in values:
                contains |= Q(**{f"{field}__icontains": value})
            queryset = queryset.filter(contains)

    if values := filters.get("actor"):
        queryset = queryset.filter(_call_actor_q(values))
    if values := filters.get("actor_not"):
        # NOT EXISTS, so a call with no actor record still counts as "not".
        queryset = queryset.filter(
            ~Exists(
                CallExecution._base_manager.filter(
                    _call_actor_q(values), pk=OuterRef("pk")
                )
            )
        )

    group_by = query.get("group_by")
    group_key = query.get("group_key")
    if group_by in GROUP_FIELDS and group_key is not None:
        queryset = queryset.filter(_group_q(group_by, group_key))

    ordering = str(query.get("ordering") or "-started_at")
    descending = ordering.startswith("-")
    requested = ordering.lstrip("-")
    field = ORDERING_FIELDS.get(requested, "started_at")
    return queryset.order_by(f"-{field}" if descending else field, "id")


def _aggregate_expressions(include_percentiles: bool = True) -> dict[str, Any]:
    expressions: dict[str, Any] = {
        "total": Count("id"),
        # Keep raw error counts for the public outcome buckets, while retaining
        # the health-error count needed to build the graded denominator.
        "measured": Count("id", filter=Q(result_outcome__in=EVALUATED_OUTCOMES)),
        "environment_errors": Count(
            "id", filter=Q(result_outcome="error", result_environment_error=True)
        ),
        "tokens_total_value": Sum("result_tokens"),
        "cost_cents_total_value": Sum("result_cost_cents"),
        "csat_average": Avg("result_csat"),
        "turns_average": Avg("result_turn_count"),
    }
    for outcome in OUTCOMES:
        expressions[f"outcome_{outcome}"] = Count(
            "id", filter=Q(result_outcome=outcome)
        )
    for name, field in {
        "duration": "duration_seconds",
        "latency": "result_latency_ms",
        "tokens": "result_tokens",
        "cost_cents": "result_cost_cents",
    }.items():
        expressions[f"{name}_average"] = Avg(field)
        expressions[f"{name}_measured"] = Count(field)
        if include_percentiles:
            for percentile in (50, 75, 90, 95, 99):
                expressions[f"{name}_p{percentile}"] = PercentileCont(
                    field, percentile / 100
                )
    return expressions


def _summary_from_values(values: dict[str, Any]) -> dict[str, Any]:
    total = values.get("total") or 0
    outcomes = {outcome: values.get(f"outcome_{outcome}") or 0 for outcome in OUTCOMES}
    # `error` is a raw public bucket. Only proven hosted health errors are
    # outside grading; an ordinary transport/evaluation error is a failure.
    environment_errors = values.get("environment_errors") or 0
    graded_failed = outcomes["failed"] + max(outcomes["error"] - environment_errors, 0)
    measured = outcomes["passed"] + graded_failed

    def stats(name: str) -> dict[str, Any]:
        return {
            "average": values.get(f"{name}_average"),
            "p50": values.get(f"{name}_p50"),
            "p75": values.get(f"{name}_p75"),
            "p90": values.get(f"{name}_p90"),
            "p95": values.get(f"{name}_p95"),
            "p99": values.get(f"{name}_p99"),
            "measured": values.get(f"{name}_measured") or 0,
            "total": total,
        }

    tokens = stats("tokens")
    tokens["total_value"] = values.get("tokens_total_value")
    cost = stats("cost_cents")
    cost["total_value"] = values.get("cost_cents_total_value")
    return {
        "total": total,
        "outcomes": outcomes,
        "measured": measured,
        "pass_rate": (
            round(outcomes["passed"] / measured * 100, 2) if measured else None
        ),
        "duration": stats("duration"),
        "latency": stats("latency"),
        "tokens": tokens,
        "cost_cents": cost,
    }


def run_outcome_summaries(executions: list[TestExecution]) -> dict[Any, dict[str, Any]]:
    """Batch history outcomes for executions of one run test, using the v3 verdicts."""
    if not executions:
        return {}
    rows = (
        run_calls_queryset(executions[0], [execution.id for execution in executions])
        .order_by()
        .values("test_execution_id")
        .annotate(
            total=Count("id"),
            measured=Count("id", filter=Q(result_outcome__in=EVALUATED_OUTCOMES)),
            **{
                f"outcome_{outcome}": Count("id", filter=Q(result_outcome=outcome))
                for outcome in OUTCOMES
            },
        )
    )
    values_by_execution = {row["test_execution_id"]: row for row in rows}
    # Empty runs have no grouped row. Preserve v3's zero measured / null rate,
    # rather than falling back to receipts or transport completion percentages.
    summaries = {}
    for execution in executions:
        summary = _summary_from_values(values_by_execution.get(execution.id, {}))
        summaries[execution.id] = {
            field: summary[field]
            for field in ("total", "outcomes", "measured", "pass_rate")
        }
    return summaries


def _result_sub_goals_expression(*, pinned: bool = False) -> Coalesce:
    """A call's own sub-goals, else its authored scenario's, as the rows show."""
    empty = Value([], output_field=JSONField())
    return Coalesce(
        NullIf(
            _json_value("call_metadata", "hosted_harness_receipt", "sub_goals"), empty
        ),
        NullIf(_json_value("call_metadata", "sub_goals"), empty),
        _authored_sub_goals_expression(pinned=pinned),
        empty,
        output_field=JSONField(),
    )


def _collation_order(values: list[str]) -> dict[str, int]:
    """Rank values as the database collation sorts them."""
    with connections[router.db_for_read(CallExecution)].cursor() as cursor:
        cursor.execute(
            "SELECT value FROM unnest(%s::text[]) AS value ORDER BY value", [values]
        )
        return {value: index for index, (value,) in enumerate(cursor.fetchall())}


class FacetCount(TypedDict):
    """How many rows hold ``value``."""

    value: Any
    count: int


def _value_facets(
    rows: Sequence[Mapping[str, Any]], fields: dict[str, str]
) -> dict[str, list[FacetCount]]:
    """Count each field's values, ordered as ``ORDER BY -count, value`` would."""
    counts = {
        name: Counter(row[field] for row in rows) for name, field in fields.items()
    }
    tied = set()
    for counter in counts.values():
        repeats = Counter(counter.values())
        tied.update(
            value
            for value, count in counter.items()
            if value is not None and repeats[count] > 1
        )
    order = _collation_order(sorted(tied)) if tied else {}
    return {
        name: [
            FacetCount(value=value, count=count)
            for value, count in sorted(
                counter.items(),
                key=lambda item: (-item[1], item[0] is None, order.get(item[0], 0)),
            )
        ]
        for name, counter in counts.items()
    }


def _sub_goal_facet(calls: QuerySet) -> list[dict[str, Any]]:
    pinned = HostedHarnessJob.no_workspace_objects.filter(
        test_execution_id__in=calls.order_by().values("test_execution_id"),
        suite_version__isnull=False,
    ).exists()
    sub_goals = Counter()
    metadata_rows = (
        calls.order_by()
        .annotate(result_sub_goals=_result_sub_goals_expression(pinned=pinned))
        .values_list("result_sub_goals", flat=True)
        .iterator(chunk_size=2000)
    )
    for values in metadata_rows:
        if not isinstance(values, list):
            continue
        for value in values:
            name = value.get("name") if isinstance(value, dict) else value
            if name:
                sub_goals[str(name)] += 1
    return [
        {"value": value, "count": count}
        for value, count in sorted(
            sub_goals.items(), key=lambda item: (-item[1], item[0].lower())
        )
    ]


def row_facets(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Facets of call-value rows; the scenario enums leave out Ungrouped, as
    ``field_catalogue`` does."""
    facets = cast(dict[str, list[dict[str, Any]]], _value_facets(rows, ROW_FACETS))
    for key in ENUM_FILTERS:
        facets[key] = [one for one in facets[key] if one["value"] != UNGROUPED]
    return facets


def facet_level_labels(facets: dict[str, Any]) -> dict[str, str]:
    """The Scenarios tab's names for the attack, task and sub-goal facet values."""
    return {
        one["value"]: level_label(one["value"])
        for key in ("attack", "task", "sub_goal")
        for one in facets.get(key) or []
    }


# How far an actor got in one call, as `call_actor_delivery` reads it, in SQL over one summary entry `e`.
_DELIVERY_SQL = """
CASE
  WHEN jsonb_typeof(e -> 'delivered') = 'number' AND (e ->> 'delivered')::numeric > 0 THEN 'delivered'
  WHEN jsonb_typeof(e -> 'acted') = 'number' AND (e ->> 'acted')::numeric > 0 THEN 'acted'
  WHEN e -> 'triggered' IS NOT NULL
       AND e -> 'triggered' NOT IN ('false'::jsonb, 'null'::jsonb, '0'::jsonb, '""'::jsonb) THEN 'dropped'
  WHEN e -> 'drawn' = 'false'::jsonb THEN 'not_drawn'
  ELSE 'not_triggered'
END
"""


def _call_actor_facet(calls: QuerySet) -> list[CallActorFacetValue]:
    """Calls per actor planned for them, by name and by how far it got; none when no run call had one. Counted by
    the database in one aggregate over the calls' actor summaries on Postgres; read call by call elsewhere."""
    database = router.db_for_read(calls.model)
    if connections[database].vendor != "postgresql":
        return _call_actor_facet_python(calls)
    calls_sql, calls_params = (
        calls.order_by().values("id", "call_metadata").query.sql_with_params()
    )
    sql = f"""
        WITH summaries AS (
            SELECT c.id, c.call_metadata -> 'harness_call_actors' -> 'summary' AS summary
            FROM ({calls_sql}) c
        ), planned AS (
            SELECT s.id, e ->> 'actor' AS actor, e ->> 'name' AS name, {_DELIVERY_SQL} AS delivery
            FROM summaries s,
                 jsonb_array_elements(
                     CASE WHEN jsonb_typeof(s.summary) = 'array' THEN s.summary ELSE '[]'::jsonb END
                 ) AS e
            WHERE jsonb_typeof(e) = 'object' AND COALESCE(e ->> 'actor', '') <> ''
        )
        SELECT actor, min(name), delivery, count(*) FROM planned
        WHERE delivery <> 'not_drawn' GROUP BY actor, delivery
        UNION ALL
        SELECT NULL, NULL, NULL, count(*) FROM summaries s
        WHERE s.id NOT IN (SELECT p.id FROM planned p WHERE p.delivery <> 'not_drawn')
    """  # noqa: S608 - the calls' own query; every value is a parameter
    with connections[database].cursor() as cursor:
        cursor.execute(sql, calls_params)
        found = cursor.fetchall()
    counts: Counter = Counter()
    deliveries: defaultdict[str, Counter] = defaultdict(Counter)
    names = {NO_CALL_ACTOR: SIMULATED_USER_ONLY}
    for actor, name, delivery, count in found:
        if actor is None:
            if count:
                counts[NO_CALL_ACTOR] += int(count)
            continue
        counts[actor] += int(count)
        deliveries[actor][delivery] += int(count)
        names.setdefault(actor, str(name or actor))
    return _actor_facet_values(counts, deliveries, names)


def _actor_facet_values(
    counts: Counter, deliveries: defaultdict[str, Counter], names: dict[str, str]
) -> list[CallActorFacetValue]:
    if set(counts) <= {NO_CALL_ACTOR}:
        return []
    return [
        {
            "value": value,
            "count": count,
            "label": names[value],
            "delivered": deliveries[value]["delivered"],
            "acted": deliveries[value]["acted"],
            "dropped": deliveries[value]["dropped"],
            "not_triggered": deliveries[value]["not_triggered"],
        }
        for value, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]


def planned_call_actors(summary: Any) -> list[dict[str, Any]]:
    """The actors a call's ``harness_call_actors.summary`` planned and drew."""
    return [
        one
        for one in (summary if isinstance(summary, list) else [])
        if isinstance(one, dict)
        and one.get("actor")
        and call_actor_delivery(one) != "not_drawn"
    ]


def call_actor_keys(summary: Any) -> list[str]:
    """The actor facet's keys a call counts under: its planned actors, else none."""
    keys = [str(one["actor"]) for one in planned_call_actors(summary)]
    return list(dict.fromkeys(keys)) or [NO_CALL_ACTOR]


def _call_actor_facet_python(calls: QuerySet) -> list[CallActorFacetValue]:
    """The actor facet read call by call: the reference the database's aggregate matches."""
    counts: Counter = Counter()
    deliveries: defaultdict[str, Counter] = defaultdict(Counter)
    names = {NO_CALL_ACTOR: SIMULATED_USER_ONLY}
    summaries = (
        calls.order_by()
        .values_list("call_metadata__harness_call_actors__summary", flat=True)
        .iterator(chunk_size=2000)
    )
    for summary in summaries:
        planned = planned_call_actors(summary)
        for one in planned:
            key = str(one["actor"])
            counts[key] += 1
            deliveries[key][call_actor_delivery(one)] += 1
            names.setdefault(key, str(one.get("name") or key))
        if not planned:
            counts[NO_CALL_ACTOR] += 1
    return _actor_facet_values(counts, deliveries, names)


def run_call_facets(
    rows: Callable[[], list[dict[str, Any]]],
    calls: Callable[[], QuerySet],
    facets_cache_key: str | None = None,
    *,
    timeout: int = 60 * 60,
) -> dict[str, list[dict[str, Any]]]:
    """Facets of the call-value rows; ``calls`` are the same calls, unannotated."""
    if facets_cache_key:
        try:
            cached = cache.get(facets_cache_key)
        except Exception:  # noqa: BLE001 - cache backend failure fails open to DB query
            logger.warning("Could not read cached run call facets", exc_info=True)
            cached = None
        if cached is not None:
            return cached
    facets = row_facets(rows())
    facets["sub_goal"] = _sub_goal_facet(calls())
    facets["actor"] = cast(list[dict[str, Any]], _call_actor_facet(calls()))
    if facets_cache_key:
        try:
            cache.set(facets_cache_key, facets, timeout=timeout)
        except Exception:  # noqa: BLE001 - cache backend failure fails open after facets built
            logger.warning("Could not cache run call facets", exc_info=True)
    return facets


def _breakdown_run_calls(queryset: QuerySet, field: str) -> list[dict[str, Any]]:
    orm_fields = {
        "goal": "result_goal",
        "scenario": "result_scenario",
        "provider": "result_provider",
        "modality": "simulation_call_type",
    }
    orm_field = orm_fields[field]
    if field == "scenario":
        rows = (
            queryset.order_by()
            .values("result_scenario_key")
            .annotate(
                scenario_label=Max("result_scenario"),
                **_aggregate_expressions(include_percentiles=False),
            )
        )
        result = [
            {
                "scenario": str(values["scenario_label"] or "Unknown"),
                "scenario_key": str(values["result_scenario_key"]),
                **_summary_from_values(values),
            }
            for values in rows
        ]
    else:
        rows = (
            queryset.order_by()
            .values(orm_field)
            .annotate(**_aggregate_expressions(include_percentiles=False))
        )
        result = [
            {field: str(values[orm_field] or "Unknown"), **_summary_from_values(values)}
            for values in rows
        ]
    return sorted(result, key=lambda row: (-row["total"], row[field].lower()))


def build_run_comparison(
    execution: TestExecution,
    queryset: QuerySet,
    *,
    against: TestExecution | None = None,
    with_pairs: bool = False,
    live_evals: LiveEvals | None = None,
) -> dict[str, Any]:
    """Compare scenario verdicts with ``against``, else the immediately preceding
    completed run.

    Only scenarios evaluated in both runs participate. A scenario passes when every
    evaluated trial passed; any evaluated failure makes it failing. Infrastructure
    errors and unevaluated trials do not invent a verdict.

    ``with_pairs`` also judges each scenario on its pass rate over trials, where a
    trial passes when all its sub-goal checks held (see ``run_compare``), and adds
    ``pairs``, ``summary`` and ``versions``.
    """
    from simulate.services import run_compare

    def verdicts(
        calls: QuerySet,
    ) -> tuple[dict[str, bool], dict[str, str], dict[str, run_compare.ScenarioTrials]]:
        counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        labels: dict[str, str] = {}
        trials: dict[str, run_compare.ScenarioTrials] = {}
        fields = ["result_scenario_key", "result_scenario", "result_outcome"]
        calls = calls.order_by().exclude(NOT_COMPARABLE)
        if with_pairs:
            calls = calls.annotate(
                result_receipt_sub_goals=_json_value(
                    "call_metadata", "hosted_harness_receipt", "sub_goals"
                ),
                result_harness_status=_json_text(
                    "call_metadata", "harness_outcome_status"
                ),
                result_unverified=_json_value("call_metadata", UNVERIFIED_KEY),
                result_failure_domain=_json_text(
                    "call_metadata", "hosted_harness_receipt", "failure", "domain"
                ),
                result_verdict_withheld=Case(
                    When(_SILENT_AGENT_SKIP, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                ),
            )
            fields += [
                "result_eval_outcome",
                "result_receipt_sub_goals",
                "result_harness_status",
                "result_unverified",
                "result_failure_domain",
                "result_required_rule",
                "result_verdict_withheld",
            ]
        for scenario_key, scenario_label, outcome, *trial in calls.values_list(
            *fields
        ).iterator(chunk_size=2000):
            key = str(scenario_key)
            labels[key] = str(scenario_label or key)
            if outcome == "passed":
                counts[key][0] += 1
            elif outcome == "failed":
                counts[key][1] += 1
            if trial:
                (
                    eval_outcome,
                    sub_goals,
                    harness_status,
                    unverified,
                    failure_domain,
                    required_rule,
                    silent_agent,
                ) = trial
                if isinstance(sub_goals, list):
                    effective_sub_goals = (
                        withheld_sub_goals(sub_goals) if silent_agent else sub_goals
                    )
                    effective_sub_goals = graded_sub_goals(
                        effective_sub_goals, unverified or []
                    )
                else:
                    effective_sub_goals = None
                effective_harness_status = (
                    "inconclusive"
                    if silent_agent
                    and str(harness_status or "").lower() in HARNESS_PASSED
                    else harness_status
                )
                trials.setdefault(key, run_compare.ScenarioTrials(labels[key])).add(
                    effective_sub_goals,
                    effective_harness_status,
                    outcome,
                    eval_outcome,
                    {"domain": failure_domain} if failure_domain else None,
                    judged=bool(required_rule),
                )
        return (
            {
                scenario: failed == 0
                for scenario, (passed, failed) in counts.items()
                if passed or failed
            },
            labels,
            trials,
        )

    previous = against or (
        user_executions()
        .filter(
            run_test=execution.run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            created_at__lt=execution.created_at,
        )
        .order_by("-created_at")
        .first()
    )
    if previous is None:
        comparison: dict[str, Any] = {
            "available": False,
            "previous_execution_id": None,
            "shared_scenarios": 0,
            "newly_passing": [],
            "newly_failing": [],
        }
        if with_pairs:
            current_trials = verdicts(queryset)[2]
            pairs, summary = run_compare.scenario_pairs(current_trials, {})
            summary["excluded_not_comparable"] = queryset.filter(NOT_COMPARABLE).count()
            current_versions = run_compare.run_versions([execution.id])[
                str(execution.id)
            ]
            comparison.update(
                pairs=pairs,
                summary=summary,
                versions={"current": current_versions, "against": None},
                comparability=run_compare.comparability(current_versions, None),
            )
        return comparison
    # ``live_evals`` belong to ``execution``'s run test; reuse them only there.
    previous_live_evals = (
        live_evals if previous.run_test_id == execution.run_test_id else None
    )
    previous_calls = run_calls_queryset(previous, live_evals=previous_live_evals)
    current_verdicts, current_labels, current_trials = verdicts(queryset)
    previous_verdicts, _, previous_trials = verdicts(previous_calls)
    shared = sorted(current_verdicts.keys() & previous_verdicts.keys())
    comparison = {
        "available": True,
        "previous_execution_id": str(previous.id),
        "shared_scenarios": len(shared),
        "newly_passing": [
            current_labels[scenario]
            for scenario in shared
            if current_verdicts[scenario] and not previous_verdicts[scenario]
        ],
        "newly_failing": [
            current_labels[scenario]
            for scenario in shared
            if not current_verdicts[scenario] and previous_verdicts[scenario]
        ],
    }
    if with_pairs:
        comparison.update(
            _run_pairs(execution, previous, current_trials, previous_trials)
        )
        # Trials of either run that did not start from the seeded records, left out of every verdict.
        comparison["summary"]["excluded_not_comparable"] = (
            queryset.filter(NOT_COMPARABLE).count()
            + previous_calls.filter(NOT_COMPARABLE).count()
        )
    return comparison


def _run_pairs(
    execution: TestExecution,
    previous: TestExecution,
    current_trials: dict[str, Any],
    previous_trials: dict[str, Any],
) -> dict[str, Any]:
    """The pairs of two runs, with the bands read from their suite versions."""
    from simulate.services import run_compare

    versions = run_compare.run_versions([execution.id, previous.id])
    current_versions = versions[str(execution.id)]
    previous_versions = versions[str(previous.id)]
    environments = [
        (one["environment"] or {}).get("id")
        for one in (current_versions, previous_versions)
    ]
    digests = (
        run_compare.sub_goal_digests(environments)
        if all(environments) and environments[0] != environments[1]
        else {}
    )
    current_suite, previous_suite = (
        (pinned["suite"] or {}).get("id")
        for pinned in (current_versions, previous_versions)
    )
    # Bands read from the older run to the newer, whichever one is compared against:
    # by suite lineage, as a rerun or a picked version can pin an older suite, else
    # by when the runs were made.
    against_is_newer = run_compare.suite_is_newer(previous_suite, current_suite)
    if against_is_newer is None:
        against_is_newer = previous.created_at > execution.created_at
    newer, older = (
        (previous_trials, current_trials)
        if against_is_newer
        else (current_trials, previous_trials)
    )
    newer_suite, older_suite = (
        (previous_suite, current_suite)
        if against_is_newer
        else (current_suite, previous_suite)
    )
    pairs, summary = run_compare.scenario_pairs(
        current_trials,
        previous_trials,
        digests=digests.get(environments[0]),
        against_digests=digests.get(environments[1]),
        removed=run_compare.removed_keys(
            older_suite, newer_suite, older.keys() - newer.keys()
        ),
        not_run=run_compare.suite_members(older_suite, newer.keys() - older.keys()),
        against_is_newer=against_is_newer,
    )
    changed = run_compare.changed_tests(
        current_suite,
        previous_suite,
        environments[0],
        environments[1],
        current_trials.keys() & previous_trials.keys(),
    )
    for pair in pairs:
        pair["changed_test"] = pair["scenario_key"] in changed
    # Runs of other splits or versions keep their pairs, but no verdict between them.
    comparability = run_compare.comparability(current_versions, previous_versions)
    if not comparability["comparable"]:
        run_compare.withhold_verdicts(pairs, summary)
    return {
        "pairs": pairs,
        "summary": summary,
        "versions": {"current": current_versions, "against": previous_versions},
        "comparability": comparability,
    }


def cell_expressions(eval_id: str, live: LiveEval | None) -> tuple[Any, Q, Q, Q]:
    """One evaluation cell's score, pass, fail and measured expressions.

    These are the expressions the run's per-evaluation figures use: a live
    config grades by its binding settings, and any other key by the config-less
    rule. Analytics surfaces aggregate them so they grade each cell the same way.
    """
    if live is None:
        score = _eval_score(eval_id)
        passed_q = _eval_verdict_q(
            {eval_id}, [True, "true", "pass", "passed", "success", "successful"]
        )
        failed_q = _eval_verdict_q(
            {eval_id},
            [False, "false", "fail", "failed", "failure", "unsuccessful"],
        )
    else:
        score, passed_q, failed_q = _configured_eval_verdict(
            eval_id, live.config, live.spec
        )
    return score, passed_q, failed_q, _eval_measured_q(eval_id)


def build_run_reliability(execution: TestExecution) -> dict[str, Any]:
    return build_reliability(
        run_calls_queryset(execution), execution.trials, ended=run_ended(execution)
    )


def build_run_analytics(execution: TestExecution) -> dict[str, Any]:
    from simulate.services.hosted_harness_ingestion import (
        live_web_run_metrics_from_rows,
    )
    from simulate.services.run_dashboard_v3 import (
        build_run_dashboard,
        dashboard_call_rows,
    )
    from simulate.services.run_outcome import call_outcome_counts, run_outcome

    # One eval-config load serves scoring and every same-run-test queryset.
    live_evals = live_eval_specs(execution.run_test_id)
    queryset = run_calls_queryset(execution, live_evals=live_evals)
    configs, _ = build_evaluation_catalog(execution, live_evals=live_evals)

    risk = _breakdown_run_calls(queryset, "scenario")
    # Weakest first; slices with too few evaluated calls to rank go last.
    risk.sort(
        key=lambda item: (
            item["measured"] < MIN_RANKED_SLICE,
            item["pass_rate"] is None,
            item["pass_rate"] or 0,
            -item["total"],
        )
    )
    # One per-call row read feeds the turn distribution below and every
    # dashboard chart built from rows (breakdowns, CSAT, response time, tools,
    # tails, short-run series), totals included; the dashboard aggregate holds
    # the remaining SQL scalars (averages, sums, percentiles).
    call_rows = dashboard_call_rows(queryset=queryset)
    turn_counts = Counter(
        (row["result_turn_count"], row["result_outcome"])
        for row in call_rows
        if row["result_turn_count"] is not None
    )
    turn_distribution: dict[int, dict[str, Any]] = {}
    # ORDER BY the raw float turn count, so a later float overwrites the same int.
    for (turn_count, outcome), count in sorted(
        turn_counts.items(), key=lambda item: item[0][0]
    ):
        turn = int(turn_count)
        bucket = turn_distribution.setdefault(
            turn, {"turn_count": turn, **dict.fromkeys(OUTCOMES, 0)}
        )
        bucket[outcome] = count

    evaluation_expressions = {}
    for config in configs:
        eval_id = config["id"]
        score, passed_q, failed_q, _ = cell_expressions(
            eval_id, live_evals.get(eval_id)
        )
        evaluation_expressions[f"passed_{eval_id}"] = Count("id", filter=passed_q)
        evaluation_expressions[f"failed_{eval_id}"] = Count("id", filter=failed_q)
        evaluation_expressions[f"present_{eval_id}"] = Count(
            "id", filter=Q(eval_outputs__has_key=eval_id)
        )
        evaluation_expressions[f"errored_{eval_id}"] = Count(
            "id", filter=_eval_errored_q(eval_id)
        )
        evaluation_expressions[f"input_missing_{eval_id}"] = Count(
            "id", filter=_eval_input_missing_q(eval_id)
        )
        evaluation_expressions[f"score_{eval_id}"] = Avg(score)
    cost_fields = {
        "stt": "stt_cost_cents",
        "llm": "llm_cost_cents",
        "tts": "tts_cost_cents",
        "storage": "storage_cost_cents",
        "customer": "customer_cost_cents",
    }
    cost_expressions = {}
    for key, field in cost_fields.items():
        cost_expressions[f"{key}_total"] = Sum(field)
        cost_expressions[f"{key}_measured"] = Count(field)
    evaluation_values = queryset.aggregate(
        **_aggregate_expressions(),
        **evaluation_expressions,
        **cost_expressions,
    )
    summary = _summary_from_values(evaluation_values)
    evaluations = []
    for config in configs:
        eval_id = config["id"]
        passed = evaluation_values.get(f"passed_{eval_id}") or 0
        failed = evaluation_values.get(f"failed_{eval_id}") or 0
        measured = passed + failed
        present = evaluation_values.get(f"present_{eval_id}") or 0
        evaluations.append(
            {
                "id": eval_id,
                "name": config["name"],
                "passed": passed,
                "failed": failed,
                "measured": measured,
                # The evaluator ran but could not produce a verdict; not a fail.
                "errored": evaluation_values.get(f"errored_{eval_id}") or 0,
                # Stored, but not graded: an input was empty on the call.
                "input_missing": evaluation_values.get(f"input_missing_{eval_id}") or 0,
                "missing": summary["total"] - present,
                "pass_rate": round(passed / measured * 100, 2) if measured else None,
                "average_score": evaluation_values.get(f"score_{eval_id}"),
                "required": eval_id in live_evals
                and is_required(live_evals[eval_id].config),
            }
        )

    failure_rows = (
        queryset.filter(GRADED_FAILURE)
        .annotate(
            failure_reason=Case(
                When(
                    Q(result_outcome="failed")
                    & Q(call_metadata__harness_outcome_status__in=list(HARNESS_FAILED)),
                    then=Value("Task checks failed"),
                ),
                When(result_outcome="failed", then=Value("Evaluation failure")),
                default=Coalesce(
                    NullIf(F("ended_reason"), Value("")),
                    NullIf(F("error_message"), Value("")),
                    F("status"),
                    Value("Unknown"),
                    output_field=CharField(),
                ),
                output_field=CharField(),
            )
        )
        .order_by()
        .values("failure_reason")
        .annotate(failures=Count("id"))
    )
    failure_counts = Counter(
        {str(row["failure_reason"]): row["failures"] for row in failure_rows}
    )
    failure_total = sum(failure_counts.values())

    cost_breakdown = {
        key: {
            "total": evaluation_values[f"{key}_total"],
            "measured": evaluation_values[f"{key}_measured"],
            "calls": summary["total"],
        }
        for key in cost_fields
    }

    siblings = list(
        user_executions()
        .filter(
            run_test=execution.run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        .order_by("-created_at")
        .values("id", "started_at")[:20]
    )
    trend_queryset = run_calls_queryset(
        execution, [sibling["id"] for sibling in siblings], live_evals=live_evals
    )
    trend_rows = (
        trend_queryset.exclude(NOT_COMPARABLE)
        .order_by()
        .values("test_execution_id")
        .annotate(**_aggregate_expressions(include_percentiles=False))
    )
    trend_summaries = {
        row["test_execution_id"]: _summary_from_values(row) for row in trend_rows
    }
    trend_excluded = dict(
        trend_queryset.filter(NOT_COMPARABLE)
        .order_by()
        .values("test_execution_id")
        .annotate(excluded=Count("id"))
        .values_list("test_execution_id", "excluded")
    )
    trends = [
        {
            "execution_id": str(sibling["id"]),
            "started_at": sibling["started_at"],
            **trend_summaries.get(sibling["id"], _summary_from_values({})),
            "excluded_not_comparable": trend_excluded.get(sibling["id"], 0),
        }
        for sibling in reversed(siblings)
    ]
    reliability = build_reliability(
        queryset, execution.trials, ended=run_ended(execution)
    )
    run_trials = trial_pass_from(*trial_outcomes(queryset))
    comparison = build_run_comparison(execution, queryset, live_evals=live_evals)
    return {
        "execution": {
            "id": str(execution.id),
            "name": execution.run_test.name,
            "started_at": execution.started_at,
            "completed_at": execution.completed_at,
        },
        "summary": {
            **summary,
            "evaluators": len(configs),
            **run_trials,
            # The run's verdict from its calls, by the rule the runs list reads.
            "outcome_status": run_outcome(
                status=execution.status,
                counts=call_outcome_counts(
                    summary["outcomes"],
                    environment_errors=evaluation_values["environment_errors"],
                ),
            )["outcome_status"],
            "live_web_metrics": live_web_run_metrics_from_rows(
                call_rows, only_if_present=True
            ),
        },
        "scenario_risk": risk,
        "reliability": reliability,
        "turn_distribution": list(turn_distribution.values()),
        "evaluations": sorted(
            evaluations,
            key=lambda row: (
                row["pass_rate"] is None,
                row["pass_rate"] or 0,
                row["name"],
            ),
        ),
        "dashboard": build_run_dashboard(
            queryset,
            summary,
            evaluations,
            risk,
            comparison,
            trials=run_trials,
            call_rows=call_rows,
        ),
        "failure_breakdown": [
            {
                "reason": reason,
                "failures": count,
                "share": round(count / failure_total * 100, 2) if failure_total else 0,
            }
            for reason, count in failure_counts.most_common()
        ],
        "distributions": {
            "duration_seconds": summary["duration"],
            "latency_ms": summary["latency"],
            "tokens": summary["tokens"],
            "cost_cents": summary["cost_cents"],
        },
        "cost_breakdown_cents": cost_breakdown,
        "provider_breakdown": _breakdown_run_calls(queryset, "provider"),
        "modality_breakdown": _breakdown_run_calls(queryset, "modality"),
        "trends": trends,
    }
