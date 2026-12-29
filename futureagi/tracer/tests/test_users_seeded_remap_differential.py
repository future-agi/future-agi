"""Seeded Users survivor map against the base statement, on the native engine.

The seeded-map optimization changed the unseeded, witness-free candidate page: the global
``end_user_id_remap`` survivor map became ``eu_remap_seed`` plus the seeded
map, and the statement states ``optimize_move_to_prewhere_if_final = 0``. The
"before" statement is never a monkeypatched helper (which would still render
the seed):

- every shape the pinned 8ddeb72ab0 oracle builder renders runs that builder
  itself, an independent pre-change statement, on the same arguments:
  numbered pages (built directly, and through ``UsersListManager._fetch_rows``
  with its presence probe), instant eval's unpaginated statement, and the
  builder's ``max_rows`` statement, with their hash-order pages;
- the cursor walks (``build_dimension_candidate_query``, with labels, search
  and workspaces), where the oracle cannot stand in, run the head statement
  with those edits reverted (``_users_seeded_remap.base_ref_sql``). That is a
  map-only differential, not an independent base-ref statement. Two pins tie
  the revert to a pre-change statement: the numbered page against the
  8ddeb72ab0 oracle (``test_user_list_base_statements``) and the unfiltered
  cursor page against its dev 4334051f sha256 (``test_users_matching_walk``).
  Nothing pins the label, search or keyset cursor shapes against a
  pre-change statement: for those the control assumes the edit is independent
  of the page shape. The 8ddeb72ab0 oracle's cursor builder cannot stand in,
  because dev legitimately changed that entry point after it, and there is no
  base-ref (4334051f) builder snapshot.

Fixtures reuse the disposable chdb engine of ``test_users_physical_latest_native``
(never a configured service database) and run with the production Users read
settings.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest

from tracer.services.clickhouse.v2.query_builders.user_list import (
    UserListQueryBuilderV2,
)
from tracer.services.users_list_manager import UsersListManager, _page_read_settings
from tracer.tests._users_seeded_remap import (
    base_ref_sql,
    seed_cte_bounds,
    with_nullable_hash,
)
from tracer.tests.test_relational_filter_native import (
    _drop_legacy_ch_spans_mvs,  # noqa: F401 -- suppress service fixtures
    _ensure_test_score_tenant_column,  # noqa: F401
    leaf,
    offline_only,  # noqa: F401
)
from tracer.tests.test_span_physical_identity_latest import (
    OTHER_PROJECT,
    PROJECT,
    START,
    time_filter,
)
from tracer.tests.test_span_physical_identity_latest import engine as engine
from tracer.tests.test_user_list_base_statements import native_dev_user_builder
from tracer.tests.test_users_physical_latest_native import (
    END,
    WINDOW,
    uid,
    users_builder,
)
from tracer.tests.test_users_physical_latest_native import (
    users_engine as users_engine,
)

pytestmark = [pytest.mark.unit, pytest.mark.integration]

# The chain counterexample: CHAIN_Y is an old id of the touched group of the
# curated CHAIN_T, and the new id of an untouched group whose survivor CHAIN_S
# is smaller than CHAIN_T in both UUID halves (so in any UUID order) and in
# string order. CHAIN_T sorts before CHAIN_Y as a string, so it survives its
# group.
CHAIN_S = str(UUID(int=1))
CHAIN_T = str(UUID(int=(1 << 64) + 2))
CHAIN_Y = str(UUID(int=(2 << 64) + 5))
CHAIN_NEW = str(UUID(int=(3 << 64) + 7))
# The first noise old id (4096 = 0x1000); its spans live in a foreign project.
NOISE_USER = "00000000-0000-0000-0000-000000001000"
POPULATION = {
    uid(10),
    uid(20),
    uid(5),
    uid(70),
    uid(60),
    uid(110),
    uid(80),
    CHAIN_T,
}


@pytest.fixture
def remap_engine(users_engine):  # noqa: F811 -- fixture injection
    execute, insert = users_engine
    # Schema 019's table with small granules, so noise and fixture groups span
    # granules and key pruning has granules to skip.
    execute("DROP TABLE end_user_id_remap")
    execute("""CREATE TABLE end_user_id_remap (
        old_id UUID, new_id UUID, version DateTime64(6, 'UTC')
    ) ENGINE=ReplacingMergeTree(version) ORDER BY old_id
      SETTINGS index_granularity = 64""")
    execute("SYSTEM STOP MERGES end_user_id_remap")
    # Noise groups of three that no fixture id or seed touches.
    execute(
        "INSERT INTO end_user_id_remap SELECT "
        "toUUID(concat('00000000-0000-0000-0000-', "
        "leftPad(lower(hex(4096 + number)), 12, '0'))), "
        "toUUID(concat('00000000-0000-0000-0001-', "
        "leftPad(lower(hex(intDiv(number, 3))), 12, '0'))), "
        "toDateTime64('2026-08-08 12:00:00', 6, 'UTC') FROM numbers(3000)"
    )

    def remap(*rows, version=START):
        values, params = [], {"version": version}
        for index, (old, new) in enumerate(rows):
            values.append(f"(%(old{index})s, %(new{index})s, %(version)s)")
            params[f"old{index}"], params[f"new{index}"] = old, new
        execute(f"INSERT INTO end_user_id_remap VALUES {', '.join(values)}", params)

    remap(
        # Sibling old ids and their shared new id.
        (uid(10), uid(40)),
        (uid(50), uid(40)),
        # The survivor uid(5) has no span and a deleted end_users row.
        (uid(5), uid(45)),
        (uid(30), uid(45)),
        # Spans carry only the new id.
        (uid(70), uid(47)),
        # uid(100) moves into uid(20)'s group in a later part (stale mover).
        (uid(20), uid(42)),
        (uid(100), uid(48)),
        # One group across projects.
        (uid(80), uid(46)),
        (uid(120), uid(46)),
        # An identity row.
        (uid(110), uid(110)),
        (CHAIN_T, CHAIN_NEW),
        (CHAIN_Y, CHAIN_NEW),
        (CHAIN_S, CHAIN_Y),
    )
    remap((uid(100), uid(42)), version=START + timedelta(seconds=1))
    for user, label, version, deleted in (
        (uid(5), "user-5", START, 0),
        (uid(5), "user-5", START + timedelta(seconds=1), 1),
        (CHAIN_T, "chain-t", START, 0),
    ):
        execute(
            "INSERT INTO end_users (project_id, organization_id, end_user_id, "
            "user_id, first_seen, version, is_deleted) VALUES (%(project)s, "
            "%(project)s, %(user)s, %(label)s, %(start)s, %(version)s, %(deleted)s)",
            {
                "project": PROJECT,
                "user": user,
                "label": label,
                "start": START,
                "version": version,
                "deleted": deleted,
            },
        )
    for name, user, minute, changes in (
        ("full", uid(10), 50, {}),
        ("sibling", uid(50), 35, {}),
        ("new-id", uid(40), 40, {}),
        ("u20", uid(20), 45, {}),
        ("u30", uid(30), 50, {}),
        ("new-id-only", uid(47), 30, {}),
        ("null-activity", uid(60), None, {}),
        ("mover", uid(100), 41, {}),
        ("identity", uid(110), 42, {}),
        ("cross", uid(80), 43, {}),
        ("cross-other", uid(120), 55, {"project_id": OTHER_PROJECT}),
        ("chain-t", CHAIN_T, 44, {}),
        ("chain-y", CHAIN_Y, 46, {}),
        ("noise-other", NOISE_USER, 30, {"project_id": uid(999)}),
    ):
        end_time = None
        if minute is not None:
            end_time = (START + timedelta(minutes=minute)).isoformat(" ")
        insert(
            id=name,
            trace_id=f"trace-{name}",
            end_user_id=user,
            cost=1,
            end_time=end_time,
            **changes,
        )
    # Every statement below runs under the production Users read settings.
    for setting, value in _page_read_settings(max_result_rows=10_000).items():
        execute(f"SET {setting} = {value!r}")
    return execute


def curated_only_seed_sql(sql):
    """The rejected curated-only seed (design note section 4): no spans arm."""

    _, opening, closing = seed_cte_bounds(sql)
    body = sql[opening + 1 : closing]
    assert body.count("UNION ALL") == 1
    return sql[: opening + 1] + body.split("UNION ALL", 1)[0] + sql[closing:]


def _walk(execute, target, limit, *, base, seeded=True):
    pages, before_time, before_id = [], None, None
    for _ in range(20):
        sql, params = target.build_dimension_candidate_query(
            limit=limit,
            window_start=WINDOW,
            window_end=END,
            before_first_seen=before_time,
            before_end_user_id=before_id,
        )
        assert ("eu_remap_seed AS (" in sql) is seeded
        page = execute(base_ref_sql(sql) if base else sql, params)
        if not page:
            return pages
        pages.append(page)
        before_id = page[-1]["end_user_id"]
        last_active = page[-1]["last_active"]
        before_time = datetime.fromisoformat(last_active) if last_active else None
    pytest.fail("the cursor walk did not finish")


@pytest.mark.parametrize("workspace", [False, True])
def test_seeded_page_resolves_every_remap_shape(remap_engine, workspace):
    execute = remap_engine
    parts = execute(
        "SELECT count() AS parts FROM system.parts WHERE database = currentDatabase() "
        "AND table = 'end_user_id_remap' AND active"
    )
    assert parts[0]["parts"] >= 3
    sql, params = users_builder(workspace=workspace).build_dimension_candidate_query(
        limit=100, window_start=WINDOW, window_end=END
    )
    rows = {row["end_user_id"]: row for row in execute(sql, params)}
    assert set(rows) == POPULATION
    assert {user: row["total_cost"] for user, row in rows.items()} == {
        uid(10): 3,
        uid(20): 2,
        uid(5): 1,
        uid(70): 1,
        uid(60): 1,
        uid(110): 1,
        uid(80): 2 if workspace else 1,
        CHAIN_T: 1,
    }
    # The survivor's own end_users row is deleted: the label is its alias's.
    assert rows[uid(5)]["user_id"] == "user-30"
    assert rows[uid(20)]["user_id"] == "user-20"
    assert rows[uid(60)]["last_active"] is None


@pytest.mark.parametrize("workspace", [False, True])
@pytest.mark.parametrize("search", [None, "user"])
@pytest.mark.parametrize("label", [False, True])
def test_seeded_page_rows_and_cursor_equal_the_base_statement(
    remap_engine, workspace, search, label
):
    execute = remap_engine
    target = users_builder(workspace=workspace, search=search)
    if label:
        target.filters.append(
            leaf(
                "text",
                "in",
                ["user-10", "user-30", "chain-t", "user-60"],
                column="user_id",
                source="SYSTEM_METRIC",
            )
        )
    sql, params = target.build_dimension_candidate_query(
        limit=100, window_start=WINDOW, window_end=END
    )
    assert "eu_remap_seed AS (" in sql
    rows = execute(sql, params)
    assert rows
    # Identical rows: every column, in order.
    assert rows == execute(base_ref_sql(sql), params)
    for limit in (2, 3):
        pages = _walk(execute, target, limit, base=False)
        assert pages == _walk(execute, target, limit, base=True)
        assert [row["end_user_id"] for page in pages for row in page] == [
            row["end_user_id"] for row in rows
        ]


def _bound_pairs(execute, target, *, dimension):
    """Resolve ``target``'s seeded survivor map on the engine, then bind it."""

    if dimension:
        sql, params = target.build_dimension_seeded_remap_pairs_query(
            window_start=WINDOW, window_end=END
        )
    else:
        sql, params = target.build_seeded_remap_pairs_query()
    # One reference to the seed: ClickHouse scans its spans arm once.
    assert sql.count("eu_remap_seed AS (") == 1
    assert sql.count("FROM eu_remap_seed") == 1
    pairs = execute(sql, params)
    assert all(str(row["any_id"]) != str(row["survivor_id"]) for row in pairs)
    if dimension:
        assert target.bind_dimension_seeded_remap_pairs(
            pairs, window_start=WINDOW, window_end=END
        )
    else:
        assert target.bind_seeded_remap_pairs(pairs)
    return {str(row["any_id"]): str(row["survivor_id"]) for row in pairs}


@pytest.mark.parametrize("workspace", [False, True])
@pytest.mark.parametrize("search", [None, "user"])
@pytest.mark.parametrize("label", [False, True])
def test_bound_pairs_page_and_cursor_equal_the_seeded_page(
    remap_engine, workspace, search, label
):
    execute = remap_engine
    seeded = users_builder(workspace=workspace, search=search)
    bound = users_builder(workspace=workspace, search=search)
    if label:
        for target in (seeded, bound):
            target.filters.append(
                leaf(
                    "text",
                    "in",
                    ["user-10", "user-30", "chain-t", "user-60"],
                    column="user_id",
                    source="SYSTEM_METRIC",
                )
            )
    pairs = _bound_pairs(execute, bound, dimension=True)
    # Not vacuous: siblings, new ids and the chain fold into other survivors.
    assert pairs[uid(50)] == uid(10) and pairs[uid(40)] == uid(10)
    assert pairs[CHAIN_Y] == CHAIN_S
    # Identity rows and unfolded ids are what a missed probe resolves to.
    assert uid(110) not in pairs and uid(10) not in pairs
    sql, params = bound.build_dimension_candidate_query(
        limit=100, window_start=WINDOW, window_end=END
    )
    assert "eu_remap_seed" not in sql and "end_user_id_remap" not in sql
    seeded_sql, seeded_params = seeded.build_dimension_candidate_query(
        limit=100, window_start=WINDOW, window_end=END
    )
    rows = execute(sql, params)
    assert rows
    # Identical rows: every column, in order.
    assert rows == execute(seeded_sql, seeded_params)
    for limit in (2, 3):
        assert _walk(execute, bound, limit, base=False, seeded=False) == _walk(
            execute, seeded, limit, base=False
        )


@pytest.mark.parametrize("pagination", [{}, {"max_rows": 4}, {"limit": 3, "offset": 3}])
@pytest.mark.parametrize("empty_remap", [False, True])
def test_bound_pairs_statement_equals_the_seeded_statement(
    remap_engine, pagination, empty_remap
):
    execute = remap_engine
    if empty_remap:
        # Nothing to fold: the page binds the typed empty map.
        execute("TRUNCATE TABLE end_user_id_remap")
    options = {
        "organization_id": PROJECT,
        "project_ids": [PROJECT],
        "search": None,
        "filters": [time_filter(WINDOW, END)],
        **pagination,
    }
    seeded_sql, seeded_params = UserListQueryBuilderV2(
        **options
    ).build_candidate_page_query()
    bound = UserListQueryBuilderV2(**options)
    pairs = _bound_pairs(execute, bound, dimension=False)
    assert bool(pairs) is not empty_remap
    sql, params = bound.build_candidate_page_query()
    assert "eu_remap_seed" not in sql and "end_user_id_remap" not in sql
    assert ("seeded_remap_any_ids" in params) is not empty_remap
    rows = execute(sql, params)
    assert rows
    assert rows == execute(seeded_sql, seeded_params)


def test_a_curated_only_seed_would_count_the_chain_span(remap_engine):
    execute = remap_engine
    sql, params = users_builder().build_dimension_candidate_query(
        limit=100, window_start=WINDOW, window_end=END
    )
    exact = {row["end_user_id"]: row["total_cost"] for row in execute(sql, params)}
    curated_only = {
        row["end_user_id"]: row["total_cost"]
        for row in execute(curated_only_seed_sql(sql), params)
    }
    # The global map resolves CHAIN_Y to CHAIN_S, who is not a user; a seed
    # without the spans arm leaves CHAIN_Y's second group untouched and counts
    # the span for CHAIN_T. Only CHAIN_T diverges.
    assert exact[CHAIN_T] == 1
    assert curated_only[CHAIN_T] == 2
    exact.pop(CHAIN_T)
    curated_only.pop(CHAIN_T)
    assert curated_only == exact


@pytest.mark.parametrize("workspace", [False, True])
@pytest.mark.parametrize("include_num_sessions", [False, True])
def test_numbered_pages_and_total_count_equal_the_pinned_oracle(
    remap_engine, workspace, include_num_sessions
):
    execute = remap_engine
    oracle = native_dev_user_builder()
    scope = (
        {"project_ids": [PROJECT, OTHER_PROJECT]}
        if workspace
        else {"project_id": PROJECT}
    )
    rows = []
    for offset in range(0, 12, 3):
        options = {
            "organization_id": PROJECT,
            **scope,
            "filters": [time_filter(WINDOW, END)],
            "limit": 3,
            "offset": offset,
            "include_num_sessions": include_num_sessions,
        }
        new = UserListQueryBuilderV2(**options)
        # Without candidate ids the builder never embeds the session count, so
        # this branch is the same statement either way.
        assert not new.include_num_sessions
        sql, params = new.build_candidate_page_query()
        oracle_sql, oracle_params = oracle(**options).build_candidate_page_query()
        assert "eu_remap_seed AS (" in sql
        assert "eu_remap_seed" not in oracle_sql
        assert params == oracle_params
        page = execute(sql, params)
        # The head reads an empty hash as NULL; give the oracle the same projection.
        assert page == execute(with_nullable_hash(oracle_sql), oracle_params)
        rows.extend(page)
    assert {row["end_user_id"] for row in rows} == POPULATION
    assert {row["total_count"] for row in rows} == {len(POPULATION)}


@pytest.mark.parametrize("max_rows", [None, 4])
def test_instant_eval_statement_and_pages_equal_the_pinned_oracle(
    remap_engine, monkeypatch, max_rows
):
    from tracer.services import instant_eval_users

    execute = remap_engine
    # instant_eval_users._UsersView._builder: no limit, no offset and no
    # candidate ids, one project in project_ids. max_rows is the builder's
    # LIMIT-only cap (UsersListManager._fetch_rows forwards it). The pinned
    # 8ddeb72ab0 oracle renders both shapes: it is the independent "before".
    options = {
        "organization_id": PROJECT,
        "project_ids": [PROJECT],
        "search": None,
        "filters": [time_filter(WINDOW, END)],
        "max_rows": max_rows,
    }
    sql, params = UserListQueryBuilderV2(**options).build_candidate_page_query()
    oracle = native_dev_user_builder()(**options)
    oracle_sql, oracle_params = oracle.build_candidate_page_query()
    assert "eu_remap_seed AS (" in sql
    assert "eu_remap_seed" not in oracle_sql
    assert params == oracle_params
    # The head reads an empty hash as NULL; give the oracle the same projection.
    oracle_sql = with_nullable_hash(oracle_sql)
    rows = execute(sql, params)
    # Identical rows: every column, in order.
    assert rows == execute(oracle_sql, oracle_params)
    if max_rows is None:
        assert {row["end_user_id"] for row in rows} == POPULATION
    else:
        assert len(rows) == max_rows

    # Instant eval reads the statement in hash-order pages that wrap it whole.
    monkeypatch.setattr(instant_eval_users, "CANDIDATE_PAGE", 3)

    def hash_pages(statement, statement_params):
        view = SimpleNamespace(statement=lambda: (statement, dict(statement_params)))
        pages, after = [], None
        for _ in range(20):
            page_sql, page_params = instant_eval_users._UsersView.page_statement(
                view, after
            )
            page = execute(page_sql, page_params)
            if not page:
                return pages
            pages.append(page)
            after = int(page[-1]["ie_h"])
        pytest.fail("the hash-order walk did not finish")

    pages = hash_pages(sql, params)
    assert pages == hash_pages(oracle_sql, oracle_params)
    walked = sorted(row["end_user_id"] for page in pages for row in page)
    assert walked == sorted(row["end_user_id"] for row in rows)


@pytest.mark.parametrize("workspace", [False, True])
def test_manager_numbered_pages_equal_the_pinned_oracle(
    remap_engine, monkeypatch, workspace
):
    execute = remap_engine
    oracle = native_dev_user_builder()
    # The real UsersListManager._fetch_rows (no Django objects needed): its
    # presence probe and its candidate page run on the fixture engine.
    manager = UsersListManager(
        organization_id=PROJECT,
        project_id=None if workspace else PROJECT,
        allowed_project_ids=[PROJECT, OTHER_PROJECT] if workspace else [PROJECT],
        filters=[time_filter(WINDOW, END)],
        requested_columns=[],
    )
    reads = []

    class Analytics:
        def execute_ch_query(self, query, params, **kwargs):
            reads.append((query, dict(params), kwargs["settings"]))
            return SimpleNamespace(data=execute(query, params))

    monkeypatch.setattr(
        "tracer.services.users_list_manager.V2AnalyticsQueryService", Analytics
    )
    rows = []
    for offset in range(0, 12, 3):
        reads.clear()
        page, total, builder = manager._fetch_rows(
            limit=3, offset=offset, deadline=None
        )
        # The oracle gets the arguments _fetch_rows gives its builder.
        oracle_sql, oracle_params = oracle(
            organization_id=manager.organization_id,
            project_ids=manager.scoped_project_ids,
            search=manager.search,
            limit=3,
            offset=offset,
            max_rows=None,
            filters=manager.filters,
            sort_params=manager.sort_params,
            empty_scope=manager.empty_scope,
        ).build_candidate_page_query()
        # The presence probe found user spans, the seeded survivor map was
        # resolved (once per manager: later pages reuse it), then the
        # candidate page ran with its pairs.
        pairs_reads = [read for read in reads if "seed_probe_id" in read[0]]
        assert len(pairs_reads) == (1 if offset == 0 else 0)
        assert len(reads) == 2 + len(pairs_reads)
        for pairs_sql, _, pairs_settings in pairs_reads:
            assert pairs_sql.count("eu_remap_seed AS (") == 1
            assert pairs_sql.count("FROM eu_remap_seed") == 1
            assert pairs_settings["optimize_move_to_prewhere_if_final"] == 0
        sql, params, settings = reads[-1]
        assert "eu_remap_seed" not in sql and "end_user_id_remap" not in sql
        assert "eu_remap_seed" not in oracle_sql
        # Not vacuous: the fixture's groups fold ids into other survivors.
        assert params["seeded_remap_any_ids"]
        assert {
            key: value
            for key, value in params.items()
            if not key.startswith("seeded_remap_")
        } == oracle_params
        assert settings["optimize_move_to_prewhere_if_final"] == 0
        # Same formatting on both sides: only the statement differs.
        expected = builder.format_rows(execute(oracle_sql, oracle_params))
        assert page == expected["table"]
        assert total == expected["total_count"]
        if page:
            assert total == len(POPULATION)
        rows.extend(page)
    assert {row["end_user_id"] for row in rows} == POPULATION
    assert len(rows) == len(POPULATION)
