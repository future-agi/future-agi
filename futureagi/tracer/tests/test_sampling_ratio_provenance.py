"""Only writers that checked the original OTLP type can attest to a keep ratio."""

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.v2.adapter import split_attributes
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard_sampling_sql import (
    compile_metric,
    expression,
    metric,
    scalar_result,
)
from tracer.utils.otel import (
    AttributeDecoder,
    _convert_single_span,
    convert_otel_span_to_observation_span,
)

pytestmark = pytest.mark.unit
RATIO = "fi.sampling.ratio"
MARKER = "fi.sampling.ratio.validated"


@pytest.mark.parametrize("converter", ["single", "bulk"])
@pytest.mark.parametrize(
    "wire, valid",
    [
        pytest.param({RATIO: 0.25}, True, id="valid-double"),
        pytest.param(
            {RATIO: 1, MARKER: False}, True, id="valid-integer-spoof-overwritten"
        ),
        pytest.param({RATIO: "0.25", MARKER: "true"}, False, id="numeric-string-spoof"),
        pytest.param({RATIO: True, MARKER: True}, False, id="boolean-spoof"),
        pytest.param({MARKER: "true"}, False, id="stamp-only"),
    ],
)
def test_python_span_writer_owns_persisted_marker(converter, wire, valid):
    span = {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "project_name": "test",
        "project_type": "observe",
        "attributes": {**wire, "gen_ai.cost.total": 2.0},
    }
    project = SimpleNamespace(id="synthetic-project")
    if converter == "bulk":
        result = _convert_single_span(
            span, {("test", "org", "observe"): project}, {}, "org"
        )
    else:
        with (
            patch("tracer.utils.otel.get_or_create_project", return_value=project),
            patch("tracer.utils.otel.get_or_create_project_version", return_value=None),
        ):
            result = convert_otel_span_to_observation_span(span, organization_id="org")

    persisted = result["observation_span"]["span_attributes"]
    tiers = split_attributes(
        persisted
    )  # v2 PG backfill must retain the same provenance
    if valid:
        assert persisted[MARKER] == "true"  # intentionally *not* the JSON boolean
        assert tiers[0][MARKER] == "true"
        assert tiers[1][RATIO] == wire[RATIO]
    else:
        assert RATIO not in persisted and MARKER not in persisted
        assert all(RATIO not in tier and MARKER not in tier for tier in tiers)


@pytest.mark.parametrize(
    "builder, string_map",
    [
        (DashboardQueryBuilder, "span_attr_str"),
        (DashboardQueryBuilderV2, "attrs_string"),
    ],
    ids=["v1", "v2"],
)
def test_dashboard_upgrade_does_not_trust_prevalidation_numeric_rows(
    builder, string_map
):
    # Old Python decoded *both* a wire string and a wire double as Float64.
    # Even an old sender pre-populating the marker couldn't store the string
    # "true": that writer would recursively decode it to a JSON boolean.
    historical = AttributeDecoder.parse_nested_json({RATIO: "0.25", MARKER: "true"})
    assert historical == {RATIO: 0.25, MARKER: True}
    _, sql, _ = compile_metric(builder, metric("cost"))
    marker_read = rf"(?:\w+\.)?{string_map}\['{re.escape(MARKER)}'\]"
    for attrs, expected in [
        ({RATIO: 0.25}, (2.0, 0)),  # existing unmarked CH row or PG backfill
        (historical, (2.0, 0)),
        ({RATIO: 0.25, MARKER: "true"}, (8.0, 1)),
    ]:
        strings, numbers, _, _ = split_attributes(attrs)
        # The only ClickHouse-specific operation not handled by scalar_result
        # is the extra String Map read (default = empty string).
        observed = [
            scalar_result(
                re.sub(
                    marker_read, f"'{strings.get(MARKER, '')}'", expression(sql, alias)
                ),
                [(2.0, numbers.get(RATIO))],
            )
            for alias in ("value", "estimated")
        ]
        assert tuple(observed) == expected, attrs
