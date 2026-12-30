"""Users monetary coverage: compatibility, exact CH rows and bounded CSV.

CH tests run only against the owned test database on the test VM. No model calls,
SQL rewriting or settings overrides stand in for executing production builders.
"""

import csv
import io
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest

from tracer.serializers.trace import UsersTableRowSerializer
from tracer.services.trajectdb.query_builders.user_list import (
    UserListQueryBuilder,
    UserListQueryBuilderV2,
)
from tracer.services.users_list_manager import UserCursorRead, UsersListManager

START = datetime(2026, 10, 20, 12, tzinfo=UTC)
UNKNOWN = {"fi.cost.kind": "unknown"}
KNOWN = {"fi.cost.kind": "provider_reported"}
NONE = {**UNKNOWN, "fi.usage.contribution": "none", "fi.usage.scope": "turn"}
_DATE_FILTER = {
    "column_id": "start_time",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [START.isoformat(), (START + timedelta(days=3)).isoformat()],
    },
}
_END_USERS_DDL = """
CREATE TABLE end_users (
    project_id UUID, end_user_id UUID, organization_id UUID,
    user_id String, user_id_type LowCardinality(Nullable(String)),
    user_id_hash String DEFAULT '',
    first_seen DateTime64(6, 'UTC'), version UInt64, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(version) ORDER BY (project_id, end_user_id)
"""


def _coverage(status, subtotal, known, unknown):
    return {
        "status": status,
        "known_subtotal": subtotal,
        "known_fact_count": known,
        "unknown_fact_count": unknown,
    }


def _manager(project, *, filters=()):
    return UsersListManager(
        organization_id=str(uuid4()),
        allowed_project_ids=[str(project)],
        project_names={str(project): "Scoped project"},
        requested_columns=[],
        filters=list(filters),
    )


def _cursor(rows):
    return UserCursorRead(
        payload={
            "table": rows,
            "query_exact": True,
            "query_complete": True,
            "ordering_exact": True,
            "has_more": False,
        },
        window_start=START,
        window_end=START + timedelta(days=3),
        checkpoint_order=None,
        seen_rows=len(rows),
        has_more=False,
        unseen_row_proven=False,
    )


def _filter(op, value=0, column="total_cost"):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "number",
            "filter_op": op,
            "filter_value": value,
        },
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "known,unknown,subtotal,status",
    [
        (1, 0, 1.25, "complete"),
        (1, 0, 0, "complete"),
        (1, 1, 1.25, "partial"),
        (0, 1, 0, "unknown"),
        (1, 1, 0, "partial"),
        (0, 0, 0, "complete"),
    ],
)
def test_format_rows_keeps_numeric_compatibility_and_typed_companion(
    known, unknown, subtotal, status
):
    row = UserListQueryBuilder.format_rows(
        [
            {
                "user_id": "customer",
                "total_cost": subtotal,
                "known_cost_fact_count": known,
                "unknown_cost_fact_count": unknown,
            }
        ]
    )["table"][0]
    assert row["total_cost"] == subtotal
    assert isinstance(row["total_cost"], (float, int))
    assert row["cost_coverage"] == _coverage(status, subtotal, known, unknown)
    serializer = UsersTableRowSerializer(data=row)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["cost_coverage"] == row["cost_coverage"]


@pytest.mark.unit
@pytest.mark.parametrize("subtotal", [0, 1.25])
def test_legacy_unqualified_row_still_parses_without_companion(subtotal):
    row = UserListQueryBuilder.format_rows([{"total_cost": subtotal}])["table"][0]
    assert row["total_cost"] == subtotal
    assert "cost_coverage" not in row
    serializer = UsersTableRowSerializer(data=row)
    assert serializer.is_valid(), serializer.errors
    assert "cost_coverage" not in serializer.validated_data


def _seed_user(
    client, project, organization, user, label="customer", *, user_type=None
):
    client.insert(
        "end_users",
        [[project, user, organization, label, user_type, START, 1]],
        column_names=[
            "project_id",
            "end_user_id",
            "organization_id",
            "user_id",
            "user_id_type",
            "first_seen",
            "version",
        ],
    )


def _seed_spans(client, project, user, specs, *, trace=None):
    trace = trace or str(uuid4())
    rows = []
    for index, overrides in enumerate(specs):
        rows.append(
            {
                "project_id": project,
                "end_user_id": user,
                "trace_id": trace,
                "id": f"request-{index}",
                "parent_span_id": "",
                "name": "request",
                "observation_type": "llm",
                "service_name": "native-test",
                "start_time": START,
                "end_time": START + timedelta(seconds=1),
                "cost": 0.0,
                "total_tokens": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "attrs_string": KNOWN,
                "is_deleted": 0,
                "_version": 1,
                **overrides,
            }
        )
    columns = list(rows[0])
    client.insert(
        "spans", [[row[key] for key in columns] for row in rows], column_names=columns
    )


def _read(
    client, project, organization, *, method="build_candidate_page_query", **kwargs
):
    builder = UserListQueryBuilderV2(
        organization_id=str(organization),
        project_ids=[str(project)],
        filters=[_DATE_FILTER, *kwargs.pop("filters", [])],
        limit=20,
        offset=0,
        **kwargs,
    )
    sql, params = getattr(builder, method)()
    raw = list(client.query(sql, parameters=params).named_results())
    return builder.format_rows(raw), raw


CASES = [
    pytest.param([{"cost": 1.25}], _coverage("complete", 1.25, 1, 0), id="known"),
    pytest.param([{}], _coverage("complete", 0, 1, 0), id="genuine-zero"),
    pytest.param(
        [{"cost": 1.25}, {"attrs_string": UNKNOWN}],
        _coverage("partial", 1.25, 1, 1),
        id="mixed",
    ),
    pytest.param(
        [{"attrs_string": UNKNOWN}], _coverage("unknown", 0, 0, 1), id="all-unknown"
    ),
    pytest.param(
        [{}, {"attrs_string": UNKNOWN}],
        _coverage("partial", 0, 1, 1),
        id="zero-plus-unknown",
    ),
    pytest.param(
        [{"cost": 1.25, "attrs_string": {}}],
        _coverage("complete", 1.25, 1, 0),
        id="legacy-known",
    ),
    pytest.param(
        [{"attrs_string": {}}], _coverage("complete", 0, 1, 0), id="legacy-zero"
    ),
    pytest.param(
        [{"observation_type": "tool", "attrs_string": UNKNOWN}],
        _coverage("complete", 0, 0, 0),
        id="tokenless-tool",
    ),
    pytest.param(
        [{"observation_type": "agent", "prompt_tokens": 100, "attrs_string": UNKNOWN}],
        _coverage("unknown", 0, 0, 1),
        id="prompt-only",
    ),
    pytest.param(
        [
            {
                "observation_type": "chain",
                "completion_tokens": 20,
                "attrs_string": UNKNOWN,
            }
        ],
        _coverage("unknown", 0, 0, 1),
        id="completion-only",
    ),
    pytest.param(
        [
            {
                "observation_type": "tool",
                "attrs_string": {**UNKNOWN, "fi.usage.scope": "turn"},
            }
        ],
        _coverage("unknown", 0, 0, 1),
        id="tokenless-turn",
    ),
    pytest.param(
        [{"observation_type": "tool", "attrs_string": KNOWN}],
        _coverage("complete", 0, 1, 0),
        id="tokenless-reported-zero",
    ),
    pytest.param(
        [
            {
                "observation_type": "agent",
                "cost": 17,
                "prompt_tokens": 100,
                "attrs_string": NONE,
            }
        ],
        _coverage("complete", 0, 0, 0),
        id="nonadditive-summary",
    ),
    pytest.param(
        [
            {
                "id": "parent",
                "name": "pydantic_ai.agent.run",
                "observation_type": "agent",
                "cost": 1.25,
                "total_tokens": 10,
            },
            {
                "id": "child",
                "parent_span_id": "parent",
                "cost": 1.25,
                "total_tokens": 10,
            },
        ],
        _coverage("complete", 1.25, 1, 0),
        id="repeated-pydantic-summary",
    ),
    pytest.param(
        [{"cost": 1.25}, {"cost": 1.25}],
        _coverage("complete", 2.5, 2, 0),
        id="equal-valued-independent-requests",
    ),
    pytest.param(
        [{"name": "pydantic_ai.agent.run", "observation_type": "agent"}],
        _coverage("complete", 0, 1, 0),
        id="summary-only-known-zero",
    ),
    pytest.param(
        [
            {
                "id": "parent",
                "name": "pydantic_ai.agent.run",
                "observation_type": "agent",
                "attrs_string": {**UNKNOWN, "fi.usage.scope": "turn"},
            },
            {"parent_span_id": "parent"},
        ],
        _coverage("complete", 0, 1, 0),
        id="unknown-wrapper-known-zero-child",
    ),
    pytest.param(
        [
            {
                "id": "parent",
                "name": "pydantic_ai.agent.run",
                "observation_type": "agent",
            },
            {
                "id": "parent",
                "name": "pydantic_ai.agent.run",
                "observation_type": "agent",
                "service_name": "another-physical-key",
                "attrs_string": {},
            },
            {"parent_span_id": "parent"},
        ],
        _coverage("complete", 0, 1, 0),
        id="same-wrapper-id-different-known-flags",
    ),
    pytest.param(
        [
            {
                "id": "parent",
                "name": "pydantic_ai.agent.run",
                "observation_type": "agent",
            },
            {"id": "parent", "service_name": "independent-physical-key"},
            {"parent_span_id": "parent"},
        ],
        # Preserve the existing fact count: only the wrapper is subtracted.
        # Counting on billable_usage_spans would also lose the colliding LLM.
        _coverage("complete", 0, 2, 0),
        id="known-fact-id-collides-with-proven-wrapper",
    ),
    pytest.param(
        [
            {"id": "shared-id", "cost": 1.25},
            {
                "id": "shared-id",
                "service_name": "independent-physical-key",
                "cost": 1.25,
            },
        ],
        _coverage("complete", 2.5, 2, 0),
        id="same-id-independent-physical-keys",
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize(
    "coverage",
    [
        None,
        _coverage("complete", 0, 1, 0),
        _coverage("partial", 1.25, 1, 1),
        _coverage("unknown", 0, 0, 1),
    ],
)
def test_csv_is_bounded_and_legacy_cells_are_unchanged(coverage):
    row = {
        "user_id": "=formula",
        "total_cost": 0 if coverage is None else coverage["known_subtotal"],
    }
    if coverage is not None:
        row["cost_coverage"] = coverage
    # Export consumes the supplied finite page; it must not query or refill it.
    manager = _manager(uuid4())
    with patch.object(
        manager, "list_cursor_payload", side_effect=AssertionError("unexpected read")
    ):
        header, cells = list(
            csv.reader(
                io.StringIO(
                    "".join(manager.iter_export_csv(cursor_read=_cursor([row])))
                )
            )
        )
    assert cells[0] == "'=formula"
    assert len(header) == len(cells) == 21
    if coverage is None:
        assert cells[9] == "0"
        assert cells[17:] == ["", "", "", ""]
    else:
        assert cells[9] == (
            str(row["total_cost"]) if coverage["status"] == "complete" else ""
        )
        assert cells[17] == coverage["status"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "count_field", ["known_cost_fact_count", "unknown_cost_fact_count"]
)
def test_half_present_internal_companion_is_not_treated_as_legacy(count_field):
    with pytest.raises(KeyError):
        UserListQueryBuilder.format_rows([{"total_cost": 0, count_field: 1}])


