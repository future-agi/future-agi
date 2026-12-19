"""Cheap teardown for transactional tests. pytest.ini loads this as a plugin.

Django ends every ``transaction=True`` test with ``flush``: one TRUNCATE of
every table, then ``post_migrate``, which writes the content types, the
permissions and the other seed rows again. Here the first teardown in a
process still does that, and the rows it leaves become the baseline. Later
teardowns delete what the test wrote and keep the baseline rows: no TRUNCATE,
no signal. A teardown that cannot reach the baseline that way runs the full
flush, which is always correct.

One difference from a flush: DELETE leaves dead rows in a table where TRUNCATE
left an empty file, so a query with no ORDER BY is not promised insertion
order. To run without this plugin: ``pytest -p no:tfc.tests.fast_flush``.

pytest imports this module before Django settings exist, so Django is
imported inside the functions.
"""

from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING
from unittest import mock

import pytest

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.test import TransactionTestCase

# A DELETE reads every page a table still holds, dead rows included. Above
# this total the full flush is cheaper, and its TRUNCATE gives the pages back.
MAX_DELETE_BYTES = 32 * 1024 * 1024

# Every table the flush reaches: Django's own, and each table with a foreign
# key into one of them, which TRUNCATE ... CASCADE empties too.
_TABLES_SQL = """
WITH RECURSIVE reached(id) AS (
    SELECT to_regclass(quote_ident(name))::oid FROM unnest(%s::text[]) AS name
  UNION
    SELECT fk.conrelid
    FROM pg_constraint AS fk JOIN reached ON fk.confrelid = reached.id
    WHERE fk.contype = 'f'
)
SELECT c.oid::regclass::text, c.relkind::text, pg_relation_size(c.oid::regclass)
FROM pg_class AS c JOIN reached ON c.oid = reached.id
ORDER BY 1
"""

_USED_SQL = """
SELECT name, pg_relation_size(to_regclass(name)) FROM unnest(%s::text[]) AS name
"""

# Deletes the rows the baseline does not hold and returns how many rows stay.
_KEEP_SEED_SQL = """
WITH gone AS (
    DELETE FROM {table} AS each_row
    WHERE md5(each_row::text) NOT IN (SELECT unnest(%s::text[]))
    RETURNING 1
)
SELECT (SELECT count(*) FROM {table}) - (SELECT count(*) FROM gone)
"""


@dataclass(frozen=True)
class Baseline:
    """The rows one full flush left in a database."""

    tables: tuple[str, ...]  # every table the flush reaches, as SQL names
    seed: dict[str, frozenset[str]]  # table -> md5 of each row post_migrate wrote


class _SeedRowsChanged(Exception):
    pass


def take_baseline(connection: BaseDatabaseWrapper) -> Baseline | None:
    """Record what a full flush just left. None: this database keeps the full flush."""
    if connection.vendor != "postgresql":
        return None
    with connection.cursor() as cursor:
        # session_replication_role (see fast_flush) is a superuser setting.
        cursor.execute("SHOW is_superuser")
        if cursor.fetchone()[0] != "on":
            return None
        names = connection.introspection.django_table_names(
            only_existing=True, include_views=False
        )
        cursor.execute(_TABLES_SQL, [names])
        tables = cursor.fetchall()
        # A partitioned table has size 0, so its rows would go unseen.
        if any(kind != "r" for _, kind, _ in tables):
            return None
        seed = {}
        for table, _, size in tables:
            if not size:
                continue
            cursor.execute(f"SELECT md5(each_row::text) FROM {table} AS each_row")
            rows = cursor.fetchall()
            hashes = frozenset(row[0] for row in rows)
            if len(hashes) != len(rows):
                return None  # duplicate rows: a hash set cannot describe them
            if hashes:
                seed[table] = hashes
    return Baseline(tuple(table for table, _, _ in tables), seed)


def fast_flush(connection: BaseDatabaseWrapper, baseline: Baseline) -> str | None:
    """Delete what a test wrote, down to ``baseline``.

    Return None when the database holds exactly the baseline rows again.
    Otherwise return the reason: nothing was changed, and the caller runs the
    full flush.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction

    with connection.cursor() as cursor:
        cursor.execute(_USED_SQL, [list(baseline.tables)])
        used = {name: size for name, size in cursor.fetchall() if size}
    if not baseline.seed.keys() <= used.keys():
        return "a seed table was emptied"
    if sum(used.values()) > MAX_DELETE_BYTES:
        return "the tables are too large to delete from"
    if not used:
        return None
    try:
        from accounts.services.hard_erase_sql import sql_authority

        with (
            transaction.atomic(using=connection.alias),
            sql_authority(connection.alias, "erase"),
            connection.cursor() as cursor,
        ):
            # No foreign-key triggers: one DELETE per table, in any order.
            cursor.execute("SET LOCAL session_replication_role = replica")
            # TRUNCATE waited for a writer that was still inside a transaction.
            # A DELETE alone would not see that writer's rows.
            cursor.execute(f"LOCK TABLE {', '.join(used)} IN EXCLUSIVE MODE")
            for table in used:
                hashes = baseline.seed.get(table)
                if hashes is None:
                    cursor.execute(f"DELETE FROM {table}")
                    continue
                cursor.execute(_KEEP_SEED_SQL.format(table=table), [list(hashes)])
                if cursor.fetchone()[0] != len(hashes):
                    raise _SeedRowsChanged
    except _SeedRowsChanged:
        return "a seed row was changed or deleted"
    # post_migrate did this on every flush; a test may have cached a content
    # type whose row is now deleted.
    ContentType.objects.clear_cache()
    return None


_baselines: dict[str, Baseline | None] = {}
# Seconds per teardown, under "fast" or under the reason for the full flush.
_seconds: defaultdict[str, list[float]] = defaultdict(list)


def _teardown(
    case: TransactionTestCase, full_flush: Callable[[TransactionTestCase], None]
) -> None:
    """``TransactionTestCase._fixture_teardown`` for the test session."""
    from django.db import DatabaseError, connections

    started = time.perf_counter()
    aliases = list(case._databases_names(include_mirrors=False))
    # These two flush without post_migrate, so they leave another state.
    plain = case.available_apps is None and not case.serialized_rollback

    def fast(alias: str) -> str | None:
        baseline = _baselines.get(alias)
        if baseline is None:
            return "no baseline"
        try:
            return fast_flush(connections[alias], baseline)
        except DatabaseError as error:
            # Rolled back. The full flush is always correct, and the session
            # summary shows this reason.
            return f"{type(error).__name__}: {error}".splitlines()[0][:120]

    # reset_sequences moved every sequence back to 1 in setup, below the ids
    # the seed rows hold. The full flush writes the seed rows again from there.
    if not plain or case.reset_sequences:
        why: str | None = "the test asked for it"
    else:
        why = next(filter(None, map(fast, aliases)), None)
    if why is not None:
        for alias in aliases:
            _baselines[alias] = None
        full_flush(case)
        if plain:
            for alias in aliases:
                _baselines[alias] = take_baseline(connections[alias])
    _seconds[why or "fast"].append(time.perf_counter() - started)


@pytest.fixture(autouse=True, scope="session")
def _fast_transactional_teardown() -> Iterator[None]:
    from django.test import TransactionTestCase

    full_flush = TransactionTestCase._fixture_teardown

    def teardown(case: TransactionTestCase) -> None:
        _teardown(case, full_flush)

    with mock.patch.object(TransactionTestCase, "_fixture_teardown", teardown):
        yield


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """One line per process: the teardowns on the fast path, and the others by reason."""
    summary = {
        outcome: {"n": len(seconds), "median_s": round(statistics.median(seconds), 4)}
        for outcome, seconds in _seconds.items()
        if seconds
    }
    if summary:
        terminalreporter.write_line("fast_flush " + json.dumps(summary))
