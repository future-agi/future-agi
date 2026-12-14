"""
Integration tests for KPI SQL query optimization.

Tests cover:
1. get_kpi_metrics_query — single-query aggregation of all counts + metric averages
2. kpi_eval_rows — the KPI evaluation rows, each cell graded as run results grade it
3. RunTestKPIsView API — end-to-end API response validation
"""

import uuid

import pytest
from django.db import connection
from rest_framework import status

from accounts.models import OrgApiKey
from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import AgentDefinition, Scenarios
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services.eval_analytics import kpi_eval_rows
from simulate.services.run_results_v3_scoring import (
    judge_stored_eval,
    resolve_eval_scoring_spec,
)
from simulate.utils.sql_query import get_kpi_metrics_query

# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="KPI Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Agent for KPI tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def chat_agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="KPI Chat Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567891",
        inbound=True,
        description="Chat agent for KPI tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="KPI Simulator Agent",
        prompt="You are a test simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def dataset_for_scenario(db, organization, user, workspace):
    dataset = Dataset.no_workspace_objects.create(
        name="KPI Test Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="Test situation")
    return dataset


@pytest.fixture
def scenario(db, organization, workspace, dataset_for_scenario, agent_definition):
    return Scenarios.objects.create(
        name="KPI Test Scenario",
        description="Scenario for KPI tests",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset_for_scenario,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    rt = RunTest.objects.create(
        name="KPI Test Run",
        description="Run for KPI tests",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def test_execution(db, run_test, simulator_agent, agent_definition):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=5,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )


@pytest.fixture
def voice_call_executions(db, test_execution, scenario):
    """Create call executions with voice metrics."""
    calls = []
    statuses = ["completed", "completed", "failed", "pending", "queued"]
    for i, call_status in enumerate(statuses):
        ce = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number=f"+100000000{i}",
            status=call_status,
            overall_score=80.0 + i * 5 if call_status == "completed" else None,
            response_time_ms=200 + i * 50 if call_status == "completed" else None,
            duration_seconds=120 + i * 30 if call_status == "completed" else 0,
            avg_agent_latency_ms=150.0 if call_status == "completed" else None,
            user_interruption_count=2 if call_status == "completed" else None,
            user_interruption_rate=0.15 if call_status == "completed" else None,
            user_wpm=130.0 if call_status == "completed" else None,
            bot_wpm=160.0 if call_status == "completed" else None,
            talk_ratio=1.2 if call_status == "completed" else None,
            ai_interruption_count=1 if call_status == "completed" else None,
            ai_interruption_rate=0.05 if call_status == "completed" else None,
            avg_stop_time_after_interruption_ms=(
                300.0 if call_status == "completed" else None
            ),
        )
        calls.append(ce)
    return calls


@pytest.fixture
def chat_call_executions(db, test_execution, scenario):
    """Create call executions with chat metrics in conversation_metrics_data."""
    calls = []
    for i in range(3):
        ce = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number=f"+200000000{i}",
            status="completed",
            overall_score=70.0 + i * 10,
            response_time_ms=100 + i * 25,
            duration_seconds=0,
            conversation_metrics_data={
                "total_tokens": 500 + i * 100,
                "input_tokens": 200 + i * 50,
                "output_tokens": 300 + i * 50,
                "avg_latency_ms": 80 + i * 10,
                "turn_count": 5 + i * 2,  # 5, 7, 9 → avg 7.0 (integer)
                "csat_score": 4.0 + i * 0.5,
            },
        )
        calls.append(ce)
    return calls


@pytest.fixture
def eval_call_executions(db, test_execution, scenario):
    """Create call executions with eval_outputs for eval metrics testing."""
    metric_id_1 = str(uuid.uuid4())
    metric_id_2 = str(uuid.uuid4())

    calls = []
    # Call 1: Pass/Fail = Passed, score = 0.85
    ce1 = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+3000000001",
        status="completed",
        eval_outputs={
            metric_id_1: {
                "name": "Quality Check",
                "output": "Passed",
                "output_type": "Pass/Fail",
            },
            metric_id_2: {
                "name": "Accuracy",
                "output": 0.85,
                "output_type": "score",
            },
        },
    )
    calls.append(ce1)

    # Call 2: Pass/Fail = Failed, score = 0.70
    ce2 = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+3000000002",
        status="completed",
        eval_outputs={
            metric_id_1: {
                "name": "Quality Check",
                "output": "Failed",
                "output_type": "Pass/Fail",
            },
            metric_id_2: {
                "name": "Accuracy",
                "output": 0.70,
                "output_type": "score",
            },
        },
    )
    calls.append(ce2)

    return calls, metric_id_1, metric_id_2


@pytest.fixture
def reversed_eval_config(db, organization, run_test):
    """A percentage eval set to reverse its output."""
    template = EvalTemplate.objects.create(
        name="Reversed Accuracy",
        config={},
        organization=organization,
        output_type_normalized="percentage",
    )
    return SimulateEvalConfig.objects.create(
        name="Reversed Accuracy",
        eval_template=template,
        run_test=run_test,
        config={"run_config": {"reverse_output": True, "pass_threshold": 0.5}},
    )


def _seed_reversed_outputs(test_execution, scenario, eval_config, outputs):
    for i, (output, output_type) in enumerate(outputs):
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number=f"+840000000{i}",
            status="completed",
            eval_outputs={
                str(eval_config.id): {
                    "name": "Reversed Accuracy",
                    "output": output,
                    "output_type": output_type,
                    "status": "completed",
                },
            },
        )


def _rows(test_execution):
    """The KPI evaluation rows over the calls the KPI view reads."""
    return kpi_eval_rows(
        test_execution, CallExecution.objects.filter(test_execution=test_execution)
    )


# ============================================================================
# get_kpi_metrics_query Tests
# ============================================================================


@pytest.mark.integration
class TestGetKpiMetricsQuery:
    """Tests for the get_kpi_metrics_query SQL function."""

    def test_counts_by_status(self, voice_call_executions, test_execution):
        """Test that status counts are correct."""
        query, params = get_kpi_metrics_query(test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            row = cursor.fetchone()
        m = dict(zip(columns, row))

        assert m["total_calls"] == 5
        assert m["pending_calls"] == 1
        assert m["queued_calls"] == 1
        assert m["failed_calls"] == 1
        assert m["completed_calls"] == 2

    def test_excludes_soft_deleted_calls(self, voice_call_executions, test_execution):
        """Soft-deleted calls should not contribute to KPI totals."""
        voice_call_executions[0].delete()

        query, params = get_kpi_metrics_query(test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            row = cursor.fetchone()

        metrics = dict(zip(columns, row))
        assert metrics["total_calls"] == 4

    def test_voice_metric_averages(self, voice_call_executions, test_execution):
        """Test that voice metric averages are computed correctly."""
        query, params = get_kpi_metrics_query(test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            row = cursor.fetchone()
        m = dict(zip(columns, row))

        # avg_agent_latency: only completed calls have 150.0, so avg = 150
        assert float(m["avg_agent_latency"]) == 150.0
        # avg_user_wpm: only completed calls have 130.0
        assert float(m["avg_user_wpm"]) == 130.0
        # avg_bot_wpm: only completed calls have 160.0
        assert float(m["avg_bot_wpm"]) == 160.0

    def test_connected_voice_calls(self, voice_call_executions, test_execution):
        """Test connected_voice_calls counts calls with duration > 0."""
        query, params = get_kpi_metrics_query(test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            row = cursor.fetchone()
        m = dict(zip(columns, row))

        # 2 completed calls have duration > 0
        assert m["connected_voice_calls"] == 2

    def test_total_duration(self, voice_call_executions, test_execution):
        """Test total duration sums correctly."""
        query, params = get_kpi_metrics_query(test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            row = cursor.fetchone()
        m = dict(zip(columns, row))

        # completed calls: 120 + 150 = 270
        assert m["total_duration"] == 270

    def test_chat_metrics_from_json(self, chat_call_executions, test_execution):
        """Test chat metrics extracted from conversation_metrics_data JSON."""
        query, params = get_kpi_metrics_query(test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            row = cursor.fetchone()
        m = dict(zip(columns, row))

        # total_tokens: (500 + 600 + 700) / 3 = 600
        assert float(m["avg_total_tokens"]) == 600
        # input_tokens: (200 + 250 + 300) / 3 = 250
        assert float(m["avg_input_tokens"]) == 250
        # output_tokens: (300 + 350 + 400) / 3 = 350
        assert float(m["avg_output_tokens"]) == 350
        # turn_count: (5 + 7 + 9) / 3 = 7.0 (rounded to integer)
        assert float(m["avg_turn_count"]) == 7.0

    def test_empty_test_execution(self, test_execution):
        """Test query returns zeros for test execution with no call executions."""
        query, params = get_kpi_metrics_query(test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            row = cursor.fetchone()
        m = dict(zip(columns, row))

        assert m["total_calls"] == 0
        assert m["total_duration"] == 0

    def test_avg_score_with_nulls(self, voice_call_executions, test_execution):
        """Test that AVG ignores NULLs (non-completed calls have NULL score)."""
        query, params = get_kpi_metrics_query(test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            row = cursor.fetchone()
        m = dict(zip(columns, row))

        # overall_score: 80.0 and 85.0 for the 2 completed calls → avg = 82.5
        assert float(m["avg_score"]) == 82.5


# ============================================================================
# kpi_eval_rows Tests
# ============================================================================


@pytest.mark.integration
class TestKpiEvalRows:
    """Tests for the KPI evaluation rows (kpi_eval_rows)."""

    def test_pass_fail_aggregation(self, eval_call_executions, test_execution):
        """A config-less verdict key averages Passed=100, Failed=0. Its stored
        type names the Pass/Fail family."""
        calls, metric_id_1, metric_id_2 = eval_call_executions

        rows = _rows(test_execution)

        pass_fail_rows = [r for r in rows if r[0] == metric_id_1]
        assert len(pass_fail_rows) == 1
        pf = pass_fail_rows[0]
        # metric_name and family
        assert (pf[1], pf[2]) == ("Quality Check", "Pass/Fail")
        # avg_value: (100 + 0) / 2 = 50.0
        assert float(pf[3]) == 50.0

    @pytest.mark.parametrize(
        ("outputs", "expected"),
        [
            (
                ((" pass_fail ", "Passed"), ("\tPASS/FAIL\n", "Failed")),
                [("Pass/Fail", 50, None, 0)],
            ),
            (((" PERCENTAGE ", 0.25), ("SCORE", 0.75)), [("score", 50, None, 0)]),
            (
                ((" deterministic ", "yes"), ("CHOICES", "yes")),
                # "yes" is graded as a pass, so the choices key lists its
                # average beside its label.
                [("choices", 100, None, 0), ("choices", None, "yes", 2)],
            ),
        ],
    )
    def test_output_type_aliases_aggregate_together(
        self, test_execution, scenario, outputs, expected
    ):
        """A key with no live config reads its stored type trimmed and in any
        case, through one alias table, so the spellings share one family."""
        metric_id = str(uuid.uuid4())
        for output_type, output in outputs:
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Quality",
                        "output_type": output_type,
                        "output": output,
                    }
                },
            )

        assert _rows(test_execution) == [
            (metric_id, "Quality", *row) for row in expected
        ]

    def test_score_aggregation(self, eval_call_executions, test_execution):
        """Test score metric averages (value * 100)."""
        calls, metric_id_1, metric_id_2 = eval_call_executions

        rows = _rows(test_execution)

        score_rows = [r for r in rows if r[0] == metric_id_2]
        assert len(score_rows) == 1
        sr = score_rows[0]
        # metric_name and family
        assert (sr[1], sr[2]) == ("Accuracy", "score")
        # avg_value: (0.85*100 + 0.70*100) / 2 = 77.5
        assert float(sr[3]) == 77.5

    def test_kpi_query_excludes_deleted_eval_configs(
        self, test_execution, scenario, run_test, organization
    ):
        template = EvalTemplate.objects.create(
            name="KPI Delete Template", config={}, organization=organization
        )
        live = SimulateEvalConfig.objects.create(
            name="Live", eval_template=template, run_test=run_test
        )
        deleted = SimulateEvalConfig.objects.create(
            name="Deleted", eval_template=template, run_test=run_test
        )
        deleted.delete()

        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+7000000001",
            status="completed",
            eval_outputs={
                str(live.id): {
                    "name": "Live Metric",
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                },
                str(deleted.id): {
                    "name": "Deleted Metric",
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                },
            },
        )

        rows = _rows(test_execution)

        # A live binding is listed under its config's name.
        metric_names = {r[1] for r in rows}
        assert metric_names == {"Live"}
        assert {r[0] for r in rows} == {str(live.id)}

    def test_no_eval_outputs(self, test_execution, scenario):
        """Test query returns empty for calls without eval_outputs."""
        # Create a call without eval_outputs
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+9000000001",
            status="completed",
        )

        assert _rows(test_execution) == []

    def test_choice_string_aggregation(self, test_execution, scenario):
        """Test choices with string values are counted correctly."""
        metric_id = str(uuid.uuid4())

        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+4000000001",
            status="completed",
            eval_outputs={
                metric_id: {
                    "name": "Sentiment",
                    "output": "positive",
                    "output_type": "choices",
                },
            },
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+4000000002",
            status="completed",
            eval_outputs={
                metric_id: {
                    "name": "Sentiment",
                    "output": "positive",
                    "output_type": "choices",
                },
            },
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+4000000003",
            status="completed",
            eval_outputs={
                metric_id: {
                    "name": "Sentiment",
                    "output": "negative",
                    "output_type": "choices",
                },
            },
        )

        rows = _rows(test_execution)

        choice_rows = [r for r in rows if r[2] == "choices" and r[4] is not None]
        choice_map = {r[4]: r[5] for r in choice_rows}

        assert choice_map.get("positive") == 2
        assert choice_map.get("negative") == 1

    def test_choice_numeric_aggregation(self, test_execution, scenario):
        """Test choices with numeric values are averaged."""
        metric_id = str(uuid.uuid4())

        for val in [3, 5, 7]:
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+500000000{val}",
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Rating",
                        "output": val,
                        "output_type": "choices",
                    },
                },
            )

        rows = _rows(test_execution)

        numeric_rows = [
            r for r in rows if r[2] == "choices" and r[3] is not None and r[4] is None
        ]
        assert len(numeric_rows) == 1
        # A number above 1 reads as a percentage: 0.03, 0.05 and 0.07 average
        # to 0.05, shown as 5.0.
        assert float(numeric_rows[0][3]) == 5.0
        # A number is not a label.
        assert [r for r in rows if r[4] is not None] == []

    def test_choice_numbers_read_on_the_percentage_scale(
        self, test_execution, scenario
    ):
        """A number in (1, 100] reads as a percentage, a number above 100 reads
        as 100 and a number below 0 reads as 0, as run results read them."""
        for i, (key, value) in enumerate(
            [("within", 50), ("above", 250), ("below", -2)]
        ):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+510000000{i}",
                status="completed",
                eval_outputs={
                    key: {"name": key, "output": value, "output_type": "choices"}
                },
            )

        rows = _rows(test_execution)

        averages = {r[0]: float(r[3]) for r in rows if r[3] is not None}
        assert averages == {"within": 50.0, "above": 100.0, "below": 0.0}
        assert {r[2] for r in rows} == {"choices"}

    def test_choice_dict_single_aggregation(self, test_execution, scenario):
        metric_id = str(uuid.uuid4())

        for i, label in enumerate(["positive", "positive", "negative"]):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+8100000{i:03d}",
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Sentiment",
                        "output": {"score": 0.7, "choice": label},
                        "output_type": "choices",
                    },
                },
            )

        rows = _rows(test_execution)

        choice_rows = [r for r in rows if r[2] == "choices" and r[4] is not None]
        choice_map = {r[4]: r[5] for r in choice_rows}
        assert choice_map.get("positive") == 2
        assert choice_map.get("negative") == 1

    def test_choice_dict_multi_aggregation(self, test_execution, scenario):
        metric_id = str(uuid.uuid4())

        for i, labels in enumerate([["joy", "love"], ["joy"]]):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+8200000{i:03d}",
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Emotions",
                        "output": {"score": 0.5, "choices": labels},
                        "output_type": "choices",
                    },
                },
            )

        rows = _rows(test_execution)

        choice_rows = [r for r in rows if r[2] == "choices" and r[4] is not None]
        choice_map = {r[4]: r[5] for r in choice_rows}
        assert choice_map.get("joy") == 2
        assert choice_map.get("love") == 1

    def test_choice_dict_uses_choices_precedence_and_skips_malformed_array(
        self, test_execution, scenario
    ):
        metric_id = str(uuid.uuid4())
        for i, output in enumerate(
            [
                {"score": 0.5, "choice": "positive", "choices": ["negative"]},
                {"score": 0.5, "choices": "invalid"},
            ]
        ):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+8250000{i:03d}",
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Sentiment",
                        "output": output,
                        "output_type": "choices",
                    },
                },
            )

        rows = _rows(test_execution)

        choice_map = {r[4]: r[5] for r in rows if r[2] == "choices" and r[4]}
        assert choice_map == {"negative": 1}

    def test_score_dict_aggregation(self, test_execution, scenario):
        metric_id = str(uuid.uuid4())

        for i, score in enumerate([0.8, 0.6, "high"]):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+8300000{i:03d}",
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Helpfulness",
                        "output": {"score": score, "choice": "Good"},
                        "output_type": "score",
                    },
                },
            )

        rows = _rows(test_execution)

        score_rows = [r for r in rows if r[2] == "score"]
        assert len(score_rows) == 1
        # The malformed score is ignored; avg of 0.8*100 and 0.6*100 is 70.0.
        assert float(score_rows[0][3]) == 70.0

    def test_reversed_score_matches_run_results(
        self, reversed_eval_config, test_execution, scenario
    ):
        """A score eval set to reverse its output averages 1 - raw, the same
        score run results show for each call."""
        eval_id = str(reversed_eval_config.id)
        _seed_reversed_outputs(
            test_execution,
            scenario,
            reversed_eval_config,
            [(0.9, "score"), ({"score": 0.9}, "score")],
        )

        rows = _rows(test_execution)

        score_rows = [r for r in rows if r[0] == eval_id and r[2] == "score"]
        assert len(score_rows) == 1
        # Raw 0.9 reversed is 0.1, so the average is 10.0, not 90.0.
        avg_value = float(score_rows[0][3])
        assert avg_value == 10.0

        # Run results judge each call by the same scoring spec.
        spec = resolve_eval_scoring_spec(reversed_eval_config)
        judgements = [
            judge_stored_eval(call.eval_outputs[eval_id], spec)
            for call in CallExecution.objects.filter(test_execution=test_execution)
        ]
        assert [j.outcome for j in judgements] == ["failed", "failed"]
        for judgement in judgements:
            assert avg_value == pytest.approx(judgement.score * 100)

    def test_kpi_clamps_scalar_and_wrapped_scores_before_reversing(
        self, reversed_eval_config, test_execution, scenario
    ):
        values = [1e307, {"score": -5}, {"score": 25}, "NaN", {"score": "Infinity"}]
        _seed_reversed_outputs(
            test_execution,
            scenario,
            reversed_eval_config,
            [(value, "score") for value in values],
        )

        (row,) = _rows(test_execution)

        # The measured scores reverse to 0, 100 and 75 percent.
        assert float(row[3]) == 58.3

    def test_reversed_score_eval_summary_matches_kpi(
        self, auth_client, reversed_eval_config, test_execution, scenario
    ):
        """The eval summary reverses a stored score by the same rule, so its
        average and percentiles read 10.0 where the KPI average does."""
        _seed_reversed_outputs(
            test_execution,
            scenario,
            reversed_eval_config,
            [(0.9, "score"), (0.9, "score")],
        )

        response = auth_client.get(
            f"/simulate/run-tests/{test_execution.run_test_id}/eval-summary/",
            {"execution_id": str(test_execution.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        (template,) = response.json()["result"]
        (stats,) = template["result"]
        assert stats["avg_score"] == 10.0
        assert stats["output"]["p50"] == 10.0
        assert stats["output"]["p100"] == 10.0

    def test_reversed_eval_keeps_stored_pass_fail_verdict(
        self, reversed_eval_config, test_execution, scenario
    ):
        """A stored Pass/Fail verdict is already final, so it is not flipped.
        The binding's template is a percentage, so its row is a score row."""
        _seed_reversed_outputs(
            test_execution,
            scenario,
            reversed_eval_config,
            [("Passed", "Pass/Fail"), ("Passed", "Pass/Fail")],
        )

        rows = _rows(test_execution)

        score_rows = [r for r in rows if r[0] == str(reversed_eval_config.id)]
        assert len(score_rows) == 1
        assert score_rows[0][2] == "score"
        assert float(score_rows[0][3]) == 100.0

    def test_fully_errored_pass_fail_emits_zero_row(self, test_execution, scenario):
        """A config-less verdict key where every entry errored still shows up
        as a scalar row with NULL avg, so the handler renders a 0% bar instead
        of dropping the metric. No measured cell names a type, so it is a score
        row."""
        metric_id = str(uuid.uuid4())

        for i in range(2):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+600000000{i}",
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Quality Check",
                        "error": "error",
                        "status": "failed",
                        "output": None,
                        "output_type": "Pass/Fail",
                    },
                },
            )

        rows = _rows(test_execution)

        pass_fail_rows = [r for r in rows if r[2] == "score"]
        assert len(pass_fail_rows) == 1
        assert pass_fail_rows[0][1] == "Quality Check"
        # Nothing is graded, so the average is NULL
        assert pass_fail_rows[0][3] is None

    def test_fully_errored_score_emits_zero_row(self, test_execution, scenario):
        """Score metric where every entry errored emits a scalar row with
        NULL avg."""
        metric_id = str(uuid.uuid4())

        for i in range(3):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+700000000{i}",
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Accuracy",
                        "error": "error",
                        "status": "failed",
                        "output": None,
                        "output_type": "score",
                    },
                },
            )

        rows = _rows(test_execution)

        score_rows = [r for r in rows if r[2] == "score"]
        assert len(score_rows) == 1
        assert score_rows[0][1] == "Accuracy"
        assert score_rows[0][3] is None

    def test_fully_errored_choices_emits_metric_row(self, test_execution, scenario):
        """A config-less key where every entry errored still emits one row, so
        the metric stays listed. Its family comes from its measured cells, and
        it has none, so the row is a score row with no average."""
        metric_id = str(uuid.uuid4())

        for i in range(2):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+800000000{i}",
                status="completed",
                eval_outputs={
                    metric_id: {
                        "name": "Sentiment",
                        "error": "error",
                        "status": "failed",
                        "output": None,
                        "output_type": "choices",
                    },
                },
            )

        rows = _rows(test_execution)

        assert len(rows) == 1
        row = rows[0]
        assert (row[0], row[1], row[2]) == (metric_id, "Sentiment", "score")
        # avg_value, choice_value both NULL; choice_count = 0
        assert row[3] is None
        assert row[4] is None
        assert row[5] == 0

    def test_partial_errored_choices_aggregates_successes_only(
        self, test_execution, scenario
    ):
        """When some entries succeed and others error, the errored entries
        add nothing and no extra empty row is emitted; the successful
        entries are counted as labels."""
        metric_id = str(uuid.uuid4())

        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+9000000001",
            status="completed",
            eval_outputs={
                metric_id: {
                    "name": "Sentiment",
                    "output": "positive",
                    "output_type": "choices",
                },
            },
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+9000000002",
            status="completed",
            eval_outputs={
                metric_id: {
                    "name": "Sentiment",
                    "error": "error",
                    "status": "failed",
                    "output": None,
                    "output_type": "choices",
                },
            },
        )

        rows = _rows(test_execution)

        choices_rows = [r for r in rows if r[2] == "choices"]
        # Only the label row for "positive" should appear, with no extra
        # empty row.
        assert len(choices_rows) == 1
        assert choices_rows[0][4] == "positive"
        assert choices_rows[0][5] == 1


@pytest.mark.unit
class TestDeriveKpiOutputType:
    """Maps EvalTemplate.output_type_normalized to the runtime KPI
    output_type the SQL aggregation pipeline keys off."""

    def test_known_mappings(self):
        from types import SimpleNamespace

        from simulate.utils.eval_summary import derive_kpi_output_type

        cases = {
            "pass_fail": "Pass/Fail",
            "percentage": "score",
            "deterministic": "choices",
        }
        for normalized, expected in cases.items():
            tpl = SimpleNamespace(output_type_normalized=normalized)
            assert derive_kpi_output_type(tpl) == expected

    def test_unknown_or_missing_falls_back_to_score(self):
        from types import SimpleNamespace

        from simulate.utils.eval_summary import derive_kpi_output_type

        assert derive_kpi_output_type(None) == "score"
        assert (
            derive_kpi_output_type(SimpleNamespace(output_type_normalized=None))
            == "score"
        )
        assert (
            derive_kpi_output_type(SimpleNamespace(output_type_normalized="custom"))
            == "score"
        )
        assert derive_kpi_output_type(SimpleNamespace()) == "score"


# ============================================================================
# RunTestKPIsView API Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestRunTestKPIsViewAPI:
    """End-to-end API tests for the optimized KPIs endpoint."""

    def test_kpi_response_structure(
        self, auth_client, voice_call_executions, test_execution
    ):
        """Test that KPI API returns all expected fields."""
        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )
        assert response.status_code == status.HTTP_200_OK

        data = response.json()
        # Core fields
        assert "total_calls" in data
        assert "avg_score" in data
        assert "avg_response" in data
        assert "calls_attempted" in data
        assert "connected_calls" in data
        assert "calls_connected_percentage" in data
        assert "agent_type" in data
        assert "failed_calls" in data
        assert "total_duration" in data

        # Voice metrics
        assert "avg_agent_latency" in data
        assert "avg_user_interruption_count" in data
        assert "agent_talk_percentage" in data
        assert "customer_talk_percentage" in data

        # Chat metrics
        assert "avg_total_tokens" in data
        assert "avg_input_tokens" in data
        assert "avg_output_tokens" in data
        assert "avg_turn_count" in data

    def test_kpi_values_correct(
        self, auth_client, voice_call_executions, test_execution
    ):
        """Test that KPI values match expected calculations."""
        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )
        data = response.json()

        assert data["total_calls"] == 5
        assert data["failed_calls"] == 1
        assert data["total_duration"] == 270

    def test_kpi_chat_agent(
        self,
        auth_client,
        chat_call_executions,
        test_execution,
        chat_agent_definition,
    ):
        """Test KPIs for chat agent type use completed_calls for connected count."""
        # Update the test execution to use the chat agent definition
        test_execution.agent_definition = chat_agent_definition
        test_execution.save()

        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )
        data = response.json()

        assert data["agent_type"] == AgentDefinition.AgentTypeChoices.TEXT
        # All 3 calls are completed
        assert data["connected_calls"] == 3

    def test_kpi_exposes_completed_calls_on_a_voice_run(
        self, auth_client, test_execution, scenario
    ):
        """The KPI body names the run's COMPLETED-status call count on a
        voice run too, where `connected_calls` is a different filter
        (`connected_voice_calls`) and cannot be used as a stand-in. Built
        locally, not from the shared fixture, so a connected-but-not-completed
        row keeps the two counts from accidentally matching."""
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1300000000",
            status="completed",
            duration_seconds=120,
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1300000001",
            status="completed",
            duration_seconds=150,
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1300000002",
            status="failed",
            duration_seconds=90,
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1300000003",
            status="pending",
            duration_seconds=0,
        )

        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )
        assert response.status_code == status.HTTP_200_OK

        data = response.json()
        assert data["agent_type"] == AgentDefinition.AgentTypeChoices.VOICE
        assert data["completed_calls"] == 2
        assert data["connected_calls"] == 3, (
            "connected_voice_calls counts the failed-but-connected call too"
        )
        assert data["completed_calls"] != data["connected_calls"], (
            "the two numbers must differ here, or this test could not catch "
            '"completed_calls": connected_calls replacing the real column'
        )
        assert data["total_calls"] == 4

    def test_kpi_exposes_completed_calls_on_a_chat_run(
        self,
        auth_client,
        chat_call_executions,
        test_execution,
        chat_agent_definition,
        scenario,
    ):
        """The same `completed_calls` field, same meaning, on a chat run --
        where it happens to equal `connected_calls`, but the client should
        not need to know that."""
        test_execution.agent_definition = chat_agent_definition
        test_execution.save()
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+2000000003",
            status="failed",
            duration_seconds=0,
        )

        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )
        assert response.status_code == status.HTTP_200_OK

        data = response.json()
        assert data["agent_type"] == AgentDefinition.AgentTypeChoices.TEXT
        assert data["completed_calls"] == 3
        assert data["total_calls"] == 4
        assert data["completed_calls"] == data["connected_calls"]

    def test_kpi_with_eval_outputs(
        self, auth_client, eval_call_executions, test_execution
    ):
        """Test that eval averages are included in KPI response."""
        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )
        data = response.json()

        # Should have eval average fields
        assert "avg_quality_check" in data  # Pass/Fail → avg_quality_check
        assert "avg_accuracy" in data  # score → avg_accuracy

    def test_kpi_reversed_score_eval(
        self, auth_client, reversed_eval_config, test_execution, scenario
    ):
        """The Runs tab average for a reversed score eval uses 1 - raw and
        matches the per-eval score on the run results page."""
        _seed_reversed_outputs(
            test_execution,
            scenario,
            reversed_eval_config,
            [(0.9, "score"), (0.9, "score")],
        )

        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )

        assert response.status_code == status.HTTP_200_OK
        kpi_avg = response.json()["avg_reversed_accuracy"]
        assert kpi_avg == 10.0

        analytics = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert analytics.status_code == status.HTTP_200_OK
        evaluation = next(
            item
            for item in analytics.json()["evaluations"]
            if item["id"] == str(reversed_eval_config.id)
        )
        # Both views agree every call failed and on the eval's average score.
        assert (evaluation["passed"], evaluation["failed"]) == (0, 2)
        assert kpi_avg == pytest.approx(evaluation["average_score"] * 100)

    def test_sdk_analytics_reversed_score_eval(
        self,
        api_client,
        organization,
        user,
        reversed_eval_config,
        test_execution,
        scenario,
    ):
        """SDK analytics reports one average for a reversed score eval: the
        eval summary and the SQL eval averages both use 1 - raw."""
        api_key = OrgApiKey.objects.create(
            organization=organization,
            user=user,
            api_key="kpi_reversed_score_api_key",
            secret_key="kpi_reversed_score_secret_key",
            name="KPI reversed score key",
            enabled=True,
            type="user",
        )
        api_client.credentials(
            HTTP_X_API_KEY=api_key.api_key, HTTP_X_SECRET_KEY=api_key.secret_key
        )
        _seed_reversed_outputs(
            test_execution,
            scenario,
            reversed_eval_config,
            [(0.9, "score"), (0.9, "score")],
        )

        response = api_client.get(
            "/sdk/api/v1/simulation/analytics/",
            {"execution_id": str(test_execution.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        (config_stats,) = [
            config
            for template in result["eval_results"]
            for config in template["result"]
            if config["id"] == str(reversed_eval_config.id)
        ]
        assert config_stats["avg_score"] == 10.0
        assert result["eval_averages"]["avg_reversed_accuracy"] == 10.0

    def test_kpi_choice_metric_uses_template_labels_when_config_omits_choices(
        self, auth_client, organization, run_test, scenario, test_execution
    ):
        # The template declares its type; its normalized type stays unset.
        template = EvalTemplate.objects.create(
            name="Politeness",
            config={"output": "choices"},
            organization=organization,
            choices=["Excellent", "Good", "Neutral", "Impolite", "Hostile"],
        )
        eval_config = SimulateEvalConfig.objects.create(
            name="Politeness", eval_template=template, run_test=run_test, config={}
        )
        for index, output in enumerate(["excellent", "impolite"]):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+800000000{index}",
                status="completed",
                eval_outputs={
                    str(eval_config.id): {
                        "name": "Politeness",
                        "output": output,
                        "output_type": "choices",
                    }
                },
            )

        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )

        assert response.status_code == status.HTTP_200_OK
        metric = response.json()["politeness"]
        assert metric["Excellent"] == 1
        assert metric["Impolite"] == 1
        assert metric["choices"] == [
            "Excellent",
            "Good",
            "Neutral",
            "Impolite",
            "Hostile",
        ]

    def test_kpi_choice_metric_uses_legacy_binding_labels(
        self, auth_client, organization, run_test, scenario, test_execution
    ):
        # The template declares its type; its normalized type stays unset.
        template = EvalTemplate.objects.create(
            name="Politeness",
            config={"output": "choices"},
            organization=organization,
        )
        eval_config = SimulateEvalConfig.objects.create(
            name="Politeness",
            eval_template=template,
            run_test=run_test,
            config={"config": {"choices": ["Excellent", "Good", "Neutral"]}},
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+80000000999",
            status="completed",
            eval_outputs={
                str(eval_config.id): {
                    "name": "Politeness",
                    "output": "excellent",
                    "output_type": "choices",
                }
            },
        )

        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )

        assert response.status_code == status.HTTP_200_OK
        metric = response.json()["politeness"]
        assert metric["Excellent"] == 1
        assert metric["choices"] == ["Excellent", "Good", "Neutral"]

    def test_kpi_empty_execution(self, auth_client, test_execution):
        """Test KPIs for execution with no call executions returns zeros."""
        response = auth_client.get(
            f"/simulate/test-executions/{test_execution.id}/kpis/"
        )
        data = response.json()

        assert data["total_calls"] == 0
        assert data["avg_score"] == 0
        assert data["total_duration"] == 0

    def test_kpi_other_workspace_returns_404(
        self, auth_client, organization, user, agent_definition, simulator_agent
    ):
        from accounts.models.workspace import Workspace

        other_workspace = Workspace.no_workspace_objects.create(
            name="Other KPI Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden KPI Run Test",
            description="Run test in another workspace",
            agent_definition=agent_definition,
            simulator_agent=simulator_agent,
            organization=organization,
            workspace=other_workspace,
        )
        hidden_test_execution = TestExecution.no_workspace_objects.create(
            run_test=hidden_run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=1,
            simulator_agent=simulator_agent,
            agent_definition=agent_definition,
        )
        response = auth_client.get(
            f"/simulate/test-executions/{hidden_test_execution.id}/kpis/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
