import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from simulate.services import harness_releases
from simulate.services.hosted_harness import HostedHarnessError


def test_generated_sample_value_must_fit_the_sqlite_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit = 1024
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_MAX_BYTES", limit)
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE samples (label TEXT, "
            "display TEXT AS (label || label || '.') VIRTUAL)",
        )
        db.execute("INSERT INTO samples (label) VALUES (?)", ("x" * (limit // 2),))
        db.commit()

    with pytest.raises(HostedHarnessError) as error:
        harness_releases._world_tables(path.read_bytes())

    assert error.value.code == "release_invalid"
    cause = error.value.__cause__
    assert isinstance(cause, sqlite3.DataError)
    assert cause.sqlite_errorcode == sqlite3.SQLITE_TOOBIG


def test_world_sample_counts_all_rows_and_returns_five(tmp_path: Path) -> None:
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY)")
        db.executemany("INSERT INTO orders VALUES (?)", [(i,) for i in range(1, 7)])
        db.commit()

    [table] = harness_releases._world_tables(path.read_bytes())

    assert table["rows"] == 6
    assert table["sample"] == [[1], [2], [3], [4], [5]]
