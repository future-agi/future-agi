"""Exact displayed session counts of a user on real TrajectDB rows.

The count is the one the Users list shows (``UsersListManager``). It folds the
ids of merged sessions into one, never counts a session of another project, and
follows the newest state of each span: a deleted span, one that moved to
another user and one that left its session no longer count.

The store is never reset, so every test has ids of its own.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.span_reader import SESSION_REMAP
from tracer.services.trajectdb.writers.dimensions import (
    CuratedEndUser,
    write_dimensions,
)
from tracer.services.users_list_manager import UsersListManager
from tracer.tests._tdb_seed import seed_spans

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _id() -> str:
    return str(uuid.uuid4())


@dataclass
class _Users:
    """One user of one project, a second user, a second project, and two
    sessions that were merged into one."""

    organization: str = field(default_factory=_id)
    project: str = field(default_factory=_id)
    other_project: str = field(default_factory=_id)
    user: str = field(default_factory=_id)
    other_user: str = field(default_factory=_id)
    session_a: str = field(default_factory=_id)
    session_b: str = field(default_factory=_id)
    start: datetime = field(
        default_factory=lambda: (
            datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
            - timedelta(hours=6)
        )
    )

    def __post_init__(self) -> None:
        write_dimensions(
            [
                CuratedEndUser(
                    project_id=self.project,
                    organization_id=self.organization,
                    end_user_id=user,
                    user_id=f"name-{user}",
                )
                for user in (self.user, self.other_user)
            ]
        )

    def merge_sessions(self) -> None:
        group = _id()
        get_trajectdb_client().insert_rows(
            SESSION_REMAP,
            [
                {
                    "old_id": old,
                    "new_id": group,
                    "project_id": self.project,
                    "version": time.time_ns(),
                }
                for old in (self.session_a, self.session_b)
            ],
        )

    def span(self, **values: Any) -> dict[str, Any]:
        """Store one span; the same ids again replace its earlier state."""
        started = values.pop("start_time", self.start)
        row = {
            "id": uuid.uuid4().hex[:16],
            "trace_id": _id(),
            "project_id": self.project,
            "org_id": self.organization,
            "parent_span_id": None,
            "name": "turn",
            "observation_type": "llm",
            "status": "OK",
            "start_time": started,
            "end_time": started + timedelta(seconds=1),
            "latency_ms": 1_000,
            "end_user_id": self.user,
            "trace_session_id": self.session_a,
            "span_attributes": {},
            "metadata": {},
            "created_at": started,
            "updated_at": started,
            **values,
        }
        seed_spans([row])
        return row

    def counts(self, *, workspace: bool = False) -> dict[str, int]:
        """``num_sessions`` of every user the list of ``project`` shows."""
        manager = UsersListManager(
            organization_id=self.organization,
            allowed_project_ids=[self.project],
            project_id=None if workspace else self.project,
            filters=[
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            (self.start - timedelta(days=1)).isoformat(),
                            (self.start + timedelta(days=1)).isoformat(),
                        ],
                    },
                }
            ],
            requested_columns=["num_sessions"],
            attribute_keys=[],
        )
        payload = manager.list_payload(page_size=20, current_page=0)
        assert payload["total_count"] == len(payload["table"])
        assert {row["project_id"] for row in payload["table"]} <= {self.project}
        return {row["end_user_id"]: row["num_sessions"] for row in payload["table"]}


@pytest.fixture
def users() -> _Users:
    return _Users()


@pytest.mark.parametrize("workspace", [False, True])
def test_display_count_folds_aliases_and_excludes_foreign_project(
    users: _Users, workspace: bool
) -> None:
    users.span(trace_session_id=users.session_a)
    users.span(trace_session_id=users.session_b)
    # Not merged, they are two sessions.
    assert users.counts(workspace=workspace) == {users.user: 2}

    users.merge_sessions()
    users.span(project_id=users.other_project, trace_session_id=_id())

    assert users.counts(workspace=workspace) == {users.user: 1}


@pytest.mark.parametrize("state", ["deleted", "other-user", "no-session"])
def test_display_count_replays_latest_tombstone_user_and_session_membership(
    users: _Users, state: str
) -> None:
    replacement, expected = {
        "deleted": ({"deleted": True}, {}),
        "other-user": ({"end_user_id": users.other_user}, {users.other_user: 1}),
        "no-session": ({"trace_session_id": None}, {users.user: 0}),
    }[state]
    stored = users.span()
    assert users.counts() == {users.user: 1}

    users.span(
        **{
            **stored,
            "start_time": users.start + timedelta(minutes=10),
            "end_time": users.start + timedelta(minutes=10, seconds=1),
            **replacement,
        }
    )

    # The earlier state of the span counts for nobody.
    assert users.counts() == expected
