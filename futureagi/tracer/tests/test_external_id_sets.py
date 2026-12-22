"""Large id lists go to ClickHouse as external data, not as SQL text.

A list narrowed to a topic binds up to 10,000 unit ids as ``<column> IN
%(name)s``. Rendered as literals, a topic of a few thousand sessions passed
ClickHouse's ``max_query_size`` (262,144 bytes) and the Sessions and Trace
lists answered 500. ``externalize_id_sets`` moves such a tuple into a
one-statement external table; the ClickHouse client applies it to every read.
The live tests run the real client against the test ClickHouse and pin that
the rows are exactly the ones the literal list selects.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.clickhouse.external_id_sets import (
    EXTERNAL_IDS_MIN,
    external_kwargs,
    externalize_id_sets,
    table_name,
)

MAX_QUERY_SIZE = 262_144


def _ids(count: int) -> tuple[str, ...]:
    return tuple(str(uuid.uuid4()) for _ in range(count))


# ─── The rewrite ─────────────────────────────────────────────────────────────
def test_a_large_id_tuple_leaves_the_sql_for_an_external_table():
    ids = _ids(13_000)
    query = "SELECT n FROM t WHERE project_id = %(project_id)s AND sid IN %(sess_1)s"
    params = {"project_id": "p", "sess_1": ids}

    sql, bound, tables = externalize_id_sets(query, params)

    assert sql == (
        "SELECT n FROM t WHERE project_id = %(project_id)s "
        f"AND sid IN (SELECT id FROM {table_name('sess_1')})"
    )
    assert bound == {"project_id": "p"}
    assert params["sess_1"] is ids  # the caller's params are not changed
    assert tables == [
        {
            "name": "_ext_ids_sess_1",
            "structure": [("id", "String")],
            "data": [{"id": item} for item in ids],
        }
    ]
    assert len(sql) < 200


def test_not_in_and_repeated_uses_read_the_same_table():
    ids = _ids(EXTERNAL_IDS_MIN + 1)
    query = (
        "SELECT 1 FROM a WHERE x NOT IN %(ids)s "
        "UNION ALL SELECT 1 FROM b WHERE y in   %(ids)s"
    )
    sql, bound, tables = externalize_id_sets(query, {"ids": ids})
    assert sql == (
        "SELECT 1 FROM a WHERE x NOT IN (SELECT id FROM _ext_ids_ids) "
        "UNION ALL SELECT 1 FROM b WHERE y IN (SELECT id FROM _ext_ids_ids)"
    )
    assert bound == {}
    assert len(tables) == 1


def test_duplicates_are_sent_once():
    ids = _ids(EXTERNAL_IDS_MIN)
    _, _, tables = externalize_id_sets(
        "SELECT 1 FROM t WHERE x IN %(ids)s", {"ids": ids + ids[:5]}
    )
    assert [row["id"] for row in tables[0]["data"]] == list(ids)


@pytest.mark.parametrize(
    "query",
    [
        "ALTER TABLE t DELETE WHERE id IN %(ids)s",
        "ALTER TABLE t UPDATE seen = 1 WHERE id IN %(ids)s",
        "INSERT INTO t SELECT * FROM s WHERE id IN %(ids)s",
        "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM s WHERE id IN %(ids)s",
    ],
)
def test_a_mutation_keeps_its_literals(query):
    """A mutation runs after its statement's external tables are gone."""
    params = {"ids": _ids(EXTERNAL_IDS_MIN + 1)}
    assert externalize_id_sets(query, params) == (query, params, [])


def test_an_array_expanded_by_array_join_reads_the_table_as_an_array():
    """The session seed: ``arrayJoin(CAST(%(ids)s AS Array(UUID)))``."""
    ids = list(_ids(EXTERNAL_IDS_MIN + 1))
    query = (
        "WITH seeds AS (SELECT arrayJoin(\n"
        "    CAST(%(seed)s AS Array(UUID))\n"
        ") AS id) SELECT id FROM seeds WHERE id IN %(seed_set)s"
    )
    sql, bound, tables = externalize_id_sets(
        query, {"seed": ids, "seed_set": tuple(ids), "project_id": "p"}
    )
    assert sql == (
        "WITH seeds AS (SELECT arrayJoin(CAST((SELECT groupArray(id) FROM "
        "_ext_ids_seed) AS Array(UUID))\n"
        ") AS id) SELECT id FROM seeds WHERE id IN (SELECT id FROM _ext_ids_seed_set)"
    )
    assert bound == {"project_id": "p"}
    assert [table["name"] for table in tables] == ["_ext_ids_seed", "_ext_ids_seed_set"]
    # The array keeps its order and every element.
    assert [row["id"] for row in tables[0]["data"]] == ids


def test_a_large_id_list_the_statement_never_reads_is_dropped():
    ids = _ids(EXTERNAL_IDS_MIN + 1)
    sql, bound, tables = externalize_id_sets(
        "SELECT %(project_id)s", {"project_id": "p", "unused": ids}
    )
    assert (sql, bound, tables) == ("SELECT %(project_id)s", {"project_id": "p"}, [])


@pytest.mark.parametrize(
    "where, value",
    [
        # Small lists keep their literals.
        ("x IN %(ids)s", tuple(str(i) for i in range(EXTERNAL_IDS_MIN))),
        # A tuple of tuples (a composite key) is not an id set.
        ("(a, b) IN %(ids)s", tuple((str(i), "v") for i in range(2000))),
        # Not strings.
        ("x IN %(ids)s", tuple(range(2000))),
        # A list renders as an array, not an IN operand.
        ("has(%(ids)s, x)", [str(i) for i in range(2000)]),
        # Used outside IN as well: keep the literal everywhere.
        ("x IN %(ids)s AND length(%(ids)s) > 0", tuple(map(str, range(2000)))),
        # An array read other than by arrayJoin keeps its order and literal.
        ("indexOf(CAST(%(ids)s AS Array(String)), x)", list(map(str, range(2000)))),
        # A tuple is not an arrayJoin array.
        (
            "x IN arrayJoin(CAST(%(ids)s AS Array(String)))",
            tuple(map(str, range(2000))),
        ),
    ],
)
def test_anything_else_is_left_as_it_was(where, value):
    query = f"SELECT 1 FROM t WHERE {where}"
    params = {"ids": value}
    assert externalize_id_sets(query, params) == (query, params, [])


def test_no_params_and_no_tables():
    assert externalize_id_sets("SELECT 1", None) == ("SELECT 1", None, [])
    assert externalize_id_sets("SELECT 1", {}) == ("SELECT 1", {}, [])
    # An INSERT's rows are data, never a parameter dict.
    rows = [("a",) for _ in range(2000)]
    assert externalize_id_sets("INSERT INTO t VALUES", rows) == (
        "INSERT INTO t VALUES",
        rows,
        [],
    )
    assert external_kwargs([]) == {}
    assert external_kwargs([{"name": "t"}]) == {"external_tables": [{"name": "t"}]}


# ─── The client sends the tables ─────────────────────────────────────────────
class _Driver:
    """A native driver stand-in that records each call's keywords."""

    def __init__(self):
        self.calls = []
        self.connection = None

    def execute(self, query, params, **kwargs):
        self.calls.append((query, params, kwargs))
        return [], []

    def disconnect(self):
        pass


@pytest.mark.parametrize("large", [False, True])
def test_the_client_read_sends_external_tables_only_when_needed(monkeypatch, large):
    from tracer.services.clickhouse.client import ClickHouseClient

    owner = ClickHouseClient(
        host="localhost", port=19999, pool_size=1, server_enforced_readonly=False
    )
    driver = _Driver()
    monkeypatch.setattr(owner, "_create_client", lambda: driver)
    ids = _ids(EXTERNAL_IDS_MIN + 1 if large else 3)

    owner.execute_read_with_progress(
        "SELECT 1 FROM t WHERE sid IN %(ids)s", {"ids": ids}, timeout_ms=1000
    )
    owner.execute("SELECT 1 FROM t WHERE sid IN %(ids)s", {"ids": ids})

    assert len(driver.calls) == 2
    for query, params, kwargs in driver.calls:
        if large:
            assert query == "SELECT 1 FROM t WHERE sid IN (SELECT id FROM _ext_ids_ids)"
            assert params == {}
            assert kwargs["external_tables"][0]["name"] == "_ext_ids_ids"
        else:
            assert query == "SELECT 1 FROM t WHERE sid IN %(ids)s"
            assert params == {"ids": ids}
            assert "external_tables" not in kwargs


# ─── Live ClickHouse ─────────────────────────────────────────────────────────
@pytest.fixture
def id_table():
    """A table with the id column types the lists filter: the session id
    (UUID and Nullable(UUID)) and the trace id (String); 20,000 rows."""
    from conftest import _ch_test_native_client, _ch_test_owned_database
    from tracer.services.clickhouse.client import ClickHouseClient

    with _ch_test_owned_database("test_ext_ids_") as database:
        with _ch_test_native_client(database=database) as driver:
            driver.execute(
                "CREATE TABLE units (n UInt32, sid UUID, nsid Nullable(UUID), "
                "tid String, at DateTime64(6, 'UTC')) "
                "ENGINE = MergeTree ORDER BY (at, n)"
            )
            start = datetime(2026, 12, 1, tzinfo=UTC)
            rows = []
            for n in range(20_000):
                unit = uuid.uuid4()
                rows.append(
                    (
                        n,
                        unit,
                        unit if n % 7 else None,
                        str(unit),
                        start + timedelta(seconds=n),
                    )
                )
            driver.execute("INSERT INTO units VALUES", rows)
            client = ClickHouseClient(
                host=driver.connection.host,
                port=driver.connection.port,
                database=database,
                user=driver.connection.user,
                password=driver.connection.password,
                server_enforced_readonly=False,
            )
            try:
                yield driver, client, rows
            finally:
                client.close()


def _topic(rows):
    """13,000 of the table's ids, newest first, plus 200 that match nothing."""
    picked = [str(row[1]) for row in rows[::-1] if row[0] % 3 != 1][:13_000]
    return tuple(picked + [str(uuid.uuid4()) for _ in range(200)])


QUERY = "SELECT n FROM units WHERE {column} {op} %(ids)s ORDER BY at DESC, n"


@pytest.mark.integration
@pytest.mark.parametrize("column", ["sid", "nsid", "tid"])
@pytest.mark.parametrize("op", ["IN", "NOT IN"])
def test_13k_ids_select_exactly_what_the_literals_select(id_table, column, op):
    from tracer.services.clickhouse.query_service import AnalyticsQueryService

    driver, client, rows = id_table
    ids = _topic(rows)
    query = QUERY.format(column=column, op=op)

    # As literals, the statement is far over ClickHouse's parser limit.
    rendered = driver.substitute_params(query, {"ids": ids}, driver.connection.context)
    assert len(rendered) > MAX_QUERY_SIZE
    with pytest.raises(Exception, match="(?i)max query size|Code: 62"):
        driver.execute(query, {"ids": ids})
    literal = [
        row[0]
        for row in driver.execute(
            query, {"ids": ids}, settings={"max_query_size": 2 * len(rendered)}
        )
    ]

    # Through the client's guarded read (readonly=2) and the analytics path.
    guarded, _, _, _, _ = client.execute_read_with_progress(
        query, {"ids": ids}, timeout_ms=30_000
    )
    analytics = AnalyticsQueryService(ch_client=client).execute_ch_query(
        query, {"ids": ids}
    )

    # Newest first; a NULL session id is neither in nor out of the set.
    wanted = set(ids)
    position = {"sid": 1, "nsid": 2, "tid": 3}[column]
    expected = [
        row[0]
        for row in reversed(rows)
        if row[position] is not None and (str(row[position]) in wanted) == (op == "IN")
    ]
    assert literal == expected
    assert [row[0] for row in guarded] == literal
    assert [row["n"] for row in analytics.data] == literal
    if op == "IN":
        assert len(literal) > 10_000


@pytest.mark.integration
def test_a_13k_array_join_seed_expands_to_the_same_ids(id_table):
    driver, client, rows = id_table
    seed = list(_topic(rows))
    query = (
        "SELECT n FROM units WHERE sid IN (SELECT arrayJoin("
        "CAST(%(seed)s AS Array(UUID)))) ORDER BY n"
    )
    literal = driver.execute(query, {"seed": seed}, settings={"max_query_size": 10**7})
    sent, _, _, _, _ = client.execute_read_with_progress(
        query, {"seed": seed}, timeout_ms=30_000
    )
    assert sent == literal
    assert len(literal) == 13_000


@pytest.mark.integration
@pytest.mark.parametrize("readonly", [1, 2])
def test_external_tables_are_read_under_a_read_only_profile(id_table, readonly):
    """The read-replica lane's profile is locked at readonly=1 and the
    application's reads run at readonly=2: both take external data."""
    driver, _client, rows = id_table
    ids = _topic(rows)
    sql, bound, tables = externalize_id_sets(
        "SELECT count() FROM units WHERE sid IN %(ids)s", {"ids": ids}
    )
    [(count,)] = driver.execute(
        sql, bound, external_tables=tables, settings={"readonly": readonly}
    )
    assert count == len({str(row[1]) for row in rows} & set(ids))


@pytest.mark.integration
def test_explain_estimate_and_count_carry_the_table(id_table):
    _driver, client, rows = id_table
    ids = _topic(rows)
    estimate, _, _, _, _ = client.execute_read_with_progress(
        "EXPLAIN ESTIMATE SELECT n FROM units WHERE sid IN %(ids)s",
        {"ids": ids},
        timeout_ms=30_000,
    )
    assert estimate
    count, _, _, _, _ = client.execute_read_with_progress(
        "SELECT count() FROM units WHERE nsid IN %(ids)s OR tid IN %(ids)s",
        {"ids": ids},
        timeout_ms=30_000,
    )
    in_table = {str(row[1]) for row in rows}
    assert count[0][0] == len(in_table & set(ids))
