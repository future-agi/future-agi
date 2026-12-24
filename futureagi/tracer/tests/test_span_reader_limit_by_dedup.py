"""The LIMIT 1 BY dedup (``dedup_via_limit_by`` opt-ins, and always-on for
``get()``) must reproduce ``spans FINAL`` exactly.

Three rules, each silent when broken: is_deleted filtered AFTER the dedup (else
deleted rows resurrect), the full sorting key as the dedup key, and every column
named (MATERIALIZED columns are absent from ``SELECT *``; the lean select stubs
heavy ones to a bare ``''``). The SQL-shape tests pin all three without CH,
mirroring ``test_span_reader_point_read_oom.py``; the last test proves the
semantics against a real ReplacingMergeTree.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2.span_reader import (
    _DATA_KEYS,
    _LIST_BY_IDS_HEAVY_BATCH_SIZE,
    _LIST_BY_IDS_LIGHT_BATCH_SIZE,
    _READ_COLUMNS,
    _SORTING_KEY,
    CHSpanReader,
    _output_name,
)


class _RecordingClient:
    """Captures the SQL + settings of the last query; returns no rows."""

    def __init__(self):
        self.sql = None
        self.settings = None

    def query(self, sql, parameters=None, settings=None):
        self.sql = sql
        self.settings = settings or {}

        class _Result:
            result_rows = []

        return _Result()


def _reader_with(client) -> CHSpanReader:
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = client
    return reader


def _dedup_reads():
    """(label, callable) for each read resolved via LIMIT 1 BY."""
    return [
        (
            "roots_by_trace_ids",
            lambda r: r.roots_by_trace_ids(
                ["t1", "t2"],
                include_heavy=False,
                dedup_via_limit_by=True,
                project_id="p1",
            ),
        ),
        (
            "list_by_ids",
            lambda r: r.list_by_ids(
                ["s1", "s2"],
                include_heavy=True,
                dedup_via_limit_by=True,
                project_id="p1",
            ),
        ),
        # Always non-FINAL: a FINAL point-read's cost tracks the partition's
        # part count, not the one target row (see CHSpanReader.get).
        ("get", lambda r: r.get("s1", project_id="p1")),
    ]


@pytest.mark.parametrize(
    "label,call", _dedup_reads(), ids=lambda v: getattr(v, "__name__", v)
)
def test_dedup_read_uses_limit_by_not_final(label, call):
    client = _RecordingClient()
    call(_reader_with(client))
    assert "FINAL" not in client.sql, f"{label} still uses FINAL"
    assert "LIMIT 1 BY" in client.sql
    # The FINAL-only workaround must go with FINAL: without FINAL, skip indexes
    # are on by default and the is_deleted minmax hazard does not arise.
    assert "use_skip_indexes_if_final" not in client.settings


@pytest.mark.parametrize(
    "label,call", _dedup_reads(), ids=lambda v: getattr(v, "__name__", v)
)
def test_dedup_key_is_the_full_sorting_key(label, call):
    """Rule 2. A shorter key collapses rows the engine considers distinct."""
    client = _RecordingClient()
    call(_reader_with(client))
    limit_by = client.sql.split("LIMIT 1 BY", 1)[1]
    for key_col in ("observation_type", "toStartOfHour(start_time)", "trace_id", "id"):
        assert key_col in limit_by, f"{label}: {key_col} missing from the dedup key"
    # project_id / service_name appear under private aliases: project_id is
    # exposed to callers as project_id_str, and service_name is not in the read
    # set at all, so both are re-selected raw for the key.
    assert "_dedup_project" in limit_by
    assert "_dedup_service" in limit_by


@pytest.mark.parametrize(
    "label,call", _dedup_reads(), ids=lambda v: getattr(v, "__name__", v)
)
def test_is_deleted_is_filtered_outside_the_dedup(label, call):
    """Rule 1 — the resurrection guard, and the reason for the subquery."""
    client = _RecordingClient()
    call(_reader_with(client))
    assert "is_deleted = 0" in client.sql
    inner = client.sql.split("LIMIT 1 BY", 1)[1]
    filter_pos = inner.index("is_deleted = 0")
    close_paren = inner.index(")")
    assert close_paren < filter_pos, (
        f"{label}: is_deleted is filtered INSIDE the dedup subquery — that "
        "resurrects rows whose newest version is deleted"
    )


@pytest.mark.parametrize(
    "label,call", _dedup_reads(), ids=lambda v: getattr(v, "__name__", v)
)
def test_every_column_is_named_for_the_outer_projection(label, call):
    """Rule 3. Decoding is positional, so a dropped/renamed column is silent."""
    client = _RecordingClient()
    call(_reader_with(client))
    projection = client.sql.split(" FROM (", 1)[0]
    for col in _READ_COLUMNS:
        name = _output_name(col)
        assert name in projection, f"{label}: {name} missing from the projection"
    # No bare '' stubs: the lean select's unnamed stubs cannot be projected.
    assert ", ''," not in projection


def test_get_is_single_row_and_scoped():
    """get() keeps its point-read contract: one row, id + tenant predicates."""
    client = _RecordingClient()
    _reader_with(client).get("s1", project_id="p1")
    assert client.sql.rstrip().endswith("LIMIT 1")
    assert "id = %(span_id)s" in client.sql
    assert "project_id = %(pid)s" in client.sql
    # Heavy columns stay real — eval mapping reads attributes_extra.
    assert "'' AS attributes_extra" not in client.sql


@pytest.mark.parametrize(
    "scope,predicate",
    [
        ({"project_ids": ["p1", "p2"]}, "project_id IN %(pids)s"),
        # One project can hold a span under two sort keys, so it is ordered too.
        ({"project_id": "p1"}, "project_id = %(pid)s"),
    ],
    ids=["project_ids", "project_id"],
)
def test_get_stays_non_final_and_orders_newest_first(scope, predicate):
    """get(span_id, ...) stays non-FINAL and picks the newest live copy."""
    client = _RecordingClient()
    _reader_with(client).get("s1", **scope)
    assert "FINAL" not in client.sql
    assert "id = %(span_id)s" in client.sql
    assert predicate in client.sql
    assert "_version AS _dedup_version" in client.sql
    assert client.sql.rstrip().endswith(
        "ORDER BY _dedup_version DESC, project_id_str DESC,"
        " trace_id DESC, start_time DESC LIMIT 1"
    )


@pytest.mark.parametrize(
    "include_heavy,batch_size",
    [
        (True, _LIST_BY_IDS_HEAVY_BATCH_SIZE),
        (False, _LIST_BY_IDS_LIGHT_BATCH_SIZE),
    ],
    ids=["heavy", "lean"],
)
def test_list_by_trace_reads_repeated_ids_again_in_batches(include_heavy, batch_size):
    """The ids are inlined into the statement, so a trace whose every span is
    stored twice is read again in batches, and each span comes back once."""
    ids = [f"span-{index:05d}" for index in range(batch_size + 5)]
    batches = []

    def row(span_id, name):
        values = {
            **dict.fromkeys(_DATA_KEYS, ""),
            "id": span_id,
            "project_id": "p1",
            "name": name,
            "start_time": datetime(2026, 9, 22, tzinfo=UTC),
            "attrs_string": {},
            "attrs_number": {},
            "attrs_bool": {},
        }
        return tuple(values[key] for key in _DATA_KEYS)

    class _Client:
        def query(self, sql, parameters=None, settings=None):
            if "FROM spans FINAL" in sql:
                rows = [row(span_id, name) for span_id in ids for name in ("a", "b")]
            else:
                assert "LIMIT 1 BY project_id_str, id" in sql
                assert parameters["trace_id"] == "t1" and parameters["pid"] == "p1"
                batches.append(parameters["repeated_ids"])
                rows = [row(span_id, "newest") for span_id in batches[-1]]
            return SimpleNamespace(result_rows=rows)

    reader = _reader_with(_Client())
    reader._hydrate_chspans = lambda spans, **_: spans

    spans = reader.list_by_trace("t1", project_id="p1", include_heavy=include_heavy)

    assert [span.id for span in spans] == ids
    assert {span.name for span in spans} == {"newest"}
    assert [len(batch) for batch in batches] == [batch_size, 5]


# ── the constant vs the live table ─────────────────────────────────────────────


@pytest.mark.django_db
def test_sorting_key_matches_the_live_spans_table():
    """``_SORTING_KEY`` must equal the real ``spans`` ORDER BY.

    Everything else here is self-consistent: ``_DEDUP_KEY`` is derived from the
    constant and the equivalence test builds its own table from it too, so all
    of it stays green if the production ORDER BY changes underneath — while the
    dedup silently over- or under-collapses. This is the one assertion tied to
    the actual table.
    """
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.span_reader import _SORTING_KEY

    with get_reader() as reader:
        rows = reader._client.query(
            "SELECT sorting_key FROM system.tables WHERE name = 'spans' "
            "AND database = currentDatabase()"
        ).result_rows
    assert rows, "spans table not found — cannot verify the dedup key"

    normalise = lambda s: ",".join(p.strip() for p in s.split(","))  # noqa: E731
    live = normalise(rows[0][0])
    assert normalise(_SORTING_KEY) == live, (
        "_SORTING_KEY has drifted from the spans ORDER BY. The LIMIT 1 BY dedup "
        "collapses on this key, so a mismatch silently returns the wrong row "
        f"version.\n  constant: {_SORTING_KEY}\n  live    : {live}"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("read", ["session", "trace"])
@pytest.mark.parametrize("trajectory_columns", [False, True])
def test_capped_session_read_runs_against_the_live_spans_table(
    settings, trajectory_columns, read
):
    """``list_by_session_bounded`` and ``list_by_trace_bounded`` are parsed
    and run by the real ClickHouse: ``limit=0`` makes each send both of its
    statements (the capped read and the count), with the default column set
    and with the trajectory pointer columns. An unknown id reads nothing."""
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TRAJECTORY_SPAN_COLUMNS,
    )

    settings.FI_TRAJECTORY_STORE_READ_ENABLED = trajectory_columns
    with get_reader() as reader:
        if trajectory_columns:
            live = {
                row[0]
                for row in reader._client.query(
                    "SELECT name FROM system.columns WHERE table = 'spans' "
                    "AND database = currentDatabase()"
                ).result_rows
            }
            missing = [c for c in TRAJECTORY_SPAN_COLUMNS if c not in live]
            if missing:
                pytest.skip(f"trajectory columns not applied: {', '.join(missing)}")
        bounded_read = (
            reader.list_by_session_bounded
            if read == "session"
            else reader.list_by_trace_bounded
        )
        page = bounded_read(
            str(uuid.uuid4()),
            limit=0,
            io_max_chars=10,
            project_id=str(uuid.uuid4()),
        )
    assert page.spans == []
    assert page.total == 0


# ── semantics against a real ReplacingMergeTree ────────────────────────────────


@pytest.mark.django_db
def test_limit_by_matches_final_including_deleted_rows():
    """LIMIT 1 BY == FINAL for newest-wins AND for deletions.

    Merges stopped, one part per row — otherwise the engine collapses the
    duplicates itself and every variant agrees, proving nothing.
    """
    import clickhouse_connect

    from conftest import _require_safe_ch25_test_target
    from tracer.services.clickhouse.v2 import get_v2_config

    table = f"th7226_probe_{uuid.uuid4().hex[:8]}"
    config = get_v2_config()
    _require_safe_ch25_test_target(host=config["host"], database=config["database"])
    ch = clickhouse_connect.get_client(
        host=config["host"],
        port=config["http_port"],
        username=config["user"],
        password=config["password"],
        database=config["database"],
    )
    try:
        ch.command(
            f"CREATE TABLE {table} ("
            "  project_id UUID, observation_type LowCardinality(String),"
            "  service_name LowCardinality(String), start_time DateTime64(6),"
            "  trace_id UUID, id String, name String,"
            "  is_deleted UInt8 DEFAULT 0, _version UInt64 DEFAULT 1"
            ") ENGINE = ReplacingMergeTree(_version, is_deleted) "
            "PARTITION BY toDate(start_time) "
            f"ORDER BY ({_SORTING_KEY})"
        )
        try:
            ch.command(f"SYSTEM STOP MERGES {table}")
            p = "11111111-1111-1111-1111-111111111111"
            t = "22222222-2222-2222-2222-222222222222"
            rows = [
                ("A", "A-v1", 0, 1),
                ("A", "A-v2-NEWEST", 0, 2),  # newest wins
                ("B", "B-v1", 0, 1),
                ("B", "B-v2-DELETED", 1, 2),  # must NOT resurrect as B-v1
                ("C", "C-v1-DELETED", 1, 1),
                ("C", "C-v2-ALIVE", 0, 2),  # deleted then revived
            ]
            for rid, nm, deleted, version in rows:  # one INSERT => one part
                ch.insert(
                    table,
                    [
                        [
                            p,
                            "span",
                            "svc",
                            "2026-07-01 10:00:00",
                            t,
                            rid,
                            nm,
                            deleted,
                            version,
                        ]
                    ],
                    column_names=[
                        "project_id",
                        "observation_type",
                        "service_name",
                        "start_time",
                        "trace_id",
                        "id",
                        "name",
                        "is_deleted",
                        "_version",
                    ],
                )
            parts = ch.query(
                f"SELECT count() FROM system.parts WHERE table = '{table}' AND active"
            ).result_rows[0][0]
            assert parts > 1, "parts already merged — the probe would prove nothing"

            def names(sql):
                return sorted(r[0] for r in ch.query(sql).result_rows)

            final = names(f"SELECT name FROM {table} FINAL")
            limit_by = names(
                f"SELECT name FROM (SELECT * FROM {table} "
                f"ORDER BY _version DESC LIMIT 1 BY {_SORTING_KEY}) "
                "WHERE is_deleted = 0"
            )
            assert final == ["A-v2-NEWEST", "C-v2-ALIVE"]
            assert limit_by == final, (
                f"LIMIT 1 BY diverged from FINAL: {limit_by} != {final}"
            )

            # And the mistake this guards against, so the test above cannot pass
            # for the wrong reason.
            naive = names(
                f"SELECT name FROM (SELECT * FROM {table} WHERE is_deleted = 0 "
                f"ORDER BY _version DESC LIMIT 1 BY {_SORTING_KEY})"
            )
            assert "B-v1" in naive, (
                "filtering is_deleted inside the dedup no longer resurrects a "
                "deleted row — re-check whether the outer filter is still needed"
            )
        finally:
            ch.command(f"SYSTEM START MERGES {table}")
            ch.command(f"DROP TABLE IF EXISTS {table}")
    finally:
        ch.close()
