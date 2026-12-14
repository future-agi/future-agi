"""A re-run keeps the call's id and the job's marks on its spans, so a call's traces and
usage are bounded below by the time the call was last reset for a re-run."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.test_execution import CallExecutionSnapshot
from simulate.services import call_evidence, run_traces_v3
from simulate.services.run_traces_v3 import RunTracesSource

PROJECT = "5f0c1a52-0000-4000-8000-000000000001"
JOB = "7a1d0c33-0000-4000-8000-000000000001"
START = datetime(2026, 11, 9, 10, tzinfo=UTC)
CALL_AND_EVAL = CallExecutionSnapshot.RerunType.CALL_AND_EVAL
EVAL_ONLY = CallExecutionSnapshot.RerunType.EVAL_ONLY


class RecordingClickHouse:
    """Keeps what each read asked for; returns no rows."""

    def __init__(self):
        self.calls = []

    def execute_read(self, query, params=None, timeout_ms=None, settings=None):
        self.calls.append(SimpleNamespace(query=query, params=params))
        return [], [], 1.0


@pytest.fixture
def clickhouse(monkeypatch):
    fake = RecordingClickHouse()
    monkeypatch.setattr(run_traces_v3, "get_clickhouse_client", lambda: fake)
    job = SimpleNamespace(
        id=JOB, created_at=START, terminal_at=START + timedelta(hours=1)
    )
    monkeypatch.setattr(
        run_traces_v3,
        "run_traces_source",
        lambda execution: RunTracesSource(job=job, project_id=PROJECT),
    )
    return fake


@pytest.fixture
def execution(db, organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="code agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    simulator = SimulatorAgent.objects.create(
        name="Bound simulator",
        prompt="You are a test simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.no_workspace_objects.create(
        name="Bound run",
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
    )
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        simulator_agent=simulator,
        agent_definition=agent,
    )


@pytest.fixture
def scenario(db, organization, workspace, execution):
    return Scenarios.objects.create(
        name="Book a ride",
        description="Test scenario",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=execution.agent_definition,
    )


def _call(execution, scenario):
    return CallExecution.objects.create(test_execution=execution, scenario=scenario)


def _snapshot(call, at, rerun_type=CALL_AND_EVAL):
    """A snapshot taken at `at`; the field stamps the creation time itself."""
    one = CallExecutionSnapshot.objects.create(
        call_execution=call, rerun_type=rerun_type
    )
    CallExecutionSnapshot.objects.filter(id=one.id).update(snapshot_timestamp=at)


def test_a_call_s_traces_are_read_from_its_last_reset_for_a_call_rerun(
    execution, scenario, clickhouse
):
    reset = START + timedelta(minutes=30)
    call, never_reset = _call(execution, scenario), _call(execution, scenario)
    _snapshot(call, START + timedelta(minutes=10))
    _snapshot(call, reset)
    # An evals-only re-run runs the call no more: it bounds nothing.
    _snapshot(call, START + timedelta(minutes=50), EVAL_ONLY)

    run_traces_v3.list_run_traces(execution, call_execution_id=call.id)
    run_traces_v3.list_run_traces(execution, call_execution_id=never_reset.id)

    bounded, unbounded = (one.params["attempt_since"] for one in clickhouse.calls)
    assert bounded == reset
    assert unbounded == datetime.fromtimestamp(0, UTC)


def test_the_call_level_trace_evidence_is_read_from_the_call_s_last_reset(
    execution, scenario, clickhouse, monkeypatch
):
    # call_evidence holds its own reference to the source lookup.
    monkeypatch.setattr(
        call_evidence, "run_traces_source", run_traces_v3.run_traces_source
    )
    reset = START + timedelta(minutes=30)
    call, never_reset = _call(execution, scenario), _call(execution, scenario)
    _snapshot(call, START + timedelta(minutes=10))
    _snapshot(call, reset)

    for one in (call, never_reset):
        read = call_evidence._Read(
            call=one,
            trial=None,
            run_kind=None,
            organization_id=None,
            workspace_id=None,
        )
        call_evidence._agent_traces(read)

    bounded, unbounded = (one.params["attempt_since"] for one in clickhouse.calls)
    assert bounded == reset
    assert unbounded == datetime.fromtimestamp(0, UTC)


def test_the_traces_read_keeps_only_traces_begun_after_the_bound():
    assert "min(start_time) > %(attempt_since)s" in run_traces_v3.run_traces_sql()


def test_usage_bounds_each_call_by_its_own_reset(execution, scenario, clickhouse):
    reset = START + timedelta(minutes=30)
    call, never_reset = _call(execution, scenario), _call(execution, scenario)
    _snapshot(call, reset)
    _snapshot(call, START + timedelta(minutes=40), EVAL_ONLY)

    run_traces_v3.run_usage(execution)

    (read,) = clickhouse.calls
    # The first pair matches no call: it keeps the arrays from being empty.
    assert read.params["reset_calls"] == ["", str(call.id)]
    assert read.params["reset_times"] == [0, int(reset.timestamp() * 1000)]
    assert str(never_reset.id) not in read.params["reset_calls"]
    assert "%(reset_calls)s" in read.query
    assert "%(reset_times)s" in read.query


def test_usage_sends_a_long_run_s_resets_in_chunks_and_merges_the_reads(
    clickhouse, monkeypatch
):
    limit = run_traces_v3._RESET_PAIRS_PER_READ
    assert limit == 2500
    resets = {f"call-{n}": START for n in range(limit + 100)}
    monkeypatch.setattr(run_traces_v3, "call_resets", lambda execution: resets)

    def execute_read(query, params=None, timeout_ms=None, settings=None):
        clickhouse.calls.append(SimpleNamespace(query=query, params=params))
        sent = set(params["reset_calls"])
        # A call is bounded (1 span) only where its reset was sent; else it reads
        # the whole run (5 spans).
        every = [*resets, "never-reset"]
        rows = [
            (call, ["m"], 1 if call in sent else 5, 1, 0.5, 0, [], 0) for call in every
        ]
        return rows, [], 1.0

    monkeypatch.setattr(clickhouse, "execute_read", execute_read)

    usage = run_traces_v3.run_usage(SimpleNamespace())

    assert len(clickhouse.calls) == 2
    for read in clickhouse.calls:
        # The leading pair matches no call.
        assert len(read.params["reset_calls"]) - 1 <= limit
        assert len(read.params["reset_times"]) == len(read.params["reset_calls"])
    sent = [call for read in clickhouse.calls for call in read.params["reset_calls"]]
    assert sorted(set(sent) - {""}) == sorted(resets)
    assert set(usage) == {*resets, "never-reset"}
    assert {call: usage[call].llm_spans for call in resets} == dict.fromkeys(resets, 1)
    assert usage["never-reset"].llm_spans == 5


def test_usage_of_an_execution_with_no_id_reads_without_resets(clickhouse):
    run_traces_v3.run_usage(SimpleNamespace())

    (read,) = clickhouse.calls
    assert (read.params["reset_calls"], read.params["reset_times"]) == ([""], [0])


def test_another_run_s_reset_does_not_bound_this_run(execution, scenario):
    other = TestExecution.objects.create(
        run_test=execution.run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        simulator_agent=execution.simulator_agent,
        agent_definition=execution.agent_definition,
    )
    _snapshot(_call(other, scenario), START + timedelta(minutes=30))
    own = _call(execution, scenario)

    assert run_traces_v3.call_resets(execution) == {}
    assert run_traces_v3.call_resets(other) != {}
    assert str(own.id) not in run_traces_v3.call_resets(other)


def test_run_traces_sql_prefilters_by_call_mark_before_grouping():
    sql = run_traces_v3.run_traces_sql()
    before_group, after_group = sql.split("GROUP BY trace_id", maxsplit=1)

    assert "AND trace_id IN (SELECT DISTINCT trace_id FROM spans WHERE " in before_group
    subquery = before_group.split("AND trace_id IN (", maxsplit=1)[1]
    assert "FINAL" not in subquery
    assert "['fi.simulator.call_execution_id'] = %(call_execution_id)s" in subquery
    assert "AND start_time > %(attempt_since)s" in subquery
    assert "HAVING call_execution_id = %(call_execution_id)s" in after_group
    assert "AND min(start_time) > %(attempt_since)s" in after_group


def test_read_run_traces_binds_every_placeholder_in_prefiltered_sql(clickhouse):
    import re

    source = RunTracesSource(
        job=SimpleNamespace(
            id=JOB, created_at=START, terminal_at=START + timedelta(hours=1)
        ),
        project_id=PROJECT,
    )
    run_traces_v3.read_run_traces(
        source,
        call_execution_id="call-42",
        since=START + timedelta(minutes=10),
    )

    (read,) = clickhouse.calls
    placeholders = set(re.findall(r"%\(([^)]+)\)s", read.query))
    assert placeholders <= set(read.params)
    assert read.params["call_execution_id"] == "call-42"
    assert read.params["attempt_since"] == START + timedelta(minutes=10)
