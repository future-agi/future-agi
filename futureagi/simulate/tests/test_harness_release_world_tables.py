"""A world's tables read back from its SQLite file, whatever their names."""

import gzip
import hashlib
import io
import sqlite3
import tarfile
import tempfile
from types import SimpleNamespace

import pytest

from simulate.services import harness_releases
from simulate.services.harness_releases import _world_tables
from simulate.services.harness_versioning import review_items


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
        "PRAGMA table_list is unavailable"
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
    # Names that only read back when quoted.
    connection.execute('CREATE TABLE "a""b" (id INTEGER NOT NULL)')
    connection.execute('CREATE TABLE "my table" (v TEXT)')
    connection.close()
    release = _template_release(path.read_bytes(), monkeypatch)

    tables = harness_releases.template_source_columns(release)

    assert tables == {
        "orders": [("id", "INTEGER", 1), ("note", "TEXT", 1), ("extra", "TEXT", 0)],
        lookalike: [("label", "TEXT", 0), ("weight", "REAL", 0)],
        "sqlite": [("v", "TEXT", 0)],
        'a"b': [("id", "INTEGER", 1)],
        "my table": [("v", "TEXT", 0)],
    }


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
