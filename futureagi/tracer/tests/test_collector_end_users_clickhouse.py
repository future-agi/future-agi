"""Live ClickHouse 25.3: the collector end-user resolver's statements.

A private database gets the complete v2 schema. Collector-shaped spans (no
``end_user_id``, a ``user.id`` attribute and the collector's resource stamp)
are written to it, and the resolver runs against it through its own code
path: Step B, the ``end_users`` insert, the restamp INSERT ... SELECT, the
revert and retire statements, and the gap gauge's stage-1 count. Projects
come from a stub rather than Postgres. They redact, as every project the
resolver resolves does: key parity is ok and the PII engines are stood in for
as in ``test_collector_end_users.py`` (each email is found and replaced; the
other user ids hold none, so their ids are derived from them as stored). One
test turns redaction off before the pass and checks that nothing is derived.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.cache import cache
from django.utils.crypto import salted_hmac

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import collector_end_users as resolver
from tracer.services.clickhouse.v2.curated_writer import CuratedEndUser
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
from tracer.services.clickhouse.v2.query_builders.user_list import (
    UserListQueryBuilderV2,
)
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests._base_list_parity import filters as window_filters
from tracer.utils import pii_scrubber, pii_settings

pytestmark = pytest.mark.integration

ORG = "0b7e4d21-3c5a-4f8e-b6d9-2a1c8e7f5b30"
USER = "collector-user-1"
EMAIL = "jane.doe@example.com"
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
START = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
START_US = int(START.timestamp()) * 1_000_000
DAY = START.date()
TUPLE_GUARD = "argMax(tuple(end_user_id), _version).1 IS NULL"
PLAIN_GUARD = "argMax(end_user_id, _version) IS NULL"
STATE_KEYS = (
    resolver.LOCK_KEY,
    resolver.WATERMARK_KEY,
    resolver.PENDING_KEY,
    resolver.RR_CURSOR_KEY,
    resolver.GAUGE_LAST_KEY,
    resolver.GAUGE_CURSOR_KEY,
    resolver.GAUGE_PARTIAL_KEY,
)


def _ch_time(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")


def _trace_id(name: str) -> str:
    """A trace id as spans store it, the dashed UUID text, stable per *name*:
    the table's ``trace_name`` column is materialized from
    ``toUUID(trace_id)``, so an insert of any other text fails."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"collector-end-users/{name}"))


class _Lent:
    """The test's client, lent to the resolver; the fixture closes it."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    def close(self):
        return None


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_collector_end_users_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            assert (
                client.query("SELECT version()").result_rows[0][0].startswith("25.3.")
            )
            # Versions are counted and compared before and after the restamp,
            # so a background merge must not collapse them mid-test; a test
            # that needs the merge runs it (``_Live.merge_spans``).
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
    ):
        attributes = {"user.id": user} if user else {}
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
        """Insert *rows* as they are: two versions of one key in the same
        block are kept, not replaced on insert."""
        self.ch.raw_insert(
            "spans",
            insert_block=b"\n".join(json.dumps(row).encode() for row in rows),
            settings={"optimize_on_insert": 0},
            fmt="JSONEachRow",
        )

    def insert_end_user(self, pid, end_user_id, user, *, deleted=0):
        """An end user row as a live mirror writes it: first_seen = version."""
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

    def merge_spans(self):
        """The merge a background merge would run, then merges held again."""
        self.ch.command("SYSTEM START MERGES spans")
        try:
            self.ch.command("OPTIMIZE TABLE spans FINAL")
        finally:
            self.ch.command("SYSTEM STOP MERGES spans")

    def resolve(self, pid, **kwargs):
        result = resolver.resolve_range(
            project_ids=[pid],
            apply=True,
            gauge=False,
            sleep_between_chunks=0,
            max_seconds=120,
            **kwargs,
        )
        assert result.get("ch_error", 0) == 0
        assert result["stopped_at"] == []
        return result

    def revert(self, pid, low, high, *, retire=False):
        return resolver.revert_range(
            project_ids=[pid],
            version_min=low,
            version_max=high,
            apply=True,
            retire_end_users=retire,
            sleep_between_chunks=0,
            max_seconds=120,
        )

    def latest(self, pid, span_id):
        """``(end_user_id, _version, is_deleted, physical rows)`` of a key's
        latest version, read the way the Users view reads it."""
        return self.ch.query(
            "SELECT argMax(tuple(end_user_id), _version).1, max(_version),"
            " argMax(is_deleted, _version), count()"
            " FROM spans WHERE project_id = {p:UUID} AND id = {s:String}",
            parameters={"p": pid, "s": span_id},
        ).result_rows[0]

    def end_user(self, pid, end_user_id):
        """``(user_id, first_seen µs, version µs, is_deleted)`` after FINAL."""
        rows = self.ch.query(
            "SELECT user_id, toUnixTimestamp64Micro(first_seen),"
            " toUnixTimestamp64Micro(version), is_deleted"
            " FROM end_users FINAL"
            " WHERE project_id = {p:UUID} AND end_user_id = {e:UUID}",
            parameters={"p": pid, "e": str(end_user_id)},
        ).result_rows
        return rows[0] if rows else None

    def arrived_us(self, pid, span_id):
        return self.ch.query(
            "SELECT toUnixTimestamp64Micro(min(created_at)) FROM spans"
            " WHERE project_id = {p:UUID} AND id = {s:String}",
            parameters={"p": pid, "s": span_id},
        ).result_rows[0][0]

    def run(self):
        token = uuid.uuid4().hex
        assert resolver.acquire_lease(resolver.LOCK_KEY, token, lease_s=300)
        run = resolver._command_run(resolver._knobs(), token, 120, 0)
        resolver._prepare_run(run)
        return run

    def stale_chunk(self, run, pid, span_id, user, counts):
        """The restamp half of a pass, sent for *span_id* as Step B read it at
        version 1000, whatever has landed since."""
        key = {
            "observation_type": "llm",
            "service_name": "svc",
            "trace_id": _trace_id(span_id),
            "id": span_id,
            "k_start_us": START_US,
            "read_version": 1_000,
        }
        end_user = CuratedEndUser(
            project_id=uuid.UUID(pid),
            end_user_id=self.end_user_id(pid, user),
            organization_id=ORG,
            user_id=user,
        )
        pctx = resolver._Project(
            project=self.projects[pid], project_id=pid, org=ORG, redacting=True
        )
        return resolver._restamp_chunk(
            run,
            pctx,
            DAY,
            [(key, end_user, False)],
            lambda name, n=1: counts.update({name: n}),
            0,
        )

    def users_view(self, pid):
        """The Users list's page for *pid*, as its reader builds it, over a
        window that holds both the spans' start and their arrival."""
        builder = UserListQueryBuilderV2(
            organization_id=ORG,
            project_id=pid,
            filters=window_filters(
                START - timedelta(days=1), datetime.now(UTC) + timedelta(days=1)
            ),
            limit=10,
            offset=0,
        )
        sql, params = builder.build_candidate_page_query()
        result = self.ch.query(sql, parameters=params)
        return [
            dict(zip(result.column_names, row, strict=True))
            for row in result.result_rows
        ]


@pytest.fixture
def live(ch, settings, monkeypatch):
    """Every project redacts, key parity is ok, and the PII engines are stood
    in for: each email is found and replaced, as in the unit tests."""
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = True
    settings.TRACER_COLLECTOR_END_USER_LAG_S = 0
    lent = _Lent(ch)
    env = _Live(ch)
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    monkeypatch.setattr(resolver, "_get_restamp_client", lambda: lent)
    monkeypatch.setattr(resolver, "_new_restamp_client", lambda session_id=None: lent)
    monkeypatch.setattr(resolver, "_reset_restamp_client", lambda: None)
    monkeypatch.setattr(resolver, "rollup_sum_guard_ok", lambda: True)
    monkeypatch.setattr(resolver, "_parity", lambda: "ok")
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
    cache.delete_many(list(STATE_KEYS))
    yield env
    cache.delete_many(list(STATE_KEYS))


def _find(*, text, **_kwargs):
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in _EMAIL_PATTERN.finditer(text)
    ]


def _scrub(text, *, strict=False):
    return _EMAIL_PATTERN.sub("<EMAIL_ADDRESS>", text)


@pytest.fixture
def redacting(live):
    """``live``, named for the tests that read a redacted value back."""
    return live


def _id_token(pid, value):
    """The keyed token of *value* in an id of project *pid*'s spans, worked
    out independently of the code under test."""
    salt = f"tracer.span-row.id-token.v1:{pid}"
    digest = salted_hmac(salt, value.encode(), algorithm="sha256").hexdigest()
    return f"<EMAIL_ADDRESS:{digest[:12]}>"


def test_a_restamp_copies_every_column_but_the_end_user_and_runs_once(live):
    pid = live.project()
    live.insert([live.span(pid, "s1", version=1_000)])

    first = live.resolve(pid)

    expected = live.end_user_id(pid)
    end_user_id, version, deleted, physical = live.latest(pid, "s1")
    assert first["restamped"] == 1
    assert first.get("skipped_superseded", 0) == 0
    assert (end_user_id, deleted, physical) == (expected, 0, 2)
    assert version % 1_000 == resolver.RESTAMP_VERSION_RESIDUE_NS
    ledger = first["ledger"][0]
    assert ledger["version_min"] <= version <= ledger["version_max"]

    # Every physical column of the new version equals the copied one except
    # the end user and the version; MATERIALIZED columns are recomputed equal.
    copies = live.ch.query(
        "SELECT * EXCEPT (end_user_id, _version) FROM spans"
        " WHERE project_id = {p:UUID} AND id = 's1' ORDER BY _version",
        parameters={"p": pid},
        settings={"asterisk_include_materialized_columns": 1},
    ).result_rows
    assert len(copies) == 2 and copies[0] == copies[1]

    user_id, first_seen, eu_version, eu_deleted = live.end_user(pid, expected)
    assert (user_id, first_seen, eu_deleted) == (USER, START_US, 0)
    assert eu_version == first_seen - 1

    second = live.resolve(pid)
    assert second.get("restamped", 0) == 0
    assert live.latest(pid, "s1")[3] == 2

    # The same chunk sent again after it committed writes nothing.
    run = live.run()
    counts = Counter()
    key = {
        "observation_type": "llm",
        "service_name": "svc",
        "trace_id": _trace_id("s1"),
        "id": "s1",
        "k_start_us": START_US,
        "read_version": 1_000,
    }
    end_user = CuratedEndUser(
        project_id=uuid.UUID(pid),
        end_user_id=expected,
        organization_id=ORG,
        user_id=USER,
    )
    pctx = resolver._Project(
        project=live.projects[pid], project_id=pid, org=ORG, redacting=True
    )
    written = resolver._restamp_chunk(
        run,
        pctx,
        DAY,
        [(key, end_user, False)],
        lambda name, n=1: counts.update({name: n}),
        0,
    )
    assert written == 0
    assert counts["skipped_superseded"] == 1
    assert live.latest(pid, "s1")[3] == 2


def test_a_latest_null_over_an_older_stamped_version_is_stamped(live, monkeypatch):
    """The tuple-wrapped guard. A plain argMax over the Nullable column skips
    the NULL and sees the older id, so with that form the same fixture writes
    nothing: the regression form runs only inside this test."""
    older = uuid.uuid4()
    pid = live.project()
    live.insert(
        [
            live.span(pid, "s1", version=1_000, end_user_id=older),
            live.span(pid, "s1", version=2_000),
        ]
    )
    assert live.latest(pid, "s1")[3] == 2

    stamped = live.resolve(pid)

    assert stamped["restamped"] == 1
    assert stamped.get("skipped_superseded", 0) == 0
    assert live.latest(pid, "s1")[0] == live.end_user_id(pid)

    plain_pid = live.project()
    live.insert(
        [
            live.span(plain_pid, "s1", version=1_000, end_user_id=older),
            live.span(plain_pid, "s1", version=2_000),
        ]
    )
    assert live.latest(plain_pid, "s1")[3] == 2
    restamp_sql = resolver._restamp_sql
    monkeypatch.setattr(
        resolver,
        "_restamp_sql",
        lambda columns: restamp_sql(columns).replace(TUPLE_GUARD, PLAIN_GUARD),
    )

    plain = live.resolve(plain_pid)

    assert plain.get("restamped", 0) == 0
    assert plain["skipped_superseded"] == 1
    assert live.latest(plain_pid, "s1")[0] is None


def test_the_guard_writes_nothing_over_a_change_made_after_step_b(live):
    """The two halves of a pass called apart: Step B read each key at version
    1000, then, before the INSERT, a span tombstone, a newer resend with no
    end user, or an end_users tombstone landed. Each chunk writes nothing.
    The restamp counts every dropped key as ``skipped_superseded``, the
    end_users tombstone included; the next pass stamps the resend, leaves the
    deleted span alone and counts the deleted end user under its own reason.
    """
    pid = live.project()
    other = "tombstoned-user"
    live.insert(
        [
            live.span(pid, "t", version=1_000),
            live.span(pid, "r", version=1_000),
            live.span(pid, "e", version=1_000, user=other),
        ]
    )
    live.insert(
        [
            live.span(pid, "t", version=2_000, deleted=True),
            live.span(pid, "r", version=2_000),
        ]
    )
    live.insert_end_user(pid, live.end_user_id(pid, other), other, deleted=1)
    run = live.run()
    counts = Counter()

    assert live.stale_chunk(run, pid, "t", USER, counts) == 0
    assert live.stale_chunk(run, pid, "r", USER, counts) == 0
    assert live.stale_chunk(run, pid, "e", other, counts) == 0

    assert counts["skipped_superseded"] == 3
    assert counts["restamped"] == 0
    assert live.latest(pid, "t") == (None, 2_000, 1, 2)
    assert live.latest(pid, "r") == (None, 2_000, 0, 2)
    assert live.latest(pid, "e") == (None, 1_000, 0, 1)

    resolver.release_lease(resolver.LOCK_KEY, run.token)
    again = live.resolve(pid)

    assert again["restamped"] == 1
    assert again["skipped_deleted_end_user"] == 1
    assert live.latest(pid, "r")[0] == live.end_user_id(pid)
    assert live.latest(pid, "t") == (None, 2_000, 1, 2)
    assert live.latest(pid, "e")[0] is None


def test_two_unlocked_restamps_sent_together_write_one_id_at_most_twice(live):
    """With no lease, two restamp statements built from the same read and sent
    at the same moment both see the version read as the latest: the guard
    does not serialise them, which is why the lease exists. The outcome is
    bounded: at most two new versions, both with the same end user, one row
    after FINAL, the span counted once by the Users view, and the per-user
    rollup raised by at most two."""
    pid = live.project()
    live.insert([live.span(pid, "s1", version=1_000)])
    expected = live.end_user_id(pid)
    live.insert_end_user(pid, expected, USER)
    run = live.run()
    resolver.release_lease(resolver.LOCK_KEY, run.token)
    database = live.ch.query("SELECT currentDatabase()").result_rows[0][0]
    sql = resolver._restamp_sql(run.columns)
    rows = [
        {
            "observation_type": "llm",
            "service_name": "svc",
            "trace_id": _trace_id("s1"),
            "id": "s1",
            "k_start_us": START_US,
            "read_version": 1_000,
            "end_user_id": str(expected),
        }
    ]
    barrier = threading.Barrier(2)
    failures = []

    def send():
        client = _open_ch_test_http_client(database=database)
        try:
            now_ns = int(client.query(resolver._CH_NOW_NS_SQL).result_rows[0][0])
            residue = resolver.RESTAMP_VERSION_RESIDUE_NS
            parameters = {
                "p": pid,
                "day": DAY.isoformat(),
                "base": (now_ns // 1_000) * 1_000 + residue,
                "residue": residue,
            }
            external = resolver.external_tables(
                [("_restamp", resolver._RESTAMP_STRUCTURE, rows)]
            )
            barrier.wait(timeout=30)
            client.command(sql, parameters=parameters, external_data=external)
        except Exception as exc:  # noqa: BLE001 - asserted below by class name
            failures.append(type(exc).__name__)
        finally:
            client.close()

    threads = [threading.Thread(target=send) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert failures == []
    end_user_id, _version, deleted, physical = live.latest(pid, "s1")
    assert (end_user_id, deleted) == (expected, 0)
    assert 2 <= physical <= 3
    stamped = live.ch.query(
        "SELECT groupUniqArray(end_user_id) FROM spans"
        " WHERE project_id = {p:UUID} AND id = 's1' AND end_user_id IS NOT NULL",
        parameters={"p": pid},
    ).result_rows[0][0]
    assert list(stamped) == [expected]
    final_rows = live.ch.query(
        "SELECT count() FROM spans FINAL WHERE project_id = {p:UUID} AND id = 's1'",
        parameters={"p": pid},
    ).result_rows[0][0]
    assert final_rows == 1
    [user] = live.users_view(pid)
    assert str(user["end_user_id"]) == str(expected)
    assert user["num_traces"] == 1
    rollup = live.ch.query(
        "SELECT countMerge(span_count) FROM span_user_rollup"
        " WHERE project_id = {p:UUID} AND end_user_id = {e:UUID}",
        parameters={"p": pid, "e": str(expected)},
    ).result_rows[0][0]
    assert 1 <= rollup <= 2


def test_a_redacting_project_shows_the_token_user_in_the_users_view(redacting):
    """Done when: a collector span of a redacting observe project, with a raw
    email as its user and no end user, is resolved by a scheduled pass. The
    Users view then lists one user whose label is the keyed token, with the
    id derived from it, and counts the span; the raw email is in no
    end_users row."""
    live = redacting
    pid = live.project()
    live.insert([live.span(pid, "s1", version=1_000, user=EMAIL)])

    result = resolver.run_pass()

    token = _id_token(pid, EMAIL)
    expected = deterministic_end_user_id(uuid.UUID(pid), ORG, token, None)
    assert result["parity_ok"] == 1
    assert result["restamped"] == 1
    assert live.latest(pid, "s1")[0] == expected
    [user] = live.users_view(pid)
    assert user["user_id"] == token
    assert str(user["end_user_id"]) == str(expected)
    assert user["num_traces"] == 1
    labels = live.ch.query(
        "SELECT user_id FROM end_users WHERE project_id = {p:UUID}",
        parameters={"p": pid},
    ).result_rows
    assert labels == [(token,)]
    assert EMAIL not in json.dumps(labels)


def test_a_project_that_stopped_redacting_gets_no_end_user_and_no_span_version(
    live, monkeypatch
):
    """The span arrived while its project redacted, so the collector left it
    with no end user; redaction is off by the time the scheduled pass runs.
    The pass derives nothing for it: no end_users row, raw or tokenised, no
    new span version, and no pending entry."""
    pid = live.project()
    live.insert([live.span(pid, "s1", version=1_000, user=EMAIL)])
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: False)

    result = resolver.run_pass()

    assert result["skipped_not_redacting_now"] == 1
    assert result.get("restamped", 0) == 0
    assert live.latest(pid, "s1") == (None, 1_000, 0, 1)
    end_users = live.ch.query(
        "SELECT count() FROM end_users WHERE project_id = {p:UUID}",
        parameters={"p": pid},
    ).result_rows
    assert end_users == [(0,)]
    assert pid not in (cache.get(resolver.PENDING_KEY) or {})


def test_a_revert_after_a_merge_rebuilds_the_null_and_spares_native_stamps(live):
    """Once a merge has dropped the version before the restamp, the revert
    still restores a latest version with no end user, copied from the
    stamped row. Two native stamped spans with versions inside the range stay
    untouched: one with another sub-microsecond residue, and one with the
    reserved residue whose version is below its own arrival."""
    pid = live.project()
    native = uuid.uuid4()
    live.insert([live.span(pid, "a", version=1_000)])
    restamped = live.resolve(pid)
    ledger = restamped["ledger"][0]
    low = ledger["version_min"] - 10_000_000
    high = ledger["version_max"] + 10_000_000
    other_residue = ledger["version_min"] + 500
    reserved_residue = ledger["version_min"] + 1_000
    live.insert(
        [
            live.span(pid, "n1", version=other_residue, end_user_id=native),
            live.span(pid, "n2", version=reserved_residue, end_user_id=native),
        ]
    )
    live.merge_spans()
    assert live.latest(pid, "a")[3] == 1

    reverted = live.revert(pid, low, high)

    assert reverted["revert_selected"] == reverted["reverted"] == 1
    end_user_id, version, deleted, _rows = live.latest(pid, "a")
    assert (end_user_id, deleted) == (None, 0)
    assert version % 1_000 == resolver.RESTAMP_VERSION_RESIDUE_NS
    assert live.latest(pid, "n1")[:2] == (native, other_residue)
    assert live.latest(pid, "n2")[:2] == (native, reserved_residue)

    again = live.resolve(pid)
    assert again["restamped"] == 1
    assert live.latest(pid, "a")[0] == live.end_user_id(pid)


def test_retire_takes_only_resolver_rows_and_a_retired_id_is_never_stamped(live):
    pid = live.project()
    python_user = "python-path-user"
    python_id = live.end_user_id(pid, python_user)
    live.insert_end_user(pid, python_id, python_user)
    live.insert(
        [
            live.span(pid, "r", version=1_000),
            live.span(pid, "p", version=1_000, user=python_user),
        ]
    )
    restamped = live.resolve(pid)
    assert restamped["restamped"] == 2
    resolver_id = live.end_user_id(pid)
    _user, first_seen, version, _deleted = live.end_user(pid, resolver_id)
    assert first_seen - version == 1
    versions = [entry["version_min"] for entry in restamped["ledger"]]
    versions += [entry["version_max"] for entry in restamped["ledger"]]
    low, high = min(versions) - 1_000, max(versions) + 1_000
    live.merge_spans()

    retired = live.revert(pid, low, high, retire=True)

    assert retired["reverted"] == 2
    assert retired["retire_expected"] == retired["retired"] == 1
    assert live.end_user(pid, resolver_id)[3] == 1
    assert live.end_user(pid, python_id)[3] == 0

    again = live.resolve(pid)
    assert again["skipped_deleted_end_user"] == 1
    assert again["restamped"] == 1
    assert live.latest(pid, "r")[0] is None
    assert live.latest(pid, "p")[0] == python_id


def test_gauge_stage_one_reads_the_latest_version_outside_its_slice(live):
    """A key whose NULL version arrived in the slice but whose stamped
    version arrived later is not a candidate; a key that is still NULL is."""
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
    arrived_us = live.arrived_us(pid, "l")
    run = live.run()

    rows = run.query(
        resolver._GAUGE_CANDIDATES_SQL,
        {
            "p": pid,
            "day": DAY.isoformat(),
            "lo": arrived_us - 1_000_000,
            "hi": arrived_us + 1_000_000,
        },
        gauge=True,
    )

    assert rows[0][0] == 1


def test_first_seen_never_comes_from_a_zero_or_future_start(live):
    pid = live.project()
    future = datetime.now(UTC) + timedelta(days=2)
    zero = datetime(1970, 1, 1, tzinfo=UTC)
    live.insert(
        [
            live.span(pid, "f", version=1_000, user="future-user", start=future),
            live.span(pid, "z", version=1_000, user="zero-user", start=zero),
        ]
    )

    result = live.resolve(pid)

    assert result["restamped"] == 2
    assert result["start_time_out_of_range"] == 2
    now_us = live.ch.query("SELECT toUnixTimestamp64Micro(now64(6))").result_rows
    for span_id, user in (("f", "future-user"), ("z", "zero-user")):
        end_user_id = live.end_user_id(pid, user)
        _user, first_seen, version, _deleted = live.end_user(pid, end_user_id)
        assert first_seen == live.arrived_us(pid, span_id)
        assert version == first_seen - 1
        assert first_seen <= now_us[0][0]

    future_id = live.end_user_id(pid, "future-user")
    live.ch.command(
        "INSERT INTO end_users (project_id, end_user_id, organization_id,"
        " user_id, user_id_type, user_id_hash, metadata, first_seen, version,"
        " is_deleted)"
        " SELECT project_id, end_user_id, organization_id,"
        " user_id, user_id_type, user_id_hash, metadata, first_seen,"
        " now64(6, 'UTC'), 1 FROM end_users FINAL"
        " WHERE project_id = {p:UUID} AND end_user_id = {e:UUID}",
        parameters={"p": pid, "e": str(future_id)},
    )
    assert live.end_user(pid, future_id)[3] == 1


def test_a_deleted_end_user_gets_no_span_version_and_no_new_row(live):
    pid = live.project()
    end_user_id = live.end_user_id(pid)
    live.insert_end_user(pid, end_user_id, USER, deleted=1)
    live.insert([live.span(pid, "s1", version=1_000)])

    result = live.resolve(pid)

    assert result["skipped_deleted_end_user"] == 1
    assert result.get("restamped", 0) == 0
    assert live.latest(pid, "s1")[:1] == (None,)
    assert live.latest(pid, "s1")[3] == 1
    assert live.end_user(pid, end_user_id)[3] == 1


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

    result = live.resolve(pid)

    assert result["skipped_simulated_trace"] == 2
    assert result["skipped_stamp_mismatch"] == 1
    assert result.get("restamped", 0) == 0
    for span_id in ("u1", "u2", "x"):
        assert live.latest(pid, span_id)[0] is None


def test_project_discovery_prunes_on_the_arrival_index(live):
    pid = live.project()
    live.insert([live.span(pid, "s1", version=1_000)])

    rows = live.ch.query(
        "EXPLAIN indexes = 1 " + resolver._STEP_A_SQL,
        parameters={"lo": START_US, "hi": START_US + 3_600_000_000},
    ).result_rows

    assert "auto_minmax_index_created_at" in "\n".join(str(row[0]) for row in rows)
