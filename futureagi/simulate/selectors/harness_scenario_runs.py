"""Read-only per-scenario run outcomes and per-trial breakdowns over existing tables."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from enum import StrEnum
from typing import Any, TypedDict
from uuid import UUID

from django.core.exceptions import EmptyResultSet
from django.db import connections, router
from django.db.models import (
    BooleanField,
    Case,
    Count,
    F,
    OuterRef,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce

from simulate.models import (
    CallExecution,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
    TestExecution,
)
from simulate.selectors.runs import user_environment_runs, user_executions
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_scenario_tags import known_keys
from simulate.services.harness_versioning.read import version_not_found
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.run_reliability_v3 import NOT_COMPARABLE
from simulate.services.run_results_v3_queries import trial_calls_queryset

DEFAULT_RECENT_RUNS = 3
DEFAULT_DETAIL_RUNS = 10
MAX_DETAIL_RUNS = 25


class ScenarioRunOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    FLAKY = "flaky"
    INCONCLUSIVE = "inconclusive"


ALL_SCENARIO_RUN_OUTCOMES: tuple[str, ...] = tuple(
    outcome.value for outcome in ScenarioRunOutcome
)


class ScenarioRecentRun(TypedDict):
    test_execution_id: str
    run_number: int | None
    outcome: ScenarioRunOutcome
    passed_trials: int
    failed_trials: int
    inconclusive_trials: int
    total_trials: int
    suite_version_id: str | None
    suite_version_label: str | None
    agent_version_label: str | None
    stale: bool
    completed_at: str | None


class ScenarioTrialOutcome(TypedDict):
    trial_index: int
    call_execution_id: str
    outcome: str
    comparable: bool


class ScenarioRunDetail(ScenarioRecentRun):
    trials: list[ScenarioTrialOutcome]


class ScenarioRunsPage(TypedDict):
    scenario_key: str
    runs: list[ScenarioRunDetail]
    truncated: bool


def _version_label(version_number: int | None) -> str | None:
    return f"v{version_number}" if version_number is not None else None


def _agent_version_label(
    version_name: str | None, version_number: int | None
) -> str | None:
    return version_name or _version_label(version_number)


def _scenario_outcome(*, passed: int, failed: int) -> ScenarioRunOutcome:
    if passed > 0 and failed > 0:
        return ScenarioRunOutcome.FLAKY
    if passed > 0:
        return ScenarioRunOutcome.PASSED
    if failed > 0:
        return ScenarioRunOutcome.FAILED
    return ScenarioRunOutcome.INCONCLUSIVE


def _resolved_scenario_key_expr() -> Coalesce:
    return Coalesce(
        F("hosted_harness_execution__source_scenario__scenario_key"),
        F("hosted_registration__scenario_key"),
        KT("call_metadata__harness_scenario_key"),
        Value(""),
        output_field=TextField(),
    )


def _ranked_runs_for_scenarios(
    environment: HostedHarnessJob,
    scenario_keys: set[str],
    *,
    max_rank: int,
) -> list[tuple[str, UUID, UUID, int]]:
    """Return top ``max_rank`` completed runs per scenario_key using SQL ROW_NUMBER()."""
    if not scenario_keys or max_rank <= 0:
        return []
    eligible_runs = user_environment_runs(environment).filter(
        test_execution__isnull=False,
        state=HostedHarnessJob.State.COMPLETED,
        test_execution__status=TestExecution.ExecutionStatus.COMPLETED,
    )
    matched = (
        CallExecution.objects.filter(
            test_execution_id__in=eligible_runs.values("test_execution_id")
        )
        .annotate(
            resolved_scenario_key=_resolved_scenario_key_expr(),
            run_completed_at=F("test_execution__completed_at"),
            run_created_at=F("test_execution__hosted_harness_job__created_at"),
            run_job_id=F("test_execution__hosted_harness_job__id"),
        )
        .filter(resolved_scenario_key__in=scenario_keys)
        .order_by()
        .values(
            "resolved_scenario_key",
            "test_execution_id",
            "run_job_id",
            "run_completed_at",
            "run_created_at",
        )
        .distinct()
    )
    db_alias = router.db_for_read(CallExecution)
    try:
        inner_sql, inner_params = matched.query.get_compiler(using=db_alias).as_sql()
    except EmptyResultSet:
        return []
    ranked_sql = (
        "SELECT resolved_scenario_key, test_execution_id, run_job_id, rn "
        "FROM ("
        "  SELECT resolved_scenario_key, test_execution_id, run_job_id, "
        "         ROW_NUMBER() OVER ("
        "           PARTITION BY resolved_scenario_key "
        "           ORDER BY run_completed_at DESC NULLS LAST, "
        "                    run_created_at DESC, "
        "                    run_job_id DESC"
        "         ) AS rn "
        f"  FROM ({inner_sql}) AS matched_runs"
        ") AS ranked "
        "WHERE rn <= %s "
        "ORDER BY resolved_scenario_key, rn"
    )
    with connections[db_alias].cursor() as cursor:
        cursor.execute(ranked_sql, [*inner_params, max_rank])
        rows = cursor.fetchall()
    return [
        (str(key), UUID(str(exec_id)), UUID(str(job_id)), int(rank))
        for key, exec_id, job_id, rank in rows
    ]


def _load_runs_by_id(job_ids: set[UUID]) -> dict[UUID, HostedHarnessJob]:
    if not job_ids:
        return {}
    return {
        run.id: run
        for run in HostedHarnessJob.no_workspace_objects.filter(
            id__in=job_ids
        ).select_related("test_execution", "suite_version", "agent_version")
    }


def _run_numbers(execution_ids: list[UUID]) -> dict[UUID, int]:
    if not execution_ids:
        return {}
    return dict(
        TestExecution.no_workspace_objects.filter(id__in=execution_ids)
        .annotate(
            run_number=Subquery(
                user_executions()
                .filter(
                    run_test=OuterRef("run_test"),
                    created_at__lte=OuterRef("created_at"),
                )
                .values("run_test")
                .annotate(total=Count("id"))
                .values("total")
            )
        )
        .values_list("id", "run_number")
    )


def _resolve_suite_version_id(
    environment: HostedHarnessJob,
    suite_version_id: UUID | None,
) -> UUID | None:
    """Verify an explicit suite version belongs to this environment; default to active suite."""
    if suite_version_id is None:
        return environment.suite_version_id
    try:
        resolved = (
            suite_version_id
            if isinstance(suite_version_id, UUID)
            else UUID(str(suite_version_id))
        )
    except ValueError as exc:
        raise version_not_found() from exc
    if resolved == environment.suite_version_id:
        return resolved
    if not HarnessSuiteVersion.no_workspace_objects.filter(
        job=environment, id=resolved
    ).exists():
        raise version_not_found()
    return resolved


def _stale_map(
    *,
    current_suite_version_id: UUID | None,
    run_suite_ids: set[UUID],
    scenario_keys: set[str],
) -> dict[tuple[UUID, str], bool]:
    """Compare each run suite member digest against the current suite version in one read."""
    if not current_suite_version_id or not scenario_keys:
        return {}
    other_suite_ids = {
        suite_id
        for suite_id in run_suite_ids
        if suite_id != current_suite_version_id
    }
    if not other_suite_ids:
        return {}
    all_suite_ids = other_suite_ids | {current_suite_version_id}
    digests: dict[tuple[UUID, str], str] = {}
    rows = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id__in=all_suite_ids,
        scenario_key__in=scenario_keys,
    ).values_list("suite_version_id", "scenario_key", "content")
    for suite_id, key, content in rows:
        digests[(suite_id, key)] = canonical_digest(
            content if isinstance(content, dict) else {}
        )
    stale: dict[tuple[UUID, str], bool] = {}
    for suite_id in other_suite_ids:
        for key in scenario_keys:
            current_digest = digests.get((current_suite_version_id, key))
            run_digest = digests.get((suite_id, key))
            stale[(suite_id, key)] = (
                current_digest is None
                or run_digest is None
                or current_digest != run_digest
            )
    return stale


def _run_entry(
    *,
    run: HostedHarnessJob,
    run_number: int | None,
    passed: int,
    failed: int,
    inconclusive: int,
    stale: bool,
) -> ScenarioRecentRun:
    execution = run.test_execution
    completed_at = execution.completed_at if execution is not None else None
    suite_version = run.suite_version
    agent_version = run.agent_version
    return ScenarioRecentRun(
        test_execution_id=str(run.test_execution_id),
        run_number=run_number,
        outcome=_scenario_outcome(passed=passed, failed=failed),
        passed_trials=passed,
        failed_trials=failed,
        inconclusive_trials=inconclusive,
        total_trials=passed + failed + inconclusive,
        suite_version_id=str(run.suite_version_id) if run.suite_version_id else None,
        suite_version_label=(
            _version_label(suite_version.version_number)
            if suite_version is not None
            else None
        ),
        agent_version_label=(
            _agent_version_label(
                agent_version.version_name, agent_version.version_number
            )
            if agent_version is not None
            else None
        ),
        stale=stale,
        completed_at=completed_at.isoformat() if completed_at is not None else None,
    )


def recent_runs_by_scenario(
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
    *,
    current_suite_version_id: UUID | None = None,
    limit_per_scenario: int = DEFAULT_RECENT_RUNS,
) -> dict[str, list[ScenarioRecentRun]]:
    """Return up to ``limit_per_scenario`` newest completed runs per scenario key."""
    wanted = {str(key) for key in scenario_keys if key}
    if not wanted or limit_per_scenario <= 0:
        return {}
    target_suite_version_id = _resolve_suite_version_id(
        environment, current_suite_version_id
    )
    ranked = _ranked_runs_for_scenarios(
        environment, wanted, max_rank=limit_per_scenario
    )
    if not ranked:
        return {key: [] for key in wanted}

    runs_by_id = _load_runs_by_id({job_id for _, _, job_id, _ in ranked})
    run_ids_by_test: dict[Any, list[Any]] = defaultdict(list)
    seen_exec_ids: set[UUID] = set()
    for _, exec_id, job_id, _ in ranked:
        if exec_id in seen_exec_ids:
            continue
        run = runs_by_id.get(job_id)
        if run is None or run.test_execution is None:
            continue
        seen_exec_ids.add(exec_id)
        run_ids_by_test[run.test_execution.run_test_id].append(exec_id)

    if not run_ids_by_test:
        return {key: [] for key in wanted}

    calls = (
        trial_calls_queryset(run_ids_by_test)
        .annotate(resolved_scenario_key=_resolved_scenario_key_expr())
        .filter(resolved_scenario_key__in=wanted)
    )
    grouped_rows = (
        calls.order_by()
        .values_list("test_execution_id", "resolved_scenario_key", "result_outcome")
        .annotate(
            comparable=Count("id", filter=~NOT_COMPARABLE),
            not_comparable=Count("id", filter=NOT_COMPARABLE),
        )
        .values_list(
            "test_execution_id",
            "resolved_scenario_key",
            "result_outcome",
            "comparable",
            "not_comparable",
        )
    )

    tallies: dict[tuple[UUID, str], dict[str, int]] = {}
    for exec_id, key, outcome, comparable, not_comparable in grouped_rows:
        bucket = tallies.setdefault(
            (exec_id, key), {"passed": 0, "failed": 0, "inconclusive": 0}
        )
        if outcome == ScenarioRunOutcome.PASSED:
            bucket["passed"] += comparable
        elif outcome == ScenarioRunOutcome.FAILED:
            bucket["failed"] += comparable
        else:
            bucket["inconclusive"] += comparable
        bucket["inconclusive"] += not_comparable

    used_exec_ids = list(seen_exec_ids)
    numbers = _run_numbers(used_exec_ids)
    used_suite_ids = {
        run.suite_version_id
        for run in runs_by_id.values()
        if run.suite_version_id is not None
    }
    stale = _stale_map(
        current_suite_version_id=target_suite_version_id,
        run_suite_ids=used_suite_ids,
        scenario_keys={key for key, _, _, _ in ranked},
    )

    result: dict[str, list[ScenarioRecentRun]] = {key: [] for key in wanted}
    for key, exec_id, job_id, _ in ranked:
        run = runs_by_id.get(job_id)
        if run is None:
            continue
        bucket = tallies.get((exec_id, key)) or {
            "passed": 0,
            "failed": 0,
            "inconclusive": 0,
        }
        is_stale = (
            stale.get((run.suite_version_id, key), False)
            if run.suite_version_id is not None
            else False
        )
        result[key].append(
            _run_entry(
                run=run,
                run_number=numbers.get(exec_id),
                passed=bucket["passed"],
                failed=bucket["failed"],
                inconclusive=bucket["inconclusive"],
                stale=is_stale,
            )
        )
    return result


def scenario_run_history(
    environment: HostedHarnessJob,
    scenario_key: str,
    *,
    current_suite_version_id: UUID | None = None,
    limit: int = DEFAULT_DETAIL_RUNS,
) -> ScenarioRunsPage:
    """Return bounded per-run trials for one scenario, newest first."""
    if scenario_key not in known_keys(environment, [scenario_key]):
        raise HostedHarnessError(
            "scenario_not_found",
            "No scenario of that key in this environment",
            status_code=404,
        )
    target_suite_version_id = _resolve_suite_version_id(
        environment, current_suite_version_id
    )
    bounded_limit = max(1, min(limit, MAX_DETAIL_RUNS))
    ranked = _ranked_runs_for_scenarios(
        environment, {scenario_key}, max_rank=bounded_limit + 1
    )
    if not ranked:
        return ScenarioRunsPage(scenario_key=scenario_key, runs=[], truncated=False)

    truncated = len(ranked) > bounded_limit
    page_ranked = ranked[:bounded_limit]
    runs_by_id = _load_runs_by_id({job_id for _, _, job_id, _ in page_ranked})

    run_ids_by_test: dict[Any, list[Any]] = defaultdict(list)
    page_runs: list[HostedHarnessJob] = []
    for _, exec_id, job_id, _ in page_ranked:
        run = runs_by_id.get(job_id)
        if run is None or run.test_execution is None:
            continue
        page_runs.append(run)
        run_ids_by_test[run.test_execution.run_test_id].append(exec_id)

    calls = (
        trial_calls_queryset(run_ids_by_test)
        .annotate(
            resolved_scenario_key=_resolved_scenario_key_expr(),
            resolved_trial_index=Coalesce(
                F("hosted_harness_execution__trial_index"), Value(1)
            ),
            is_not_comparable=Case(
                When(NOT_COMPARABLE, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
        .filter(resolved_scenario_key=scenario_key)
        .order_by("resolved_trial_index", "id")
        .values_list(
            "test_execution_id",
            "id",
            "resolved_trial_index",
            "result_outcome",
            "is_not_comparable",
        )
    )

    trials_by_exec: dict[UUID, list[ScenarioTrialOutcome]] = defaultdict(list)
    for exec_id, call_id, trial_index, outcome, not_comparable in calls:
        trials_by_exec[exec_id].append(
            ScenarioTrialOutcome(
                trial_index=int(trial_index),
                call_execution_id=str(call_id),
                outcome=str(outcome or ScenarioRunOutcome.INCONCLUSIVE),
                comparable=not bool(not_comparable),
            )
        )

    page_exec_ids = [
        run.test_execution_id
        for run in page_runs
        if run.test_execution_id is not None
    ]
    numbers = _run_numbers(page_exec_ids)
    suite_ids = {
        run.suite_version_id
        for run in page_runs
        if run.suite_version_id is not None
    }
    stale = _stale_map(
        current_suite_version_id=target_suite_version_id,
        run_suite_ids=suite_ids,
        scenario_keys={scenario_key},
    )

    details: list[ScenarioRunDetail] = []
    for run in page_runs:
        exec_id = run.test_execution_id
        if exec_id is None:
            continue
        trials = trials_by_exec.get(exec_id, [])
        passed = sum(
            1
            for trial in trials
            if trial["comparable"] and trial["outcome"] == ScenarioRunOutcome.PASSED
        )
        failed = sum(
            1
            for trial in trials
            if trial["comparable"] and trial["outcome"] == ScenarioRunOutcome.FAILED
        )
        inconclusive = len(trials) - passed - failed
        is_stale = (
            stale.get((run.suite_version_id, scenario_key), False)
            if run.suite_version_id is not None
            else False
        )
        summary = _run_entry(
            run=run,
            run_number=numbers.get(exec_id),
            passed=passed,
            failed=failed,
            inconclusive=inconclusive,
            stale=is_stale,
        )
        details.append(ScenarioRunDetail(**summary, trials=trials))

    return ScenarioRunsPage(
        scenario_key=scenario_key,
        runs=details,
        truncated=truncated,
    )
