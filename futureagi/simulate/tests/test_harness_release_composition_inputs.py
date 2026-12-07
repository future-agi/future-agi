import sqlite3
from types import SimpleNamespace

import pytest

from simulate.services import harness_composition_edits as edits
from simulate.services import harness_releases as releases
from simulate.services import harness_run_report as reports
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_designs import _archive


def _job(composition):
    return SimpleNamespace(
        id="test", payload={"metadata": {"release_composition": composition}}
    )


def test_composition_revision_and_workspace_share_the_required_release():
    composition = {"suite": {"digest": "suite-v1"}}
    assert edits.composition_revision(_job(composition)) == "suite-v1"
    for operation in (edits.composition_revision, edits.composition_workspace_archive):
        with pytest.raises(HostedHarnessError) as error:
            operation(_job(None))
        assert error.value.code == "composition_missing"


def test_release_archive_preserves_empty_and_nested_files():
    files = {"empty.txt": b"", "world/world.sqlite": b"world"}
    assert releases.archive_files(_archive(files)) == files


def test_world_tables_reads_a_table_whose_name_needs_quoting(tmp_path):
    name = 'x"; DROP TABLE y; --'
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path)
    quoted = '"x""; DROP TABLE y; --"'
    connection.execute(f"CREATE TABLE {quoted} (id INTEGER, label TEXT)")
    connection.execute(f"INSERT INTO {quoted} VALUES (1, 'one')")
    connection.execute("CREATE TABLE y (id INTEGER)")
    connection.executemany("INSERT INTO y VALUES (?)", [(1,), (2,)])
    connection.commit()
    connection.close()

    assert releases._world_tables(path.read_bytes()) == [
        {
            "name": name,
            "columns": ["id", "label"],
            "types": {"id": "INTEGER", "label": "TEXT"},
            "rows": 1,
            "sample": [[1, "one"]],
        },
        # The name is read as one identifier; y is listed on its own with its own rows.
        {
            "name": "y",
            "columns": ["id"],
            "types": {"id": "INTEGER"},
            "rows": 2,
            "sample": [[1], [2]],
        },
    ]


def test_world_table_identifiers_are_quoted_and_must_be_non_empty_without_nul():
    assert releases._sqlite_identifier("plain") == '"plain"'
    assert releases._sqlite_identifier('a "b"') == '"a ""b"""'
    hostile = 'x"; DROP TABLE y; --'
    assert releases._sqlite_identifier(hostile) == '"x""; DROP TABLE y; --"'
    for name in ("", "a\x00b"):
        with pytest.raises(HostedHarnessError) as error:
            releases._sqlite_identifier(name)
        assert error.value.code == "release_invalid"


def test_composition_with_no_environment_releases_has_no_stage_outputs():
    assert releases.composition_stage_outputs(_job({"environment": []})) == []


def test_run_report_handles_a_missing_suite(monkeypatch):
    monkeypatch.setattr(reports, "_visible", lambda *args: None)
    run = _job({"suite": {"digest": "deleted"}})
    with pytest.raises(HostedHarnessError) as error:
        reports.run_report(
            SimpleNamespace(organization=None), run, {"suite": {"digest": "deleted"}}
        )
    assert error.value.code == "release_not_found"
