"""First/last message list filters (the panel's equals/not equals) on real ClickHouse."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.application_read_policy import (
    application_read_settings,
)
from tracer.services.clickhouse.query_builders.session_list import (
    SessionListQueryBuilder,
)
from tracer.services.clickhouse.schema import SPANS_TABLE, _to_single_node_engine
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import (  # noqa: F401 -- isolate root fixture mutators
    _REMAP_DDL,
    _SPANS_DDL,
    _drop_legacy_ch_spans_mvs,
    _ensure_test_score_tenant_column,
)

pytestmark = pytest.mark.integration
START = datetime(2026, 10, 20, 12, tzinfo=UTC)
# Session name -> (first root input, last root input).
MESSAGES = {"hello": ("hello", "see you"), "bye": ("bye", "later")}


@pytest.fixture(scope="module", params=["v1", "v2"])
def sessions(request):
    with _ch_test_owned_database("test_session_message_ops_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(
                _to_single_node_engine(SPANS_TABLE)
                if request.param == "v1"
                else _SPANS_DDL
            )
            client.execute(_REMAP_DDL)
            project = uuid4()
            session_ids = {
                name: str(UUID(int=index + 1)) for index, name in enumerate(MESSAGES)
            }
            for index, (name, inputs) in enumerate(MESSAGES.items()):
                for turn, text in enumerate(inputs):
                    started = START + timedelta(minutes=index * 10 + turn)
                    row = {
                        "project_id": project,
                        "trace_id": str(UUID(int=100 + index * 10 + turn)),
                        "trace_session_id": UUID(session_ids[name]),
                        "id": "root",
                        "parent_span_id": "",
                        "start_time": started,
                        "end_time": started + timedelta(seconds=1),
                        "name": "root",
                        "observation_type": "agent",
                        "input": text,
                        "attrs_string": {},
                        "_version": 1,
                        "is_deleted": 0,
                    }
                    if request.param == "v1":
                        row["created_at"] = START
                        row["span_attr_str"] = row.pop("attrs_string")
                        row["_peerdb_version"] = row.pop("_version")
                        row["_peerdb_is_deleted"] = row.pop("is_deleted")
                    client.execute(
                        f"INSERT INTO spans ({', '.join(row)}) VALUES",
                        [tuple(row.values())],
                    )
            yield (
                client,
                project,
                session_ids,
                (
                    SessionListQueryBuilder
                    if request.param == "v1"
                    else SessionListQueryBuilderV2
                ),
            )


def _execute(client, query):
    sql, params = query
    rows, columns = client.execute(
        sql, params, with_column_types=True, settings=application_read_settings()
    )
    return [
        dict(zip((column[0] for column in columns), row, strict=True)) for row in rows
    ]


def _filters(column_id, filter_op, filter_value):
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [
                    START.isoformat(),
                    (START + timedelta(days=1)).isoformat(),
                ],
            },
        },
        {
            "column_id": column_id,
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": filter_op,
                "filter_value": filter_value,
            },
        },
    ]


@pytest.mark.parametrize(
    ("column_id", "filter_op", "filter_value", "expected"),
    [
        ("first_message", "in", ["hello"], {"hello"}),
        ("first_message", "not_in", ["zzz"], {"hello", "bye"}),
        ("first_message", "not_in", ["hello"], {"bye"}),
        ("last_message", "in", ["later"], {"bye"}),
        ("last_message", "not_in", ["later"], {"hello"}),
        ("first_message", "equals", "hello", {"hello"}),
    ],
)
def test_message_list_filters_return_matching_sessions(
    sessions, column_id, filter_op, filter_value, expected
):
    client, project, session_ids, builder_class = sessions
    builder = builder_class(
        project_id=str(project),
        filters=_filters(column_id, filter_op, filter_value),
    )

    rows = _execute(client, builder.build())
    count = _execute(client, builder.build_count_query())

    assert {str(row["session_id"]) for row in rows} == {
        session_ids[name] for name in expected
    }
    assert count == [{"total": len(expected)}]
