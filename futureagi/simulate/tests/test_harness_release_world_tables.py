"""A world's tables read back from its SQLite file, whatever their names."""

import gzip
import hashlib
import io
import json
import sqlite3
import tarfile
import tempfile
from contextlib import closing
from types import SimpleNamespace

import pytest

from simulate.services import harness_releases, harness_starting_records
from simulate.services.harness_releases import _world_tables
from simulate.services.harness_versioning import review_items, world_sqlite
from simulate.services.hosted_harness import HostedHarnessError


def test_world_tables_reads_a_table_whose_name_has_a_double_quote(tmp_path):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path)
    connection.execute('CREATE TABLE "a""b" (id INTEGER, label TEXT)')
    connection.executemany('INSERT INTO "a""b" VALUES (?, ?)', [(1, "x"), (2, "y")])
    connection.execute("CREATE TABLE plain (id INTEGER)")
    connection.execute("INSERT INTO plain VALUES (7)")
    connection.commit()
    connection.close()

    tables = _world_tables(path.read_bytes())

    assert [table["name"] for table in tables] == ['a"b', "plain"]
    assert [table["rows"] for table in tables] == [2, 1]
    quoted = tables[0]
    assert quoted["columns"] == ["id", "label"]
    assert quoted["types"] == {"id": "INTEGER", "label": "TEXT"}
    assert quoted["sample"] == [[1, "x"], [2, "y"]]


def test_world_tables_reads_a_world_with_a_pragma_table_info_view(tmp_path):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE plain (id INTEGER, label TEXT)")
    connection.execute("INSERT INTO plain VALUES (1, 'x')")
    connection.execute("CREATE VIEW pragma_table_info AS SELECT 1 AS x")
    connection.close()
    (table,) = _world_tables(path.read_bytes())
    assert (table["name"], table["rows"]) == ("plain", 1)
    assert table["types"] == {"id": "INTEGER", "label": "TEXT"}


def test_world_tables_leaves_no_journal_files_beside_a_wal_world(tmp_path, monkeypatch):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE plain (id INTEGER)")
    connection.execute("INSERT INTO plain VALUES (7)")
    connection.close()
    world = path.read_bytes()
    assert world[18:20] == b"\x02\x02"  # the header still marks WAL
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    (table,) = _world_tables(world)
    assert (table["name"], table["rows"], table["sample"]) == ("plain", 1, [[7]])
    assert list(scratch.iterdir()) == []


def test_sqlite_supports_the_pragmas_world_files_need():
    assert sqlite3.sqlite_version_info >= (3, 37, 0), (
        f"SQLite {sqlite3.sqlite_version} is older than 3.37: "
        "PRAGMA table_list, sqlite_schema or PRAGMA trusted_schema is unavailable"
    )


def test_template_columns_list_only_ordinary_tables_beside_fts(tmp_path, monkeypatch):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, note TEXT)")
        connection.execute("CREATE VIRTUAL TABLE notes USING fts5(body)")
        connection.commit()

    with world_sqlite.open_world(str(path)) as connection:
        assert world_sqlite.table_names(connection, virtual=False) == ["orders"]
        assert "notes_data" in world_sqlite.table_names(connection)
    release = _template_release(path.read_bytes(), monkeypatch)
    assert harness_releases.template_source_columns(release) == {
        "orders": [("id", "INTEGER", 1), ("note", "TEXT", 0)]
    }


def test_world_preview_reads_generated_columns_using_innocuous_functions(tmp_path):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(
            "CREATE TABLE items (label TEXT, folded TEXT AS (lower(label)) VIRTUAL)"
        )
        connection.execute("INSERT INTO items (label) VALUES ('Mixed')")

    (table,) = _world_tables(path.read_bytes())
    assert table["columns"] == ["label", "folded"]
    assert table["sample"] == [["Mixed", "mixed"]]


def test_open_world_rejects_non_innocuous_view_functions_and_writes(tmp_path):
    calls = []

    def side_effect():
        calls.append(1)
        return 1

    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.create_function("side_effect", 0, side_effect)
    connection.execute("CREATE TABLE items (v TEXT)")
    connection.execute("CREATE TABLE seen (v TEXT)")
    connection.execute("CREATE VIEW calls AS SELECT side_effect() AS x")
    connection.execute(
        "CREATE TRIGGER on_insert AFTER INSERT ON items "
        "BEGIN INSERT INTO seen VALUES (side_effect()); END"
    )
    connection.close()
    assert calls == []

    # A connection that trusts the file's schema runs the function the view calls.
    control = sqlite3.connect(path)
    control.execute("PRAGMA trusted_schema=ON")
    control.create_function("side_effect", 0, side_effect)
    assert control.execute("SELECT x FROM calls").fetchall() == [(1,)]
    control.close()
    assert calls == [1]
    calls.clear()

    with world_sqlite.open_world(str(path)) as reader:
        reader.create_function("side_effect", 0, side_effect)
        with pytest.raises(sqlite3.DatabaseError):
            reader.execute("SELECT x FROM calls").fetchall()
        with pytest.raises(sqlite3.DatabaseError):
            reader.execute("INSERT INTO items VALUES ('x')")
    assert calls == []


def test_open_world_leaves_the_file_as_it_was(tmp_path):
    folder = tmp_path / "world"
    folder.mkdir()
    # Characters that end or escape a URI path unless the path is quoted.
    path = folder / "w o?r#l%d.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE items (v TEXT)")
    connection.execute("INSERT INTO items VALUES ('x')")
    connection.close()
    before = (path.read_bytes(), path.stat().st_mtime_ns, sorted(folder.iterdir()))
    assert before[0][18:20] == b"\x02\x02"  # the header still marks WAL

    with world_sqlite.open_world(str(path)) as reader:
        assert reader.execute("PRAGMA trusted_schema").fetchone() == (0,)
        assert reader.execute("PRAGMA query_only").fetchone() == (1,)
        assert reader.execute("SELECT v FROM items").fetchall() == [("x",)]
        with pytest.raises(sqlite3.DatabaseError):
            reader.execute("INSERT INTO items VALUES ('y')")
        # No -wal or -shm file beside it, even while it is open.
        assert sorted(folder.iterdir()) == before[2]

    after = (path.read_bytes(), path.stat().st_mtime_ns, sorted(folder.iterdir()))
    assert after == before


# Names a careless read takes for SQL, for a pragma, or for the end of a quoted name.
_ODD_TABLES = {
    "pragma_table_info": "pragma_table_info",
    "select": '"select"',
    'a"b': '"a""b"',
    "my table ☕": '"my table ☕"',
}


def _odd_world(path):
    connection = sqlite3.connect(path, isolation_level=None)
    for name, sql_name in _ODD_TABLES.items():
        connection.execute(
            f"CREATE TABLE {sql_name} (id INTEGER PRIMARY KEY, label TEXT)"
        )
        connection.execute(f"INSERT INTO {sql_name} VALUES (1, ?)", (name,))
    connection.close()
    return path.read_bytes()


def test_every_reader_reads_tables_named_like_sql(tmp_path, monkeypatch):
    world = _odd_world(tmp_path / "world.sqlite")

    shown = [
        (table["name"], table["rows"], table["types"], table["sample"])
        for table in _world_tables(world)
    ]
    assert shown == [
        (name, 1, {"id": "INTEGER", "label": "TEXT"}, [[1, name]])
        for name in sorted(_ODD_TABLES)
    ]
    columns = harness_releases.template_source_columns(
        _template_release(world, monkeypatch)
    )
    assert columns == {
        name: [("id", "INTEGER", 1), ("label", "TEXT", 0)] for name in _ODD_TABLES
    }
    assert review_items._world_tables("world/world.sqlite", world) == {
        name: {"1": _row_digest({"id": 1, "label": name})} for name in _ODD_TABLES
    }


def _sqlite_master_view_world(path):
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE items (sku TEXT PRIMARY KEY, qty INTEGER)")
    connection.execute("INSERT INTO items VALUES ('A-1', 3)")
    connection.execute("CREATE TABLE planted (v TEXT)")
    # A view that lists only "planted"; CREATE VIEW refuses the name, so it is
    # written into the schema table directly.
    connection.execute("PRAGMA writable_schema=ON")
    connection.execute(
        "INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) VALUES "
        "('view', 'sqlite_master', 'sqlite_master', 0, "
        "'CREATE VIEW sqlite_master AS SELECT ''table'' AS type, "
        "''planted'' AS name, ''planted'' AS tbl_name, 0 AS rootpage, "
        "'''' AS sql')"
    )
    connection.close()
    return path.read_bytes()


def test_every_reader_ignores_a_view_planted_as_sqlite_master(tmp_path, monkeypatch):
    world = _sqlite_master_view_world(tmp_path / "world.sqlite")

    # SQLite refuses the file as malformed or reads its own schema table; the
    # planted view never decides which tables are read.
    try:
        names = [table["name"] for table in _world_tables(world)]
    except sqlite3.DatabaseError:
        names = None
    assert names in (None, ["items", "planted"])
    try:
        columns = harness_releases.template_source_columns(
            _template_release(world, monkeypatch)
        )
    except sqlite3.DatabaseError:
        columns = None
    assert columns in (
        None,
        {
            "items": [("sku", "TEXT", 1), ("qty", "INTEGER", 0)],
            "planted": [("v", "TEXT", 0)],
        },
    )
    assert review_items._world_tables("world/world.sqlite", world) in (
        None,
        {
            "items": {"A-1": _row_digest({"sku": "A-1", "qty": 3})},
            "planted": {},
        },
    )
    assert _starting_tables(world) in (
        (None, harness_starting_records._UNREADABLE),
        (
            [("items", ["qty", "sku"], ["sku"], ["sku"]), ("planted", ["v"], [], [])],
            None,
        ),
    )


def _starting_tables(world):
    """Each table the starting-records reader finds in a world file, with its fields and
    keys, and why the file can't be read when it can't."""

    def shape(tables):
        return [
            (
                table.name,
                sorted(table.fields),
                sorted(table.primary),
                sorted(table.unique),
            )
            for table in tables
        ]

    return harness_starting_records._with_tables({"world.sqlite": world}, shape)


def test_starting_records_read_keys_past_tables_named_like_pragmas(tmp_path):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(
        "CREATE TABLE users (rider_id TEXT PRIMARY KEY, phone TEXT UNIQUE, "
        "city TEXT, a TEXT, b TEXT)"
    )
    connection.execute("INSERT INTO users VALUES ('rdr_1', '+1', 'Pune', 'x', 'y')")
    # Neither index names a row by one fact: one is not unique, one spans two columns.
    connection.execute("CREATE INDEX users_city ON users (city)")
    connection.execute("CREATE UNIQUE INDEX users_a_b ON users (a, b)")
    # A double quote in the table's name, so in its automatic index's name, and in an
    # index's own name.
    connection.execute(
        'CREATE TABLE "a""b" (id INTEGER PRIMARY KEY, code TEXT UNIQUE, label TEXT)'
    )
    connection.execute('CREATE UNIQUE INDEX "i""x" ON "a""b" (label)')
    connection.execute('INSERT INTO "a""b" VALUES (?, ?, ?)', (1, "c-1", "first"))
    for name in ("pragma_table_info", "pragma_index_list", "pragma_index_info"):
        connection.execute(f"CREATE TABLE {name} (name TEXT, pk INTEGER)")
    connection.close()
    world = path.read_bytes()

    def read(tables):
        held = {table.name: table for table in tables}
        settings = tables[0].connection
        return (
            held["users"].lookup("rider_id", "rdr_1"),
            held['a"b'].lookup("code", "c-1"),
            settings.execute("PRAGMA trusted_schema").fetchone()[0],
            settings.execute("PRAGMA query_only").fetchone()[0],
        )

    assert _starting_tables(world) == (
        [
            ('a"b', ["code", "id", "label"], ["id"], ["code", "label"]),
            ("pragma_index_info", ["name", "pk"], [], []),
            ("pragma_index_list", ["name", "pk"], [], []),
            ("pragma_table_info", ["name", "pk"], [], []),
            (
                "users",
                ["a", "b", "city", "phone", "rider_id"],
                ["rider_id"],
                ["phone", "rider_id"],
            ),
        ],
        None,
    )
    assert harness_starting_records._with_tables({"world.sqlite": world}, read) == (
        (
            {"rider_id": "rdr_1", "phone": "+1", "city": "Pune", "a": "x", "b": "y"},
            {"id": 1, "code": "c-1", "label": "first"},
            0,
            1,
        ),
        None,
    )


def _targz(files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return gzip.compress(raw.getvalue(), mtime=0)


def _template_release(body, monkeypatch):
    """A registered release whose sealed archive holds ``body`` as its world file."""
    name = f"{harness_releases.WORLD}/world.sqlite"
    manifest = {
        "kind": "environment",
        "name": "template-sample",
        "files": [
            {
                "path": name,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        ],
    }
    archive = _targz({name: body})
    object_key = "releases/template-sample.tar.gz"

    def download(key):
        assert key == object_key
        return archive

    monkeypatch.setattr(harness_releases, "_download", download)
    return SimpleNamespace(
        manifest=manifest,
        digest=harness_releases._release_digest(manifest),
        object_key=object_key,
    )


@pytest.mark.parametrize(
    ("view", "lookalike"),
    [
        ("pragma_table_info", "pragma_table_list"),
        ("pragma_table_list", "pragma_table_info"),
    ],
)
def test_template_source_columns_reads_tables_named_like_built_ins(
    tmp_path, monkeypatch, view, lookalike
):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, note TEXT NOT NULL, extra TEXT)"
    )
    connection.execute("INSERT INTO orders VALUES (1, 'first', NULL)")
    connection.execute(f"CREATE VIEW {view} AS SELECT 1 AS x")
    connection.execute(f"CREATE TABLE {lookalike} (label TEXT, weight REAL)")
    connection.execute(f"INSERT INTO {lookalike} VALUES ('a', 1.5)")
    connection.execute("CREATE TABLE clock (now TEXT)")
    # Left out as by LIKE 'sqlite_%': any name of seven or more characters
    # starting with "sqlite"; a table named exactly "sqlite" is kept.
    connection.execute("CREATE TABLE SqliteX (v TEXT)")
    connection.execute("CREATE TABLE sqlite (v TEXT)")
    connection.execute("INSERT INTO sqlite VALUES ('before')")
    # Names that only read back when quoted.
    connection.execute('CREATE TABLE "a""b" (id INTEGER NOT NULL)')
    connection.execute('CREATE TABLE "my table" (v TEXT)')
    connection.close()
    before = path.read_bytes()
    release = _template_release(before, monkeypatch)

    tables = harness_releases.template_source_columns(release)

    assert tables == {
        "orders": [("id", "INTEGER", 1), ("note", "TEXT", 1), ("extra", "TEXT", 0)],
        lookalike: [("label", "TEXT", 0), ("weight", "REAL", 0)],
        "sqlite": [("v", "TEXT", 0)],
        'a"b': [("id", "INTEGER", 1)],
        "my table": [("v", "TEXT", 0)],
    }
    assert {table["name"] for table in _world_tables(before)} == set(tables)

    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("UPDATE sqlite SET v = 'after'")
        connection.execute("INSERT INTO SqliteX VALUES ('after')")
    assert review_items.world_rows("world/world.sqlite", before, path.read_bytes()) == [
        {"table": "sqlite", "added": 0, "removed": 0, "changed": 1}
    ]


def _row_digest(record):
    return hashlib.sha256(repr(sorted(record.items())).encode()).hexdigest()


def test_review_world_tables_reads_a_world_with_a_pragma_table_info_view(tmp_path):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE items (sku TEXT PRIMARY KEY, qty INTEGER)")
    connection.executemany("INSERT INTO items VALUES (?, ?)", [("A-1", 3), ("B-2", 5)])
    connection.execute("CREATE VIEW pragma_table_info AS SELECT 1 AS x")
    connection.execute('CREATE TABLE "a""b" (code TEXT PRIMARY KEY)')
    connection.execute('INSERT INTO "a""b" VALUES (?)', ("z",))
    connection.close()

    tables = review_items._world_tables("world/world.sqlite", path.read_bytes())

    assert tables == {
        "items": {
            "A-1": _row_digest({"sku": "A-1", "qty": 3}),
            "B-2": _row_digest({"sku": "B-2", "qty": 5}),
        },
        'a"b': {"z": _row_digest({"code": "z"})},
    }


def test_review_world_tables_leaves_no_journal_files_beside_a_wal_world(
    tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE items (sku TEXT PRIMARY KEY, qty INTEGER)")
    connection.execute("INSERT INTO items VALUES ('A-1', 3)")
    connection.close()
    world = path.read_bytes()
    assert world[18:20] == b"\x02\x02"  # the header still marks WAL
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    tables = review_items._world_tables("world/world.sqlite", world)

    assert tables == {"items": {"A-1": _row_digest({"sku": "A-1", "qty": 3})}}
    assert list(scratch.iterdir()) == []


# A name no SQL statement can carry: SQL text ends at its NUL.
_NUL_NAME = "a\x00b"


def test_quoted_refuses_a_name_holding_a_nul():
    with pytest.raises(world_sqlite.UnquotableNameError) as refused:
        world_sqlite.quoted(_NUL_NAME)
    # Readers that take a malformed world file as unreadable take this one the same way.
    assert isinstance(refused.value, sqlite3.DatabaseError)
    assert "\x00" not in str(refused.value)


def _also_listing_a_nul_name(table_names):
    """``table_names`` that also lists a table whose name holds a NUL character."""

    def listed(connection, *, virtual=True):
        return sorted([*table_names(connection, virtual=virtual), _NUL_NAME])

    return listed


def test_every_reader_ends_cleanly_when_a_listed_table_name_holds_a_nul(
    tmp_path, monkeypatch
):
    world = _odd_world(tmp_path / "world.sqlite")
    release = _template_release(world, monkeypatch)
    listed = _also_listing_a_nul_name(world_sqlite.table_names)
    # The release readers hold the function under their own name; the others call it
    # on the module.
    monkeypatch.setattr(harness_releases, "table_names", listed)
    monkeypatch.setattr(world_sqlite, "table_names", listed)

    with pytest.raises(HostedHarnessError) as preview:
        _world_tables(world)
    with pytest.raises(HostedHarnessError) as columns:
        harness_releases.template_source_columns(release)
    for refused in (preview.value, columns.value):
        assert refused.code == "release_invalid"
        assert "\x00" not in refused.message
    assert review_items._world_tables("world/world.sqlite", world) is None
    assert _starting_tables(world) == (None, harness_starting_records._UNREADABLE)


def test_starting_records_take_a_contract_key_holding_a_nul_as_unreadable(tmp_path):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE users (rider_id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO users VALUES ('rdr_1')")
    # The contract declares a key field the world file cannot hold.
    schema = {"users": {_NUL_NAME: "TEXT PRIMARY KEY"}}
    contract = json.dumps({"data_schema": schema}).encode()
    files = {"contract.json": contract, "world.sqlite": path.read_bytes()}

    def read(tables):
        (users,) = tables
        assert _NUL_NAME in users.primary
        return users.lookup(_NUL_NAME, "rdr_1")

    unreadable = (None, harness_starting_records._UNREADABLE)
    assert harness_starting_records._with_tables(files, read) == unreadable


def _nul_named_world(path):
    """A world whose schema row names a table ``a``, a NUL, then ``b``. SQL text ends at
    a NUL, so the name is written into the schema table directly; SQLite builds the
    table itself from its CREATE statement, which names it ``a``."""
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE a (id INTEGER PRIMARY KEY, label TEXT)")
    connection.execute("INSERT INTO a VALUES (1, 'x')")
    connection.execute("CREATE TABLE plain (id INTEGER PRIMARY KEY, label TEXT)")
    connection.execute("INSERT INTO plain VALUES (7, 'y')")
    connection.execute("PRAGMA writable_schema=ON")
    connection.execute(
        "UPDATE sqlite_master SET name = ?, tbl_name = ? WHERE name = 'a'",
        (_NUL_NAME, _NUL_NAME),
    )
    connection.close()
    return path.read_bytes()


def _outcome(read):
    """What a reader makes of a world file: its result, the code it refuses the release
    with, or None when SQLite refuses the file as malformed. A name refusal escaping
    the reader is told apart, so it never passes for SQLite's."""
    try:
        return read()
    except HostedHarnessError as refused:
        return refused.code
    except sqlite3.DatabaseError as malformed:
        if isinstance(malformed, world_sqlite.UnquotableNameError):
            return "unquotable name escaped"
        return None


def test_every_reader_ends_cleanly_on_a_world_file_naming_a_table_with_a_nul(
    tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    world = _nul_named_world(path)

    def listed():
        with world_sqlite.open_world(str(path)) as connection:
            return (
                world_sqlite.table_names(connection),
                world_sqlite.table_names(connection, virtual=False),
            )

    # SQLite refuses the file as malformed, or lists the schema row's name with its NUL;
    # the ordinary tables it built leave that name out.
    names = _outcome(listed)
    assert names in (None, ([_NUL_NAME, "plain"], ["plain"]))
    read = names is not None
    preview = _outcome(lambda: _world_tables(world))
    assert preview == ("release_invalid" if read else None)
    # Template columns read only the ordinary tables, so the row is never quoted there.
    release = _template_release(world, monkeypatch)
    template = _outcome(lambda: harness_releases.template_source_columns(release))
    plain = {"plain": [("id", "INTEGER", 1), ("label", "TEXT", 0)]}
    assert template == (plain if read else None)
    assert review_items._world_tables("world/world.sqlite", world) is None
    assert _starting_tables(world) == (None, harness_starting_records._UNREADABLE)
