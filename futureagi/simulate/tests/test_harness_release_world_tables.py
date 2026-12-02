"""A world's tables read back from its SQLite file, whatever their names."""

import sqlite3

from simulate.services.harness_releases import _world_tables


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
