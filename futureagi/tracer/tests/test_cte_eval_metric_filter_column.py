"""Unit tests for eval-metric column validation in the CTE filter builder."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.queries.prompt.prompt_metrics import fetch_prompt_metrics_query_sql_cte
from tracer.utils.filters import ColType, FilterEngine

pytestmark = pytest.mark.unit

CONFIG_UUID = "2eb3795d-9234-4a0c-a5ca-2bcf56cf2291"
CONFIG_SQL_ID = "2eb3795d_9234_4a0c_a5ca_2bcf56cf2291"
OTHER_UUID = "8c1f4a20-7d3e-4b91-9a62-1f0d8e4b7c35"
OTHER_SQL_ID = "8c1f4a20_7d3e_4b91_9a62_1f0d8e4b7c35"
QUOTED_CHOICE = "yes' OR '1'='1"


def _eval_filter(
    column_id,
    *,
    filter_op="equals",
    filter_value=0.5,
    filter_type="number",
    col_type=ColType.EVAL_METRIC.value,
):
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": col_type,
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


@pytest.mark.parametrize(
    ("filter_op", "value", "expected_clause", "expected_params"),
    [
        ("equals", 0.5, f"(metric_{CONFIG_SQL_ID}->>'score')::numeric = %s", [0.5]),
        (
            "not_equals",
            "0.25",
            f"(metric_{CONFIG_SQL_ID}->>'score')::numeric != %s",
            [0.25],
        ),
        (
            "greater_than",
            1,
            f"(metric_{CONFIG_SQL_ID}->>'score')::numeric > %s",
            [1.0],
        ),
        (
            "less_than_or_equal",
            2,
            f"(metric_{CONFIG_SQL_ID}->>'score')::numeric <= %s",
            [2.0],
        ),
        (
            "between",
            [0.2, 0.8],
            f"(metric_{CONFIG_SQL_ID}->>'score')::numeric BETWEEN %s AND %s",
            [0.2, 0.8],
        ),
        (
            "not_between",
            [0.2, 0.8],
            f"(metric_{CONFIG_SQL_ID}->>'score')::numeric NOT BETWEEN %s AND %s",
            [0.2, 0.8],
        ),
    ],
)
def test_cte_eval_metric_accepts_canonical_uuid(
    filter_op, value, expected_clause, expected_params
):
    sql, params = FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics(
        [_eval_filter(CONFIG_UUID, filter_op=filter_op, filter_value=value)],
        allowed_column_ids={CONFIG_UUID},
    )

    assert sql == f" WHERE {expected_clause}"
    assert params == expected_params
    assert sql.count("%s") == len(params)


@pytest.mark.parametrize(
    ("filter_op", "value", "expected_clause", "expected_params"),
    [
        (
            "greater_than_or_equal",
            0.75,
            f"(metric_{CONFIG_SQL_ID}->%s->>'score')::numeric >= %s",
            [QUOTED_CHOICE, 0.75],
        ),
        (
            "between",
            [0.1, 0.9],
            f"(metric_{CONFIG_SQL_ID}->%s->>'score')::numeric BETWEEN %s AND %s",
            [QUOTED_CHOICE, 0.1, 0.9],
        ),
        (
            "not_between",
            [0.1, 0.9],
            f"(metric_{CONFIG_SQL_ID}->%s->>'score')::numeric NOT BETWEEN %s AND %s",
            [QUOTED_CHOICE, 0.1, 0.9],
        ),
    ],
)
def test_cte_eval_metric_accepts_uuid_choice_and_binds_choice(
    filter_op, value, expected_clause, expected_params
):
    col_id = f"{CONFIG_UUID}**{QUOTED_CHOICE}"
    sql, params = FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics(
        [_eval_filter(col_id, filter_op=filter_op, filter_value=value)],
        allowed_column_ids={col_id},
    )

    assert sql == f" WHERE {expected_clause}"
    assert params == expected_params
    assert QUOTED_CHOICE not in sql
    assert sql.count("%s") == len(params)


def test_cte_eval_metric_normalizes_uppercase_uuid_when_unconstrained():
    sql, params = FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics(
        [_eval_filter(CONFIG_UUID.upper(), filter_op="equals", filter_value=1)]
    )

    assert sql == f" WHERE (metric_{CONFIG_SQL_ID}->>'score')::numeric = %s"
    assert params == [1.0]


@pytest.mark.parametrize(
    "bad_column_id",
    [
        "",
        None,
        123,
        ["not-hashable"],
        {"bad": "id"},
        "x); SELECT pg_sleep(10); --",
        f"{CONFIG_UUID}); DROP TABLE spans; --",
        f"{{{CONFIG_UUID}}}",
        CONFIG_UUID.replace("-", ""),
        f"urn:uuid:{CONFIG_UUID}",
        f"{CONFIG_UUID}\n",
        f" {CONFIG_UUID}",
        "not-a-uuid**yes",
        f"{CONFIG_UUID}**",
        f"{CONFIG_UUID} **yes",
        f"{{{CONFIG_UUID}}}**yes",
        "metric_1",
    ],
)
def test_cte_eval_metric_rejects_malformed_column_ids(bad_column_id):
    with pytest.raises(ValueError, match="eval metric filter column"):
        FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics(
            [_eval_filter(bad_column_id)]
        )


@pytest.mark.parametrize(
    ("column_id", "allowed"),
    [
        (OTHER_UUID, {CONFIG_UUID}),
        (CONFIG_UUID, set()),
        (f"{CONFIG_UUID}**no", {f"{CONFIG_UUID}**yes"}),
        (CONFIG_UUID.upper(), {CONFIG_UUID}),
    ],
)
def test_cte_eval_metric_rejects_unlisted_column_ids(column_id, allowed):
    with pytest.raises(ValueError, match="Unsupported eval metric filter column"):
        FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics(
            [_eval_filter(column_id)],
            allowed_column_ids=allowed,
        )


def test_cte_eval_metric_skips_system_and_span_attribute_filters():
    filters = [
        _eval_filter("avg_cost", col_type=ColType.SYSTEM_METRIC.value),
        _eval_filter("prompt_label_id", filter_type="text", filter_value=CONFIG_UUID),
        _eval_filter(
            "custom.attr",
            col_type=ColType.SPAN_ATTRIBUTE.value,
            filter_type="text",
            filter_value="ok",
        ),
    ]

    sql, params = FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics(
        filters, allowed_column_ids=set()
    )

    assert (sql, params) == (None, [])


def test_cte_eval_metric_rejects_malformed_id_even_when_listed():
    malformed = "x); SELECT pg_sleep(10); --"
    with pytest.raises(ValueError, match="Invalid eval metric filter column"):
        FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics(
            [_eval_filter(malformed)],
            allowed_column_ids={malformed},
        )


def test_fetch_prompt_metrics_query_sql_cte_passes_allowed_column_ids():
    class _Cursor:
        description = (
            ("prompt_version_id",),
            ("__total_rows",),
            ("__resolved_total_rows",),
        )

        def execute(self, sql, params):
            self.sql = sql
            self.params = params

        def fetchall(self):
            return [(None, None, 0)]

    cursor = _Cursor()

    @contextmanager
    def cursor_context():
        yield cursor

    eval_configs = [
        SimpleNamespace(
            id=CONFIG_UUID,
            eval_template=SimpleNamespace(config={"output": "score"}, choices=[]),
        ),
        SimpleNamespace(
            id=OTHER_UUID,
            eval_template=SimpleNamespace(
                config={"output": "choices"}, choices=[QUOTED_CHOICE]
            ),
        ),
    ]
    choice_col = f"{OTHER_UUID}**{QUOTED_CHOICE}"
    filters = [
        _eval_filter(choice_col, filter_op="greater_than_or_equal", filter_value=0.75)
    ]

    with (
        patch(
            "model_hub.queries.prompt.prompt_metrics.connection.cursor",
            side_effect=cursor_context,
        ),
        patch.object(
            FilterEngine,
            "get_sql_filter_conditions_for_cte_eval_metrics",
            wraps=FilterEngine.get_sql_filter_conditions_for_cte_eval_metrics,
        ) as builder_spy,
    ):
        rows, total_count = fetch_prompt_metrics_query_sql_cte(
            SimpleNamespace(id="prompt-template-1"),
            eval_configs,
            filters,
            page_number=0,
            page_size=10,
        )

    assert (rows, total_count) == ([], 0)
    builder_spy.assert_called_once_with(
        filters,
        allowed_column_ids={CONFIG_UUID, choice_col},
    )
    assert f"(metric_{OTHER_SQL_ID}->%s->>'score')::numeric >= %s" in cursor.sql
    assert QUOTED_CHOICE not in cursor.sql
    assert QUOTED_CHOICE in cursor.params
