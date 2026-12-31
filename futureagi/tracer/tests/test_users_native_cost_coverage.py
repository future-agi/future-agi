"""Users monetary coverage: the typed companion of a cost, and the bounded CSV.

What counts as a known or an unknown cost is tested on a real store, in
``trajectdb/tests/test_w5_sessions_dashboards_fixes_live.py`` and beside it.
"""

import csv
import io
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest

from tracer.serializers.trace import UsersTableRowSerializer
from tracer.services.users_list_manager import UserCursorRead, UsersListManager

pytestmark = pytest.mark.unit

START = datetime(2026, 10, 20, 12, tzinfo=UTC)


def _coverage(status, subtotal, known, unknown):
    return {
        "status": status,
        "known_subtotal": subtotal,
        "known_fact_count": known,
        "unknown_fact_count": unknown,
    }


def _stored_row(**values):
    """A user as the page statement returns it."""
    return {
        "user_id": "customer",
        "user_id_type": None,
        "user_id_hash": "",
        "end_user_id": str(uuid4()),
        "project_id": str(uuid4()),
        "activated_at": START,
        "last_active": START,
        "total_tokens": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "num_traces": 1,
        "num_llm_calls": 1,
        "num_guardrails_triggered": 0,
        "num_traces_with_errors": 0,
        **values,
    }


def _manager():
    project = str(uuid4())
    return UsersListManager(
        organization_id=str(uuid4()),
        allowed_project_ids=[project],
        project_names={project: "Scoped project"},
        requested_columns=[],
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
def test_a_row_keeps_its_number_and_says_how_much_of_the_cost_is_known(
    known, unknown, subtotal, status
):
    row = UsersListManager._format_row(
        _stored_row(
            total_cost=subtotal,
            known_cost_fact_count=known,
            unknown_cost_fact_count=unknown,
        )
    )
    assert row["total_cost"] == subtotal
    assert isinstance(row["total_cost"], (float, int))
    assert row["cost_coverage"] == _coverage(status, subtotal, known, unknown)
    serializer = UsersTableRowSerializer(data=row)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["cost_coverage"] == row["cost_coverage"]


@pytest.mark.parametrize(
    "count_field", ["known_cost_fact_count", "unknown_cost_fact_count"]
)
def test_a_row_without_both_counts_is_not_called_complete(count_field):
    with pytest.raises(KeyError):
        UsersListManager._format_row(_stored_row(total_cost=0, **{count_field: 1}))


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
    manager = _manager()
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
