"""Topics reads when Postgres is short of shared memory (``pg_memory``).

The database here is made short of shared memory the way a Postgres
container with Docker's default 64 MB /dev/shm is: a SELECT on a Topics
table fails with SQLSTATE 53100 while parallel workers are allowed, and reads
when they are off. Every Topics read path is read once on a database with
enough memory and once on the short one, and must answer the same numbers,
with each failed query read again with parallel workers off.

These tests commit (``transaction=True``): the retry runs only on a
connection in autocommit, as a request's reads are, and the readers
``analytics.prefetch`` starts read on connections of their own.
"""

from __future__ import annotations

import threading

import pytest
from django.core.cache import cache
from django.db import connection, transaction
from django.db.backends.utils import CursorWrapper
from django.db.utils import OperationalError

from tracer.services.topics import (
    changes,
    explore,
    gate,
    org_overview,
    pg_memory,
    split,
    topic_detail,
)
from tracer.tests import test_topics_map_1_read as maps
from tracer.tests._topics import topic
from tracer.tests.test_topics_map_1_read import live_project as live_project
from tracer.tests.test_topics_map_1_read import no_map_lobes as no_map_lobes
from tracer.tests.test_topics_overview_2_reads import EVAL_ID, WINDOW, overview
from tracer.tests.test_topics_overview_2_reads import world as world

pytestmark = pytest.mark.django_db(transaction=True)

WORKERS_SQL = "SHOW max_parallel_workers_per_gather"


def _shortage() -> OperationalError:
    """The error Django raises when Postgres has no shared memory left for a
    parallel query (psycopg's DiskFull, SQLSTATE 53100, wrapped)."""
    import psycopg

    try:
        try:
            raise psycopg.errors.DiskFull("could not resize shared memory segment")
        except psycopg.Error as exc:
            raise OperationalError(str(exc)) from exc
    except OperationalError as wrapped:
        return wrapped


class ShortOfSharedMemory:
    """Postgres without the shared memory a parallel read needs: a SELECT on
    a Topics table, outside a caller's transaction, fails with 53100 while
    parallel workers are on and reads when they are off. Counts both, on
    every thread's connection."""

    def __init__(self):
        self.failed = 0
        self.serial = 0
        self._lock = threading.Lock()

    def install(self, monkeypatch) -> None:
        original = CursorWrapper._execute
        short = self

        def execute(cursor, sql, params, *args):
            text = str(sql).lstrip().upper()
            if '"TRACER_TOPIC' in text and text.startswith(("SELECT", "WITH")):
                with cursor.db.connection.cursor() as raw:
                    raw.execute(WORKERS_SQL)
                    workers = raw.fetchone()[0]
                if workers == "0":
                    with short._lock:
                        short.serial += 1
                elif not cursor.db.in_atomic_block:
                    with short._lock:
                        short.failed += 1
                    raise _shortage()
            return original(cursor, sql, params, *args)

        monkeypatch.setattr(CursorWrapper, "_execute", execute)


@pytest.fixture
def short():
    return ShortOfSharedMemory()


def numbers(value, path: str = "") -> dict[str, float]:
    """Every number in a result, by where it sits."""
    if value is None or isinstance(value, bool):
        return {}
    if isinstance(value, int | float):
        return {path: value}
    found: dict[str, float] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            found.update(numbers(item, f"{path}.{key}"))
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            found.update(numbers(item, f"{path}[{index}]"))
    return found


def read_clean_then_short(read, short, monkeypatch):
    """The read's numbers on a database with enough shared memory, then on
    the short one (no copies kept between)."""
    cache.clear()
    clean = read()
    cache.clear()
    short.install(monkeypatch)
    shorted = read()
    return numbers(clean), numbers(shorted)


def _workers() -> str:
    with connection.cursor() as cursor:
        cursor.execute(WORKERS_SQL)
        return cursor.fetchone()[0]


# ── The helper ──────────────────────────────────────────────────────────────
def test_a_query_short_of_memory_is_read_again_with_parallel_workers_off(
    short, monkeypatch
):
    short.install(monkeypatch)
    default = _workers()
    assert default != "0"

    with pg_memory.parallel_fallback():
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) FROM "tracer_topic"')
            assert cursor.fetchone() == (0,)

    assert short.failed == 1
    assert short.serial == 1
    # Parallel workers were off for that one transaction only.
    assert _workers() == default


def test_without_the_helper_the_query_fails(short, monkeypatch):
    short.install(monkeypatch)
    with pytest.raises(OperationalError) as raised:
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) FROM "tracer_topic"')
    assert pg_memory.short_of_memory(raised.value)
    assert short.serial == 0


def test_a_query_in_the_callers_transaction_is_not_read_again():
    """Inside the caller's transaction the failure has aborted it: the error
    is the caller's to handle, never retried in a transaction it owns."""
    calls = []

    def failing(execute, sql, params, many, context):
        calls.append(sql)
        raise _shortage()

    with pytest.raises(OperationalError):
        with transaction.atomic():
            with pg_memory.parallel_fallback():
                with connection.execute_wrapper(failing):
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT 1")
    assert calls == ["SELECT 1"]


def test_other_failures_are_not_read_again():
    calls = []

    def failing(execute, sql, params, many, context):
        calls.append(sql)
        raise OperationalError("connection closed")

    with pytest.raises(OperationalError):
        with pg_memory.parallel_fallback():
            with connection.execute_wrapper(failing):
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
    assert calls == ["SELECT 1"]


def test_entering_it_twice_installs_it_once():
    with pg_memory.parallel_fallback():
        with pg_memory.parallel_fallback():
            installed = connection.execute_wrappers.count(pg_memory._serial_retry)
    assert installed == 1
    assert pg_memory._serial_retry not in connection.execute_wrappers


def test_every_topics_view_reads_under_it(monkeypatch):
    """The API's Topics views are all gated: a gated view reads under the
    helper."""
    monkeypatch.setattr(gate, "topics_enabled", lambda request: True)
    seen = []

    class View:
        @gate.topics_gated
        def get(self, request):
            seen.append(pg_memory._serial_retry in connection.execute_wrappers)
            return "ok"

    assert View().get(object()) == "ok"
    assert seen == [True]


# ── Every Topics read path ──────────────────────────────────────────────────
def _hurt(world):
    return explore.run(
        "hurt",
        world["project"],
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={
            "run_id": None,
            "run": None,
            "signal": None,
            "eval_id": None,
            "attributes": None,
            "split": None,
            "grid": False,
            "filters": [],
            "rows_lens": "want",
            "unit": "sessions",
        },
        source="live",
    )


READS = {
    "analytics": lambda world: overview(world),
    "topic_detail": lambda world: topic_detail.detail(
        world["project"],
        world["refunds"],
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    ),
    "org_overview": lambda world: org_overview.overview(
        [world["project"]], window=WINDOW, compare="prev7"
    ),
    "split": lambda world: split.split(
        world["project"],
        lens="want",
        prop={"key": EVAL_ID, "type": "eval", "value_type": "string", "label": "Eval"},
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=None,
        topic_ids=None,
        source="live",
        run_id=None,
        filters=[],
    ),
    "hurt": _hurt,
    "changes": lambda world: changes.cards(
        world["project"],
        "want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        filters=[],
    ),
}


@pytest.mark.parametrize("path", sorted(READS))
def test_each_read_answers_the_same_numbers_when_short(path, world, short, monkeypatch):
    clean, shorted = read_clean_then_short(
        lambda: READS[path](world), short, monkeypatch
    )

    assert clean, "the read answered no numbers"
    assert shorted == clean
    assert short.failed > 0
    assert short.serial >= short.failed


def test_the_map_answers_the_same_dots_when_short(
    live_project, no_map_lobes, short, monkeypatch
):
    refunds = topic(live_project, "Refund status")
    maps.layout(live_project, "want")
    maps.group(
        live_project,
        "want",
        refunds,
        12,
        prefix="r",
        outcomes=("resolved", "unresolved", "escalated"),
    )
    maps.group(live_project, "want", refunds, 4, prefix="r-last", days_ago=10)
    maps.group(live_project, "want", None, 3, prefix="o", centre=(6.0, 6.0))

    clean, shorted = read_clean_then_short(
        lambda: maps.model_for(live_project), short, monkeypatch
    )

    # This week: Refund status's 12 and Other's 3.
    assert clean[".meta.total"] == 15
    assert shorted == clean
    assert short.failed > 0
    assert short.serial >= short.failed
