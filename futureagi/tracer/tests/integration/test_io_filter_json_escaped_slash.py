"""Input/output filters on real ClickHouse for a JSON string that escapes '/'.

JSON allows '/' to be written as '\\/'. A value stored as the JSON string
"a\\/b" unwraps to a/b, so a filter for a/b must match it: the raw substring
prefilter must not run for a needle holding '/'.
"""

import pytest

from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.tests._ch_seed import _get_ch_client

pytestmark = [pytest.mark.integration]


@pytest.mark.parametrize(
    ("op", "needle"),
    [
        ("contains", "a/b"),
        ("equals", "path a/b/c"),
        ("starts_with", "path a/"),
        ("ends_with", "/b/c"),
    ],
)
def test_io_filter_matches_json_string_with_escaped_slash(ch_schema, op, needle):
    where_sql, params = ClickHouseFilterBuilderV2(query_mode="span").translate(
        [
            {
                "column_id": "input",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": op,
                    "filter_value": needle,
                },
            }
        ]
    )
    assert "positionCaseInsensitive(" not in where_sql
    client = _get_ch_client()
    try:
        stored = client.query("SELECT '\"path a\\\\/b\\\\/c\"'").result_rows[0][0]
        # Precondition: the raw value really holds the escaped slash.
        assert stored == '"path a\\/b\\/c"'
        count = client.query(
            "SELECT count() FROM (SELECT %(stored)s AS input) WHERE " + where_sql,
            parameters={"stored": stored, **params},
        ).result_rows[0][0]
    finally:
        client.close()
    assert count == 1
