"""Live CH25 lane (``CH25_DATABASE``): Users pages over max-length text stay exact
under the parser limit. Default granularity: membership and size, not pruning."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from tracer.services import users_matching_walk as walk
from tracer.services.clickhouse.list_cursor import ListCursor
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _CLICKHOUSE_MAX_QUERY_SIZE_BYTES,
)
from tracer.services.users_list_manager import UsersListManager
from tracer.tests._users_live_ch import LiveExecutor, lane_client
from tracer.tests.test_bounded_trace_filter_reads import _render_driver_sql
from tracer.tests.test_list_long_text_parser_limit import _literal, _max_length_with_k

pytestmark = pytest.mark.integration

ORGANIZATION = str(uuid.UUID(int=374))
PROJECTS = {"p1": str(uuid.uuid4()), "p2": str(uuid.uuid4())}
KEY, OTHER_KEY = "raw_log", "raw_log_copy"
WINDOW_START = datetime(2026, 8, 4, tzinfo=UTC)
WINDOW_END = WINDOW_START + timedelta(days=3)
SERVICE = "tracer.services.users_list_manager.V2AnalyticsQueryService"
KELVIN = "\N{KELVIN SIGN}"

# Three "k"s: the guard declines 8 x 16 KiB of spellings.
A = _max_length_with_k(3)
# Eight "k"s: inside the count cap, so only the byte bound declines its 4 MiB.
A8 = _max_length_with_k(8)
# "k"-free: exactly one value's worth of spellings, which the guard keeps.
B = _max_length_with_k(0, "the order 4471 shipped from the north depot on time; ")
# Equal length, differing in the last byte: one never stored, one a near miss.
ABSENT, NEAR = A[:-1] + "q", A[:-1] + "z"
LONGER = A + "x"
# The helper asserts each is 16 KiB, the public maximum.
assert len({A, A8, B, ABSENT, NEAR}) == 5 and len(ABSENT) == len(NEAR) == len(A)

# (user label, span id, key, stored value, hours after WINDOW_START); every
# hour distinct, so newest-matching-activity order has no ties.
STORED = [
    ("a-exact", "a-exact-1", KEY, A, 50),
    ("a-upper", "a-upper-1", KEY, A.upper(), 44),
    ("a-kelvin", "a-kelvin-1", KEY, A.replace("k", KELVIN), 38),
    ("b-exact", "b-exact-1", KEY, B, 32),
    ("b-upper", "b-upper-1", KEY, B.upper(), 26),
    ("a8-exact", "a8-exact-1", KEY, A8, 17),
    ("a8-upper", "a8-upper-1", KEY, A8.upper(), 11),
    ("a8-kelvin", "a8-kelvin-1", KEY, A8.replace("k", KELVIN), 5),
    ("both", "both-a", KEY, A, 20),
    ("both", "both-b", KEY, B, 47),
    ("dup", "dup-1", KEY, A, 14),  # also written again (REPLAYED)
    ("dup", "dup-2", KEY, A, 8),
    ("near", "near-1", KEY, NEAR, 41),
    ("longer", "longer-1", KEY, LONGER, 35),
    ("other-key", "other-key-1", OTHER_KEY, A, 29),
    ("outside", "outside-1", KEY, A, -5),
]
REPLAYED = "dup-1"
LABELS = list(dict.fromkeys(entry[0] for entry in STORED))
OFFSET_HOURS = {"p1": 0.0, "p2": 0.5}  # p2 newer: distinct across the workspace
# As views/trace.py builds the manager: (project_id, projects in scope).
SCOPES = {"project": (PROJECTS["p1"], ("p1",)), "workspace": (None, ("p1", "p2"))}


def _end_user(project: str, label: str) -> str:
    return str(uuid.uuid5(uuid.UUID(PROJECTS[project]), f"user-{label}"))


def _start(project: str, hours: float) -> datetime:
    return WINDOW_START + timedelta(hours=hours + OFFSET_HOURS[project])


SPAN_DEFAULTS: dict[str, object] = {"observation_type": "llm", "service_name": "svc"}
SPAN_DEFAULTS |= {"latency_ms": 10, "cost": 1.0, "total_tokens": 3, "prompt_tokens": 2}
SPAN_DEFAULTS |= {"completion_tokens": 1, "status": "OK", "model": "", "provider": ""}
SPAN_DEFAULTS |= {"is_deleted": 0, "_version": 1}


def _span_row(project, label, span_id, key, value, hours) -> dict:
    start, project_uuid = _start(project, hours), uuid.UUID(PROJECTS[project])
    return {
        **SPAN_DEFAULTS,
        "project_id": project_uuid,
        "start_time": start,
        "end_time": start + timedelta(seconds=1),
        "trace_id": str(uuid.uuid5(project_uuid, span_id)),
        "id": f"{project}-{span_id}",
        "name": span_id,
        "end_user_id": uuid.UUID(_end_user(project, label)),
        "attrs_string": {key: value},
    }


def _insert(ch_client, table: str, rows: list[dict]) -> None:
    columns = list(rows[0])
    ch_client.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES",
        [tuple(row[column] for column in columns) for row in rows],
    )


@pytest.fixture(scope="module")
def ch_client():
    with lane_client() as client:
        yield client


@pytest.fixture(scope="module")
def stored_world(ch_client):
    projects = tuple(uuid.UUID(project) for project in PROJECTS.values())
    ch_client.execute("SYSTEM STOP MERGES spans")
    try:
        rows = [_span_row(project, *entry) for project in PROJECTS for entry in STORED]
        _insert(ch_client, "spans", rows)
        # The replayed write: a separate, newer physical version, same value.
        replayed = [r for r in rows if r["id"].endswith(f"-{REPLAYED}")]
        _insert(ch_client, "spans", [{**r, "_version": 2} for r in replayed])
        physical = ch_client.execute(
            "SELECT id, count() FROM spans WHERE project_id IN %(projects)s "
            "AND name = %(replayed)s GROUP BY id",
            {"projects": projects, "replayed": REPLAYED},
        )
        assert dict(physical) == {f"{p}-{REPLAYED}": 2 for p in PROJECTS}
        user = {"organization_id": uuid.UUID(ORGANIZATION), "user_id_type": "string"}
        user["first_seen"] = WINDOW_START - timedelta(days=1)
        users = [
            {
                **user,
                "project_id": uuid.UUID(PROJECTS[project]),
                "end_user_id": uuid.UUID(_end_user(project, label)),
                "user_id": f"{project}-{label}",
            }
            for project in PROJECTS
            for label in LABELS
        ]
        _insert(ch_client, "end_users", users)
        yield
    finally:
        ch_client.execute("SYSTEM START MERGES spans")
        for table in ("spans", "end_users"):
            ch_client.execute(
                f"ALTER TABLE {table} DELETE WHERE project_id IN %(projects)s "
                "SETTINGS mutations_sync = 2",
                {"projects": projects},
            )


def _expected(scope: tuple[str, ...], values: list[str]) -> list[str]:
    """Oracle: users with a stored whole-value match in the window, newest first."""

    targets = {value.lower() for value in values}  # str.lower folds U+212A to "k"
    newest: dict[tuple[str, str], datetime] = {}
    for project in scope:
        for label, _span, key, value, hours in STORED:
            start, user = _start(project, hours), (project, label)
            if key == KEY and value.lower() in targets:
                if WINDOW_START <= start < WINDOW_END:
                    newest[user] = max(newest.get(user, start), start)
    ordered = sorted(newest, key=lambda u: (newest[u], _end_user(*u)), reverse=True)
    return [f"{project}-{label}" for project, label in ordered]


def _filters(operation: str, values: list[str]) -> list[dict]:
    config = {
        "col_type": "SPAN_ATTRIBUTE",
        "filter_type": "text",
        "filter_op": operation,
        "filter_value": values[0] if operation == "equals" else values,
    }
    if operation == "in":  # the picker's provenance shape
        config["attribute_value_types"] = ["string"] * len(values)
    window = {"filter_type": "datetime", "filter_op": "between"}
    window["filter_value"] = [WINDOW_START.isoformat(), WINDOW_END.isoformat()]
    return [
        {"column_id": "created_at", "filter_config": window},
        {"column_id": KEY, "filter_config": config},
    ]


class _MeasuredExecutor(LiveExecutor):
    """Runs each statement as sent and keeps it as clickhouse-driver renders it."""

    rendered: list[str]

    def execute_ch_query(self, query, params=None, *args, **kwargs):
        self.rendered.append(_render_driver_sql(query, params or {}))
        return super().execute_ch_query(query, params, *args, **kwargs)


def _follow(ch_client, scope: str, filters: list[dict], page_size: int = 2):
    """Every page of one Users list, following its cursor to the terminal page."""

    project_id, scope_projects = SCOPES[scope]
    allowed = [PROJECTS[name] for name in scope_projects]
    reads, rendered, cursor = [], [], None
    # Wide walls (membership, not timing); a small slice limit forces continuations.
    with (
        patch.object(walk, "USER_LIST_WALK_SLICE_USER_LIMIT", 2),
        patch.object(walk, "USER_LIST_WALK_MAX_STATEMENTS", 64),
        patch.object(walk, "USER_LIST_PAGE_WALL_MS", 120_000),
        patch.object(walk, "USER_LIST_WALK_FINISH_WALL_MS", 240_000),
    ):
        for _ in range(40):
            manager = UsersListManager(
                organization_id=ORGANIZATION,
                allowed_project_ids=allowed,
                project_id=project_id,
                filters=filters,
                requested_columns=[],
                attribute_keys=[],
            )
            assert manager.scoped_project_ids == allowed
            executor = _MeasuredExecutor(ch_client)
            executor.rendered = rendered
            with patch(SERVICE, return_value=executor):
                read = manager.list_cursor_payload(page_size=page_size, cursor=cursor)
            reads.append(read)
            payload, witness = read.payload, manager._walk_witness
            # The raw text witness walks the page: no other lane answers it.
            assert payload["query_provenance"] == "matching_activity_walk"
            assert (witness.family, witness.key) == ("raw", KEY)
            assert payload["query_status"] == "complete" and payload["query_complete"]
            assert payload["has_more"] is read.has_more
            assert len(payload["table"]) <= page_size
            if not read.has_more:
                assert read.checkpoint_order is None  # terminal: nothing to resume
                return reads, rendered
            assert read.checkpoint_order is not None
            cursor = ListCursor(
                window_start=read.window_start,
                window_end=read.window_end,
                order=tuple(read.checkpoint_order),
                seen_rows=read.seen_rows,
            )
    pytest.fail("the Users cursor did not reach a terminal page in 40 pages")


def _assert_within_the_parser_limit(rendered: list[str], values: list[str]) -> None:
    assert rendered
    assert max(len(s.encode()) for s in rendered) < _CLICKHOUSE_MAX_QUERY_SIZE_BYTES
    for value in dict.fromkeys(values):  # not vacuous: the value is in what we measured
        assert any(_literal(value) in statement for statement in rendered)
    # No Kelvin-sign spelling is enumerated: those are what the guard declines.
    assert not any(KELVIN in statement for statement in rendered)


@pytest.mark.parametrize("scope", list(SCOPES))
@pytest.mark.parametrize(
    ("operation", "values"),
    [
        pytest.param("equals", [A], id="max-length-three-k"),
        pytest.param("equals", [A8], id="max-length-eight-k"),
        pytest.param("equals", [B], id="max-length-at-the-boundary"),
        pytest.param("in", [A, B], id="stored-pair"),
        pytest.param("in", [A, B, A, B], id="stored-pair-duplicated"),
    ],
)
def test_users_long_text_membership_pages_exactly_within_the_parser_limit(
    ch_client, stored_world, scope, operation, values
):
    reads, rendered = _follow(ch_client, scope, _filters(operation, values))

    names = [row["user_id"] for read in reads for row in read.payload["table"]]
    expected = _expected(SCOPES[scope][1], values)
    assert len(expected) >= 3
    assert len(names) == len(set(names)), "a user was published twice"
    assert names == expected
    assert reads[-1].seen_rows == len(expected)
    assert len(reads) >= -(-len(expected) // 2)  # page_size 2: cursors followed
    assert all(read.has_more for read in reads[:-1]) and not reads[-1].has_more
    _assert_within_the_parser_limit(rendered, values)


@pytest.mark.parametrize("scope", list(SCOPES))
def test_users_equal_length_absent_value_is_empty_and_terminal(
    ch_client, stored_world, scope
):
    assert _expected(SCOPES[scope][1], [ABSENT]) == []
    reads, rendered = _follow(ch_client, scope, _filters("equals", [ABSENT]))

    assert all(read.payload["table"] == [] for read in reads)
    assert all(read.has_more for read in reads[:-1])
    assert reads[-1].has_more is False and reads[-1].seen_rows == 0
    _assert_within_the_parser_limit(rendered, [ABSENT])
