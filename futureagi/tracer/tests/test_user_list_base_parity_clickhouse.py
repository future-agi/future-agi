# ruff: noqa: F811 -- shared isolated ClickHouse/Postgres fixtures
"""Actual old/new Users entry points on replacement/remap-aware synthetic data.

Static pins below assert fixture assumptions only; BL01-Q live qualification and
M16 performance remain integration gates. No production authority is installed.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from tracer.models.derived_metric import MetricProjectRefresh
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.clickhouse.v2.query_builders.user_list import (
    UserListQueryBuilderV2,
)
from tracer.services.derived_metrics.base_list_current_clickhouse import freeze_changes
from tracer.services.derived_metrics.publication import committed_rows_select
from tracer.services.derived_metrics.storage import LIST_USER_ACTIVITY
from tracer.tests._base_list_parity import (
    ApplicationQueries,
    filters,
    parity_hashes,
    source_row,
)
from tracer.tests.test_base_list_current_publication_clickhouse import (  # noqa: F401
    authority,
    current_writer,
    live_writer,
    metric_ch,
    publication_store,
    publish_current,
)
from tracer.tests.test_derived_metric_clickhouse import SCHEMA
from tracer.tests.test_user_list_base_statements import (
    old_user_builder,
    user_fixture_pin,
)

START = datetime(2026, 10, 1, 12, tzinfo=UTC)
END = START + timedelta(days=30)
USERS = [UUID(int=value) for value in range(101, 110)]
SESSIONS = [UUID(int=value) for value in range(201, 205)]


def query(client, statement):
    sql, params = statement
    rows, columns = client.execute(
        sql,
        params,
        with_column_types=True,
        settings={
            "max_threads": 1,
            "max_memory_usage": 512 * 1024 * 1024,
            "max_block_size": 500,
            "max_joined_block_size_rows": 500,
            "use_query_cache": 0,
        },
    )
    return [dict(zip((name for name, _ in columns), row, strict=True)) for row in rows]


@pytest.fixture
def user_facts(current_writer, settings):
    settings.METRICS_ENABLED = 1
    writer = current_writer
    client = writer.store.client
    client.execute(split_statements((SCHEMA / "017_end_users.sql").read_text())[0])
    for index, user in enumerate(USERS):
        client.execute(
            "INSERT INTO end_users (project_id, organization_id, end_user_id, user_id, first_seen, version, is_deleted) VALUES",
            [
                (
                    writer.lease.project_id,
                    writer.org_id,
                    user,
                    "" if index == 6 else f"synthetic-user-{index}",
                    START,
                    START,
                    int(index == 4),
                )
            ],
        )
    # Merge user aliases and session aliases using the real survivor map rule.
    client.execute(
        "INSERT INTO end_user_id_remap (old_id, new_id) VALUES", [(USERS[0], USERS[1])]
    )
    client.execute(
        "INSERT INTO trace_session_id_remap (old_id, new_id) VALUES",
        [(SESSIONS[0], SESSIONS[1])],
    )
    keys = set()

    def row(span, user, at, **payload):
        trace = payload.pop("trace", span)
        session = payload.pop("session", SESSIONS[0])
        source_row(
            writer,
            span=span,
            trace=trace,
            session=session,
            at=at,
            end_user_id=user,
            cost=0.125,
            total_tokens=8,
            prompt_tokens=5,
            completion_tokens=3,
            **payload,
        )
        keys.add((trace, span))

    row(
        "first", USERS[0], START, trace="shared", end_time=START + timedelta(seconds=10)
    )
    row(
        "child",
        USERS[1],
        START + timedelta(seconds=1),
        trace="shared",
        session=SESSIONS[1],
        parent_span_id="first",
        attrs_string={"b": "2", "a": "1"},
    )
    row("late", USERS[1], START + timedelta(days=2), session=SESSIONS[2])
    row("null-a", USERS[2], START + timedelta(days=3), end_time=None)
    row("null-b", USERS[3], START + timedelta(days=3), end_time=None)
    row("deleted-user", USERS[4], START + timedelta(days=4))
    row("empty-label", USERS[6], START + timedelta(days=4))
    row("not-curated", uuid4(), START + timedelta(days=5))
    row("foreign-project", USERS[0], START, project_id=uuid4())
    row("moved", USERS[7], START + timedelta(minutes=1), version=1)
    row("moved", USERS[8], START + timedelta(minutes=2), version=2)
    row("deleted", USERS[7], START + timedelta(minutes=3), version=1)
    row("deleted", USERS[7], START + timedelta(minutes=3), version=2, is_deleted=1)
    row("upper-bound", USERS[7], END)
    # A correction within the physical hour moves a row outside a partial window.
    row("time-corrected", USERS[7], START + timedelta(minutes=5), version=1)
    row("time-corrected", USERS[7], START + timedelta(minutes=55), version=2)
    head = publish_current(writer, sorted(keys), as_of=END + timedelta(days=1))
    return writer, head


def builders(writer, **kwargs):
    options = {
        "organization_id": str(writer.org_id),
        "project_id": str(writer.lease.project_id),
        "filters": filters(START, END),
        "limit": 2,
        "offset": 0,
        **kwargs,
    }
    return old_user_builder()(**options), UserListQueryBuilderV2(**options)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("offset", [0, 2, 4, 100])
def test_old_new_numbered_rows_counts_and_hashes(user_facts, offset):
    writer, _ = user_facts
    old, new = builders(writer, offset=offset)
    with user_fixture_pin(writer, authority) as read:
        new.bind_current_facts(read)
        a = query(writer.store.client, old.build_candidate_page_query())
        b = query(writer.store.client, old.build_candidate_page_query())
        c = query(writer.store.client, new.build_candidate_page_query())
        assert parity_hashes(a) == parity_hashes(b) == parity_hashes(c)
        assert a == c
        assert old.format_rows(a) == new.format_rows(c)


@pytest.mark.django_db(transaction=True)
def test_cursor_walk_through_null_activity_and_uuid_ties(user_facts):
    writer, _ = user_facts
    old, new = builders(writer, limit=2)
    before = None
    all_ids = []
    with user_fixture_pin(writer, authority) as read:
        new.bind_current_facts(read)
        for _ in range(20):
            a = query(
                writer.store.client,
                old.build_candidate_page_query(cursor_mode=True, cursor_before=before),
            )
            b = query(
                writer.store.client,
                new.build_candidate_page_query(cursor_mode=True, cursor_before=before),
            )
            assert a == b
            if not a:
                break
            # One public row plus one sentinel; never publish the sentinel twice.
            row = a[0]
            all_ids.append(row["end_user_id"])
            before = row["last_active"], str(row["end_user_id"])
        else:
            pytest.fail("cursor failed to exhaust")
    assert all_ids[-2:] == [USERS[3], USERS[2]]
    assert len(all_ids) == len(set(all_ids))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "start,end",
    [
        (START, START + timedelta(minutes=30)),
        (START + timedelta(microseconds=1), END),
        (START, END + timedelta(microseconds=1)),
    ],
)
def test_half_open_window_after_replacement_collapse(user_facts, start, end):
    writer, _ = user_facts
    old, new = builders(writer, limit=25, filters=filters(start, end))
    with user_fixture_pin(writer, authority) as read:
        new.bind_current_facts(read)
        assert query(writer.store.client, old.build_candidate_page_query()) == query(
            writer.store.client, new.build_candidate_page_query()
        )


@pytest.mark.django_db(transaction=True)
def test_first_active_filter_compares_the_zoned_instant(user_facts):
    # Every fixture user's first_seen (activated_at) is START, 12:00 UTC.
    writer, _ = user_facts

    def users_first_active_after(value):
        first_active = {
            "column_id": "activated_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "greater_than",
                "filter_value": value,
            },
        }
        _old, new = builders(
            writer, limit=25, filters=[*filters(START, END), first_active]
        )
        with user_fixture_pin(writer, authority) as read:
            new.bind_current_facts(read)
            rows = query(writer.store.client, new.build_candidate_page_query())
        return {row["end_user_id"] for row in rows}

    # 17:20 +05:30 is 11:50 UTC, before START; naive 17:20 is UTC, after it.
    assert USERS[2] in users_first_active_after("2026-10-01T17:20:00+05:30")
    assert users_first_active_after("2026-10-01T17:20:00") == set()


@pytest.mark.django_db(transaction=True)
def test_user_key_moves_retractions_remap_only_and_compaction(user_facts):
    writer, first = user_facts
    source_row(
        writer,
        span="late",
        trace="late",
        session=SESSIONS[2],
        at=START + timedelta(days=2),
        end_user_id=USERS[8],
        version=3,
    )
    second = publish_current(writer, [("late", "late")], as_of=END + timedelta(days=1))
    sql, params = committed_rows_select(
        LIST_USER_ACTIVITY,
        second,
        org_id=writer.org_id,
        project_id=writer.lease.project_id,
    )
    rows = writer.store.execute(
        f"SELECT canonical_user_id, is_deleted FROM ({sql}) WHERE span_id = 'late' ORDER BY canonical_user_id",
        params,
    )
    assert rows == [(str(USERS[0]), 1), (str(USERS[8]), 0)]
    # Both sides must be written by THIS publication, not a stale live old-user
    # row plus a new-user insertion from another attempt/generation.
    assert writer.store.execute(
        f"SELECT canonical_user_id, is_deleted, generation, attempt_id FROM ({sql}) "
        "WHERE span_id = 'late' ORDER BY canonical_user_id",
        params,
    ) == [
        (str(USERS[0]), 1, second.generation, second.published_by_id),
        (str(USERS[8]), 0, second.generation, second.published_by_id),
    ]
    client = writer.store.client
    client.execute(
        "INSERT INTO end_user_id_remap (old_id,new_id) VALUES", [(USERS[2], USERS[3])]
    )
    third = publish_current(
        writer,
        [("null-a", "null-a"), ("null-b", "null-b")],
        as_of=END + timedelta(days=1),
    )
    assert third.id != second.id != first.id
    remapped_sql, remapped_params = committed_rows_select(
        LIST_USER_ACTIVITY,
        third,
        org_id=writer.org_id,
        project_id=writer.lease.project_id,
    )
    # A remap-only move uses the same old-key/new-key publication contract.
    # The canonical survivor is the smaller UUID, even when it is the old_id.
    assert writer.store.execute(
        f"SELECT canonical_user_id, is_deleted, generation, attempt_id FROM ({remapped_sql}) "
        "WHERE span_id = 'null-b' ORDER BY canonical_user_id",
        remapped_params,
    ) == [
        (str(USERS[2]), 0, third.generation, third.published_by_id),
        (str(USERS[3]), 1, third.generation, third.published_by_id),
    ]
    # Native and current fold the remap identically; no insert-only user state.
    old, new = builders(writer, limit=25)
    with user_fixture_pin(writer, authority) as read:
        new.bind_current_facts(read)
        assert query(client, old.build_candidate_page_query()) == query(
            client, new.build_candidate_page_query()
        )
    before = query(
        client,
        committed_rows_select(
            LIST_USER_ACTIVITY,
            third,
            org_id=writer.org_id,
            project_id=writer.lease.project_id,
        ),
    )
    compacted = writer.compact()
    after = query(
        client,
        committed_rows_select(
            LIST_USER_ACTIVITY,
            compacted,
            org_id=writer.org_id,
            project_id=writer.lease.project_id,
        ),
    )

    def payload(rows):
        return sorted(
            (
                str(row["canonical_user_id"]),
                row["span_id"],
                row["is_deleted"],
                row["cost"],
            )
            for row in rows
        )

    assert payload(before) == payload(after)


@pytest.mark.django_db(transaction=True)
def test_equal_version_ambiguity_never_publishes_activity(user_facts):
    writer, head = user_facts
    writer.store.client.execute("SYSTEM STOP MERGES spans")
    source_row(
        writer,
        span="tie",
        trace="tie",
        session=SESSIONS[0],
        at=START,
        end_user_id=USERS[0],
        version=5,
    )
    source_row(
        writer,
        span="tie",
        trace="tie",
        session=SESSIONS[0],
        at=START,
        end_user_id=USERS[8],
        version=5,
    )
    # Disable merges only on this test's isolated source, preserving both tie rows.
    # Native argMax can choose either; no fabricated stable tie-break is allowed.
    attempt = writer.begin(ceilings={"as_of": END})
    assert not freeze_changes(writer, attempt, head, keys=[("tie", "tie")], as_of=END)
    assert not attempt.batches.exists()
    assert (
        MetricProjectRefresh.for_project(writer.lease.project_id).head_manifest_id
        == head.id
    )


@pytest.mark.django_db(transaction=True)
def test_real_manager_numbered_and_cursor_parity_with_exact_session_counts(
    user_facts, monkeypatch
):
    from tracer.services import users_list_manager as module

    writer, _ = user_facts
    api = ApplicationQueries(writer.store.client)
    monkeypatch.setattr(module, "V2AnalyticsQueryService", lambda: api)
    kwargs = {
        "organization_id": str(writer.org_id),
        "project_id": str(writer.lease.project_id),
        "allowed_project_ids": [str(writer.lease.project_id)],
        "filters": filters(START, END),
        "requested_columns": ["num_sessions"],
    }
    with monkeypatch.context() as historical:
        historical.setattr(module, "UserListQueryBuilderV2", old_user_builder())
        old_manager = module.UsersListManager(**kwargs)
        a = old_manager.list_payload(page_size=25, current_page=0)
        cursor_a = module.UsersListManager(**kwargs).list_cursor_payload(
            page_size=2, page_wall=False
        )
    with user_fixture_pin(writer, authority) as read:
        current = module.UsersListManager(**kwargs)
        current.bind_current_facts(read)
        api.statements.clear()
        b = current.list_payload(page_size=25, current_page=0)
        assert a == b
        assert any("list_current_user_activity" in sql for sql in api.statements)
        assert any("trace_session_id_remap" in sql for sql in api.statements)
        canonical = next(
            row for row in b["table"] if row["end_user_id"] == str(USERS[0])
        )
        assert canonical["num_sessions"] == 2
        cursor_b = module.UsersListManager(**kwargs)
        cursor_b.bind_current_facts(read)
        result = cursor_b.list_cursor_payload(page_size=2, page_wall=False)
        assert cursor_a == result


@pytest.mark.django_db(transaction=True)
def test_user_id_hash_filter_matches_on_sorted_and_cursor_paths(
    user_facts, monkeypatch
):
    from tracer.services import users_list_manager as module

    writer, _ = user_facts
    client = writer.store.client
    # Every fixture user stores the empty hash; give one surviving user a hash.
    hashed = USERS[2]
    client.execute(
        "INSERT INTO end_users (project_id, organization_id, end_user_id, user_id, user_id_hash, first_seen, version, is_deleted) VALUES",
        [
            (
                writer.lease.project_id,
                writer.org_id,
                hashed,
                "synthetic-user-2",
                "hash-2",
                START,
                START + timedelta(seconds=1),
                0,
            )
        ],
    )
    api = ApplicationQueries(client)
    monkeypatch.setattr(module, "V2AnalyticsQueryService", lambda: api)
    kwargs = {
        "organization_id": str(writer.org_id),
        "project_id": str(writer.lease.project_id),
        "allowed_project_ids": [str(writer.lease.project_id)],
        "requested_columns": ["num_sessions"],
    }

    def hash_filter(op, value=None):
        config = {"filter_type": "text", "filter_op": op, "col_type": "SYSTEM_METRIC"}
        if value is not None:
            config["filter_value"] = value
        return filters(START, END) + [
            {"column_id": "user_id_hash", "filter_config": config}
        ]

    def numbered(user_filters, sort_column="total_cost", direction="desc"):
        payload = module.UsersListManager(
            **kwargs,
            filters=user_filters,
            sort_params=[{"column_id": sort_column, "direction": direction}],
        ).list_payload(page_size=25, current_page=0)
        return payload, {row["end_user_id"] for row in payload["table"]}

    def cursor(user_filters):
        read = module.UsersListManager(
            **kwargs, filters=user_filters
        ).list_cursor_payload(page_size=25, page_wall=False)
        assert not read.has_more
        return {row["end_user_id"] for row in read.payload["table"]}

    _, everyone = numbered(filters(START, END))
    assert str(hashed) in everyone
    no_hash = everyone - {str(hashed)}
    assert no_hash
    # Users with no hash sort last in both directions, like other NULL columns.
    for direction in ("asc", "desc"):
        payload, _ = numbered(filters(START, END), "user_id_hash", direction)
        assert payload["table"][0]["end_user_id"] == str(hashed), direction

    payload, ids = numbered(hash_filter("is_null"))
    assert ids == no_hash
    assert payload["total_count"] == len(no_hash)
    assert all(row["user_id_hash"] is None for row in payload["table"])
    assert numbered(hash_filter("is_not_null"))[1] == {str(hashed)}
    assert numbered(hash_filter("not_equals", "hash-2"))[1] == set()
    assert numbered(hash_filter("not_in", ["hash-2"]))[1] == set()
    assert numbered(hash_filter("equals", ""))[1] == set()

    for op, value in (
        ("is_null", None),
        ("is_not_null", None),
        ("not_equals", "hash-2"),
        ("not_in", ["hash-2"]),
        ("equals", ""),
    ):
        user_filters = hash_filter(op, value)
        assert numbered(user_filters)[1] == cursor(user_filters), op


@pytest.mark.django_db(transaction=True)
def test_authenticated_users_http_parity_and_exact_failure(
    user_facts, monkeypatch, auth_client
):
    import json

    from tracer.services import users_list_manager as module
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
    from tracer.views import trace as views

    writer, _ = user_facts
    api = ApplicationQueries(writer.store.client)
    monkeypatch.setattr(module, "V2AnalyticsQueryService", lambda: api)
    params = {
        "project_id": str(writer.lease.project_id),
        "filters": json.dumps(filters(START, END)),
        "requested_columns": json.dumps(["num_sessions"]),
        "page_size": 25,
    }
    with monkeypatch.context() as historical:
        historical.setattr(module, "UserListQueryBuilderV2", old_user_builder())
        before = auth_client.get("/tracer/users/", params)
        repeated = auth_client.get("/tracer/users/", params)
    assert before.status_code == repeated.status_code == 200
    assert before.json() == repeated.json()
    with user_fixture_pin(writer, authority) as read:

        def manager(**kwargs):
            result = module.UsersListManager(**kwargs)
            result.bind_current_facts(read)
            return result

        monkeypatch.setattr(views, "UsersListManager", manager)
        # The route's static request-column parser remains unchanged.
        after = auth_client.get("/tracer/users/", params)
        assert after.status_code == 200
        assert after.json() == before.json()
        assert parity_hashes(after.json()) == parity_hashes(before.json())
        execute = api.execute_ch_query

        def timeout_count(sql, params, **kwargs):
            if "count() OVER() AS total_count" in sql:
                raise ReadDeadlineExceeded("synthetic-private-count-timeout")
            return execute(sql, params, **kwargs)

        monkeypatch.setattr(api, "execute_ch_query", timeout_count)
        failed = auth_client.get("/tracer/users/", params)
        assert failed.status_code == 503
        assert b"synthetic-private-count-timeout" not in failed.content
        assert "table" not in failed.json().get("result", {})


@pytest.fixture
def native_user_facts(request, monkeypatch):
    # Never substitute the embedded engine for the deployment compatibility matrix.
    monkeypatch.delenv("DERIVED_METRIC_TEST_CHDB", raising=False)
    return request.getfixturevalue("user_facts")


@pytest.mark.django_db(transaction=True)
def test_users_eval_join_legacy_string_trace_id(
    native_user_facts, settings, record_property
):
    check_eval_trace_key(
        native_user_facts, settings, "tracer_eval_logger", "String", record_property
    )


@pytest.mark.django_db(transaction=True)
def test_users_eval_join_legacy_nullable_string_trace_id(
    native_user_facts, settings, record_property
):
    check_eval_trace_key(
        native_user_facts,
        settings,
        "tracer_eval_logger",
        "Nullable(String)",
        record_property,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("key_type", ["Nullable(UUID)", "UUID"])
def test_users_eval_join_legacy_uuid_trace_id_control(
    native_user_facts, settings, key_type, record_property
):
    check_eval_trace_key(
        native_user_facts, settings, "tracer_eval_logger", key_type, record_property
    )


@pytest.mark.django_db(transaction=True)
def test_users_eval_join_v2_uuid_trace_id_control(
    native_user_facts, settings, record_property
):
    check_eval_trace_key(
        native_user_facts,
        settings,
        "tracer_eval_logger_v2",
        "Nullable(UUID)",
        record_property,
    )


def check_eval_trace_key(native_user_facts, settings, table, key_type, record_property):
    from tracer.services.clickhouse.schema import (
        CDC_EVAL_LOGGER,
        _to_single_node_engine,
    )
    from tracer.services.users_list_manager import UsersListManager

    writer, _ = native_user_facts
    client = writer.store.client
    settings.CH25_EVAL_LOGGER_TABLE = table
    version = client.execute("SELECT version()")[0][0]
    assert version.startswith("25.3.")
    record_property("server_version", version)
    legacy = table == "tracer_eval_logger"
    if legacy:
        ddl = _to_single_node_engine(CDC_EVAL_LOGGER)
        client.execute(ddl.replace("trace_id Nullable(UUID)", f"trace_id {key_type}"))
    types = dict(
        client.execute(
            "SELECT table, type FROM system.columns WHERE database = currentDatabase() "
            "AND table IN ('spans', %(table)s) AND name = 'trace_id'",
            {"table": table},
        )
    )
    assert types == {"spans": "String", table: key_type}
    record_property("trace_keys", str(types))

    project, other = writer.lease.project_id, UUID(int=901)
    config, other_config = UUID(int=801), UUID(int=802)
    common, edge, unmatched, other_user = USERS[2], USERS[3], USERS[5], UUID(int=903)
    client.execute(
        "INSERT INTO end_users (project_id, organization_id, end_user_id, user_id, first_seen, version) VALUES",
        [(other, writer.org_id, other_user, "other", START, START)],
    )
    first, second, upper = (str(UUID(int=i)) for i in (0xFFA, 0xFFB, 0xFFC))
    text = "String" in key_type
    edge_trace = "opaque-A" if text else upper.upper()
    for span, trace, user, pid in [
        ("root", first, common, project),
        ("child", first, common, project),
        ("second", second, common, project),
        ("root", first, other_user, other),
        ("edge", edge_trace, edge, project),
        ("near-miss", "OPAQUE-A" if text else "not-a-uuid", unmatched, project),
        # An empty span key must not join trace-less evals stored as ''.
        ("empty", "", unmatched, project),
    ]:
        source_row(
            writer,
            span=span,
            trace=trace,
            end_user_id=user,
            project_id=pid,
            at=START,
            session=SESSIONS[0],
        )

    # A later tombstone must retract its live predecessor, not just filter itself.
    scores: list[tuple[int, str | None, UUID, int, float, int, int]] = [
        (1, first, config, 1, 0.25, 1, 0),
        (2, second, config, 0, 0.75, 1, 0),
        (3, first, other_config, 0, 0.125, 1, 0),
        (4, "opaque-A" if text else upper, config, 1, 0.875, 1, 0),
        (5, str(UUID(int=0)), config, 0, 9.0, 1, 0),
        (6, first, config, 1, 9.0, 1, 0),
        (6, first, config, 1, 9.0, 2, 1),
    ]
    if text:
        scores.append((7, "opaque-a", config, 0, 9.0, 1, 0))
        # Trace-less eval in scope; joining the empty span would surface unmatched.
        scores.append((9, "", config, 1, 9.0, 1, 0))
    if key_type.startswith("Nullable"):
        scores.append((8, None, config, 0, 9.0, 1, 0))
    meta = "_peerdb_version, _peerdb_is_deleted" if legacy else "_version, is_deleted"
    client.execute(
        f"INSERT INTO {table} (id, trace_id, custom_eval_config_id, output_bool, output_float, {meta}, created_at) VALUES",
        [
            (UUID(int=i), trace, cfg, passed, score, revision, dead, START)
            for i, trace, cfg, passed, score, revision, dead in scores
        ],
    )
    if not text:
        # Multiple unrelated granules make the UUID control's plan and read counters meaningful.
        client.execute(
            f"INSERT INTO {table} (id, trace_id, created_at) SELECT "
            "toUUID(concat('12345678-0000-0000-0000-', leftPad(toString(number), 12, '0'))) AS k, "
            "k, toDateTime('2026-10-01') FROM numbers(32768)"
        )
    projects: dict[str, list[str] | tuple[str, ...]] = {
        str(project): [str(config)],
        str(other): [str(other_config)],
    }
    page_ids = [str(u) for u in (common, edge, unmatched, other_user)]
    builder = UserListQueryBuilderV2(
        organization_id=str(writer.org_id),
        project_ids=list(projects),
        filters=filters(START, END),
    )
    statement = builder.build_eval_query(
        page_ids, allowed_eval_config_ids_by_project=projects
    )
    rows = query(client, statement)
    if not text:
        progress = client.last_query.progress
        record_property("read_rows", progress.rows)
        record_property("read_bytes", progress.bytes)
        sql, params = statement
        plan = client.execute("EXPLAIN indexes=1 " + sql, params)
        record_property("explain", "\n".join(line for (line,) in plan))
    actual = {str(row["end_user_id"]): row for row in rows}
    assert str(unmatched) not in actual  # its '' span must not join the '' eval
    assert {
        u: (r["bool_eval_pass_rate"], r["avg_output_float"]) for u, r in actual.items()
    } == {
        str(common): (50, 0.5),
        str(edge): (100, 0.875),
        str(other_user): (0, 0.125),
    }
    manager = UsersListManager(
        organization_id=str(writer.org_id),
        allowed_project_ids=list(projects),
        requested_columns=["eval_score"],
    )
    page = [{"end_user_id": u} for u in page_ids]
    manager._apply_evals(page, actual)
    assert page[2] == {
        "end_user_id": str(unmatched),
        "bool_eval_pass_rate": None,
        "avg_output_float": None,
    }
    # Nonempty page and valid scoped configs: execute the same join on an empty logger.
    client.execute(f"TRUNCATE TABLE {table}")
    assert query(client, statement) == []


@pytest.mark.django_db
def test_no_eval_read_without_users_or_live_configs(monkeypatch):
    from tracer.services import users_list_manager as module

    monkeypatch.setattr(
        module, "V2AnalyticsQueryService", lambda: pytest.fail("unexpected eval SQL")
    )
    org, project = str(uuid4()), str(uuid4())
    manager = module.UsersListManager(
        organization_id=org,
        allowed_project_ids=[project],
        requested_columns=["eval_score"],
    )
    builder = UserListQueryBuilderV2(organization_id=org, project_id=project)
    assert manager.needs_evals
    assert manager._read_evals([], builder, None) == {}
    assert manager._read_evals([{"end_user_id": str(USERS[2])}], builder, None) == {}
