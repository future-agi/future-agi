"""
Tests for Simulation Dashboard Query Builder and ClickHouse schema.

Tests cover:
- SimulationQueryBuilder system metric queries
- SimulationQueryBuilder eval metric queries
- Breakdown support (scenario, agent_definition, agent_version, call_type, status)
- Filter support
- Result formatting
- Schema DDL includes simulation tables
"""

import re
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from tracer.serializers.dashboard import DashboardQuerySerializer
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    InvalidMetricCombinationError,
    SimulationQueryBuilder,
)
from tracer.services.trajectdb.query_builders.why_events import to_ns


class TestSimulationQueryBuilderSystemMetric(unittest.TestCase):
    """Test SimulationQueryBuilder system metric query generation."""

    def _make_config(self, metric_name="duration", aggregation="avg", **kwargs):
        config = {
            "metrics": [
                {
                    "name": metric_name,
                    "type": "system_metric",
                    "aggregation": aggregation,
                }
            ],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "workspace_id": "ws-123",
            **kwargs,
        }
        return config


    def test_call_count_forces_count_aggregation(self):
        builder = SimulationQueryBuilder(self._make_config("call_count", "avg"))
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn("count()", sql)

    def test_base_query_excludes_soft_deleted_calls(self):
        builder = SimulationQueryBuilder(self._make_config("ended_reason", "count"))
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        calls = sql.split("FROM pg_simulate_call_execution WHERE ", 1)[1]
        self.assertTrue(calls.startswith("NOT ifNull(deleted, false) AND "), calls)

    def test_ended_reason_unsupported_aggregation_uses_distinct_non_empty_reasons(self):
        builder = SimulationQueryBuilder(self._make_config("ended_reason", "avg"))
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn(
            "uniqExactIf(ifNull(c.ended_reason, ''), ifNull(c.ended_reason, '') != '')",
            sql,
        )

    def test_ended_reason_count_counts_non_empty_reasons(self):
        builder = SimulationQueryBuilder(self._make_config("ended_reason", "count"))
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn("countIf(ifNull(c.ended_reason, '') != '')", sql)

    def test_ended_reason_count_distinct_ignores_empty_reasons(self):
        builder = SimulationQueryBuilder(
            self._make_config("ended_reason", "count_distinct")
        )
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn(
            "uniqExactIf(ifNull(c.ended_reason, ''), ifNull(c.ended_reason, '') != '')",
            sql,
        )


    def test_cost_metric(self):
        builder = SimulationQueryBuilder(self._make_config("total_cost", "sum"))
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn("sum(c.cost_cents)", sql)

    def test_conversation_metrics(self):
        for metric in ["user_wpm", "bot_wpm", "talk_ratio", "user_interruptions"]:
            builder = SimulationQueryBuilder(self._make_config(metric, "avg"))
            queries = builder.build_all_queries()
            sql, _, _ = queries[0]
            self.assertIn("avg(", sql)
            self.assertIn("simulate_call_execution", sql)

    def test_component_latency_metrics_use_customer_latency_json(self):
        expected_paths = {
            "stt_latency": "transcriber",
            "tts_latency": "voice",
            "llm_latency": "model",
        }
        for metric, customer_key in expected_paths.items():
            builder = SimulationQueryBuilder(self._make_config(metric, "avg"))
            queries = builder.build_all_queries()
            sql, _, _ = queries[0]
            self.assertIn("customer_latency_metrics", sql)
            self.assertIn(
                f"JSONExtractFloat(c.customer_latency_metrics, 'systemMetrics', '{customer_key}')",
                sql,
            )

    def test_run_test_and_test_execution_string_metrics_are_queryable(self):
        expected_sql = {
            "run_test": "uniqExactIf(ifNull(rt.name, '')",
            "test_execution": "c.test_execution_id",
        }
        for metric, sql_snippet in expected_sql.items():
            builder = SimulationQueryBuilder(self._make_config(metric, "avg"))
            queries = builder.build_all_queries()
            sql, _, _ = queries[0]
            self.assertIn("uniqExactIf(", sql)
            self.assertIn(sql_snippet, sql)

    def test_persona_string_metrics_are_queryable(self):
        expected_sql = {
            "persona_gender": "gender",
            "persona_language": "language",
        }
        for metric, field_snippet in expected_sql.items():
            builder = SimulationQueryBuilder(self._make_config(metric, "avg"))
            queries = builder.build_all_queries()
            sql, _, _ = queries[0]
            self.assertIn("uniqExactIf(", sql)
            self.assertIn(field_snippet, sql)

    def test_string_metric_reports_actual_aggregation(self):
        builder = SimulationQueryBuilder(self._make_config("ended_reason", "avg"))
        queries = builder.build_all_queries()
        _, _, info = queries[0]
        self.assertEqual(info["aggregation"], "count_distinct")

    def test_granularity_hour(self):
        config = self._make_config()
        config["granularity"] = "hour"
        builder = SimulationQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn("intDiv(c.created_ns, 3600000000000) * 3600000000000", sql)

    def test_granularity_month(self):
        config = self._make_config()
        config["granularity"] = "month"
        config["time_range"] = {
            "custom_start": "2026-10-15T00:00:00Z",
            "custom_end": "2026-12-15T00:00:00Z",
        }
        builder = SimulationQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        # Each calendar month in the window is a branch on its first day.
        bucket = sql.split(" AS time_bucket", 1)[0]
        for month in (10, 11, 12):
            self.assertIn(str(to_ns(datetime(2026, month, 1, tzinfo=UTC))), bucket)


class TestSimulationQueryBuilderBreakdowns(unittest.TestCase):
    """Test breakdown dimension in queries."""

    def _make_config(self, breakdown_name, metric="duration"):
        return {
            "metrics": [
                {"name": metric, "type": "system_metric", "aggregation": "avg"}
            ],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "workspace_id": "ws-123",
            "breakdowns": [{"name": breakdown_name}],
        }


    def test_unknown_simulation_breakdown_fails_closed(self):
        builder = SimulationQueryBuilder(self._make_config("unknown_dimension"))

        with self.assertRaisesRegex(
            InvalidMetricCombinationError,
            "Unsupported simulation breakdown dimension",
        ):
            builder.build_all_queries()

    def test_non_system_simulation_breakdown_fails_closed(self):
        config = self._make_config("quality")
        config["breakdowns"][0].update({"type": "eval_metric", "source": "simulation"})

        with self.assertRaisesRegex(
            InvalidMetricCombinationError,
            "Simulation breakdowns do not support this property type",
        ):
            SimulationQueryBuilder(config).build_all_queries()

    def test_trace_breakdown_is_not_applied_to_simulation_metric(self):
        config = self._make_config("status")
        config["breakdowns"][0]["source"] = "traces"

        sql, _, _ = SimulationQueryBuilder(config).build_all_queries()[0]

        self.assertNotIn("breakdown_value", sql)


class TestSimulationQueryBuilderFilters(unittest.TestCase):
    """Test filter application in queries."""

    def _make_config(self, filters):
        return {
            "metrics": [
                {"name": "duration", "type": "system_metric", "aggregation": "avg"}
            ],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "workspace_id": "ws-123",
            "filters": filters,
        }


    def test_non_system_simulation_filter_fails_closed(self):
        config = self._make_config(
            [
                {
                    "metric_type": "eval_metric",
                    "metric_name": str(uuid.uuid4()),
                    "operator": "equal_to",
                    "value": "Passed",
                    "source": "simulation",
                }
            ]
        )

        with self.assertRaisesRegex(
            InvalidMetricCombinationError,
            "Simulation filters do not support this property type",
        ):
            SimulationQueryBuilder(config).build_all_queries()

    def test_unknown_simulation_filter_fails_closed(self):
        config = self._make_config(
            [
                {
                    "metric_type": "system_metric",
                    "metric_name": "unknown_dimension",
                    "operator": "equal_to",
                    "value": "value",
                    "source": "simulation",
                }
            ]
        )

        with self.assertRaisesRegex(
            InvalidMetricCombinationError,
            "Unsupported simulation filter dimension",
        ):
            SimulationQueryBuilder(config).build_all_queries()

    def test_trace_filter_is_not_applied_to_simulation_metric(self):
        config = self._make_config(
            [
                {
                    "metric_type": "custom_attribute",
                    "metric_name": "customer.attr",
                    "operator": "equal_to",
                    "value": "value",
                    "source": "traces",
                }
            ]
        )

        sql, _, _ = SimulationQueryBuilder(config).build_all_queries()[0]

        self.assertNotIn("customer.attr", sql)


    def test_non_system_filter_fails_closed(self):
        config = self._make_config(
            [
                {
                    "metric_type": "custom",
                    "metric_name": "foo",
                    "operator": "equal_to",
                    "value": "bar",
                }
            ]
        )
        with self.assertRaisesRegex(
            InvalidMetricCombinationError,
            "Simulation filters do not support this property type",
        ):
            SimulationQueryBuilder(config).build_all_queries()

    def test_empty_value_filter_skipped(self):
        config = self._make_config(
            [
                {
                    "metric_type": "system_metric",
                    "metric_name": "status",
                    "operator": "equal_to",
                    "value": "",
                }
            ]
        )
        builder = SimulationQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        self.assertNotIn("sf_0_val", params)


class TestSimulationDashboardQueryValidation(unittest.TestCase):
    @staticmethod
    def _query_config(**overrides):
        data = {
            "workflow": "observability",
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "name": "duration",
                    "type": "system_metric",
                    "aggregation": "avg",
                    "source": "simulation",
                }
            ],
        }
        data.update(overrides)
        return data

    def test_serializer_rejects_simulation_eval_filter(self):
        eval_config_id = str(uuid.uuid4())
        serializer = DashboardQuerySerializer(
            data=self._query_config(
                filters=[
                    {
                        "column_id": eval_config_id,
                        "property_id": f"eval_config:{eval_config_id}",
                        "source": "simulation",
                        "filter_config": {
                            "filter_type": "text",
                            "filter_op": "in",
                            "filter_value": ["Passed"],
                            "col_type": "EVAL_METRIC",
                        },
                    }
                ]
            )
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn(
            "Simulation filters support only cataloged system dimensions",
            str(serializer.errors),
        )

    def test_serializer_rejects_simulation_eval_breakdown(self):
        eval_config_id = str(uuid.uuid4())
        serializer = DashboardQuerySerializer(
            data=self._query_config(
                breakdowns=[
                    {
                        "name": eval_config_id,
                        "property_id": f"eval_config:{eval_config_id}",
                        "type": "eval_metric",
                        "source": "simulation",
                        "config_id": eval_config_id,
                    }
                ]
            )
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn(
            "Simulation breakdowns support only cataloged system dimensions",
            str(serializer.errors),
        )

    def test_serializer_accepts_simulation_system_breakdown(self):
        serializer = DashboardQuerySerializer(
            data=self._query_config(
                breakdowns=[
                    {
                        "name": "status",
                        "property_id": "system_attribute:simulation:status",
                        "type": "system_metric",
                        "source": "simulation",
                    }
                ]
            )
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)


class TestSimulationQueryBuilderEvalMetric(unittest.TestCase):
    """Test eval metric queries from eval_outputs JSONB."""

    def _make_config(
        self, config_id="eval-123", output_type="SCORE", aggregation="avg"
    ):
        return {
            "metrics": [
                {
                    "name": config_id,
                    "type": "eval_metric",
                    "config_id": config_id,
                    "output_type": output_type,
                    "aggregation": aggregation,
                }
            ],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "workspace_id": "ws-123",
        }

    def test_score_eval_metric(self):
        builder = SimulationQueryBuilder(self._make_config())
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        self.assertIn("toFloat64OrNull", sql)
        self.assertIn("JSONExtractRaw(c.eval_outputs", sql)
        self.assertNotIn("JSONExtractFloat(c.eval_outputs", sql)
        self.assertIn("eval-123", params.values())
        self.assertNotIn("eval-123", sql)
        self.assertIn("ifNull(entry, '') != ''", sql)

    def test_pass_fail_eval_metric(self):
        builder = SimulationQueryBuilder(self._make_config(output_type="PASS_FAIL"))
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn("JSONExtractRaw(c.eval_outputs", sql)
        self.assertIn("countIf", sql)
        self.assertIn("nullIf(countIf(", sql)
        self.assertNotIn("nullIf(count(), 0)", sql)

    def test_choice_eval_metric(self):
        builder = SimulationQueryBuilder(
            self._make_config(output_type="CHOICE", aggregation="count")
        )
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn("count()", sql)
        self.assertIn("ifNull(entry, '') != ''", sql)

    def test_choice_count_distinct_eval_metric(self):
        builder = SimulationQueryBuilder(
            self._make_config(output_type="CHOICE", aggregation="count_distinct")
        )
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        self.assertIn("groupUniqArrayArray", sql)
        # A plain list of choices, or one under ``choices``.
        self.assertIn("JSONExtractArrayRaw(out)", sql)
        self.assertIn("JSONExtractArrayRaw(out, 'choices')", sql)

    def test_eval_config_registry_id_resolves_mapping_by_config_id(self):
        from types import SimpleNamespace

        config_id = "11111111-1111-4111-8111-111111111111"

        class _ConfigQuery:
            def __init__(self):
                self.filters = []

            def select_related(self, *_args):
                return self

            def filter(self, **kwargs):
                self.filters.append(kwargs)
                return self

            def __getitem__(self, _item):
                return [
                    SimpleNamespace(
                        id=config_id,
                        mapping={"key": "quality-eval"},
                        eval_template=None,
                    )
                ]

        query = _ConfigQuery()
        config = self._make_config(config_id=config_id)
        config["metrics"][0]["property_id"] = f"eval_config:{config_id}"
        with patch("simulate.models.eval_config.SimulateEvalConfig.objects", query):
            sql, params, _ = SimulationQueryBuilder(config).build_all_queries()[0]

        self.assertIn(config_id, params.values())
        self.assertNotIn(config_id, sql)
        self.assertNotIn("quality-eval", sql + repr(params))
        self.assertTrue(any(row.get("id") == config_id for row in query.filters))

    def test_explicit_uuid_eval_key_applies_configured_spec(self):
        from types import SimpleNamespace

        config_id = "22222222-2222-4222-8222-222222222222"
        template = SimpleNamespace(
            output_type_normalized="percentage",
            config={"output": "percentage", "reverse_output": True},
            choice_scores={},
            pass_threshold=0.5,
            eval_type="llm",
        )
        cfg = SimpleNamespace(
            id=config_id,
            config={},
            eval_template=template,
        )

        class _ConfigQuery:
            def select_related(self, *_args):
                return self

            def filter(self, **_kwargs):
                return self

            def first(self):
                return cfg

        config = self._make_config(
            config_id="",
            output_type="PASS_FAIL",
            aggregation="pass_rate",
        )
        config["metrics"][0]["eval_key"] = config_id
        with patch(
            "simulate.models.eval_config.SimulateEvalConfig.objects",
            _ConfigQuery(),
        ):
            sql, params, _ = SimulationQueryBuilder(config).build_all_queries()[0]

        self.assertIn(config_id, params.values())
        self.assertNotIn(config_id, sql)
        self.assertIn("JSONExtractRaw(out, 'failure')", sql)
        self.assertIn("0.5", sql)


class TestSimulationQueryBuilderTimeRange(unittest.TestCase):
    """Test time range parsing."""

    def test_preset_7d(self):
        config = {
            "metrics": [
                {"name": "duration", "type": "system_metric", "aggregation": "avg"}
            ],
            "time_range": {"preset": "7D"},
            "granularity": "day",
        }
        builder = SimulationQueryBuilder(config)
        start, end = builder.parse_time_range()
        self.assertAlmostEqual(
            (end - start).total_seconds(),
            timedelta(days=7).total_seconds(),
            delta=5,
        )

    def test_custom_range(self):
        config = {
            "metrics": [
                {"name": "duration", "type": "system_metric", "aggregation": "avg"}
            ],
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-31T23:59:59",
            },
            "granularity": "day",
        }
        builder = SimulationQueryBuilder(config)
        start, end = builder.parse_time_range()
        self.assertEqual(start.year, 2025)
        self.assertEqual(start.month, 1)
        self.assertEqual(end.day, 31)


class TestSimulationQueryBuilderResultFormatting(unittest.TestCase):
    """Test result formatting with time bucket filling."""

    def test_format_empty_results(self):
        config = {
            "metrics": [
                {"name": "duration", "type": "system_metric", "aggregation": "avg"}
            ],
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-03T00:00:00",
            },
            "granularity": "day",
        }
        builder = SimulationQueryBuilder(config)
        result = builder.format_results(
            [({"name": "duration", "aggregation": "avg"}, [])]
        )
        self.assertIn("metrics", result)
        self.assertEqual(len(result["metrics"]), 1)
        metric = result["metrics"][0]
        self.assertEqual(metric["name"], "duration")
        self.assertEqual(metric["unit"], "s")
        self.assertEqual(len(metric["series"]), 1)
        self.assertEqual(metric["series"][0]["name"], "total")

    def test_format_with_breakdown(self):
        config = {
            "metrics": [
                {"name": "duration", "type": "system_metric", "aggregation": "avg"}
            ],
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-02T00:00:00",
            },
            "granularity": "day",
            "breakdowns": [{"name": "scenario"}],
        }
        builder = SimulationQueryBuilder(config)
        result = builder.format_results(
            [
                (
                    {"name": "duration", "aggregation": "avg"},
                    [
                        {
                            "time_bucket": datetime(2025, 1, 1),
                            "breakdown_value": "Login Flow",
                            "value": 45.5,
                        },
                        {
                            "time_bucket": datetime(2025, 1, 1),
                            "breakdown_value": "Checkout",
                            "value": 30.2,
                        },
                    ],
                )
            ]
        )
        metric = result["metrics"][0]
        self.assertEqual(len(metric["series"]), 2)
        names = [s["name"] for s in metric["series"]]
        self.assertIn("Login Flow", names)
        self.assertIn("Checkout", names)

    def test_format_rounds_floats(self):
        config = {
            "metrics": [
                {"name": "overall_score", "type": "system_metric", "aggregation": "avg"}
            ],
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-02T00:00:00",
            },
            "granularity": "day",
        }
        builder = SimulationQueryBuilder(config)
        result = builder.format_results(
            [
                (
                    {"name": "overall_score", "aggregation": "avg"},
                    [
                        {"time_bucket": datetime(2025, 1, 1), "value": 7.123456789},
                    ],
                )
            ]
        )
        val = result["metrics"][0]["series"][0]["data"][0]["value"]
        self.assertEqual(val, 7.123457)


class TestSimulationQueryBuilderMultiMetric(unittest.TestCase):
    """Test multi-metric query building."""

    def test_multiple_metrics(self):
        config = {
            "metrics": [
                {"name": "duration", "type": "system_metric", "aggregation": "avg"},
                {
                    "name": "overall_score",
                    "type": "system_metric",
                    "aggregation": "avg",
                },
                {"name": "call_count", "type": "system_metric", "aggregation": "count"},
            ],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "workspace_id": "ws-123",
        }
        builder = SimulationQueryBuilder(config)
        queries = builder.build_all_queries()
        self.assertEqual(len(queries), 3)
        names = [q[2]["name"] for q in queries]
        self.assertEqual(names, ["duration", "overall_score", "call_count"])


class TestSimulationQueryBuilderAgentFilter(unittest.TestCase):
    """Test agent_definition_ids filtering."""

    def test_agent_definition_ids_in_where(self):
        config = {
            "metrics": [
                {"name": "duration", "type": "system_metric", "aggregation": "avg"}
            ],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "workspace_id": "ws-123",
            "agent_definition_ids": ["agent-1", "agent-2"],
        }
        builder = SimulationQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        (name,) = re.findall(r"agent_definition_id IN \{(\w+):Array", sql)
        self.assertEqual(params[name], ["agent-1", "agent-2"])
        # An inner join, so a call of no listed agent is left out.
        self.assertRegex(
            sql, r"INNER JOIN \(SELECT [^()]*FROM pg_simulate_agent_version"
        )


class TestSimulationQueryBuilderWhereClause(unittest.TestCase):
    """Test WHERE clause construction."""

    config = {
        "metrics": [
            {"name": "duration", "type": "system_metric", "aggregation": "avg"}
        ],
        "time_range": {"preset": "7D"},
        "granularity": "day",
        "workspace_id": "ws-123",
    }

    def test_every_table_is_read_without_its_deleted_rows(self):
        sql, _, _ = SimulationQueryBuilder(self.config).build_all_queries()[0]
        tables = re.findall(r"FROM (pg_\w+) WHERE (.{0,26})", sql)
        self.assertIn("pg_simulate_call_execution", dict(tables))
        self.assertEqual(sql.count("FROM pg_"), len(tables))
        for table, live in tables:
            self.assertEqual(live, "NOT ifNull(deleted, false)", table)

    def test_calls_are_read_in_the_workspace_and_window(self):
        sql, params, _ = SimulationQueryBuilder(self.config).build_all_queries()[0]
        self.assertEqual(params["workspace_id"], "ws-123")
        self.assertIn("workspace_id = {workspace_id:String}", sql)
        self.assertEqual(params["end_ns"] - params["start_ns"], 7 * 86_400 * 10**9)
        self.assertIn(">= {start_ns:Int64}", sql)
        self.assertIn("< {end_ns:Int64}", sql)

    def test_a_dashboard_without_a_workspace_is_refused(self):
        config = {k: v for k, v in self.config.items() if k != "workspace_id"}
        with self.assertRaisesRegex(ValueError, "needs its workspace"):
            SimulationQueryBuilder(config).build_all_queries()


class TestSimulationQueryBuilderSecurity(unittest.TestCase):
    """Security tests for SimulationQueryBuilder to prevent injection and misuse."""

    def _make_config(self, metric_name="duration", aggregation="avg", **kwargs):
        config = {
            "metrics": [
                {
                    "name": metric_name,
                    "type": "system_metric",
                    "aggregation": aggregation,
                }
            ],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "workspace_id": "ws-123",
            **kwargs,
        }
        return config

    def test_unknown_metric_raises_value_error(self):
        """Verify that passing an unknown metric_name raises ValueError."""
        builder = SimulationQueryBuilder(self._make_config("nonexistent_metric"))
        with self.assertRaises(ValueError):
            builder.build_all_queries()

    def test_sql_injection_in_metric_name_blocked(self):
        """Verify that a SQL injection attempt in metric_name raises ValueError."""
        builder = SimulationQueryBuilder(
            self._make_config("1; DROP TABLE simulate_call_execution--")
        )
        with self.assertRaises(ValueError):
            builder.build_all_queries()


    def test_filter_value_is_bound(self):
        """A simulation filter's value is a parameter of the statement."""
        config = self._make_config(
            filters=[
                {
                    "metric_type": "system_metric",
                    "metric_name": "status",
                    "operator": "equal_to",
                    "value": "completed",
                }
            ]
        )
        builder = SimulationQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        (name,) = re.findall(r"ifNull\(c\.status, ''\) = \{(\w+):String\}", sql)
        self.assertEqual(params[name], "completed")
        self.assertNotIn("'completed'", sql)


if __name__ == "__main__":
    unittest.main()
