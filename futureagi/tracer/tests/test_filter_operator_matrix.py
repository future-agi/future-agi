import json
import uuid
from pathlib import Path

import pytest
from django.db.models import Q

from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.utils.constants import LIST_OPS, NO_VALUE_OPS, RANGE_OPS
from tracer.utils.filter_operators import FILTER_TYPE_ALLOWED_OPS
from tracer.utils.filters import ColType, FilterEngine


@pytest.mark.parametrize(
    "apply",
    [
        lambda rows: FilterEngine([]).apply_filters(rows),
        FilterEngine.get_filter_conditions_for_system_metrics,
        FilterEngine.get_filter_conditions_for_non_system_metrics,
        FilterEngine.get_filter_conditions_for_voice_system_metrics,
        FilterEngine.get_sql_filter_conditions_for_cte_system_metrics,
        FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics,
        lambda rows: FilterEngine.get_sql_filter_conditions_for_system_metrics(
            rows, "SELECT 1"
        ),
        lambda rows: FilterEngine.get_sql_filter_conditions_for_eval_metrics(
            rows, "SELECT 1"
        ),
    ],
)
@pytest.mark.parametrize(
    "column_id", ["metric_field:2eb3795d-9234-4a0c-a5ca-2bcf56cf2291", "latency"]
)
def test_python_filter_engine_explicitly_rejects_metric_fields(apply, column_id):
    rows = [
        {
            "column_id": column_id,
            "filter_config": {
                "col_type": "METRIC_FIELD",
                "filter_type": "number",
                "filter_op": "equals",
                "filter_value": 0,
            },
        }
    ]
    with pytest.raises(ValueError, match="Python FilterEngine does not support"):
        apply(rows)


def test_packaged_filter_contract_matches_repo_contract():
    repo_contract = next(
        (
            parent / "api_contracts" / "filter_contract.json"
            for parent in Path(__file__).resolve().parents
            if (parent / "api_contracts" / "filter_contract.json").exists()
        ),
        None,
    )
    packaged_contract = (
        Path(__file__).resolve().parents[1] / "contracts" / "filter_contract.json"
    )

    if repo_contract is None:
        pytest.skip("repo-level filter contract is not packaged in this test image")

    with repo_contract.open("r", encoding="utf-8") as fh:
        repo_payload = json.load(fh)
    with packaged_contract.open("r", encoding="utf-8") as fh:
        packaged_payload = json.load(fh)

    assert packaged_payload == repo_payload


def _value_for(filter_type, filter_op):
    if filter_op in NO_VALUE_OPS:
        return None
    if filter_op in RANGE_OPS:
        if filter_type == "datetime":
            return ["2026-01-01T00:00:00.000Z", "2026-01-02T00:00:00.000Z"]
        if filter_type == "number":
            return [10, 20]
        return ["alpha", "omega"]
    if filter_op in LIST_OPS:
        if filter_type == "annotator":
            return [str(uuid.uuid4()), str(uuid.uuid4())]
        if filter_type == "thumbs":
            return ["Thumbs Up", "Thumbs Down"]
        return ["alpha", "beta"]
    if filter_type == "number":
        return 10
    if filter_type == "boolean":
        return True
    if filter_type == "datetime":
        return "2026-01-01T00:00:00.000Z"
    if filter_type == "annotator":
        return str(uuid.uuid4())
    if filter_type == "thumbs":
        return "Thumbs Up"
    return "alpha"


def _api_filter(column_id, col_type, filter_type, filter_op, filter_value):
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": col_type,
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


def _translate(filter_item, *, query_mode=ClickHouseFilterBuilder.QUERY_MODE_TRACE):
    builder = ClickHouseFilterBuilder(query_mode=query_mode)
    return builder.translate([filter_item])


def _assert_sql_shape(where):
    assert where
    assert "IS NULL %(" not in where
    assert "IS NOT NULL %(" not in where
    assert "IN ()" not in where
    assert "NOT IN ()" not in where


class _FakeValuesList:
    def __init__(self, values):
        self.values = values

    def __iter__(self):
        return iter(self.values)

    def first(self):
        return self.values[0] if self.values else None


class _FakeConfigQuerySet:
    def __init__(self, config_id, template_id):
        self.config_id = config_id
        self.template_id = template_id

    def exists(self):
        return True

    def filter(self, **kwargs):
        return self

    def values_list(self, field, flat=False):
        if field == "id":
            return _FakeValuesList([self.config_id])
        if field == "eval_template_id":
            return _FakeValuesList([self.template_id])
        return _FakeValuesList([])


class _FakeConfigManager:
    def __init__(self, config_id, template_id):
        self.queryset = _FakeConfigQuerySet(config_id, template_id)

    def filter(self, **kwargs):
        return self.queryset


class _FakeEvalTemplateManager:
    def __init__(self, output_type):
        self.output_type = output_type

    def filter(self, **kwargs):
        return self

    def values(self, *fields):
        return self

    def first(self):
        return {"config": {"output": self.output_type}}


def _patch_eval_template_output(monkeypatch, output_type):
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig

    config_id = str(uuid.uuid4())
    template_id = str(uuid.uuid4())
    monkeypatch.setattr(
        CustomEvalConfig,
        "objects",
        _FakeConfigManager(config_id, template_id),
    )
    monkeypatch.setattr(
        EvalTemplate,
        "no_workspace_objects",
        _FakeEvalTemplateManager(output_type),
    )
    return template_id


class TestClickHouseFilterOperatorMatrix:
    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["number"]))
    def test_system_number_metrics_accept_every_number_operator(self, filter_op):
        where, _ = _translate(
            _api_filter(
                "latency_ms",
                ClickHouseFilterBuilder.SYSTEM_METRIC,
                "number",
                filter_op,
                _value_for("number", filter_op),
            )
        )

        _assert_sql_shape(where)

    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["text"]))
    def test_system_text_metrics_accept_every_text_operator(self, filter_op):
        where, params = _translate(
            _api_filter(
                "model",
                ClickHouseFilterBuilder.SYSTEM_METRIC,
                "text",
                filter_op,
                _value_for("text", filter_op),
            )
        )

        _assert_sql_shape(where)
        if filter_op == "contains":
            assert "positionUTF8(lowerUTF8(toString(model))" in where
            assert "> 0" in where
        if filter_op == "starts_with":
            assert "startsWith(lowerUTF8(toString(model))" in where
        if filter_op == "ends_with":
            assert "endsWith(lowerUTF8(toString(model))" in where
        if filter_op in {"contains", "starts_with", "ends_with"}:
            # Wildcard characters are user data under the literal-text
            # contract.  Prefix/suffix semantics live in the SQL function,
            # never in a LIKE-shaped parameter.
            assert "alpha" in params.values()
            assert not {"%alpha%", "alpha%", "%alpha"}.intersection(params.values())

    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["number"]))
    def test_voice_numeric_expression_metrics_accept_every_number_operator(
        self, filter_op
    ):
        where, _ = _translate(
            _api_filter(
                "agent_talk_percentage",
                ClickHouseFilterBuilder.SYSTEM_METRIC,
                "number",
                filter_op,
                _value_for("number", filter_op),
            )
        )

        _assert_sql_shape(where)

    def test_voice_interruption_rate_uses_float_metric_expression(self):
        where, _ = _translate(
            _api_filter(
                "user_interruption_rate",
                ClickHouseFilterBuilder.SYSTEM_METRIC,
                "number",
                "greater_than",
                2,
            )
        )

        _assert_sql_shape(where)
        assert "user_interruption_rate" in where
        assert "round(span_attr_num['user_interruption_rate'])" not in where

    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["text"]))
    def test_voice_text_expression_metrics_accept_every_text_operator(self, filter_op):
        where, params = _translate(
            _api_filter(
                "call_type",
                ClickHouseFilterBuilder.SYSTEM_METRIC,
                "text",
                filter_op,
                _value_for("text", filter_op),
            )
        )

        _assert_sql_shape(where)
        if filter_op == "in":
            assert ("alpha", "beta") in params.values()
        if filter_op == "not_in":
            assert ("alpha", "beta") in params.values()

    @pytest.mark.parametrize(
        "filter_type,filter_op",
        [
            (filter_type, filter_op)
            for filter_type in (
                "number",
                "text",
                "categorical",
                "thumbs",
                "annotator",
                "boolean",
                "array",
            )
            for filter_op in sorted(FILTER_TYPE_ALLOWED_OPS[filter_type])
        ],
    )
    def test_annotation_metrics_accept_every_operator_for_their_value_type(
        self, filter_type, filter_op
    ):
        where, _ = _translate(
            _api_filter(
                str(uuid.uuid4()),
                ClickHouseFilterBuilder.ANNOTATION,
                filter_type,
                filter_op,
                _value_for(filter_type, filter_op),
            )
        )

        _assert_sql_shape(where)
        if filter_type == "boolean" and filter_op == "not_equals":
            assert "!=" in where
        if filter_type == "annotator" and filter_op in ("not_equals", "not_in"):
            assert " NOT IN " in where

    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["annotator"]))
    def test_global_annotator_filter_accepts_every_annotator_operator(self, filter_op):
        where, _ = _translate(
            _api_filter(
                "annotator",
                ClickHouseFilterBuilder.NORMAL,
                "annotator",
                filter_op,
                _value_for("annotator", filter_op),
            )
        )

        _assert_sql_shape(where)
        if filter_op in ("not_equals", "not_in", "is_null"):
            assert " NOT IN " in where

    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["number"]))
    def test_eval_score_metrics_accept_every_number_operator(
        self, monkeypatch, filter_op
    ):
        eval_id = _patch_eval_template_output(monkeypatch, "SCORE")

        where, _ = _translate(
            _api_filter(
                eval_id,
                ClickHouseFilterBuilder.EVAL_METRIC,
                "number",
                filter_op,
                _value_for("number", filter_op),
            )
        )

        _assert_sql_shape(where)

    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["text"]))
    def test_eval_choice_metrics_accept_every_text_operator(
        self, monkeypatch, filter_op
    ):
        eval_id = _patch_eval_template_output(monkeypatch, "CHOICE")

        where, _ = _translate(
            _api_filter(
                eval_id,
                ClickHouseFilterBuilder.EVAL_METRIC,
                "text",
                filter_op,
                _value_for("text", filter_op),
            )
        )

        _assert_sql_shape(where)

    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["boolean"]))
    def test_eval_pass_fail_metrics_accept_every_boolean_operator(
        self, monkeypatch, filter_op
    ):
        eval_id = _patch_eval_template_output(monkeypatch, "PASS_FAIL")

        where, _ = _translate(
            _api_filter(
                eval_id,
                ClickHouseFilterBuilder.EVAL_METRIC,
                "boolean",
                filter_op,
                _value_for("boolean", filter_op),
            )
        )

        _assert_sql_shape(where)


class TestDjangoFilterOperatorMatrix:
    @pytest.mark.parametrize(
        "filter_op",
        sorted(FILTER_TYPE_ALLOWED_OPS["number"]),
    )
    def test_pg_system_number_metrics_accept_every_number_operator(self, filter_op):
        q = FilterEngine.get_filter_conditions_for_system_metrics(
            [
                _api_filter(
                    "latency_ms",
                    ColType.SYSTEM_METRIC.value,
                    "number",
                    filter_op,
                    _value_for("number", filter_op),
                )
            ]
        )

        assert isinstance(q, Q)
        assert q.children

    @pytest.mark.parametrize(
        "filter_op",
        sorted(FILTER_TYPE_ALLOWED_OPS["text"]),
    )
    def test_pg_system_text_metrics_accept_every_text_operator(self, filter_op):
        q = FilterEngine.get_filter_conditions_for_system_metrics(
            [
                _api_filter(
                    "status",
                    ColType.SYSTEM_METRIC.value,
                    "text",
                    filter_op,
                    _value_for("text", filter_op),
                )
            ]
        )

        assert isinstance(q, Q)
        assert q.children

    @pytest.mark.parametrize(
        "filter_op",
        sorted(FILTER_TYPE_ALLOWED_OPS["number"]),
    )
    def test_pg_voice_numeric_metrics_accept_every_number_operator(self, filter_op):
        q, annotations = FilterEngine.get_filter_conditions_for_voice_system_metrics(
            [
                _api_filter(
                    "agent_talk_percentage",
                    ColType.SYSTEM_METRIC.value,
                    "number",
                    filter_op,
                    _value_for("number", filter_op),
                )
            ]
        )

        assert isinstance(q, Q)
        assert q.children
        assert "_voice_agent_talk_pct" in annotations

    def test_pg_voice_interruption_rate_filters_are_applied(self):
        q, annotations = FilterEngine.get_filter_conditions_for_voice_system_metrics(
            [
                _api_filter(
                    "user_interruption_rate",
                    ColType.SYSTEM_METRIC.value,
                    "number",
                    "greater_than",
                    2,
                )
            ]
        )

        assert isinstance(q, Q)
        assert q.children
        assert "_voice_user_interruption_rate" in annotations

    @pytest.mark.parametrize(
        "filter_type,filter_op",
        [
            (filter_type, filter_op)
            for filter_type in (
                "number",
                "text",
                "categorical",
                "thumbs",
                "annotator",
                "boolean",
                "array",
            )
            for filter_op in sorted(FILTER_TYPE_ALLOWED_OPS[filter_type])
        ],
    )
    def test_voice_annotation_filters_accept_every_operator_for_their_value_type(
        self, filter_type, filter_op
    ):
        q, _ = FilterEngine.get_filter_conditions_for_voice_call_annotations(
            [
                _api_filter(
                    str(uuid.uuid4()),
                    ColType.ANNOTATION.value,
                    filter_type,
                    filter_op,
                    _value_for(filter_type, filter_op),
                )
            ]
        )

        assert isinstance(q, Q)
        assert q.children

    @pytest.mark.parametrize("filter_op", sorted(FILTER_TYPE_ALLOWED_OPS["datetime"]))
    def test_in_memory_datetime_filter_accepts_every_datetime_operator(self, filter_op):
        engine = FilterEngine([])
        rows = [
            {"created_at": "2026-01-01T12:00:00.000Z"},
            {"created_at": "2026-01-03T12:00:00.000Z"},
            {"created_at": None},
        ]

        out = engine._filter_datetime(
            rows,
            "created_at",
            filter_op,
            _value_for("datetime", filter_op),
            ColType.NORMAL,
        )

        assert isinstance(out, list)

    def test_in_memory_filters_cover_multi_select_and_native_boolean_values(self):
        engine = FilterEngine([])

        assert engine._filter_text(
            [{"k": "alpha"}, {"k": "beta"}, {"k": "gamma"}],
            "k",
            "in",
            ["alpha", "beta"],
            ColType.NORMAL,
        ) == [{"k": "alpha"}, {"k": "beta"}]
        assert engine._filter_boolean(
            [{"b": True}, {"b": False}, {"b": "true"}],
            "b",
            True,
            ColType.NORMAL,
            "equals",
        ) == [{"b": True}]


_QUOTED_VALUE = "alpha' OR '1'='1"
_EVAL_CONFIG_ID = "2eb3795d-9234-4a0c-a5ca-2bcf56cf2291"


_BASE_SQL = "SELECT 1 WHERE x = 1"


def _assert_values_are_bound(sql, params):
    assert sql.count("%s") == len(params)
    assert "%" not in sql.replace("%s", "")


def _system_sql(*filters):
    return FilterEngine.get_sql_filter_conditions_for_system_metrics(
        list(filters), _BASE_SQL
    )


def _eval_sql(*filters):
    return FilterEngine.get_sql_filter_conditions_for_eval_metrics(
        list(filters), _BASE_SQL
    )


def _system_filter(column_id, filter_type, filter_op, filter_value):
    return _api_filter(column_id, "SYSTEM_METRIC", filter_type, filter_op, filter_value)


def _eval_filter(column_id, filter_type, filter_op, filter_value):
    return _api_filter(column_id, "EVAL_METRIC", filter_type, filter_op, filter_value)


class TestLegacySqlFilterBuilderParameters:
    @pytest.mark.parametrize(
        "filter_op,sql_operator",
        [
            ("equals", "="),
            ("not_equals", "!="),
            ("greater_than", ">"),
            ("less_than", "<"),
            ("greater_than_or_equal", ">="),
            ("less_than_or_equal", "<="),
        ],
    )
    def test_system_scalar_values_are_passed_as_parameters(
        self, filter_op, sql_operator
    ):
        sql, params = _system_sql(
            _system_filter("node_type", "text", filter_op, _QUOTED_VALUE)
        )

        assert sql == f"{_BASE_SQL} AND os.observation_type {sql_operator} %s"
        assert params == [_QUOTED_VALUE]
        assert _QUOTED_VALUE not in sql
        _assert_values_are_bound(sql, params)

    def test_system_numeric_value_is_bound_as_converted_number(self):
        sql, params = _system_sql(
            _system_filter("avg_latency", "number", "greater_than", 100)
        )

        assert sql == f"{_BASE_SQL} AND os.latency_ms > %s"
        assert params == [100]
        assert type(params[0]) is int

    @pytest.mark.parametrize(
        "filter_op,sql_operator",
        [("between", "BETWEEN"), ("not_between", "NOT BETWEEN")],
    )
    def test_system_range_values_are_passed_as_parameters(
        self, filter_op, sql_operator
    ):
        value = ["2026-01-01T00:00:00.000Z", _QUOTED_VALUE]
        sql, params = _system_sql(
            _system_filter("created_at", "datetime", filter_op, value)
        )

        assert sql == f"{_BASE_SQL} AND os.created_at {sql_operator} %s AND %s"
        assert params == value
        assert _QUOTED_VALUE not in sql
        _assert_values_are_bound(sql, params)

    def test_system_contains_pattern_is_built_in_parameters(self):
        sql, params = _system_sql(
            _system_filter("run_name", "text", "contains", _QUOTED_VALUE)
        )

        assert sql == f"{_BASE_SQL} AND t.run_name ILIKE %s"
        assert params == [f"%{_QUOTED_VALUE}%"]
        assert _QUOTED_VALUE not in sql
        _assert_values_are_bound(sql, params)

    def test_system_multiple_filters_keep_parameter_order(self):
        sql, params = _system_sql(
            _system_filter("run_name", "text", "contains", "one"),
            _system_filter("node_type", "text", "equals", "llm"),
        )

        assert sql == (
            f"{_BASE_SQL} AND t.run_name ILIKE %s AND os.observation_type = %s"
        )
        assert params == ["%one%", "llm"]

    @pytest.mark.parametrize(
        "column_id,filter_op",
        [
            ("os.id; SELECT 1", "equals"),
            ("node_type", "equals; SELECT 1"),
            ("node_type", "starts_with"),
        ],
    )
    def test_system_unknown_columns_and_operators_are_refused(
        self, column_id, filter_op
    ):
        sql, params = _system_sql(_system_filter(column_id, "text", filter_op, "alpha"))

        assert sql == _BASE_SQL
        assert params == []

    def test_system_without_filters_returns_query_and_no_parameters(self):
        assert FilterEngine.get_sql_filter_conditions_for_system_metrics(
            [], "SELECT 1"
        ) == ("SELECT 1", [])

    @pytest.mark.parametrize(
        "filter_op,value,comparison,expected_params",
        [
            ("equals", 0.5, "= %s", [0.5]),
            ("not_equals", "7", "<> %s", [7.0]),
            ("greater_than", 10, "> %s", [10.0]),
            ("less_than", 10, "< %s", [10.0]),
            ("between", [10, 20], "BETWEEN %s AND %s", [10.0, 20.0]),
            ("not_between", [10, 20], "NOT BETWEEN %s AND %s", [10.0, 20.0]),
        ],
    )
    def test_eval_number_values_are_passed_as_parameters(
        self, filter_op, value, comparison, expected_params
    ):
        sql, params, having, having_params = _eval_sql(
            _eval_filter(_EVAL_CONFIG_ID, "number", filter_op, value)
        )

        assert sql == (
            f"{_BASE_SQL} AND "
            f"(metric_{_EVAL_CONFIG_ID}->>'score')::numeric {comparison}"
        )
        assert params == expected_params
        assert having is None
        assert having_params == []
        _assert_values_are_bound(sql, params)

    @pytest.mark.parametrize(
        "column_id,value",
        [
            (_EVAL_CONFIG_ID, "1; SELECT 1"),
            (_EVAL_CONFIG_ID, [1, "2 OR 1=1"]),
            ("abc') OR (1=1", 1),
            ("{" + _EVAL_CONFIG_ID + "}", 1),
        ],
    )
    def test_eval_number_non_numeric_values_and_columns_are_refused(
        self, column_id, value
    ):
        filter_op = "between" if isinstance(value, list) else "equals"
        sql, params, having, having_params = _eval_sql(
            _eval_filter(column_id, "number", filter_op, value)
        )

        assert sql == _BASE_SQL
        assert params == []
        assert having is None
        assert having_params == []

    def test_eval_choice_key_and_values_are_passed_as_having_parameters(self):
        sql, params, having, having_params = _eval_sql(
            _eval_filter("cfg_ye's", "number", "between", [1, 2])
        )

        assert sql == _BASE_SQL
        assert params == []
        assert having.startswith("having COALESCE(")
        assert "%s, %s, 'score'" in having
        assert having.endswith(" BETWEEN %s AND %s;")
        assert "ye's" not in having
        assert having_params == ["metric_cfg", "ye's", 1.0, 2.0]
        _assert_values_are_bound(having, having_params)

    def test_eval_boolean_and_array_values_are_passed_as_parameters(self):
        sql, params, having, having_params = _eval_sql(
            _eval_filter(_EVAL_CONFIG_ID, "boolean", "equals", True),
            _eval_filter(_EVAL_CONFIG_ID, "array", "contains", _QUOTED_VALUE),
        )

        assert sql == (
            f"{_BASE_SQL} AND bool_pass_rate = %s AND str_list_values::text ILIKE %s"
        )
        assert params == [True, f"%{_QUOTED_VALUE}%"]
        assert _QUOTED_VALUE not in sql
        assert having is None
        assert having_params == []
        _assert_values_are_bound(sql, params)
