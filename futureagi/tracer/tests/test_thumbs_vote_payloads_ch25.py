"""Live ClickHouse proof that a thumbs filter reads every stored vote shape."""

from __future__ import annotations

import re

import pytest

from conftest import _ch_test_native_client
from tracer.services.clickhouse.query_builders.filters import (
    build_annotation_value_predicate,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard import _single_metric_config

pytestmark = pytest.mark.integration

LABEL_ID = "44444444-4444-4444-4444-444444444444"
FILTER_LABEL_ID = "66666666-6666-4666-8666-666666666666"

UP = ['{"value": "up"}', '"up"', "true", '{"value": true}']
DOWN = ['{"value": "down"}', '"down"', "false", '{"value": false}']
BLANK = ["", "null", "{}", '""', '{"value": null}', '{"value": ""}']


@pytest.fixture(scope="module")
def matching():
    """The stored values a predicate over ``<alias>.value`` keeps."""
    with _ch_test_native_client() as client:

        def run(predicate, params, alias):
            rows = client.execute(
                f"SELECT {alias}.value FROM (SELECT arrayJoin(%(stored)s) AS value) "
                f"AS {alias} WHERE {predicate}",
                {**params, "stored": UP + DOWN + BLANK},
            )
            return {row[0] for row in rows}

        yield run


def _dashboard_predicate(operator, value):
    metric = {
        "id": LABEL_ID,
        "name": "quality",
        "type": "annotation_metric",
        "label_id": LABEL_ID,
        "output_type": "text",
        "aggregation": "count",
        "filters": [
            {
                "metric_type": "annotation_metric",
                "metric_name": FILTER_LABEL_ID,
                "operator": operator,
                "value": value,
                "output_type": "thumbs_up_down",
                "source": "both",
            }
        ],
    }
    sql, params, _ = DashboardQueryBuilderV2(
        _single_metric_config(metric)
    ).build_all_queries()[0]
    # The vote condition is the only line of the scan that reads the payload.
    (line,) = [
        line.strip()
        for line in sql.splitlines()
        if "annotation_ann_metric_filter_0.value" in line
    ]
    return re.sub(r"^AND ", "", line), {"ann_metric_0_val": params["ann_metric_0_val"]}


@pytest.mark.parametrize(
    "operator,value,expected",
    [
        ("equal_to", "Thumbs Up", UP),
        ("contains", ["thumbs_down"], DOWN),
        ("not_equal_to", "Thumbs Up", DOWN),
        ("not_contains", ["thumbs_down"], UP),
    ],
)
def test_dashboard_thumbs_filter_reads_every_vote_shape(
    matching, operator, value, expected
):
    predicate, params = _dashboard_predicate(operator, value)
    assert matching(predicate, params, "annotation_ann_metric_filter_0") == set(
        expected
    )


@pytest.mark.parametrize(
    "filter_type,operator,value,expected",
    [
        ("thumbs", "equals", "thumbs_up", UP),
        ("thumbs", "not_equals", "thumbs_up", DOWN),
        ("categorical", "in", ["Thumbs Down"], DOWN),
    ],
)
def test_annotation_filter_reads_every_vote_shape(
    matching, filter_type, operator, value, expected
):
    params = {}

    def bind(prefix, bound):
        name = f"{prefix}_{len(params)}"
        params[name] = bound
        return name

    predicate = build_annotation_value_predicate(
        filter_type, operator, value, bind=bind
    )
    assert matching(predicate, params, "s") == set(expected)
