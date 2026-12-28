# The Topics grouped reads (the Topics list, its change cards, a topic page,
# All projects) summed every assignment of a window joined to its fact on
# each read: at 10x volume, millions of rows per read. Each lens's units are
# now also counted per UTC hour, topic and sub-topic
# (tracer_topic_hour_count), so a read sums whole hours (the pages ask for
# windows that end on the hour) and reads only the units of the hours that
# changed since they were counted.
#
# A count is only ever a recount of its hour's units
# (tracer.services.topics.hour_counts.roll_up, on a schedule): no write adds
# to it. What the writes leave is a mark: statement-level AFTER triggers on
# the assignments and the facts insert, in the transaction that changed
# them, one tracer_topic_hour_mark row per lens and hour they touched,
# however the change was made (the store, queryset updates, bulk inserts,
# deletes). A marked hour is read from the units until a recount that saw
# the change removes the mark, so a read is exact at any moment. Two
# transactions never wait for each other here: a mark's key holds its own
# transaction's id, and nothing else is written.
#
# - An assignment's insert, update or delete marks the hours it started in,
#   before and after; an update that changes nothing counted marks nothing.
# - A fact's insert, update or delete marks its hours of the lens "" (every
#   unit); its update also marks its live assignments' hours. Its insert and
#   delete need not: the foreign key lets no assignment commit before its
#   fact does, or outlive it.
# - A fact's update cannot mark an assignment another transaction is just
#   placing, so before it looks for them it takes its project's advisory
#   lock WRITER_LOCK, shared, to its end: no two writers wait for it, and the
#   roll-up only looks who holds it (hour_counts._writing), so it waits for
#   the project's own writers and never makes one wait.
#
# A project that already holds units when this runs is listed in
# tracer_topic_hour_count_state with no marked_at: its reads read the units,
# as before, until the roll-up has marked each of its hours (one index probe
# an hour) and recounted them, newest first. Nothing is recounted here.
#
# Not atomic: CREATE TRIGGER holds SHARE ROW EXCLUSIVE on its table until its
# transaction ends, and the writers take the facts and the assignments in
# either order (the drain the facts first, an erasure the assignments), so a
# transaction holding both tables' locks could deadlock with one. Each table's
# triggers therefore go in on their own (``_step``): a transaction that locks
# that table alone, waits LOCK_TIMEOUT for it at most, and is tried again.
# Each step leaves alone what is there already, so a run that failed is run
# again as it is, and two runs at once (replicas that start together) take
# turns a step at a time (RUN_LOCK): the second finds what the first made. The
# new tables' content types and permissions go in with them (TYPE, PERMISSION):
# Django adds those it finds missing after a migrate, and has no lock for it.
#
# Reversed, the marks stop a table at a time too. The transaction that takes
# the first triggers off also has every project read from its units again, so
# no count is read that a change could have missed; a reversal that gives up
# later puts everything back. The roll-up counts nothing while a trigger is
# missing or switched off, however that came about (hour_counts.halted).

import logging
import time
import uuid

from django.contrib.auth import get_permission_codename
from django.db import OperationalError, migrations, models, transaction

logger = logging.getLogger(__name__)

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:tracer_topic_hour_count",
        "postgres:tracer_topic_hour_mark",
        "postgres:tracer_topic_hour_count_state",
        "postgres:tracer_topic_assignment",
        "postgres:tracer_topic_session_fact",
        "postgres:pg_proc",
        "postgres:pg_trigger",
        "postgres:django_content_type",
        "postgres:auth_permission",
    ],
    "mitigation": "New empty tables. The migration is not atomic: the fact table's triggers and the assignment table's are installed in separate transactions, so no transaction ever holds both table locks and none can deadlock with a writer that takes the two tables in either order. Each waits for SHARE ROW EXCLUSIVE on its one table under a 2 s lock_timeout (writes to that table wait meanwhile, reads do not), holds it only until its commit, and is retried on a lock timeout. Every step leaves alone what is there already, so a failed run is run again, and holds one transaction-level advisory lock that only these steps take, so two runs at once take turns. The new tables' content types and permissions, which Django adds after a migrate, go in with the tables where they are missing (15 small rows, no existing one changed), so that two runs that end together do not both add them. The triggers insert rows keyed by their own transaction id and take one shared advisory lock per project, so they add no wait between writers. The pending-project list is one loose index scan of the facts' project ids. No existing row is rewritten here: a scheduled, resumable roll-up counts existing hours in short transactions afterwards, and until then reads use the raw rows, so an upgrade never shows partial counts. Reverse drops each table's triggers in a transaction of its own (ACCESS EXCLUSIVE, the same timeout and retries), then the functions and the new tables. The first of those transactions also has every project's reads use the raw rows, so a reversal that stops part way never leaves counts in use that a write could have missed; one that gives up on a lock puts back what it had dropped, and the roll-up counts nothing while any trigger is missing or disabled.",
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/16059#discussion_r5068840041",
    "large_volume_rehearsal": True,
}

# The UTC hour a unit started in (whatever the session's TimeZone).
HOUR = "date_trunc('hour', r.started_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
# Marks the hours of ``rows`` (project_id, lens, started_at), each once a
# transaction. The key holds this transaction's own id and start, so the
# conflict can only be with a mark this transaction made itself.
MARK = f"""
  INSERT INTO tracer_topic_hour_mark (project_id, lens, hour, txid, marked_at)
  SELECT DISTINCT r.project_id, r.lens, {HOUR},
    pg_current_xact_id()::text::bigint, transaction_timestamp()
  FROM (%(rows)s) AS r
  ON CONFLICT (project_id, lens, hour, txid, marked_at) DO NOTHING;"""

# What the counts hold of an assignment, and of a fact: a write that changes
# none of it marks nothing.
ASSIGNMENT = "id, project_id, lens, topic_id, sub_topic_id, started_at, fact_id"
FACT = (
    "id, project_id, unit, started_at, outcome, feeling, no_tool, silent_failure,"
    " failure_present, reading_mode, signals, metrics -> 'error_count',"
    " metrics -> 'cost_usd', lens_readings #> '{short,answer}'"
)
# The rows of an update that differ before and after, each version of them:
# a row unchanged is in both sides and so counted twice.
CHANGED = """
      SELECT %(picked)s FROM (
        SELECT %(columns)s FROM old_rows WHERE NOT deleted
        UNION ALL
        SELECT %(columns)s FROM new_rows WHERE NOT deleted
      ) AS v(%(names)s)
      GROUP BY %(names)s HAVING COUNT(*) = 1"""
ASSIGNMENT_CHANGED = CHANGED % {
    "picked": "project_id, lens, started_at",
    "columns": ASSIGNMENT,
    "names": ASSIGNMENT,
}
FACT_NAMES = (
    "id, project_id, unit, started_at, outcome, feeling, no_tool, silent_failure,"
    " failure_present, reading_mode, signals, errors, cost, short_answer"
)
FACT_CHANGED = CHANGED % {
    "picked": "id, project_id, started_at",
    "columns": FACT,
    "names": FACT_NAMES,
}
# A changed fact's live assignments, each looked up by the fact id index: a
# transition table has no statistics, and a planned join could scan every
# assignment for one fact (OFFSET 0 keeps the lookup per row).
FACT_UPDATED = f"""
    WITH changed AS MATERIALIZED ({FACT_CHANGED}
    )
    SELECT c.project_id, ''::varchar AS lens, c.started_at FROM changed AS c
    UNION ALL
    SELECT a.project_id, a.lens, a.started_at
    FROM (SELECT DISTINCT id FROM changed) AS c
    CROSS JOIN LATERAL (
      SELECT project_id, lens, started_at FROM tracer_topic_assignment
      WHERE fact_id = c.id AND NOT deleted OFFSET 0
    ) AS a"""

OLD = "OLD TABLE AS old_rows"
NEW = "NEW TABLE AS new_rows"
TRIGGERS = (
    # name, table, event, transition tables, the rows whose hours to mark
    (
        "asg_ins",
        "tracer_topic_assignment",
        "INSERT",
        NEW,
        "SELECT project_id, lens, started_at FROM new_rows WHERE NOT deleted",
    ),
    (
        "asg_upd",
        "tracer_topic_assignment",
        "UPDATE",
        f"{OLD} {NEW}",
        ASSIGNMENT_CHANGED,
    ),
    (
        "asg_del",
        "tracer_topic_assignment",
        "DELETE",
        OLD,
        "SELECT project_id, lens, started_at FROM old_rows WHERE NOT deleted",
    ),
    (
        "fact_ins",
        "tracer_topic_session_fact",
        "INSERT",
        NEW,
        "SELECT project_id, ''::varchar AS lens, started_at FROM new_rows"
        " WHERE NOT deleted",
    ),
    (
        "fact_upd",
        "tracer_topic_session_fact",
        "UPDATE",
        f"{OLD} {NEW}",
        FACT_UPDATED,
    ),
    (
        "fact_del",
        "tracer_topic_session_fact",
        "DELETE",
        OLD,
        "SELECT project_id, ''::varchar AS lens, started_at FROM old_rows"
        " WHERE NOT deleted",
    ),
)

# The advisory lock a fact's update holds, shared, for each project it writes
# in: this and the project id's hash (``hour_counts.WRITER_LOCK``). Taken
# before the update looks for the facts' assignments: one placed since is
# then marked by it, or it is seen at work by a roll-up that read the mark of
# the transaction that placed it.
WRITER_LOCK = 1953460323
HOLD = f"""
  PERFORM pg_advisory_xact_lock_shared({WRITER_LOCK}, hashtext(w.project_id::text))
  FROM (SELECT project_id FROM old_rows UNION SELECT project_id FROM new_rows) AS w;"""

FUNCTIONS = [
    f"""
CREATE OR REPLACE FUNCTION topic_hour_mark_{name}() RETURNS trigger
LANGUAGE plpgsql AS $body$
BEGIN{HOLD if name == "fact_upd" else ""}{MARK % {"rows": rows}}
  RETURN NULL;
END
$body$;"""
    for name, _table, _event, _transition, rows in TRIGGERS
]
FACTS, ASSIGNMENTS = "tracer_topic_session_fact", "tracer_topic_assignment"
TABLES = ("TopicHourCount", "TopicHourMark", "TopicHourCountState")

# Every project holding units now waits for its hours to be marked. One
# loose scan of the project ids (an index probe a project), not a pass over
# rows. Listed with the new tables, so whatever reads them before the
# triggers are in reads the units, and again after the triggers, whose locks
# let every write before them commit: a project marked in between is marked
# again.
PENDING = """
INSERT INTO tracer_topic_hour_count_state (project_id)
WITH RECURSIVE p AS (
  (SELECT project_id FROM tracer_topic_session_fact ORDER BY project_id LIMIT 1)
  UNION ALL
  SELECT (SELECT f.project_id FROM tracer_topic_session_fact AS f
          WHERE f.project_id > p.project_id ORDER BY f.project_id LIMIT 1)
  FROM p WHERE p.project_id IS NOT NULL
)
SELECT project_id FROM p WHERE project_id IS NOT NULL
ON CONFLICT (project_id) DO UPDATE SET marked_at = NULL
"""

# A new table's content type and its permissions, as Django names them.
TYPE = """
INSERT INTO django_content_type (app_label, model) VALUES ('tracer', %s)
ON CONFLICT DO NOTHING
"""
PERMISSION = """
INSERT INTO auth_permission (content_type_id, codename, name)
SELECT id, %s, %s FROM django_content_type
WHERE app_label = 'tracer' AND model = %s
ON CONFLICT DO NOTHING
"""

# How long a step waits for its table's lock, when writes to the table queue
# behind it, and how often it is tried, PAUSE_S apart: a transaction of
# minutes on the table (a project's deletion) ends within the tries, and the
# writers go on between them.
LOCK_TIMEOUT = "2s"
TRIES = 60
PAUSE_S = 2
# Lock not available, and a deadlock.
RETRIED = {"55P03", "40P01"}
# The advisory lock a step holds to its end, so that of two runs at once only
# one looks for what is there and makes the rest. Only the runs take it.
RUN_LOCK = 1953460324


def _step(schema_editor, work):
    """``work(cursor)`` in a transaction of its own, one run's at a time, tried
    again while it cannot have its locks."""
    connection = schema_editor.connection
    for left in reversed(range(TRIES)):
        try:
            with transaction.atomic(using=connection.alias):
                with connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [RUN_LOCK])
                    work(cursor)
            return
        except OperationalError as exc:
            if not left or getattr(exc.__cause__, "sqlstate", None) not in RETRIED:
                raise
        time.sleep(PAUSE_S)


def _held_triggers(cursor, table) -> set[str]:
    cursor.execute(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = %s::regclass", [table]
    )
    return {row[0] for row in cursor.fetchall()}


def install(apps, schema_editor):
    def tables(cursor):
        held = schema_editor.connection.introspection.table_names(cursor)
        for name in TABLES:
            model = apps.get_model("tracer", name)
            meta = model._meta
            if meta.db_table not in held:
                schema_editor.create_model(model)
            cursor.execute(TYPE, [meta.model_name])
            for action in meta.default_permissions:
                codename = get_permission_codename(action, meta)
                called = f"Can {action} {meta.verbose_name_raw}"
                cursor.execute(PERMISSION, [codename, called, meta.model_name])
        cursor.execute(PENDING)

    def functions(cursor):
        for function in FUNCTIONS:
            cursor.execute(function)

    def triggers_on(table):
        def work(cursor):
            held = _held_triggers(cursor, table)
            for name, on, event, transition, _rows in TRIGGERS:
                if on == table and f"topic_hour_mark_{name}" not in held:
                    cursor.execute(
                        f"CREATE TRIGGER topic_hour_mark_{name} AFTER {event} ON {on}"
                        f" REFERENCING {transition} FOR EACH STATEMENT"
                        f" EXECUTE FUNCTION topic_hour_mark_{name}()"
                    )

        return work

    _step(schema_editor, tables)
    _step(schema_editor, functions)
    _step(schema_editor, triggers_on(FACTS))
    _step(schema_editor, triggers_on(ASSIGNMENTS))
    _step(schema_editor, lambda cursor: cursor.execute(PENDING))


def uninstall(apps, schema_editor):
    def triggers_off(table):
        def work(cursor):
            for name, on, *_ in TRIGGERS:
                if on == table:
                    cursor.execute(
                        f"DROP TRIGGER IF EXISTS topic_hour_mark_{name} ON {on}"
                    )

        return work

    def functions(cursor):
        for name, *_ in TRIGGERS:
            cursor.execute(f"DROP FUNCTION IF EXISTS topic_hour_mark_{name}()")

    def there(cursor, name):
        """The table's model, None where an earlier run dropped it."""
        model = apps.get_model("tracer", name)
        held = schema_editor.connection.introspection.table_names(cursor)
        return model if model._meta.db_table in held else None

    def table_off(name):
        def work(cursor):
            model = there(cursor, name)
            if model is not None:
                schema_editor.delete_model(model)

        return work

    def first_triggers_off(cursor):
        # The projects first: a roll-up at work holds its project's row while
        # it reads the assignments. One that holds no unit now too, as its
        # next ones may go unmarked.
        if there(cursor, "TopicHourCountState") is not None:
            cursor.execute("UPDATE tracer_topic_hour_count_state SET marked_at = NULL")
            cursor.execute(PENDING)
        triggers_off(ASSIGNMENTS)(cursor)

    _step(schema_editor, first_triggers_off)
    try:
        _step(schema_editor, triggers_off(FACTS))
        _step(schema_editor, functions)
        # One at a time too: a roll-up still at work takes them in its own
        # order.
        for name in TABLES:
            _step(schema_editor, table_off(name))
    except Exception:
        _put_back(apps, schema_editor)
        raise


def _put_back(apps, schema_editor):
    """This migration stays applied when its reversal gives up, so what the
    reversal had taken out is installed again. Where that fails too, the
    reads go on taking the units: every project was listed for it with the
    first triggers dropped, and the roll-up counts nothing without them."""
    try:
        install(apps, schema_editor)
    except Exception:  # noqa: BLE001 - the reversal's own error is raised
        logger.exception("topic_hour_marks_not_put_back")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("tracer", "0174_spannotes_organization_project")]

    operations = [
        # The new tables, made by ``install`` (which leaves alone one an
        # earlier run made, as CreateModel would not). Every field is written
        # out: the update tools read migrations as text, without running them.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name="TopicHourCount",
                    fields=[
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        (
                            "lens",
                            models.CharField(blank=True, default="", max_length=64),
                        ),
                        ("hour", models.DateTimeField()),
                        ("unit", models.CharField(max_length=16)),
                        ("topic_id", models.UUIDField(default=uuid.UUID(int=0))),
                        ("sub_topic_id", models.UUIDField(default=uuid.UUID(int=0))),
                        ("n", models.BigIntegerField(default=0)),
                        ("cost_sum", models.FloatField(default=0)),
                        ("no_tool", models.BigIntegerField(default=0)),
                        ("silent", models.BigIntegerField(default=0)),
                        ("errored", models.BigIntegerField(default=0)),
                        ("hit_error", models.BigIntegerField(default=0)),
                        ("cost_n", models.BigIntegerField(default=0)),
                        ("o_resolved", models.BigIntegerField(default=0)),
                        ("o_partial", models.BigIntegerField(default=0)),
                        ("o_escalated", models.BigIntegerField(default=0)),
                        ("o_unresolved", models.BigIntegerField(default=0)),
                        ("o_unclear", models.BigIntegerField(default=0)),
                        ("f_satisfied", models.BigIntegerField(default=0)),
                        ("f_neutral", models.BigIntegerField(default=0)),
                        ("f_confused", models.BigIntegerField(default=0)),
                        ("f_frustrated", models.BigIntegerField(default=0)),
                        ("s_reasked", models.BigIntegerField(default=0)),
                        ("s_corrected", models.BigIntegerField(default=0)),
                        ("s_left_mid", models.BigIntegerField(default=0)),
                        ("s_asked_human", models.BigIntegerField(default=0)),
                        ("model_read", models.BigIntegerField(default=0)),
                        ("erroring", models.BigIntegerField(default=0)),
                        ("no_problem", models.BigIntegerField(default=0)),
                        ("odd", models.BigIntegerField(default=0)),
                        (
                            "project",
                            models.ForeignKey(
                                db_constraint=False,
                                db_index=False,
                                on_delete=models.deletion.CASCADE,
                                related_name="+",
                                to="tracer.project",
                            ),
                        ),
                    ],
                    options={"db_table": "tracer_topic_hour_count"},
                ),
                migrations.AddConstraint(
                    model_name="topichourcount",
                    constraint=models.UniqueConstraint(
                        fields=(
                            "project",
                            "lens",
                            "hour",
                            "unit",
                            "topic_id",
                            "sub_topic_id",
                        ),
                        name="topic_hour_count_key",
                    ),
                ),
                migrations.CreateModel(
                    name="TopicHourMark",
                    fields=[
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        (
                            "lens",
                            models.CharField(blank=True, default="", max_length=64),
                        ),
                        ("hour", models.DateTimeField()),
                        ("txid", models.BigIntegerField()),
                        ("marked_at", models.DateTimeField()),
                        (
                            "project",
                            models.ForeignKey(
                                db_constraint=False,
                                db_index=False,
                                on_delete=models.deletion.CASCADE,
                                related_name="+",
                                to="tracer.project",
                            ),
                        ),
                    ],
                    options={"db_table": "tracer_topic_hour_mark"},
                ),
                migrations.AddConstraint(
                    model_name="topichourmark",
                    constraint=models.UniqueConstraint(
                        fields=("project", "lens", "hour", "txid", "marked_at"),
                        name="topic_hour_mark_key",
                    ),
                ),
                migrations.CreateModel(
                    name="TopicHourCountState",
                    fields=[
                        (
                            "project",
                            models.OneToOneField(
                                db_constraint=False,
                                on_delete=models.deletion.CASCADE,
                                primary_key=True,
                                related_name="+",
                                serialize=False,
                                to="tracer.project",
                            ),
                        ),
                        ("marked_at", models.DateTimeField(blank=True, null=True)),
                        ("rolled_at", models.DateTimeField(blank=True, null=True)),
                    ],
                    options={"db_table": "tracer_topic_hour_count_state"},
                ),
            ],
        ),
        migrations.RunPython(install, uninstall),
    ]
