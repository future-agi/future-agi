"""The one-pass call scan returns exactly the rows the SQL read model derives."""

import itertools
import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import CallExecution, Scenarios, SimulateEvalConfig, TestExecution
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario
from simulate.models.run_test import RunTest
from simulate.services import run_results_v3_page as page_module
from simulate.services import run_results_v3_scan as scan_module
from simulate.services.harness_scenarios import AuthoredPick
from simulate.services.run_results_v3 import build_call_rows, call_outcome
from simulate.services.run_results_v3_page import (
    CALL_VALUE_FIELDS,
    SCENARIO_ORDERINGS,
    SQL_ORDERED_FIELDS,
    _call_values,
    _score_expressions,
    run_calls_page,
)
from simulate.services.run_results_v3_queries import (
    apply_run_call_query,
    run_call_facets,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scan import scan_call_values, scan_run_verdicts
from simulate.services.run_results_v3_scoring import (
    judge_stored_eval,
    resolve_eval_scoring_spec,
)
from simulate.services.scoring_status import SCORING_ROW_FIELDS
from simulate.tests.eval_corpus import (
    _ABSENT,
    CORPUS_OUTPUT_TYPES,
    CORPUS_SPECS,
    _corpus_entries,
)
from simulate.utils.processing_outcomes import SILENT_AGENT_SKIP_REASON
from simulate.views.run_results_v3 import RunCallsV3QuerySerializer


def _assert_identical(actual: Any, expected: Any, path: str = "") -> None:
    assert type(actual) is type(expected), (path, actual, expected)
    if isinstance(expected, dict):
        assert list(actual) == list(expected), path
        for key in expected:
            _assert_identical(actual[key], expected[key], f"{path}.{key}")
    elif isinstance(expected, list):
        assert len(actual) == len(expected), path
        for index, (one, other) in enumerate(zip(actual, expected, strict=True)):
            _assert_identical(one, other, f"{path}[{index}]")
    else:
        assert actual == expected, (path, actual, expected)


def _orm_rows(
    execution: TestExecution, columns: list[dict[str, str]], ordering: str | None
) -> list[dict[str, Any]]:
    queryset = run_calls_queryset(execution)
    if ordering is not None:
        queryset = apply_run_call_query(queryset, {"ordering": ordering})
    return _call_values(queryset, columns, _score_expressions(execution, columns))


def _assert_parity(execution: TestExecution, columns: list[dict[str, str]]) -> None:
    for ordering in ("-started_at", "started_at"):
        _assert_identical(
            scan_call_values(execution, columns, ordering),
            _orm_rows(execution, columns, ordering),
        )
    # The model's default order breaks no ties, so compare the same set by call.
    by_id = {row["id"]: row for row in _orm_rows(execution, columns, None)}
    scanned = scan_call_values(execution, columns, "-started_at")
    assert len(scanned) == len(by_id)
    for row in scanned:
        _assert_identical(row, by_id[row["id"]])


@pytest.fixture
def run(organization, workspace):
    run_test = RunTest.objects.create(
        name="Scan run", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    scenario = Scenarios.objects.create(
        name="Scan scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    return execution, scenario


def _config(execution: TestExecution, organization, name: str, **template) -> str:
    binding = template.pop("binding", {})
    eval_template = EvalTemplate.objects.create(
        name=name, organization=organization, **template
    )
    return str(
        SimulateEvalConfig.objects.create(
            name=name,
            run_test=execution.run_test,
            eval_template=eval_template,
            config=binding,
        ).id
    )


ENTRIES = [
    None,
    {"status": "completed", "output": True},
    {"status": "completed", "output": False},
    {"status": "completed", "output": "Passed"},
    {"status": "completed", "output": " FAILED ", "output_type": "Pass/Fail"},
    {"status": "completed", "output": "passed", "output_type": " pass_fail "},
    {"status": "completed", "output": {"failure": False}},
    {"status": "completed", "output": {"failure": True}, "output_type": "pass/fail"},
    {"status": "completed", "output": {"failure": 0}, "output_type": "pass/fail"},
    {"status": "completed", "output": 0.8},
    {"status": "completed", "output": 80},
    {"status": "completed", "output": "65"},
    {"status": "completed", "output": " 0.3"},
    {"status": "completed", "output": "+1e-1"},
    {"status": "completed", "output": -2},
    {"status": "completed", "output": "yes"},
    {"status": "completed", "output": "No"},
    {"status": "completed", "output": "success"},
    {"status": "completed", "output": "safe"},
    {"status": "completed", "output": " Unsafe "},
    {"status": "completed", "output": ["SAFE", "maybe", "safe"]},
    {"status": "completed", "output": [["safe"]]},
    {"status": "completed", "output": [[["maybe"]]]},
    {"status": "completed", "output": [[[["maybe"]]]]},
    {"status": "completed", "output": ["x", [["Unsafe"]], 3, {"a": "safe"}]},
    {"status": "completed", "output": {"choice": "safe", "choices": [["maybe"]]}},
    {"status": "Completed", "output": 0.5},
    {"status": "completed", "output": 0.7},
    {"status": "completed", "output": 70},
    {"status": " Failed", "output": "passed"},
    {"status": "completed", "output": {"score": "abc"}},
    {"status": "completed", "output": {"failure": "true"}, "output_type": "pass/fail"},
    {"status": "completed", "output": {"choices": ["safe ", "\tunsafe"]}},
    {"status": "completed", "output": {"choice": "maybe"}},
    {"status": "completed", "output": {"choice": "maybe", "choices": []}},
    {"status": "completed", "output": {"choice": "nothing", "choices": ["maybe"]}},
    {"status": "completed", "output": {"score": 0.9}},
    {"status": "completed", "output": {"score": "0.9"}},
    {"status": "completed", "output": {"result": "pass"}},
    {"status": "completed", "output": {"value": 3, "score": None}},
    {"status": "completed", "output": {"label": "x"}},
    {"status": "completed", "output": {}},
    {"status": "completed", "output": []},
    {"status": "completed", "output": None},
    {"status": "completed", "output": ""},
    {"status": "completed"},
    {"output": 0.75},
    {"status": "", "output": "true"},
    {"status": " ERROR ", "output": "passed"},
    {"status": "failed", "output": 1},
    {"status": "Pending", "output": 1},
    {"status": "skipped", "output": "passed"},
    {"status": None, "output": "failed"},
    "passed",
    5,
    ["passed"],
    True,
    None,
]
NATIVE = [
    None,
    {"source": "harness", "status": "completed", "output": "PASS "},
    {"source": "harness", "status": "completed", "output": False},
    {"source": "harness", "status": "error", "output": "pass"},
    {"source": "harness", "status": "completed", "output": 1},
    {"source": "harness", "output": "unsuccessful"},
    {"source": "other", "status": "completed", "output": "fail"},
    {"source": "harness", "status": "skipped", "output": "fail"},
    "harness",
]


@pytest.mark.django_db
@pytest.mark.parametrize("bounded", [False, True], ids=["default", "bounded"])
def test_scored_calls_match_the_sql_read_model(run, organization, monkeypatch, bounded):
    execution, scenario = run
    if bounded:
        # Small batches and memos that start over often must not change a row.
        monkeypatch.setattr(scan_module, "_SCAN_BATCH_SIZE", 3)
        monkeypatch.setattr(scan_module, "_MEMO_TEXT_LIMIT", 64)
    eval_ids = [
        _config(
            execution,
            organization,
            "pass fail",
            output_type_normalized="pass_fail",
            pass_threshold=0.5,
        ),
        _config(
            execution,
            organization,
            "reversed percentage",
            output_type_normalized="percentage",
            pass_threshold=0.7,
            binding={"reverse_output": True},
        ),
        _config(
            execution,
            organization,
            "choices",
            output_type_normalized="deterministic",
            pass_threshold=0.5,
            choice_scores={"safe": 1.0, "unsafe": 0.0, "maybe": 0.4},
        ),
        _config(
            execution,
            organization,
            "reversed choices",
            output_type_normalized="deterministic",
            pass_threshold=0.5,
            choice_scores={"safe": 2, "unsafe": -1},
            binding={"reverse_output": True},
        ),
        _config(
            execution,
            organization,
            "no threshold",
            output_type_normalized="percentage",
            binding={"pass_threshold": "bad"},
        ),
        _config(
            execution,
            organization,
            "no threshold pass fail",
            output_type_normalized="pass_fail",
            binding={"pass_threshold": True},
        ),
    ]
    columns = [{"id": eval_id} for eval_id in [*eval_ids, "native-check", "loose"]]
    statuses = ["completed"] * 5 + ["failed", "pending", "ongoing", "cancelled"]
    harness_statuses = [None, None, "failed", "Passed", "passed", "error", "unknown", 1]
    started = timezone.now()
    for index in range(len(ENTRIES)):
        for offset in range(2):
            outputs = {
                eval_id: ENTRIES[(index + offset * 7 + position * 5) % len(ENTRIES)]
                for position, eval_id in enumerate(eval_ids)
            }
            outputs["native-check"] = NATIVE[(index + offset) % len(NATIVE)]
            outputs["loose"] = ENTRIES[(index * 3 + offset) % len(ENTRIES)]
            outputs = {
                key: value
                for key, value in outputs.items()
                if value is not None or (index + offset) % 4 == 0
            }
            call_number = index * 2 + offset
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status=statuses[call_number % len(statuses)],
                # Repeated and missing start times exercise the id tie-break.
                started_at=(
                    None
                    if call_number % 11 == 0
                    else started - timedelta(seconds=call_number // 3)
                ),
                call_metadata={
                    "harness_outcome_status": harness_statuses[
                        call_number % len(harness_statuses)
                    ]
                },
                eval_outputs=outputs,
            )
    _assert_parity(execution, columns)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "eval_outputs",
    [None, {}, [], "text", 3, ["{eval_id}"], ["other"], "{eval_id}"],
)
def test_eval_outputs_that_are_not_objects_match(run, organization, eval_outputs):
    execution, scenario = run
    eval_id = _config(
        execution,
        organization,
        "choices",
        output_type_normalized="deterministic",
        pass_threshold=0.5,
        choice_scores={"safe": 1.0},
    )
    if isinstance(eval_outputs, str):
        eval_outputs = eval_outputs.format(eval_id=eval_id)
    elif isinstance(eval_outputs, list):
        eval_outputs = [item.format(eval_id=eval_id) for item in eval_outputs]
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        eval_outputs=eval_outputs,
    )
    _assert_parity(execution, [{"id": eval_id}, {"id": "loose"}])


@pytest.mark.django_db
def test_run_without_configs_or_calls_matches(run):
    execution, scenario = run
    assert scan_call_values(execution, []) == []
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        eval_outputs={"native": {"source": "harness", "output": "pass"}},
    )
    _assert_parity(execution, [])
    _assert_parity(execution, [{"id": "native"}])


@pytest.mark.django_db
def test_metrics_and_goals_match(run, organization, workspace, user):
    execution, scenario = run
    dataset = Dataset.no_workspace_objects.create(
        name="Scan dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    columns = {
        name: Column.objects.create(
            dataset=dataset,
            name=name,
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        for name in ("use_case", "goal", "other")
    }

    def dataset_row(*cells):
        row = Row.objects.create(dataset=dataset, order=0)
        for name, value in cells:
            Cell.objects.create(
                dataset=dataset, column=columns[name], row=row, value=value
            )
        return row.id

    described = Scenarios.objects.create(
        name="Described",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
        metadata={"use_case": "", "goal": "Scenario goal"},
    )
    unnamed = Scenarios.objects.create(
        name="",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    calls = [
        ({"use_case": "Metadata use case", "goal": "Metadata goal"}, None, scenario),
        ({"use_case": "", "goal": "Metadata goal"}, None, scenario),
        ({"row_data": {"use_case": "", "goal": "Row goal"}}, None, scenario),
        (
            {},
            dataset_row(("goal", "Cell goal"), ("use_case", "Cell use case")),
            scenario,
        ),
        ({}, dataset_row(("goal", "Cell goal"), ("other", "Other")), scenario),
        ({}, dataset_row(("use_case", "")), described),
        ({}, dataset_row(("use_case", None), ("goal", "Later")), described),
        ({}, dataset_row(), described),
        ({}, uuid.uuid4(), unnamed),
        ({}, None, unnamed),
    ]
    metrics = [
        ({"avg_latency_ms": "12.5", "turn_count": 4, "csat_score": 7.5}, None, None),
        ({"avg_latency_ms": "abc", "bot_message_count": 3, "csat_score": 11}, 250, 13),
        ({"turn_count": "", "bot_message_count": "2", "total_tokens": 1234}, None, 7),
        ({"total_tokens": "1e3", "csat_score": "-1"}, 9, None),
        ({"total_tokens": " 12", "csat_score": "10"}, None, None),
        (None, None, None),
    ]
    for index, (metadata, row_id, call_scenario) in enumerate(calls):
        conversation, latency, cost = metrics[index % len(metrics)]
        CallExecution.objects.create(
            test_execution=execution,
            scenario=call_scenario,
            status="completed",
            call_metadata=metadata,
            row_id=row_id,
            duration_seconds=index * 10 or None,
            avg_agent_latency_ms=latency,
            customer_cost_cents=cost,
            avg_stop_time_after_interruption_ms=index or None,
            ai_interruption_count=index % 3 or None,
            conversation_metrics_data=conversation,
        )
    _assert_parity(execution, [])


@pytest.mark.django_db
@pytest.mark.parametrize("use_case,goal", [(None, "Scenario goal"), ("", "")])
def test_a_use_case_cell_without_a_value_still_shadows_the_goal_cell(
    run, organization, workspace, user, use_case, goal
):
    execution, _ = run
    dataset = Dataset.no_workspace_objects.create(
        name="Goal cells",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    for name, value in (("use_case", use_case), ("goal", "Cell goal")):
        column = Column.objects.create(
            dataset=dataset,
            name=name,
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        Cell.objects.create(dataset=dataset, column=column, row=row, value=value)
    scenario = Scenarios.objects.create(
        name="Goal scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
        metadata={"goal": "Scenario goal"},
    )
    CallExecution.objects.create(
        test_execution=execution, scenario=scenario, status="completed", row_id=row.id
    )
    (scanned,) = scan_call_values(execution, [])
    assert scanned["result_goal"] == goal
    _assert_parity(execution, [])


def _harness_job(organization, workspace, **fields) -> HostedHarnessJob:
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest="digest",
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={},
        **fields,
    )


@pytest.mark.django_db
def test_authored_scenarios_match(run, organization, workspace):
    execution, scenario = run
    sibling = TestExecution.objects.create(run_test=execution.run_test)
    environment = _harness_job(organization, workspace)
    own = _harness_job(
        organization,
        workspace,
        environment=environment,
        run_test=execution.run_test,
        test_execution=execution,
    )
    other = _harness_job(
        organization, workspace, run_test=execution.run_test, test_execution=sibling
    )

    def call(key: str | None) -> CallExecution:
        return CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            call_metadata={"harness_scenario_key": key} if key is not None else {},
        )

    def authored(job, key, **fields) -> HostedHarnessScenario:
        return HostedHarnessScenario.no_workspace_objects.create(
            job=job, scenario_key=key, **fields
        )

    authored(
        environment,
        "shared",
        use_case="Environment",
        name="Environment shared",
        persona={"accent": "Scottish", "name": "Older"},
        sub_goals=["older"],
    )
    authored(
        own,
        "shared",
        use_case="Own",
        name="Own shared",
        instruction="Ask for a refund",
        persona={"accent": "", "age_group": "adult", "name": "Ana"},
        coverage={"overlay": "jailbreak", "task": "refund"},
        sub_goals=["book", {"name": "pay"}],
    )
    authored(
        environment,
        "environment-only",
        use_case="",
        name="",
        persona={"name": 7},
        sub_goals=None,
    )
    authored(other, "sibling-only", use_case="Sibling", name="Sibling")
    authored(environment, "newest", use_case="Environment newest", instruction="Env")
    authored(own, "newest", use_case="Own", persona=["not", "object"])
    linked_call = call("shared")
    authored(
        other,
        "linked",
        call_execution=linked_call,
        use_case="Linked",
        name="Linked",
        instruction="Linked situation",
        persona={"name": ""},
        coverage={"task": "linked task"},
        sub_goals=[],
    )
    for key in ("shared", "environment-only", "sibling-only", "newest", "", None):
        call(key)
    _assert_parity(execution, [])


@pytest.mark.parametrize("rank", ["linked", "own_job", "environment"])
def test_newest_authored_scenario_wins_within_a_rank(rank):
    # The schema allows one row per rank for a call, so the rows are built here;
    # the SQL read model orders them by ``match_rank, -created_at``.
    call_id, own_job, environment = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    job = environment if rank == "environment" else own_job
    linked = call_id if rank == "linked" else None
    now = timezone.now()
    older, newer = (
        SimpleNamespace(
            job_id=job,
            scenario_key="repeated",
            call_execution_id=linked,
            created_at=created_at,
            use_case=use_case,
        )
        for created_at, use_case in (
            (now - timedelta(hours=1), "Older"),
            (now, "Newer"),
        )
    )

    # The older row comes first, so row order alone cannot pick the newer one.
    authored = AuthoredPick([older, newer], {own_job}, {own_job, environment})

    assert authored.pick(call_id, "repeated") == newer


@pytest.mark.django_db
def test_keys_the_sql_reads_as_text_match(run, organization, workspace):
    execution, scenario = run
    own = _harness_job(
        organization,
        workspace,
        run_test=execution.run_test,
        test_execution=execution,
    )
    # SQL drops only '' keys and reads a JSON number as its text; the scan must
    # too, unlike authored_scenarios_for_calls, which strips its keys.
    for key, use_case in (("  ", "Blank key"), ("5", "Numeric key")):
        HostedHarnessScenario.no_workspace_objects.create(
            job=own, scenario_key=key, use_case=use_case
        )
    for key in ("  ", 5, ""):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            call_metadata={"harness_scenario_key": key},
        )
    goals = {row["result_goal"] for row in scan_call_values(execution, [])}
    assert {"Blank key", "Numeric key"} <= goals
    _assert_parity(execution, [])


@pytest.mark.django_db
def test_jobs_outside_the_request_workspace_match(run, organization, workspace, user):
    execution, scenario = run
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other scan workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden = _harness_job(
        organization,
        other_workspace,
        run_test=execution.run_test,
        test_execution=execution,
    )
    HostedHarnessScenario.no_workspace_objects.create(
        job=hidden, scenario_key="hidden", use_case="Hidden job"
    )
    linked_call = CallExecution.objects.create(
        test_execution=execution, scenario=scenario, status="completed"
    )
    HostedHarnessScenario.no_workspace_objects.create(
        job=hidden,
        scenario_key="linked",
        use_case="Linked across workspaces",
        call_execution=linked_call,
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        call_metadata={"harness_scenario_key": "hidden"},
    )
    # The conftest scopes managers to the default workspace, as a request does.
    goals = {row["result_goal"] for row in scan_call_values(execution, [])}
    assert "Linked across workspaces" in goals
    assert "Hidden job" not in goals
    _assert_parity(execution, [])


@pytest.mark.django_db
def test_authored_scenarios_are_read_with_an_indexable_linked_arm(run):
    execution, scenario = run
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        call_metadata={"harness_scenario_key": "key"},
    )
    with CaptureQueriesContext(connection) as queries:
        scan_call_values(execution, [])
    (sql,) = [
        query["sql"]
        for query in queries.captured_queries
        if f'FROM "{HostedHarnessScenario._meta.db_table}"' in query["sql"]
    ]
    # An IN (subquery) under the OR makes Postgres scan every authored scenario.
    assert '"call_execution_id" = ANY(ARRAY(SELECT' in sql
    assert not re.search(r"\bIN\s*\(\s*SELECT", sql, re.IGNORECASE)


@pytest.mark.django_db
def test_rows_keep_the_call_value_shape(run, organization):
    execution, scenario = run
    eval_id = _config(
        execution, organization, "shape", output_type_normalized="percentage"
    )
    CallExecution.objects.create(
        test_execution=execution, scenario=scenario, status="completed"
    )
    (row,) = scan_call_values(execution, [{"id": eval_id}])
    assert list(row) == [
        *dict.fromkeys(CALL_VALUE_FIELDS),
        "scores",
        *SCORING_ROW_FIELDS,
    ]
    assert list(row["scores"]) == [eval_id]


@pytest.mark.django_db
def test_scoring_state_matches_the_scoring_projection(run, organization):
    """The scan reads the scoring columns in its own query, as the ORM projects them."""
    from simulate.services.scoring_status import scoring_counts

    execution, scenario = run
    eval_id = _config(
        execution, organization, "scoring", output_type_normalized="percentage"
    )
    now = timezone.now()
    shapes = [
        {"call_metadata": {"eval_dispatch_failed": "boom", "csat_status": "pending"}},
        {"eval_outputs": [{"status": "pending"}]},
        {"eval_outputs": "text"},
        {"eval_outputs": {eval_id: "not an object", "other": {"status": "pending"}}},
        {
            "eval_outputs": {
                eval_id: {"status": "completed", "source": "harness", "error": None}
            }
        },
        {"conversation_metrics_data": {"csat_score": "7.5"}},
        {"conversation_metrics_data": {"csat_score": 8}},
        {"conversation_metrics_data": {"csat_score": None}},
        {"conversation_metrics_data": {}},
        {"overall_score": 0.25, "completed_at": now - timedelta(hours=2)},
        {"overall_score": None, "ended_at": now - timedelta(minutes=5)},
        {"status": "analyzing", "call_metadata": {"eval_started": True}},
        {"status": "failed", "eval_outputs": {eval_id: {"status": "pending"}}},
    ]
    for fields in shapes:
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            **{"status": "completed", **fields},
        )
    columns = [{"id": eval_id}]
    _assert_parity(execution, columns)
    scanned = scan_call_values(execution, columns)
    for rows in (scanned, _orm_rows(execution, columns, "-started_at")):
        assert {row["id"] for row in rows} == {row["id"] for row in scanned}
    counts = [
        scoring_counts(
            rows,
            visible_ids=[eval_id],
            runnable_ids=[eval_id],
            run_status=execution.status,
            now=now,
        )
        for rows in (scanned, _orm_rows(execution, columns, "-started_at"))
    ]
    assert counts[0] == counts[1]
    assert sum(counts[0].values()) == len(shapes)


@pytest.mark.django_db
def test_scan_reads_the_scoring_state_without_a_second_query(run, organization):
    execution, scenario = run
    CallExecution.objects.create(
        test_execution=execution, scenario=scenario, status="completed"
    )
    with CaptureQueriesContext(connection) as scoring:
        scan_call_values(execution, [])
    with CaptureQueriesContext(connection) as without:
        scan_call_values(execution, [], scoring=False)
    assert len(scoring) == len(without)


def _page(execution, query, monkeypatch=None, scan=True):
    if not scan:
        monkeypatch.setattr(page_module, "_scan_ordering", lambda query: None)
        monkeypatch.setattr(
            page_module,
            "scan_call_values",
            lambda execution, columns, ordering, **kwargs: _orm_rows(
                execution, columns, ordering
            ),
        )
    return run_calls_page(
        execution,
        {"page": 1, "page_size": 3, **query},
        [],
        lambda: run_calls_queryset(execution),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "query",
    [
        {},
        {"ordering": "started_at", "search": "  ", "filters": {"goal": []}},
        {"group_by": "goal"},
        {"search": "Scan"},
        {"filters": {"status": ["passed"]}},
        {"ordering": "started_at", "filters": {"status": ["passed"]}},
        {"ordering": "started_at", "filters": {"status_not": ["failed"]}},
        {"group_by": "status", "group_key": "inconclusive"},
        {"ordering": "-duration_seconds"},
    ],
)
def test_page_matches_the_sql_read_model(run, monkeypatch, query):
    execution, scenario = run
    execution.status = TestExecution.ExecutionStatus.RUNNING
    execution.save(update_fields=["status"])
    started = timezone.now()
    for index, status in zip(range(7), itertools.cycle(["completed", "failed"])):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=status,
            started_at=started - timedelta(seconds=index // 2),
            duration_seconds=index,
        )
    scanned = _page(execution, query)
    with monkeypatch.context() as patched:
        expected = _page(execution, query, patched, scan=False)
    for key in ("rows", "page_ids", "summary", "execution_summary", "count"):
        _assert_identical(scanned[key], expected[key], key)


@pytest.mark.django_db
def test_filtered_views_sum_the_run_like_the_default_view(run):
    execution, scenario = run
    started = timezone.now()
    # The float total depends on the order the calls are summed in.
    for index, tokens in enumerate((0.1, 0.2, 0.3)):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            started_at=started - timedelta(seconds=index),
            conversation_metrics_data={"total_tokens": tokens},
        )
    assert 0.1 + 0.2 + 0.3 != 0.3 + 0.2 + 0.1
    default = _page(execution, {})["execution_summary"]
    for query in (
        {"search": "Scan"},
        {"filters": {"status": ["passed"]}},
        {"ordering": "started_at", "filters": {"status": ["passed"]}},
        {"ordering": "started_at", "filters": {"status_not": ["failed"]}},
        {"group_by": "status", "group_key": "inconclusive"},
    ):
        _assert_identical(_page(execution, query)["execution_summary"], default)


@pytest.mark.parametrize(
    "query,ordering",
    [
        ({}, "-started_at"),
        ({"ordering": "started_at", "filters": {"goal": []}}, "started_at"),
        ({"group_by": "goal", "group_key": None}, "-started_at"),
        ({"search": " x "}, None),
        ({"filters": {"call_execution_id": ["x"]}}, None),
        ({"group_by": "goal", "group_key": ""}, None),
        ({"ordering": "goal"}, None),
    ],
)
def test_scan_serves_only_unfiltered_start_time_orderings(query, ordering):
    assert page_module._scan_ordering(query) == ordering


BOUNDARY_CONFIGS = [
    ("deterministic", 0.15, False, {"a": 0.1, "b": 0.2}, [["a", "b"]]),
    ("deterministic", 0.45, False, {"a": 0.7, "b": 0.2}, [["a", "b"], ["b"]]),
    ("deterministic", 0.45, True, {"a": 0.7, "b": 0.2}, [["a", "b"]]),
    (
        "deterministic",
        0.3666666666666667,
        False,
        {"a": 0.3, "b": 0.7, "c": 0.1},
        [["a", "b", "c"], {"choices": ["c", "a"]}],
    ),
    ("deterministic", 0.4, False, {"a": 0.4}, ["a", {"choice": "a"}]),
    ("percentage", 0.7, False, {}, [0.7, 70, "0.7", 0.69]),
    ("percentage", 0.3, True, {}, [0.7, 0.3, 30]),
    ("pass_fail", 0.5, False, {}, [0, 1, "pass"]),
    ("pass_fail", 0.5, True, {}, [0, 1]),
]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "output_type,threshold,reverse,choices,outputs", BOUNDARY_CONFIGS
)
def test_scores_on_the_threshold_match(
    run, organization, output_type, threshold, reverse, choices, outputs
):
    execution, scenario = run
    eval_id = _config(
        execution,
        organization,
        "boundary",
        output_type_normalized=output_type,
        pass_threshold=threshold,
        choice_scores=choices,
        binding={"reverse_output": reverse},
    )
    for output in outputs:
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            eval_outputs={eval_id: {"status": "completed", "output": output}},
        )
    _assert_parity(execution, [{"id": eval_id}])


# Numbers float8 cannot hold, which failed the whole SQL read, and one whose
# exponent is too long to range check.
OUT_OF_RANGE_OUTPUTS = [
    "1e400",
    "-1e400",
    "1e-400",
    "9" * 400,
    "0e1000",
    {"score": "1e400"},
    10**400,
]
IN_RANGE_OUTPUTS = ["1e-300", "1e300", "-1e300", 1e-300, 0]


@pytest.mark.django_db
@pytest.mark.parametrize("output_type", ["percentage", "pass_fail"])
def test_numbers_beyond_float_range_read_unmeasured_on_every_path(
    run, organization, output_type
):
    execution, scenario = run
    eval_id = _config(
        execution,
        organization,
        "range",
        output_type_normalized=output_type,
        pass_threshold=0.5,
    )
    outputs = [*OUT_OF_RANGE_OUTPUTS, *IN_RANGE_OUTPUTS]
    call_ids = [
        str(
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status="completed",
                eval_outputs={eval_id: {"status": "completed", "output": output}},
            ).id
        )
        for output in outputs
    ]
    _assert_parity(execution, [{"id": eval_id}])
    spec = resolve_eval_scoring_spec(SimulateEvalConfig.objects.get(id=eval_id))
    scores = {
        row["id"]: row["scores"][eval_id]
        for row in scan_call_values(execution, [{"id": eval_id}])
    }
    for index, (call_id, output) in enumerate(zip(call_ids, outputs, strict=True)):
        stored = CallExecution.objects.get(id=call_id).eval_outputs[eval_id]
        judged = judge_stored_eval(stored, spec).score
        assert scores[call_id] == judged, output
        assert (judged is None) == (index < len(OUT_OF_RANGE_OUTPUTS)), output


@pytest.mark.django_db
@pytest.mark.parametrize(
    "output,score",
    [
        (10**400, None),
        (-(10**400), None),
        ({"score": 10**400}, None),
        ("1e400", None),
        (0.8, 0.8),
    ],
)
def test_a_harness_check_beyond_float_range_reads_unmeasured_on_the_page(
    run, output, score
):
    execution, scenario = run
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        eval_outputs={
            "harness-range": {
                "source": "harness",
                "status": "completed",
                "output": output,
            }
        },
    )

    # A harness check has no eval config, so the page reads its score itself.
    [row], _ = build_call_rows(execution)

    [check] = row["evaluations"]
    assert (check["id"], check["score"]) == ("harness-range", score)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "choices,threshold,score,outcome",
    [
        ({"a": 0.1, "b": 0.2}, 0.15, 0.15, "passed"),
        ({"a": 0.7, "b": 0.2}, 0.45, 0.45, "passed"),
        # Rounded half away from zero, not truncated.
        ({"a": 1e-20, "b": 1e-20, "c": 3e-20}, 0.5, 1.6666666666666668e-20, "failed"),
        # Divided at numeric's 16 significant digits.
        ({"a": 0.0097, "b": 0.0035, "c": 0.2603}, 0.5, 0.09116666666666666, "failed"),
    ],
)
def test_choice_means_use_numeric_arithmetic(
    run, organization, choices, threshold, score, outcome
):
    execution, scenario = run
    eval_id = _config(
        execution,
        organization,
        "numeric mean",
        output_type_normalized="deterministic",
        pass_threshold=threshold,
        choice_scores=choices,
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        eval_outputs={eval_id: {"status": "completed", "output": list(choices)}},
    )
    (row,) = scan_call_values(execution, [{"id": eval_id}])
    assert row["scores"][eval_id] == score
    assert row["result_outcome"] == outcome
    _assert_parity(execution, [{"id": eval_id}])


# The stored entry corpus (CORPUS_SPECS, _corpus_entries) lives in
# eval_corpus, shared with the analytics parity tests.
@pytest.mark.django_db
@pytest.mark.parametrize(
    "output_type",
    CORPUS_OUTPUT_TYPES,
    ids=lambda value: "absent" if value is _ABSENT else repr(value),
)
def test_every_stored_entry_shape_scores_like_the_sql_read_model(
    run, organization, output_type
):
    execution, scenario = run
    eval_ids = [
        _config(execution, organization, name, **dict(template))
        for name, template in CORPUS_SPECS
    ]
    # Unconfigured keys, scored natively and judged as harness checks.
    columns = [{"id": eval_id} for eval_id in [*eval_ids, "native", "loose"]]
    entries = _corpus_entries(output_type)
    calls: list[tuple[str, Any, Any, str | None]] = [
        ("completed", None, outputs, None)
        for outputs in (None, {}, [], "text", [eval_ids[0]], eval_ids[0], 3)
    ]
    for index, entry in enumerate(entries):
        outputs = dict.fromkeys(eval_ids, entry)
        # Shifted entries mix verdicts across keys within a call.
        outputs["native"] = entries[(index * 7 + 3) % len(entries)]
        outputs["loose"] = entries[(index * 11 + 5) % len(entries)]
        calls.append(("completed", None, outputs, None))
    # The lifecycle and harness outcome around a sample of the entries, with and without the receipt's failure
    # domain: an errored trial the agent failed counts as failed, any other errored trial as an error.
    lifecycle = itertools.product(
        [
            "completed",
            "failed",
            "cancelled",
            "pending",
            "queued",
            "ongoing",
            "analyzing",
            "x",
        ],
        [
            None,
            "failed",
            " Passed",
            "passed",
            "error",
            "errored",
            "unknown",
            1,
            "no_score",
            "skipped",
        ],
        [None, "agent", "environment"],
    )
    for index, (status, harness_status, domain) in enumerate(lifecycle):
        outputs = {key: entries[index * 13 % len(entries)] for key in eval_ids[:3]}
        outputs["native"] = entries[index * 17 % len(entries)]
        calls.append((status, harness_status, outputs, domain))
    started = timezone.now()
    CallExecution.objects.bulk_create(
        CallExecution(
            test_execution=execution,
            scenario=scenario,
            status=status,
            started_at=started - timedelta(seconds=index // 2),
            call_metadata={
                "harness_outcome_status": harness_status,
                **(
                    {"hosted_harness_receipt": {"failure": {"domain": domain}}}
                    if domain
                    else {}
                ),
            },
            eval_outputs=outputs,
        )
        for index, (status, harness_status, outputs, domain) in enumerate(calls)
    )
    _assert_identical(
        scan_call_values(execution, columns, "-started_at"),
        _orm_rows(execution, columns, "-started_at"),
    )


@pytest.mark.django_db
def test_a_no_score_receipt_with_an_undecided_eval_reads_no_score(run, organization):
    # The receipt says no eval decided, and the configured evals' verdicts are
    # undecided (NULL in SQL): no eval passed, so the call reads no_score on
    # both paths, not inconclusive. These are the corpus entries the sampled
    # lifecycle call above puts on such a call.
    execution, scenario = run
    eval_ids = [
        _config(execution, organization, name, **dict(template))
        for name, template in CORPUS_SPECS
    ]
    columns = [{"id": eval_id} for eval_id in [*eval_ids, "native", "loose"]]
    entries = _corpus_entries("pass/fail")
    outputs = dict.fromkeys(eval_ids[:3], entries[312])
    outputs["native"] = entries[408]
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        call_metadata={"harness_outcome_status": "no_score"},
        eval_outputs=outputs,
    )

    scanned = scan_call_values(execution, columns, "-started_at")
    _assert_identical(scanned, _orm_rows(execution, columns, "-started_at"))
    assert [row["result_outcome"] for row in scanned] == ["no_score"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("skipped", "expected", "expected_harness_passed"),
    [
        (True, "inconclusive", False),
        (False, "passed", True),
        ("true", "passed", True),
        (None, "passed", True),
    ],
)
def test_a_skipped_call_with_a_harness_pass_is_inconclusive_in_all_four_copies(
    run, skipped, expected, expected_harness_passed
):
    execution, scenario = run
    metadata = {"harness_outcome_status": "passed"}
    if skipped is not None:
        metadata["harness_verdict_withheld"] = skipped
        metadata["processing_skipped"] = True
        metadata["processing_skip_reason"] = SILENT_AGENT_SKIP_REASON
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        started_at=timezone.now(),
        call_metadata=metadata,
        eval_outputs={},
    )
    scanned = scan_call_values(execution, [], "-started_at")
    assert [row["result_outcome"] for row in scanned] == [expected]
    assert [row["result_harness_passed"] for row in scanned] == [
        expected_harness_passed
    ]
    orm = _orm_rows(execution, [], "-started_at")
    assert [row["result_outcome"] for row in orm] == [expected]
    _assert_identical(scanned, orm)
    assert call_outcome(call, {}) == expected
    verdicts = scan_run_verdicts([execution])[execution.id]
    assert verdicts["graded_passed"] == (1 if expected == "passed" else 0)
    assert verdicts["graded_measured"] == (1 if expected == "passed" else 0)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("withheld", "reason", "harness_status", "expected"),
    [
        (True, SILENT_AGENT_SKIP_REASON, "failed", "failed"),
        (True, SILENT_AGENT_SKIP_REASON, "passed", "inconclusive"),
        (True, "Call too short to process.", "passed", "inconclusive"),
        (
            True,
            "We could not find enough conversation from either side to process this call.",
            "passed",
            "inconclusive",
        ),
        (
            False,
            "We could not find enough customer conversation to process this call.",
            "failed",
            "failed",
        ),
        (
            False,
            "We could not find enough customer conversation to process this call.",
            "passed",
            "passed",
        ),
        (False, SILENT_AGENT_SKIP_REASON, "passed", "passed"),
        (False, "Call too short to process.", "failed", "failed"),
        (False, None, "failed", "failed"),
        (False, None, "passed", "passed"),
    ],
)
def test_a_skip_never_hides_a_harness_failure_in_all_four_copies(
    run, withheld, reason, harness_status, expected
):
    execution, scenario = run
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        started_at=timezone.now(),
        call_metadata={
            "harness_outcome_status": harness_status,
            "harness_verdict_withheld": withheld,
            "processing_skipped": True,
            "processing_skip_reason": reason,
        },
        eval_outputs={},
    )
    scanned = scan_call_values(execution, [], "-started_at")
    assert [row["result_outcome"] for row in scanned] == [expected]
    orm = _orm_rows(execution, [], "-started_at")
    assert [row["result_outcome"] for row in orm] == [expected]
    _assert_identical(scanned, orm)
    assert call_outcome(call, {}) == expected
    verdicts = scan_run_verdicts([execution])[execution.id]
    expected_passed = 1 if expected == "passed" else 0
    expected_measured = 1 if expected in ("passed", "failed") else 0
    assert verdicts["graded_passed"] == expected_passed
    assert verdicts["graded_measured"] == expected_measured


ORDERING_CHOICES = list(RunCallsV3QuerySerializer().fields["ordering"].choices)


@pytest.mark.django_db
def test_scan_rejects_an_unknown_ordering(run):
    execution, _ = run
    with pytest.raises(ValueError, match="-started_at"):
        scan_call_values(execution, [], "name")


def test_every_accepted_ordering_is_scanned_or_left_to_sql():
    assert {choice.lstrip("-") for choice in ORDERING_CHOICES} == (
        SQL_ORDERED_FIELDS | {"started_at"} | SCENARIO_ORDERINGS
    )


@pytest.mark.django_db
def test_orderings_the_sql_path_sorts_by_are_never_scanned(run):
    execution, _ = run
    queryset = run_calls_queryset(execution)
    probes = {
        *ORDERING_CHOICES,
        *(field.name for field in CallExecution._meta.get_fields()),
        *queryset.query.annotations,
    }
    for ordering in sorted(probes):
        for signed in (ordering, f"-{ordering}"):
            first = apply_run_call_query(queryset, {"ordering": signed}).query.order_by
            sorted_by = first[0].lstrip("-")
            scanned = page_module._scan_ordering({"ordering": signed})
            if sorted_by == "started_at":
                expected = "-started_at" if signed.startswith("-") else "started_at"
                assert scanned == expected, signed
            else:
                assert scanned is None, signed
                assert signed.lstrip("-") in SQL_ORDERED_FIELDS, signed


@pytest.mark.django_db
def test_every_accepted_ordering_pages_like_the_sql_read_model(
    run, organization, workspace, monkeypatch
):
    execution, scenario = run
    # A running run is never cached, so both paths read their own rows.
    execution.status = TestExecution.ExecutionStatus.RUNNING
    execution.save(update_fields=["status"])
    other = Scenarios.objects.create(
        name="Another scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    started = timezone.now()
    statuses = ["completed", "failed", "pending", "ongoing"]
    for index in range(9):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=other if index % 2 else scenario,
            status=statuses[index % len(statuses)],
            # Repeated and missing start times exercise the tie-break.
            started_at=started - timedelta(seconds=index // 3) if index % 4 else None,
            duration_seconds=None if index % 3 == 0 else index % 4,
            customer_cost_cents=index % 2,
            avg_agent_latency_ms=index % 5 or None,
            conversation_metrics_data={
                "turn_count": index % 3,
                "total_tokens": index * 7 % 4,
                "csat_score": index % 4 * 2,
            },
            call_metadata={"goal": f"Goal {index % 3}"},
        )
    for ordering in ORDERING_CHOICES:
        for page in (1, 3):
            query = {"ordering": ordering, "page": page}
            scanned = _page(execution, query)
            with monkeypatch.context() as patched:
                expected = _page(execution, query, patched, scan=False)
            for key in ("rows", "page_ids", "count"):
                _assert_identical(scanned[key], expected[key], f"{ordering}.{key}")


def _facets(rows: list[dict[str, Any]], execution: TestExecution) -> dict[str, Any]:
    return run_call_facets(
        lambda: rows, lambda: CallExecution.objects.filter(test_execution=execution)
    )


@pytest.mark.django_db
def test_soft_deleted_calls_are_left_out_like_the_sql_read_model(
    run, organization, workspace, monkeypatch
):
    execution, scenario = run
    execution.status = TestExecution.ExecutionStatus.RUNNING
    execution.save(update_fields=["status"])
    eval_id = _config(
        execution,
        organization,
        "deleted",
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )
    job = _harness_job(
        organization,
        workspace,
        run_test=execution.run_test,
        test_execution=execution,
    )
    started = timezone.now()
    live, deleted = [], []
    for index in range(6):
        removed = index % 2 == 1
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed" if index % 3 else "failed",
            started_at=started - timedelta(seconds=index),
            duration_seconds=100 if removed else index,
            call_metadata={
                "harness_scenario_key": "shared",
                "goal": "Deleted goal" if removed else "Live goal",
            },
            eval_outputs={
                eval_id: {"status": "completed", "output": 0.0 if removed else 0.9}
            },
        )
        (deleted if removed else live).append(call)
    HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key="shared",
        use_case="Authored for a deleted call",
        call_execution=deleted[0],
    )
    CallExecution.all_objects.filter(id__in=[call.id for call in deleted]).update(
        deleted=True
    )
    columns = [{"id": eval_id}]
    _assert_parity(execution, columns)
    live_ids = {str(call.id) for call in live}
    assert {row["id"] for row in scan_call_values(execution, columns)} == live_ids

    # Whole-run rows are scanned for both a default page and a filtered one.
    for query in ({}, {"filters": {"goal": ["Live goal"]}}):
        scanned = run_calls_page(
            execution,
            {"page": 1, "page_size": 3, **query},
            columns,
            lambda: run_calls_queryset(execution),
        )
        with monkeypatch.context() as patched:
            patched.setattr(page_module, "_scan_ordering", lambda query: None)
            patched.setattr(
                page_module,
                "scan_call_values",
                lambda execution, columns, ordering, **kwargs: _orm_rows(
                    execution, columns, ordering
                ),
            )
            expected = run_calls_page(
                execution,
                {"page": 1, "page_size": 3, **query},
                columns,
                lambda: run_calls_queryset(execution),
            )
        for key in ("rows", "page_ids", "summary", "execution_summary", "count"):
            _assert_identical(scanned[key], expected[key], key)
        by_id = {row["id"]: row for row in expected["execution_rows"]}
        assert len(scanned["execution_rows"]) == len(by_id) == len(live_ids)
        for row in scanned["execution_rows"]:
            _assert_identical(row, by_id[row["id"]])
        assert _facets(scanned["execution_rows"], execution) == _facets(
            expected["execution_rows"], execution
        )
        status_facet = _facets(scanned["execution_rows"], execution)["status"]
        assert sum(facet["count"] for facet in status_facet) == len(live_ids)


@pytest.mark.django_db
def test_a_worker_s_own_failed_check_never_fails_the_call_on_either_read(run):
    execution, scenario = run
    checks = {
        "task": {
            "kind": "checkpoint",
            "name": "task",
            "output": "Passed",
            "status": "completed",
            "source": "harness",
            "output_type": "Pass/Fail",
        },
        "worker": {
            "kind": "checkpoint",
            "name": "worker check",
            "output": "Failed",
            "status": "completed",
            "source": "harness",
            "output_type": "Pass/Fail",
            "subject": "worker:order_lookup",
        },
    }
    for harness_status in ("passed", None):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            started_at=timezone.now(),
            call_metadata={"harness_outcome_status": harness_status}
            if harness_status
            else {},
            eval_outputs=checks,
        )
    columns: list[dict[str, str]] = []
    scanned = scan_call_values(execution, columns, "-started_at")
    assert [row["result_outcome"] for row in scanned] == ["passed", "passed"]
    assert sorted(
        row["result_outcome"] for row in _orm_rows(execution, columns, None)
    ) == ["passed", "passed"]
    _assert_parity(execution, columns)


@pytest.mark.django_db
def test_required_skipped_evals_preserve_parity_across_scan_sql_and_rollups(
    run, organization, settings
):
    from simulate.services.run_results_v3 import call_outcome
    from simulate.services.run_results_v3_scan import scan_run_verdicts

    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    execution, scenario = run
    req_one = _config(
        execution,
        organization,
        "req-one",
        output_type_normalized="pass_fail",
        binding={"required": True},
    )
    req_two = _config(
        execution,
        organization,
        "req-two",
        output_type_normalized="pass_fail",
        binding={"required": True},
    )
    opt_eval = _config(
        execution,
        organization,
        "opt-eval",
        output_type_normalized="pass_fail",
        binding={"required": False},
    )
    configs = {
        str(cfg.id): cfg
        for cfg in SimulateEvalConfig.objects.filter(
            id__in=[req_one, req_two, opt_eval]
        ).select_related("eval_template")
    }
    cases = [
        # Missing transcript skipped required eval -> inconclusive
        (
            "passed",
            {
                req_one: {"status": "skipped", "skipped": True, "output": None},
                req_two: {"status": "completed", "output": "Passed"},
                opt_eval: {"status": "completed", "output": "Passed"},
            },
            "inconclusive",
        ),
        # Optional eval skipped alongside passing required evals -> passed
        (
            "passed",
            {
                req_one: {"status": "completed", "output": "Passed"},
                req_two: {"status": "completed", "output": "Passed"},
                opt_eval: {"status": "skipped", "skipped": True, "output": None},
            },
            "passed",
        ),
        # Pending required eval still running -> passed
        (
            "passed",
            {
                req_one: {"status": "pending", "output": None},
                req_two: {"status": "completed", "output": "Passed"},
            },
            "passed",
        ),
        # Failed harness with skipped required eval -> failed
        (
            "failed",
            {
                req_one: {"status": "skipped", "skipped": True, "output": None},
            },
            "failed",
        ),
        # Failed second required eval with first skipped -> failed
        (
            "passed",
            {
                req_one: {"status": "skipped", "skipped": True, "output": None},
                req_two: {"status": "completed", "output": "Failed"},
            },
            "failed",
        ),
        # No harness outcome status with skipped required + passed optional -> inconclusive
        (
            None,
            {
                req_one: {"status": "skipped", "skipped": True, "output": None},
                opt_eval: {"status": "completed", "output": "Passed"},
            },
            "inconclusive",
        ),
        # No harness outcome status with skipped required + failed optional -> failed
        (
            None,
            {
                req_one: {"status": "skipped", "skipped": True, "output": None},
                opt_eval: {"status": "completed", "output": "Failed"},
            },
            "failed",
        ),
        # no_score receipt with skipped required eval -> no_score
        (
            "no_score",
            {
                req_one: {"status": "skipped", "skipped": True, "output": None},
            },
            "no_score",
        ),
    ]
    started = timezone.now()
    created = []
    for index, (harness_status, eval_outputs, expected_outcome) in enumerate(cases):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            started_at=started - timedelta(seconds=index),
            call_metadata=(
                {"harness_outcome_status": harness_status}
                if harness_status is not None
                else {}
            ),
            eval_outputs=eval_outputs,
        )
        assert call_outcome(call, configs) == expected_outcome
        created.append((str(call.id), expected_outcome))

    columns = [{"id": req_one}, {"id": req_two}, {"id": opt_eval}]
    _assert_parity(execution, columns)

    by_id = {
        row["id"]: row["result_outcome"]
        for row in scan_call_values(execution, columns, "-started_at")
    }
    for call_id, expected_outcome in created:
        assert by_id[call_id] == expected_outcome

    rollup = scan_run_verdicts([execution])[execution.id]
    assert rollup["graded_passed"] == 2
    assert rollup["graded_measured"] == 5
    assert rollup["trial_pass"]["trials_passed"] == 2
    assert rollup["trial_pass"]["trials_evaluated"] == 5
    assert rollup["trial_pass"]["trials_inconclusive"] == 2


@pytest.mark.django_db
def test_diagnostic_field_checks_preserve_parity_across_call_outcome_sql_scan_and_rollups(
    run,
):
    from simulate.services.run_results_v3 import call_outcome
    from simulate.services.run_results_v3_scan import scan_run_verdicts

    execution, scenario = run
    cases = [
        # S1/S3 materialized corpus pass: primary verifier passed + harness passed + optional field:* failed -> passed
        (
            "passed",
            {
                "score": {
                    "kind": "metric",
                    "name": "document_fields.v1_score",
                    "output": 0.99,
                    "status": "completed",
                    "source": "harness",
                    "output_type": "score",
                },
                "primary": {
                    "kind": "checkpoint",
                    "name": "document_fields.v1",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "field_fail": {
                    "kind": "checkpoint",
                    "name": "field:bank_name",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "passed",
        ),
        # No harness_outcome_status, primary verifier passed + diagnostic field failed -> passed
        (
            None,
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "document_fields.v1",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "field_fail": {
                    "kind": "checkpoint",
                    "name": "field:analyte_hb",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "passed",
        ),
        # Genuine corpus failure: primary verifier failed + harness failed -> failed
        (
            "failed",
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "document_fields.v1",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "field_fail": {
                    "kind": "checkpoint",
                    "name": "field:grand_total",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "failed",
        ),
        # Diagnostic-only checks without primary or harness status -> falls back to diagnostic verdict
        (
            None,
            {
                "field_fail": {
                    "kind": "checkpoint",
                    "name": "field:bank_name",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "failed",
        ),
    ]
    started = timezone.now()
    created = []
    for index, (harness_status, eval_outputs, expected_outcome) in enumerate(cases):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            started_at=started - timedelta(seconds=index),
            call_metadata=(
                {"harness_outcome_status": harness_status}
                if harness_status is not None
                else {}
            ),
            eval_outputs=eval_outputs,
        )
        assert call_outcome(call, {}) == expected_outcome
        created.append((str(call.id), expected_outcome))

    columns: list[dict[str, str]] = []
    _assert_parity(execution, columns)

    by_id = {
        row["id"]: row["result_outcome"]
        for row in scan_call_values(execution, columns, "-started_at")
    }
    for call_id, expected_outcome in created:
        assert by_id[call_id] == expected_outcome

    rollup = scan_run_verdicts([execution])[execution.id]
    assert rollup["graded_passed"] == 2
    assert rollup["graded_measured"] == 4
    assert rollup["trial_pass"]["trials_passed"] == 2
    assert rollup["trial_pass"]["trials_evaluated"] == 4


@pytest.mark.django_db
def test_skipped_and_input_missing_primary_checks_preserve_inconclusive_parity_over_diagnostics(
    run, organization
):
    """Skipped or input_missing primary checks must NOT fall back to field:* diagnostics on any read path."""
    from simulate.services.run_results_v3 import call_outcome
    from simulate.services.run_results_v3_scan import scan_run_verdicts
    from simulate.utils.processing_outcomes import REASON_INPUT_MISSING

    execution, scenario = run
    opt_eval = _config(
        execution,
        organization,
        "opt-primary",
        output_type_normalized="pass_fail",
        binding={"required": False},
    )
    configs = {
        str(config.id): config
        for config in SimulateEvalConfig.objects.filter(
            run_test=execution.run_test, deleted=False
        ).select_related("eval_template")
    }
    cases = [
        # Native primary check skipped + passing diagnostic -> inconclusive (never rubber-stamped passed)
        (
            None,
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "document_fields.v1",
                    "output": None,
                    "status": "skipped",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "field_pass": {
                    "kind": "checkpoint",
                    "name": "field:invoice_number",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "inconclusive",
        ),
        # Native primary check skipped + failing diagnostic -> inconclusive (not failed)
        (
            None,
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "document_fields.v1",
                    "output": None,
                    "status": "skipped",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "field_fail": {
                    "kind": "checkpoint",
                    "name": "field:bank_name",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "inconclusive",
        ),
        # Configured non-required primary eval skipped + passing diagnostic -> inconclusive
        (
            None,
            {
                opt_eval: {"status": "skipped", "output": None},
                "field_pass": {
                    "kind": "checkpoint",
                    "name": "field:invoice_number",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "inconclusive",
        ),
        # Native primary check with reason_code=input_missing (even with Failed output) + passing diagnostic -> inconclusive
        (
            None,
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "document_fields.v1",
                    "output": "Failed",
                    "status": "completed",
                    "reason_code": REASON_INPUT_MISSING,
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "field_pass": {
                    "kind": "checkpoint",
                    "name": "field:invoice_number",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "inconclusive",
        ),
        # Native primary check with reason_code=input_missing + failing diagnostic -> inconclusive
        (
            None,
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "document_fields.v1",
                    "output": None,
                    "status": "skipped",
                    "reason_code": REASON_INPUT_MISSING,
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "field_fail": {
                    "kind": "checkpoint",
                    "name": "field:bank_name",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "inconclusive",
        ),
        # Configured non-required eval with reason_code=input_missing + passing diagnostic -> inconclusive
        (
            None,
            {
                opt_eval: {
                    "status": "completed",
                    "output": None,
                    "reason_code": REASON_INPUT_MISSING,
                },
                "field_pass": {
                    "kind": "checkpoint",
                    "name": "field:invoice_number",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "inconclusive",
        ),
    ]
    started = timezone.now()
    created = []
    for index, (harness_status, eval_outputs, expected_outcome) in enumerate(cases):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            started_at=started - timedelta(seconds=index),
            call_metadata=(
                {"harness_outcome_status": harness_status}
                if harness_status is not None
                else {}
            ),
            eval_outputs=eval_outputs,
        )
        assert call_outcome(call, configs) == expected_outcome
        created.append((str(call.id), expected_outcome))

    columns = [{"id": opt_eval}]
    _assert_parity(execution, columns)

    by_id = {
        row["id"]: row["result_outcome"]
        for row in scan_call_values(execution, columns, "-started_at")
    }
    for call_id, expected_outcome in created:
        assert by_id[call_id] == expected_outcome

    rollup = scan_run_verdicts([execution])[execution.id]
    assert rollup["graded_passed"] == 0
    assert rollup["graded_measured"] == 0
    assert rollup["trial_pass"]["trials_inconclusive"] == len(cases)


@pytest.mark.django_db
def test_diagnostic_prefix_advisory_checks_preserve_three_way_parity(run):
    """P1-8: diagnostic:* advisory checks (e.g. diagnostic:asr_error_rate.v1) preserve 3-way parity across Python/SQL/Scan."""
    from simulate.services.run_results_v3 import call_outcome
    from simulate.services.run_results_v3_scan import scan_run_verdicts
    from simulate.utils.processing_outcomes import REASON_INPUT_MISSING

    execution, scenario = run
    cases = [
        # S4 #7 pattern: spoken_entities.v1 passed + non-gating diagnostic:asr_error_rate.v1 failed -> passed
        (
            "passed",
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "spoken_entities.v1",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "advisory_wer": {
                    "kind": "checkpoint",
                    "name": "diagnostic:asr_error_rate.v1",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "passed",
        ),
        # No harness_outcome_status + case/whitespace variant Diagnostic:* -> still passed
        (
            None,
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "spoken_entities.v1",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "advisory_wer": {
                    "kind": "checkpoint",
                    "name": "  Diagnostic:asr_error_rate.v1",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "passed",
        ),
        # Primary failed + advisory passed -> failed
        (
            "failed",
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "spoken_entities.v1",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "advisory_wer": {
                    "kind": "checkpoint",
                    "name": "diagnostic:asr_error_rate.v1",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "failed",
        ),
        # Primary skipped + advisory passed -> inconclusive (must not rubber-stamp)
        (
            None,
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "spoken_entities.v1",
                    "output": None,
                    "status": "skipped",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "advisory_wer": {
                    "kind": "checkpoint",
                    "name": "diagnostic:asr_error_rate.v1",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "inconclusive",
        ),
        # Primary input_missing + advisory failed -> inconclusive
        (
            None,
            {
                "primary": {
                    "kind": "checkpoint",
                    "name": "spoken_entities.v1",
                    "output": None,
                    "status": "completed",
                    "reason_code": REASON_INPUT_MISSING,
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
                "advisory_wer": {
                    "kind": "checkpoint",
                    "name": "diagnostic:asr_error_rate.v1",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "inconclusive",
        ),
        # Diagnostic-only call with no primary and no harness outcome -> falls back to diagnostic
        (
            None,
            {
                "advisory_wer": {
                    "kind": "checkpoint",
                    "name": "diagnostic:asr_error_rate.v1",
                    "output": "Failed",
                    "status": "completed",
                    "source": "harness",
                    "output_type": "Pass/Fail",
                },
            },
            "failed",
        ),
    ]
    started = timezone.now()
    created = []
    for index, (harness_status, eval_outputs, expected_outcome) in enumerate(cases):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            started_at=started - timedelta(seconds=index),
            call_metadata=(
                {"harness_outcome_status": harness_status}
                if harness_status is not None
                else {}
            ),
            eval_outputs=eval_outputs,
        )
        assert call_outcome(call, {}) == expected_outcome
        created.append((str(call.id), expected_outcome))

    columns: list[dict[str, str]] = []
    _assert_parity(execution, columns)

    by_id = {
        row["id"]: row["result_outcome"]
        for row in scan_call_values(execution, columns, "-started_at")
    }
    for call_id, expected_outcome in created:
        assert by_id[call_id] == expected_outcome

    rollup = scan_run_verdicts([execution])[execution.id]
    assert rollup["graded_passed"] == 2
    assert rollup["graded_measured"] == 4
    assert rollup["trial_pass"]["trials_passed"] == 2
    assert rollup["trial_pass"]["trials_evaluated"] == 4
    assert rollup["trial_pass"]["trials_inconclusive"] == 2

