"""Live ClickHouse 25.3 coverage for the count-only collector resolver.

Only the fixture seeds the private database. The resolver gets a query-only
view of the test client. Projects, trace ownership and PII engines are stubbed.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.cache import cache

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import collector_end_users as resolver
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET, expected_id_token
from tracer.utils import pii_scrubber, pii_settings

pytestmark = pytest.mark.integration

ORG = "0b7e4d21-3c5a-4f8e-b6d9-2a1c8e7f5b30"
USER = "collector-user-1"
EMAIL = "jane.doe@example.com"
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
START = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
START_US = int(START.timestamp()) * 1_000_000
DAY = START.date()
STATE_KEYS = [resolver.LOCK_KEY, resolver.WATERMARK_KEY, resolver.GAUGE_CURSOR_KEY]


def _ch_time(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")


def _trace_id(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"collector-end-users/{name}"))


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_collector_end_users_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            assert (
                client.query("SELECT version()").result_rows[0][0].startswith("25.3.")
            )
            # Keep tied versions intact for the latest-version tests.
            client.command("SYSTEM STOP MERGES spans")
            yield client
        finally:
            client.close()


class _Live:
    def __init__(self, ch):
        self.ch = ch
        self.projects = {}

    def project(self) -> str:
        pid = str(uuid.uuid4())
        self.projects[pid] = SimpleNamespace(
            pk=pid,
            id=uuid.UUID(pid),
            name="collector-project",
            organization_id=ORG,
            workspace_id=None,
            metadata={},
            trace_type="observe",
            deleted=False,
            simulation_agent_id=None,
        )
        return pid

    def end_user_id(self, pid, user=USER):
        return deterministic_end_user_id(uuid.UUID(pid), ORG, user, None)

    def span(
        self,
        pid,
        span_id,
        *,
        version,
        user=USER,
        end_user_id=None,
        trace_id=None,
        start=START,
        created_at=None,
        stamp_project=None,
        marked=False,
        deleted=False,
        extra_attrs=None,
    ):
        attributes = {"user.id": user} if user else {}
        attributes.update(extra_attrs or {})
        if marked:
            attributes[SIMULATION_MARK_KEY] = "simulated-call"
        row = {
            "project_id": pid,
            "org_id": ORG,
            "observation_type": "llm",
            "service_name": "svc",
            "start_time": _ch_time(start),
            "trace_id": _trace_id(trace_id or span_id),
            "id": span_id,
            "name": "call",
            "input": "question",
            "output": "answer",
            "attrs_string": attributes,
            "resource_attrs": {
                "fi.org_id": ORG,
                "fi.project_id": stamp_project or pid,
            },
            "attributes_extra": "{}",
            "is_deleted": int(deleted),
            "_version": version,
        }
        if end_user_id is not None:
            row["end_user_id"] = str(end_user_id)
        if created_at is not None:
            row["created_at"] = _ch_time(created_at)
        return row

    def insert(self, rows):
        self.ch.raw_insert(
            "spans",
            insert_block=b"\n".join(json.dumps(row).encode() for row in rows),
            settings={"optimize_on_insert": 0},
            fmt="JSONEachRow",
        )

    def insert_end_user(self, pid, end_user_id, user, *, deleted=0):
        now = datetime.now(UTC)
        row = [
            uuid.UUID(pid),
            end_user_id,
            uuid.UUID(ORG),
            user,
            None,
            "",
            "{}",
            now,
            now,
            deleted,
        ]
        self.ch.insert(
            "end_users",
            [row],
            column_names=[
                "project_id",
                "end_user_id",
                "organization_id",
                "user_id",
                "user_id_type",
                "user_id_hash",
                "metadata",
                "first_seen",
                "version",
                "is_deleted",
            ],
        )

    def resolve(self, pid, **kwargs):
        result = resolver.resolve_range(
            project_ids=[pid], gauge=False, max_seconds=120, **kwargs
        )
        assert result.get("ch_error", 0) == 0
        assert result["stopped_at"] == []
        return result

    def latest(self, pid, span_id):
        return self.ch.query(
            "SELECT argMax(tuple(end_user_id), _version).1, max(_version),"
            " argMax(is_deleted, _version), count()"
            " FROM spans WHERE project_id = {p:UUID} AND id = {s:String}",
            parameters={"p": pid, "s": span_id},
        ).result_rows[0]

    def user_count(self, pid):
        return self.ch.query(
            "SELECT count() FROM end_users WHERE project_id = {p:UUID}",
            parameters={"p": pid},
        ).result_rows[0][0]


@pytest.fixture
def live(ch, settings, monkeypatch):
    settings.ID_TOKEN_SECRET = TEST_ID_TOKEN_SECRET
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = True
    settings.TRACER_COLLECTOR_END_USER_LAG_S = 0
    env = _Live(ch)
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    lent = SimpleNamespace(query=ch.query, close=lambda: None)
    monkeypatch.setattr(resolver, "_new_client", lambda: lent)
    monkeypatch.setattr(resolver, "_parity", lambda: "ok")
    monkeypatch.setattr(resolver, "_load_trace_states", lambda ids: {})
    monkeypatch.setattr(
        resolver,
        "_load_projects",
        lambda ids: {pid: env.projects[pid] for pid in ids if pid in env.projects},
    )
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: True)
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", mock.Mock(return_value=True))
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(
        pii_scrubber, "scrub_pii_in_string", mock.Mock(side_effect=_scrub)
    )
    cache.delete_many(STATE_KEYS)
    yield env
    cache.delete_many(STATE_KEYS)


def _find(*, text, **_kwargs):
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in _EMAIL_PATTERN.finditer(text)
    ]


def _scrub(text, *, strict=False):
    return _EMAIL_PATTERN.sub("<EMAIL_ADDRESS>", text)


@pytest.mark.parametrize(
    ("key", "tiers", "reason"),
    [
        ("user.id", [("s", USER), ("b", 0)], "value_non_string_uid"),
        ("user.id", [("b", 0), ("s", USER)], "value_non_string_uid"),
        ("user.id", [("n", 42)], "value_non_string_uid"),
        ("user.id", [("b", 0)], "value_non_string_uid"),
        ("user.id.type", [("b", 0)], "value_non_string_typ"),
        ("user.id.type", [("b", 1)], "value_non_string_typ"),
        ("user.id", [("x", "Inf")], "value_non_string_uid"),
        ("user.id", [("x", "-Inf")], "value_non_string_uid"),
        ("langfuse.user.id", [("x", "Inf")], "value_non_string_lf"),
        ("langfuse.user.id", [("x", "-Inf")], "value_non_string_lf"),
        ("langfuse.user.id", [("s", USER), ("n", 0)], "value_non_string_lf"),
        ("user.id.hash", [("n", 0)], "value_non_string_hsh"),
        ("user.id.hash", [("b", 0)], "value_non_string_hsh"),
        ("user.metadata", [("b", 0)], "value_non_string_md"),
        ("user.metadata", [("x", {"plan": "pro"})], "value_non_string_md"),
        ("enduser.id", [("s", EMAIL)], "value_other_id_name"),
        ("enduser.id", [("n", 42)], "value_other_id_name"),
        ("user.id.type", [("s", EMAIL)], "value_unnamed_id_type"),
        ("user.id.type", [("s", "account")], "value_unnamed_id_type"),
    ],
)
def test_non_string_identity_is_counted_without_either_write(live, key, tiers, reason):
    pid = live.project()
    span = live.span(pid, "typed", version=1000)
    if key in ("user.id", "langfuse.user.id"):
        del span["attrs_string"]
    columns = {"s": "attrs_string", "n": "attrs_number", "b": "attrs_bool"}
    for tier, value in tiers:
        if tier == "x":
            span["attributes_extra"] = json.dumps({key: value})
        else:
            span.setdefault(columns[tier], {})[key] = value
    live.insert([span])

    assert live.resolve(pid)["projects"][pid] == {reason: 1}
    assert live.latest(pid, "typed") == (None, 1000, 0, 1)
    assert live.user_count(pid) == 0


def test_unreadable_overflow_cannot_establish_an_absent_canonical_id(live):
    pid = live.project()
    span = live.span(pid, "broken", version=1000)
    span["attributes_extra"] = '{"user.id":'
    span["attrs_string"] = {"langfuse.user.id": USER}
    live.insert([span])
    assert live.resolve(pid)["value_invalid_overflow"] == 1
    assert live.latest(pid, "broken") == (None, 1000, 0, 1)
    assert live.user_count(pid) == 0


def test_keyed_alias_and_canonical_ids_count_without_changing_either_table(live):
    pid = live.project()
    token = expected_id_token(live.projects[pid], EMAIL)
    live.insert_end_user(pid, live.end_user_id(pid, token), token)
    live.insert(
        [
            live.span(pid, "one", version=1000, user=EMAIL),
            live.span(
                pid,
                "two",
                version=2000,
                user=None,
                extra_attrs={"langfuse.user.id": EMAIL},
            ),
            live.span(pid, "three", version=3000),
        ]
    )
    for _ in range(2):
        result = live.resolve(pid)
        assert result["projects"][pid] == {"would_stamp": 3}
        assert live.user_count(pid) == 1
        for i, name in enumerate(("one", "two", "three"), 1):
            assert live.latest(pid, name) == (None, 1000 * i, 0, 1)


def test_a_latest_null_over_an_older_link_is_counted_only_once(live):
    pid = live.project()
    arrived = datetime.now(UTC) - timedelta(hours=2)
    live.insert(
        [
            live.span(pid, "k", version=1, end_user_id=uuid.uuid4()),
            live.span(pid, "k", version=2, created_at=arrived),
            live.span(pid, "k", version=3),
            live.span(pid, "deleted", version=1),
            live.span(pid, "deleted", version=2, deleted=True),
        ]
    )
    since = int((arrived - timedelta(seconds=1)).timestamp()) * 1_000_000
    assert live.resolve(pid, since_us=since)["would_stamp"] == 1
    assert live.latest(pid, "k") == (None, 3, 0, 3)
    assert live.user_count(pid) == 0


def test_tie_admission_uses_whole_live_null_alternatives_in_both_orders(live):
    pid = live.project()
    rows = []
    for name, reverse in (("first", False), ("last", True)):
        bad = live.span(pid, name, version=1000)
        bad["attrs_number"] = {"user.id": 1}
        alternatives = [bad, live.span(pid, name, version=1000)]
        rows.extend(alternatives[::-1] if reverse else alternatives)
    invalid = live.span(pid, "invalid", version=1000)
    invalid["attrs_bool"] = {"user.id": True}
    rows.extend(
        [invalid, live.span(pid, "invalid", version=1000, end_user_id=uuid.uuid4())]
    )
    live.insert(rows)
    assert live.resolve(pid)["projects"][pid] == {
        "skipped_tied_version": 2,
        "value_non_string_uid": 1,
    }
    assert live.user_count(pid) == 0


def test_mixed_latest_ties_remain_visible_in_either_order(live):
    pid = live.project()
    for name, reverse in (("first", False), ("last", True)):
        rows = [
            live.span(pid, name, version=1000),
            live.span(pid, name, version=1000, end_user_id=uuid.uuid4()),
        ]
        live.insert(rows[::-1] if reverse else rows)
    assert live.resolve(pid)["projects"][pid] == {"skipped_tied_version": 2}
    assert live.user_count(pid) == 0


def test_a_project_that_stopped_redacting_gets_no_end_user(live, monkeypatch):
    pid = live.project()
    live.insert([live.span(pid, "s", version=1000, user=EMAIL)])
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: False)
    with mock.patch.object(resolver, "_derive") as derive:
        assert live.resolve(pid)["skipped_not_redacting_now"] == 1
    derive.assert_not_called()
    assert live.latest(pid, "s") == (None, 1000, 0, 1)
    assert live.user_count(pid) == 0


def test_gauge_stage_one_reads_the_latest_version_outside_its_slice(live):
    pid = live.project()
    arrived = datetime.now(UTC) - timedelta(hours=3)
    live.insert(
        [
            live.span(pid, "k", version=1_000, created_at=arrived),
            live.span(pid, "k", version=2_000, end_user_id=uuid.uuid4()),
            live.span(pid, "l", version=1_000, created_at=arrived),
        ]
    )
    assert live.latest(pid, "k")[3] == 2
    arrived_us = int(arrived.timestamp()) * 1_000_000
    rows = live.ch.query(
        resolver._GAUGE_CANDIDATES_SQL,
        parameters={
            "p": pid,
            "day": DAY.isoformat(),
            "lo": arrived_us - 1_000_000,
            "hi": arrived_us + 1_000_000,
        },
    ).result_rows
    assert rows[0][0] == 1
    result = live.resolve(
        pid, since_us=arrived_us - 1_000_000, until_us=arrived_us + 1_000_000
    )
    assert result["would_stamp"] == 1


def test_a_deleted_end_user_gets_no_span_version_and_no_new_row(live):
    pid = live.project()
    live.insert_end_user(pid, live.end_user_id(pid), USER, deleted=1)
    live.insert([live.span(pid, "s1", version=1_000)])
    assert live.resolve(pid)["projects"][pid] == {"skipped_deleted_end_user": 1}
    assert live.latest(pid, "s1") == (None, 1000, 0, 1)
    assert live.user_count(pid) == 1


def test_simulated_traces_and_foreign_stamps_are_left_null(live):
    pid = live.project()
    live.insert(
        [
            live.span(pid, "m1", version=1_000, trace_id="sim-1", marked=True),
            live.span(pid, "u1", version=1_000, trace_id="sim-1"),
            live.span(
                pid,
                "m2",
                version=1_000,
                trace_id="sim-2",
                marked=True,
                start=START - timedelta(days=1),
            ),
            live.span(pid, "u2", version=1_000, trace_id="sim-2"),
            live.span(pid, "x", version=1_000, stamp_project=str(uuid.uuid4())),
        ]
    )
    assert live.resolve(pid)["projects"][pid] == {
        "skipped_simulated_trace": 2,
        "skipped_stamp_mismatch": 1,
    }
    for span_id in ("u1", "u2", "x"):
        assert live.latest(pid, span_id)[0] is None


@pytest.mark.parametrize(
    ("tier", "value"),
    [
        ("attrs_bool", False),
        ("attrs_number", 0),
        ("attributes_extra", None),
        ("attributes_extra", []),
    ],
)
@pytest.mark.parametrize("copies", [1, 2])
def test_non_string_simulation_mark_excludes_discovery_and_siblings(
    live, tier, value, copies
):
    pid = live.project()
    now = live.ch.query(resolver._CH_NOW_SQL).result_rows[0][0]
    cache.set(resolver.GAUGE_CURSOR_KEY, {"last_us": now}, None)
    marked = live.span(pid, "mark", version=100, trace_id="marked-trace")
    payload = {SIMULATION_MARK_KEY: value}
    marked[tier] = json.dumps(payload) if tier == "attributes_extra" else payload
    live.insert([marked])
    rows = live.ch.query(
        resolver._STEP_A_SQL,
        parameters={"lo": now - 900_000_000, "hi": now + 60_000_000},
    ).result_rows
    assert pid not in {str(row[0]) for row in rows}
    sibling = live.span(pid, "sibling", version=200, trace_id="marked-trace")
    live.insert([sibling] * copies)
    assert resolver.run_pass()["projects"][pid] == {"skipped_simulated_trace": 1}
    assert live.latest(pid, "mark") == (None, 100, 0, 1)
    assert live.latest(pid, "sibling") == (None, 200, 0, copies)
    live.insert([live.span(pid, "ordinary", version=300)])
    assert resolver.run_pass()["projects"][pid]["would_stamp"] == 1
    assert live.latest(pid, "ordinary") == (None, 300, 0, 1)
    assert live.user_count(pid) == 0


def test_project_discovery_prunes_on_the_arrival_index(live):
    pid = live.project()
    live.insert([live.span(pid, "s1", version=1_000)])
    rows = live.ch.query(
        "EXPLAIN indexes = 1 " + resolver._STEP_A_SQL,
        parameters={"lo": START_US, "hi": START_US + 3_600_000_000},
    ).result_rows
    assert "auto_minmax_index_created_at" in "\n".join(str(row[0]) for row in rows)
