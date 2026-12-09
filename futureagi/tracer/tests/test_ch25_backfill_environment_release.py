"""ch25_backfill --environment-release: the schema 028 backfill pass.

Opt-in, scoped to explicit projects, dry run unless --execute, batched by
--batch-size. Every test runs against a recording fake ClickHouse client; no
real database is touched.
"""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from tracer.management.commands import ch25_backfill
from tracer.management.commands.ch25_backfill import (
    _DIMENSION_KEYS,
    Command,
    derive_environment_release,
)

PROJECT = "00000000-0000-4000-8000-000000000001"


def _row(span_id, strings=None, numbers=None, bools=None, resource=None):
    resource = resource or {}
    return (
        span_id,
        strings or {},
        numbers or {},
        bools or {},
        *[resource.get(key) for key in _DIMENSION_KEYS],
    )


class _Result:
    def __init__(self, rows):
        self.result_rows = rows


class _FakeClient:
    """Serves the default-valued rows in id order, honouring after_id / limit."""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda r: r[0])
        self.queries = []
        self.commands = []

    def query(self, sql, parameters=None, **_):
        self.queries.append((sql, parameters))
        after = parameters["after_id"]
        rows = [r for r in self.rows if r[0] > after][: parameters["limit"]]
        return _Result(rows)

    def command(self, sql, parameters=None, settings=None, **_):
        self.commands.append((sql, parameters, settings))


@pytest.fixture
def fake(monkeypatch):
    client = _FakeClient(
        [
            _row("s1", resource={"deployment.environment": "production"}),
            _row("s2", strings={"langfuse.environment": "staging"}),
            _row("s3"),
            _row(
                "s4",
                resource={
                    "deployment.environment": "production",
                    "service.version": "1.2.3",
                },
            ),
            _row("s5", resource={"deployment.environment": "production"}),
        ]
    )
    monkeypatch.setattr(Command, "_ch_client", lambda self: client)

    def _no_subprocess(*_a, **_k):
        raise AssertionError("the span backfill script must not run")

    monkeypatch.setattr("subprocess.call", _no_subprocess)
    return client


def _run(*args):
    out = StringIO()
    call_command("ch25_backfill", "--environment-release", *args, stdout=out)
    return out.getvalue()


def test_derivation_reuses_the_adapter_precedence():
    assert derive_environment_release(_row("a")) == ("default", "")
    assert derive_environment_release(
        _row(
            "a",
            strings={"deployment.environment": "span-env"},
            resource={"langfuse.environment": "res-env", "service.version": "2"},
        )
    ) == ("span-env", "2")
    # Typed maps: a float renders without ".0", a bool as "true".
    assert derive_environment_release(
        _row("a", numbers={"service.version": 2.0}, bools={"langfuse.environment": 1})
    ) == ("true", "2")


def test_requires_an_explicit_project(fake):
    with pytest.raises(CommandError, match="--project-id"):
        _run("--execute")
    assert fake.queries == [] and fake.commands == []


def test_dry_run_by_default_writes_nothing(fake):
    out = _run("--project-id", PROJECT)
    assert fake.commands == []
    assert "DRY RUN" in out
    assert "would update 4" in out


def test_dry_run_flag_wins_over_execute(fake):
    _run("--project-id", PROJECT, "--execute", "--dry-run")
    assert fake.commands == []


def test_execute_updates_in_batches_scoped_to_the_project(fake):
    out = _run("--project-id", PROJECT, "--execute", "--batch-size", "2")
    assert "updated 4" in out

    # Batched reads: 5 rows at 2 per batch, keyset on id.
    assert [p["after_id"] for _, p in fake.queries] == ["", "s2", "s4"]
    for sql, params in fake.queries:
        assert "FROM spans FINAL" in sql
        assert "project_id = %(project_id)s" in sql
        assert params["project_id"] == PROJECT
        assert params["limit"] == 2

    updates = [(p["environment"], p["release"], p["ids"]) for _, p, _ in fake.commands]
    assert updates == [
        ("production", "", ("s1",)),
        ("staging", "", ("s2",)),
        ("production", "1.2.3", ("s4",)),
        ("production", "", ("s5",)),
    ]
    for sql, params, settings in fake.commands:
        assert sql.startswith("ALTER TABLE spans UPDATE environment = %(environment)s")
        # Parameterised, scoped to the project, never overwriting a set value.
        assert "project_id = %(project_id)s" in sql
        assert "id IN %(ids)s" in sql
        assert "environment = %(default_environment)s AND release = ''" in sql
        assert params["project_id"] == PROJECT
        assert params["default_environment"] == "default"
        assert settings == {"mutations_sync": 1}
        assert "production" not in sql and "staging" not in sql


def test_help_warns_against_unapproved_runs():
    text = ch25_backfill.ENVIRONMENT_RELEASE_HELP
    assert "never run it against real or staging data" in text.lower()
    assert "explicit approval" in text


def test_execute_sends_bounded_updates_for_a_large_batch(monkeypatch):
    """One batch of 50,000 spans sharing a value must not become one ALTER whose
    inlined id list exceeds ClickHouse's 256 KiB query text limit."""
    total = 50_000
    rows = [
        _row(
            f"span-{index:012d}",
            resource={"deployment.environment": "production"},
        )
        for index in range(total)
    ]
    client = _FakeClient(rows)
    monkeypatch.setattr(Command, "_ch_client", lambda self: client)

    out = _run("--project-id", PROJECT, "--execute", "--batch-size", "50000")

    assert f"updated {total}" in out
    sent = []
    for sql, params, _ in client.commands:
        assert len(params["ids"]) <= 2000
        rendered = sql.replace(
            "%(ids)s", "(" + ",".join(f"'{i}'" for i in params["ids"]) + ")"
        )
        assert len(rendered.encode()) < 256 * 1024
        sent.extend(params["ids"])
    assert sorted(sent) == sorted(row[0] for row in rows)
    assert len(client.commands) == total // 2000
