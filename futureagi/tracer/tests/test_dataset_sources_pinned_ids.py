"""Pinned IDs select sources by identity; only discovery implies a recent window."""

import sqlite3
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.dataset_sources import preview_sources

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
PROJECT = SimpleNamespace(id="project", organization_id="org")


@pytest.fixture
def preview():
    # Execute the emitted WHERE/ORDER/LIMIT on a local fixture, adapting just
    # ClickHouse parameter binding. The ``spans`` view is the FINAL state: the
    # ReplacingMergeTree(_version, is_deleted) engine drops deleted rows.
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE stored_spans (id, trace_id, trace_session_id, name, "
            "start_time, project_id, org_id, is_deleted, parent_span_id)"
        )
        db.execute(
            "CREATE VIEW spans AS SELECT * FROM stored_spans WHERE is_deleted = 0"
        )

        def row(span, trace, days, parent="", project="project", org="org", deleted=0):
            start = (NOW - timedelta(days=days)).isoformat()
            return span, trace, None, span, start, project, org, deleted, parent

        db.executemany(
            "INSERT INTO stored_spans VALUES (?,?,?,?,?,?,?,?,?)",
            [
                row("old-root", "old", 20),
                row("old-child", "old", 20, "old-root"),
                row("new-root", "new", 1),
                row("new-child", "new", 1, "new-root"),
                row("other", "unselected", 2),
                row("old-child", "old", 1, project="other-project"),
                row("old-child", "old", 1, org="other-org"),
                row("old-child", "old", 1, deleted=1),
            ],
        )

        def query(sql, parameters, settings=None):
            bindings = {}
            for key, value in parameters.items():
                if isinstance(value, tuple):
                    names = [f"{key}_{i}" for i in range(len(value))]
                    bindings.update(zip(names, value, strict=True))
                    placeholder = "(" + ",".join(f":{name}" for name in names) + ")"
                else:
                    placeholder = f":{key}"
                    bindings[key] = (
                        value.isoformat() if isinstance(value, datetime) else value
                    )
                sql = sql.replace(f"%({key})s", placeholder)
            return SimpleNamespace(
                result_rows=[
                    (*cols, datetime.fromisoformat(start))
                    for *cols, start in db.execute(sql, bindings)
                ]
            )

        reader = SimpleNamespace(_client=SimpleNamespace(query=query))
        with (
            patch(
                "tracer.services.dataset_sources.get_reader",
                return_value=nullcontext(reader),
            ),
            patch("tracer.services.dataset_sources.timezone.now", return_value=NOW),
        ):
            yield lambda options: preview_sources(
                PROJECT, {"failures_only": False, **options}
            )


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (
            {"source_kind": "spans", "span_ids": ["old-child", "new-child"]},
            ["new-child", "old-child"],
        ),
        (
            {"source_kind": "traces", "trace_ids": ["old", "new"]},
            ["new-root", "old-root"],
        ),
        ({"source_kind": "traces"}, ["new-root", "other"]),
        ({"source_kind": "traces", "trace_ids": []}, []),
    ],
)
def test_preview_pinned_vs_discovery(preview, options, expected):
    result = preview(options)
    assert [item["span_id"] for item in result["items"]] == expected
    assert not result["limited"]
