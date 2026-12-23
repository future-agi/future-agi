"""The migration that has the Topics hours marked, run beside writers.

- It goes in and comes out while units are written, in either order of the
  two tables, without a deadlock: no transaction of it holds both tables'
  locks. A table it cannot have in time is tried again, and the writers go
  on in between.
- A run that failed part way is run again as it is, and every project that
  held units is counted from its units again, whatever was counted meanwhile.
- Two runs at once both succeed, and leave what one run leaves.
- A reversal that gives up part way puts back what it had taken out, and no
  count is used from its first step on until the hours are counted again.
- Triggers that are gone are put back by the ``backfill_topic_hour_counts``
  command, without reversing it.
"""

from __future__ import annotations

import importlib
import pkgutil
import threading
import time
from io import StringIO
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.auth.management import create_permissions
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext

from tracer import migrations
from tracer.models.topics import (
    TopicAssignment,
    TopicHourCount,
    TopicHourCountState,
    TopicHourMark,
    TopicSessionFact,
)
from tracer.services.topics import hour_counts, store
from tracer.tests import test_topics_hour_counts as counts
from tracer.tests import test_topics_overview_2_reads as reads
from tracer.tests.test_topics_overview_2_reads import at, fact

pytestmark = pytest.mark.django_db

world = reads.world

(NAME,) = (
    module.name
    for module in pkgutil.iter_modules(migrations.__path__)
    if module.name.endswith("_topic_hour_counts")
)
migration = importlib.import_module(f"tracer.migrations.{NAME}")


def _install() -> None:
    with connection.schema_editor(atomic=False) as editor:
        migration.install(apps, editor)


def _uninstall() -> None:
    with connection.schema_editor(atomic=False) as editor:
        migration.uninstall(apps, editor)


def _rows(sql: str, *params) -> list:
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def _there() -> tuple[int, int, int]:
    """How many of its triggers, functions and tables are in the database."""
    triggers = _rows("SELECT 1 FROM pg_trigger WHERE tgname LIKE 'topic_hour_%%'")
    functions = _rows("SELECT 1 FROM pg_proc WHERE proname LIKE 'topic_hour_%%'")
    made = {apps.get_model("tracer", name)._meta.db_table for name in migration.TABLES}
    tables = made & set(connection.introspection.table_names())
    return len(triggers), len(functions), len(tables)


@pytest.fixture
def out(world, monkeypatch):
    """The world as it was before the migration; the database whole again
    after the test."""
    monkeypatch.setattr(migration, "PAUSE_S", 0.1)
    _uninstall()
    assert _there() == (0, 0, 0)
    yield world
    monkeypatch.undo()
    _install()
    assert _there() == (6, 6, 3)


class _Writer:
    """A transaction on a connection of its own that makes its writes one at
    a time, as ``step`` asks; ``end`` commits it and raises what it met."""

    def __init__(self, *writes):
        self.error: BaseException | None = None
        self._go = threading.Semaphore(0)
        self._done = threading.Semaphore(0)
        self._thread = threading.Thread(target=self._run, args=(writes,))
        self._thread.start()

    def _run(self, writes):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL deadlock_timeout = '200ms'")
                for write in writes:
                    assert self._go.acquire(timeout=60)
                    write()
                    self._done.release()
                assert self._go.acquire(timeout=60)
        except BaseException as exc:  # noqa: BLE001 - raised by ``end``
            self.error = exc
        finally:
            self._done.release()
            connections.close_all()

    def step(self, wait: bool = True) -> None:
        self._go.release()
        if wait:
            assert self._done.acquire(timeout=30)
            assert self.error is None, self.error

    def commit(self) -> None:
        """Commits as soon as its writes are made, without waiting for it."""
        self._go.release()

    def end(self) -> None:
        self.commit()
        self._thread.join(60)
        assert not self._thread.is_alive()
        if self.error is not None:
            raise self.error


def _in_thread(work) -> tuple[threading.Thread, list]:
    errors: list = []

    def run():
        try:
            work()
        except Exception as exc:  # noqa: BLE001 - asserted by the test
            errors.append(exc)
        finally:
            connections.close_all()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


TABLE_LOCKS = """
SELECT pid, granted, array_agg(DISTINCT relation::regclass::text)
FROM pg_locks WHERE locktype = 'relation'
  AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND mode IN ('ShareRowExclusiveLock', 'AccessExclusiveLock')
  AND relation IN ('tracer_topic_session_fact'::regclass,
                   'tracer_topic_assignment'::regclass)
GROUP BY pid, granted
"""


def _wait_for(condition, seconds: float = 20) -> bool:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _unit(world):
    (unit,) = store.facts(world["project"], window=reads.WINDOW).filter(
        metrics__error_count=2
    )
    return unit


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", [_install, _uninstall])
def test_it_runs_beside_writers_of_both_orders(out, change):
    """A drain writes a unit's fact, then its assignments; an erasure the
    assignments, then the facts. Each has made its first write when the
    migration comes, and makes its second while the migration waits."""
    if change is _uninstall:
        _install()
    project = out["project"]
    unit = _unit(out)
    ids = {f.pk for f in store.facts(project)} - {unit.pk}
    drain = _Writer(
        lambda: TopicSessionFact.no_workspace_objects.filter(pk=unit.pk).update(
            outcome="resolved"
        ),
        lambda: TopicAssignment.no_workspace_objects.filter(fact_id=unit.pk).update(
            topic_id=out["billing"].id
        ),
    )
    erasure = _Writer(
        lambda: TopicAssignment.no_workspace_objects.filter(fact_id__in=ids).update(
            sub_topic_id=None
        ),
        lambda: TopicSessionFact.no_workspace_objects.filter(pk__in=ids).update(
            feeling="neutral"
        ),
    )
    drain.step()
    erasure.step()
    held: list = []
    running, errors = _in_thread(change)
    try:
        assert _wait_for(
            lambda: any(not granted for _, granted, _ in _rows(TABLE_LOCKS))
        )
        drain.step(wait=False)
        erasure.step(wait=False)

        def ended() -> bool:
            held.extend(tables for _, granted, tables in _rows(TABLE_LOCKS) if granted)
            return not running.is_alive()

        time.sleep(0.5)
        # Whichever can goes first: the migration has one table then, and the
        # other writer is still to end.
        drain.commit()
        erasure.commit()
        assert _wait_for(ended, 60)
        drain.end()
        erasure.end()
    finally:
        running.join(60)
    assert errors == []
    # Never both tables' at once.
    assert all(len(tables) == 1 for tables in held)
    assert _there() == ((6, 6, 3) if change is _install else (0, 0, 0))
    if change is _install:
        assert hour_counts.roll_up(project.id)["left"] is None
        counts.assert_counts_whole(project)
        counts.assert_reads_exact(project)


@pytest.mark.django_db(transaction=True)
def test_a_table_it_cannot_have_in_time_is_tried_again(out, monkeypatch):
    project = out["project"]
    monkeypatch.setattr(migration, "LOCK_TIMEOUT", "200ms")
    unit = _unit(out)
    long_write = _Writer(
        lambda: TopicSessionFact.no_workspace_objects.filter(pk=unit.pk).update(
            outcome="resolved"
        )
    )
    long_write.step()
    tries: list = []

    def pause(seconds):
        tries.append(1)
        time.sleep(seconds)

    monkeypatch.setattr(migration, "time", SimpleNamespace(sleep=pause))
    running, errors = _in_thread(_install)
    # Another project's drain, say, goes on between two tries.
    for _ in range(3):
        fact(project, out["refunds"], at(hours=3))
    assert _wait_for(lambda: len(tries) >= 3)
    assert running.is_alive()
    long_write.end()
    running.join(60)
    assert errors == []
    assert _there() == (6, 6, 3)
    assert hour_counts.roll_up(project.id)["left"] is None
    counts.assert_counts_whole(project)


WAITING = """
SELECT DISTINCT pid FROM pg_locks WHERE NOT granted
  AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""


@pytest.mark.django_db(transaction=True)
def test_two_runs_at_once_take_turns(out, monkeypatch):
    """Two replicas that start together: both runs are at work when a long
    write lets go of the facts, and the second finds what the first made."""
    project = out["project"]
    monkeypatch.setattr(migration, "LOCK_TIMEOUT", "20s")
    unit = _unit(out)
    long_write = _Writer(
        lambda: TopicSessionFact.no_workspace_objects.filter(pk=unit.pk).update(
            outcome="resolved"
        )
    )
    long_write.step()
    runs = [_in_thread(_install) for _ in range(2)]
    try:
        both = _wait_for(lambda: len(_rows(WAITING)) == 2)
    finally:
        long_write.end()
        for running, _ in runs:
            running.join(60)
    assert [errors for _, errors in runs] == [[], []]
    assert both
    assert _there() == (6, 6, 3)
    assert hour_counts.missing() == []
    assert hour_counts.roll_up(project.id)["left"] is None
    counts.assert_counts_whole(project)
    counts.assert_reads_exact(project)


@pytest.mark.django_db(transaction=True)
def test_django_finds_nothing_to_add_after_it(out):
    """Django adds the content types and permissions it finds missing after a
    migrate, so of two runs that end together one would fail on the other's.
    The new tables' are there once their step is done, as Django has them."""
    tracer = apps.get_app_config("tracer")
    ours = ContentType.objects.filter(
        app_label="tracer", model__in=[name.lower() for name in migration.TABLES]
    )

    def called() -> set:
        found = Permission.objects.filter(content_type__in=ours)
        return set(found.values_list("content_type__model", "codename", "name"))

    create_permissions(tracer, verbosity=0)
    as_django = called()
    assert len(as_django) == 12
    ours.delete()
    _install()
    assert called() == as_django
    with CaptureQueriesContext(connection) as asked:
        create_permissions(tracer, verbosity=0)
    assert [q["sql"] for q in asked if "INSERT" in q["sql"]] == []


@pytest.mark.django_db(transaction=True)
def test_a_run_that_failed_is_run_again(out, monkeypatch):
    """It gives up on the assignments, whose triggers go in last: the facts'
    are in, and nothing is counted from its counts yet."""
    project = out["project"]
    monkeypatch.setattr(migration, "LOCK_TIMEOUT", "100ms")
    monkeypatch.setattr(migration, "TRIES", 2)
    unit = _unit(out)
    placed = TopicAssignment.no_workspace_objects.filter(fact_id=unit.pk)
    long_write = _Writer(lambda: placed.update(topic_id=out["billing"].id))
    long_write.step()
    with pytest.raises(OperationalError):
        _install()
    long_write.end()
    assert _there() == (3, 6, 3)
    state = TopicHourCountState.objects.get()
    assert state.project_id == project.id and state.marked_at is None
    assert hour_counts.reading(project, "want", reads.WINDOW) is None
    counts.assert_reads_exact(project)

    # Were anything counted now, a move after it would be marked by nothing.
    assert hour_counts.roll_up(project.id) == {"hours": 0, "left": "triggers"}
    placed.filter(lens="want").update(topic_id=out["new"].id)
    assert not TopicHourMark.objects.filter(project=project).exists()
    assert hour_counts.reading(project, "want", reads.WINDOW) is None
    counts.assert_reads_exact(project)

    monkeypatch.undo()
    _install()
    assert _there() == (6, 6, 3)
    assert TopicHourCountState.objects.get().marked_at is None
    counts.assert_reads_exact(project)
    assert hour_counts.roll_up(project.id)["left"] is None
    counts.assert_counts_whole(project)
    counts.assert_reads_exact(project)
    # And once more changes nothing but what waits to be counted.
    _install()
    assert _there() == (6, 6, 3)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("held", ["facts", "counts", "facts, then assignments"])
def test_a_reversal_that_gives_up_leaves_no_count_in_use(out, monkeypatch, held):
    """The assignments' triggers are off when it cannot have the facts, or a
    table to drop, which a long read keeps from it. The migration stays
    applied, so they are put back; where the assignments cannot be had again
    either, no count is used without them. (An update of facts keeps the
    assignments from it too, as its trigger looks its units up there: then
    nothing is off yet.)"""
    project = out["project"]
    _install()
    assert hour_counts.roll_up(project.id)["left"] is None
    counts.assert_counts_whole(project)
    # One whose units are all gone: its next ones could go unmarked too.
    empty = counts.another_project(project, "Empty")
    assert hour_counts.roll_up(empty.id)["left"] is None
    assert hour_counts.reading(empty, "want", reads.WINDOW) is not None
    monkeypatch.setattr(migration, "LOCK_TIMEOUT", "100ms")
    monkeypatch.setattr(migration, "TRIES", 2)
    placed = TopicAssignment.no_workspace_objects.filter(fact_id=_unit(out).pk)
    read = (
        TopicHourCount.objects
        if held == "counts"
        else TopicSessionFact.no_workspace_objects
    )
    long_ones = [_Writer(lambda: list(read.values_list("pk")[:1]))]
    if held == "facts, then assignments":
        long_ones.append(_Writer(lambda: placed.update(sub_topic_id=None)))
    long_ones[0].step()

    started: list = []
    counted: list = []

    def before_another_try(seconds):
        # The assignments' triggers are off, and were it stopped here nothing
        # would put them back: no count is in use already.
        assert _there()[0] < 6
        for of in (project, empty):
            counted.append(hour_counts.reading(of, "want", reads.WINDOW))
        if len(long_ones) > 1 and not started:
            started.append(1)
            long_ones[1].step()
        time.sleep(seconds)

    monkeypatch.setattr(migration, "time", SimpleNamespace(sleep=before_another_try))
    try:
        with pytest.raises(OperationalError):
            _uninstall()
        put_back = held != "facts, then assignments"
        assert _there() == ((6, 6, 3) if put_back else (3, 6, 3))
        assert bool(started) is not put_back
        assert counted and set(counted) == {None}
        # Whatever is written next, and whether it is marked, no page is
        # wrong: every project is read from its units.
        states = TopicHourCountState.objects.values_list("project", "marked_at")
        assert dict(states) == {project.pk: None, empty.pk: None}
        assert hour_counts.reading(project, "want", reads.WINDOW) is None
        fact(project, out["refunds"], at(hours=3))
        counts.assert_reads_exact(project)
    finally:
        for long_one in long_ones:
            long_one.end()
    counts.assert_reads_exact(project)
    if not put_back:
        assert hour_counts.missing() == [
            f"topic_hour_mark_asg_{event}" for event in ("ins", "upd", "del")
        ]
        assert hour_counts.roll_up(project.id) == {"hours": 0, "left": "triggers"}
        assert hour_counts.reading(project, "want", reads.WINDOW) is None
        counts.assert_reads_exact(project)
        _install()
    # The hours are counted again as after the upgrade.
    assert hour_counts.missing() == []
    assert hour_counts.roll_up(project.id)["left"] is None
    counts.assert_counts_whole(project)
    counts.assert_reads_exact(project)
    # And a reversal that has the tables goes through, and through again.
    for _ in range(2):
        _uninstall()
        assert _there() == (0, 0, 0)


@pytest.mark.django_db(transaction=True)
def test_an_hour_emptied_before_the_marks_were_in_keeps_no_count(out, monkeypatch):
    """Counted, then emptied while nothing marked it: marking every hour
    marks the ones that hold counts too, and their lens."""
    project = out["project"]
    _install()
    assert hour_counts.roll_up(project.id)["left"] is None
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE tracer_topic_assignment DISABLE TRIGGER USER")
        cursor.execute("DELETE FROM tracer_topic_assignment WHERE lens = 'short'")
        cursor.execute("ALTER TABLE tracer_topic_assignment ENABLE TRIGGER USER")
        cursor.execute(migration.PENDING)
    assert hour_counts.roll_up(project.id)["left"] is None
    counts.assert_counts_whole(project)
    counts.assert_reads_exact(project)


def test_it_lists_the_projects_that_hold_units(world):
    project = world["project"]
    TopicHourCountState.objects.all().delete()
    with connection.cursor() as cursor:
        cursor.execute(migration.PENDING)
        cursor.execute(migration.PENDING)
    state = TopicHourCountState.objects.get()
    assert state.project_id == project.id and state.marked_at is None


def test_the_roll_up_looks_for_the_lock_the_writers_take():
    assert hour_counts.WRITER_LOCK == migration.WRITER_LOCK
    (body,) = (f for f in migration.FUNCTIONS if "topic_hour_mark_fact_upd" in f)
    # Held before the assignments are looked for.
    assert 0 < body.index("pg_advisory_xact_lock_shared") < body.index("INSERT INTO")


def test_the_roll_up_looks_for_every_trigger_that_marks():
    made = {f"topic_hour_mark_{name}": on for name, on, *_ in migration.TRIGGERS}
    assert hour_counts.TRIGGERS == made and len(made) == 6
    assert hour_counts.missing() == hour_counts.gone() == []
    assert hour_counts.MIGRATION == migration.__name__


@pytest.mark.django_db(transaction=True)
def test_the_command_puts_back_the_triggers_that_are_gone(world):
    """While the app runs: its tables stay, and a page can be read at every
    step. What was written while nothing marked it is counted again."""
    project = world["project"]
    assert hour_counts.roll_up(project.id)["left"] is None
    counts.assert_counts_whole(project)
    dropped = {
        "topic_hour_mark_asg_ins": "tracer_topic_assignment",
        "topic_hour_mark_fact_upd": "tracer_topic_session_fact",
    }

    def run(*args) -> str:
        out = StringIO()
        call_command("backfill_topic_hour_counts", *args, stdout=out)
        return out.getvalue()

    try:
        with connection.cursor() as cursor:
            for name, table in dropped.items():
                cursor.execute(f"DROP TRIGGER {name} ON {table}")
        fact(project, world["refunds"], at(hours=3))
        assert hour_counts.gone() == list(dropped)

        with pytest.raises(CommandError) as refused:
            run()
        assert "--install-triggers: " + ", ".join(dropped) in str(refused.value)
        assert "reverse" not in str(refused.value)
        counts.assert_reads_exact(project)

        said = run("--install-triggers", "--check")
        assert "Put back: " + ", ".join(dropped) in said
    finally:
        if hour_counts.gone():
            _install()
    assert _there() == (6, 6, 3) and hour_counts.missing() == []
    counts.assert_counts_whole(project)
    counts.assert_reads_exact(project)
    # With every trigger there it is the command as it is without the option.
    assert "Put back" not in run("--install-triggers")
    assert TopicHourCountState.objects.get(project=project).marked_at is not None
    fact(project, world["refunds"], at(hours=3))
    assert TopicHourMark.objects.filter(project=project).exists()
