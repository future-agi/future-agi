"""Window contract on the legacy heartbeat table: columns, CHECKs, FK RESTRICT.

The usage app holds no Django state for these tables since 0028, so this is
database-only and irreversible (RunPython without reverse code).

Re-runnable after a crash at any point: every step reads pg_catalog first and
acts only on what is missing. The retry rule and the guarded table builder
here are shared with 0034 and 0035.
"""

import random
import time

from django.db import OperationalError, migrations, transaction

HEARTBEAT = "usage_deploymenttelemetryheartbeat"
INSTANCE = "usage_deploymenttelemetryinstance"
ATTEMPTS = 5
RETRYABLE = {"55P03", "40P01"}  # lock_not_available, deadlock_detected
TIMEOUTS = ("SET LOCAL lock_timeout = '1s'", "SET LOCAL statement_timeout = '30s'")

PREAMBLE = (
    *TIMEOUTS,
    # Both locks up front in one fixed order: no lock upgrade mid-transaction.
    # Heartbeat first, the order legacy intake takes them (window insert, then
    # instance update), so a lock wait here cannot deadlock an intake request.
    "LOCK TABLE usage_deploymenttelemetryheartbeat, "
    "usage_deploymenttelemetryinstance IN ACCESS EXCLUSIVE MODE",
)

# The Django-created FK, found by catalog, never by a guessed name. Only a
# non-RESTRICT FK counts, so a re-run never drops the new one.
OLD_FK = """
SELECT c.conname
FROM pg_constraint c
JOIN pg_attribute child ON child.attrelid = c.conrelid
    AND c.conkey = ARRAY[child.attnum]
JOIN pg_attribute parent ON parent.attrelid = c.confrelid
    AND c.confkey = ARRAY[parent.attnum]
WHERE c.contype = 'f' AND c.confdeltype <> 'r'
    AND c.conrelid = 'usage_deploymenttelemetryheartbeat'::regclass
    AND c.confrelid = 'usage_deploymenttelemetryinstance'::regclass
    AND child.attname = 'instance_id' AND parent.attname = 'id'
    AND c.conname <> 'deploy_hb_instance_restrict'
"""

# Names of the constraints already on a table (resolved through search_path).
CONSTRAINT_NAMES = "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass"
RELATION = "SELECT to_regclass(%s) IS NOT NULL"

# The whole end state: 4 window columns and 6 constraints (old FK checked apart).
END_STATE = """
SELECT
    (SELECT count(*) FROM pg_attribute
     WHERE attrelid = 'usage_deploymenttelemetryheartbeat'::regclass
         AND NOT attisdropped AND attname IN (
             'notice_id', 'content_digest', 'deleted_at', 'deployment_type')),
    (SELECT count(*) FROM pg_constraint
     WHERE conrelid = 'usage_deploymenttelemetryheartbeat'::regclass
         AND conname IN (
             'deploy_hb_notice_hex', 'deploy_hb_digest_hex',
             'deploy_hb_deployment_type', 'deploy_hb_version',
             'deploy_hb_digest_deleted', 'deploy_hb_instance_restrict'))
"""

COLUMNS = (
    ("notice_id", "char(64)"),
    ("content_digest", "char(64)"),
    ("deleted_at", "timestamptz"),
    ("deployment_type", "varchar(16)"),
)
CONSTRAINTS = (
    (
        "deploy_hb_notice_hex",
        """CHECK (notice_id COLLATE "C" ~ '^[0-9a-f]{64}$') NOT VALID""",
    ),
    (
        "deploy_hb_digest_hex",
        """CHECK (content_digest COLLATE "C" ~ '^[0-9a-f]{64}$') NOT VALID""",
    ),
    (
        "deploy_hb_deployment_type",
        """CHECK (deployment_type COLLATE "C" IN (
            'kubernetes', 'docker', 'bare_metal', 'unknown'
        )) NOT VALID""",
    ),
    (
        "deploy_hb_version",
        """CHECK (notice_id IS NULL OR (
            octet_length(version) <= 32 AND version COLLATE "C" ~
            '^(v?(0|[1-9][0-9]{0,3})([.](0|[1-9][0-9]{0,3})){2}'
            '([+]source)?|prerelease|source|unknown)$'
        )) NOT VALID""",
    ),
    (
        "deploy_hb_digest_deleted",
        """CHECK (notice_id IS NULL OR (
            (content_digest IS NULL) = (deleted_at IS NOT NULL)
        )) NOT VALID""",
    ),
    (
        "deploy_hb_instance_restrict",
        """FOREIGN KEY (instance_id)
            REFERENCES usage_deploymenttelemetryinstance(id)
            ON DELETE RESTRICT NOT DEFERRABLE NOT VALID""",
    ),
)


def retry(attempt, sleep, jitter):
    """The a1 retry rule: each attempt is one transaction that rolls back
    whole; only lock timeouts and deadlocks are retried, at most 5 times."""
    for number in range(1, ATTEMPTS + 1):
        try:
            return attempt()
        except OperationalError as error:
            sqlstate = getattr(error.__cause__, "sqlstate", None)
            if sqlstate not in RETRYABLE or number == ATTEMPTS:
                raise
        sleep(jitter())


def existing_constraints(cursor, table):
    cursor.execute(CONSTRAINT_NAMES, [table])
    return {name for (name,) in cursor.fetchall()}


def add_missing(cursor, table, constraints):
    """ADD CONSTRAINT for each name not already on the table."""
    present = existing_constraints(cursor, table)
    for name, body in constraints:
        if name not in present:
            cursor.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {body}")


def _attempt(connection):
    with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
        for statement in PREAMBLE:
            cursor.execute(statement)
        cursor.execute(
            f"ALTER TABLE {HEARTBEAT} "
            + ", ".join(f"ADD COLUMN IF NOT EXISTS {n} {t}" for n, t in COLUMNS)
        )
        add_missing(cursor, HEARTBEAT, CONSTRAINTS)
        cursor.execute(OLD_FK)
        old = cursor.fetchall()
        if len(old) > 1:
            raise RuntimeError(f"expected one heartbeat FK, found {len(old)}")
        if old:
            name = connection.ops.quote_name(old[0][0])
            cursor.execute(f"ALTER TABLE {HEARTBEAT} DROP CONSTRAINT {name}")


def _applied(connection):
    """Lock-free: an earlier run committed but was not recorded as applied."""
    with connection.cursor() as cursor:
        cursor.execute(END_STATE)
        if cursor.fetchone() != (4, 6):
            return False
        cursor.execute(OLD_FK)
        return not cursor.fetchall()


def apply_contract(connection, sleep, jitter):
    """Each attempt reads the end state first: if present, no lock at all."""
    retry(lambda: _applied(connection) or _attempt(connection), sleep, jitter)


def table_built(connection, table, constraints, indexes):
    """Lock-free end-state read: table, every named constraint and index."""
    with connection.cursor() as cursor:
        cursor.execute(RELATION, [table])
        if not cursor.fetchone()[0]:
            return False
        present = existing_constraints(cursor, table)
        if not {name for name, _ in constraints} <= present:
            return False
        for name, _ in indexes:
            cursor.execute(RELATION, [name])
            if not cursor.fetchone()[0]:
                return False
    return True


def _build_table(connection, table, columns, constraints, indexes):
    with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
        for statement in TIMEOUTS:
            cursor.execute(statement)
        # The FK needs SHARE ROW EXCLUSIVE on the parent: take it first.
        cursor.execute(f"LOCK TABLE {INSTANCE} IN SHARE ROW EXCLUSIVE MODE")
        cursor.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns})")
        add_missing(cursor, table, constraints)
        for name, create in indexes:
            cursor.execute(RELATION, [name])
            if not cursor.fetchone()[0]:
                cursor.execute(create)


def create_table(connection, table, spec, sleep, jitter):
    """0034/0035: a new child table of the instance table, re-runnable.

    `spec` is (columns, constraints, indexes); constraints are created only
    if no pg_constraint row of that name exists, indexes only if absent.
    Each attempt reads the end state first, without a lock.
    """

    def attempt():
        built = table_built(connection, table, spec[1], spec[2])
        return built or _build_table(connection, table, *spec)

    retry(attempt, sleep, jitter)


def backoff():
    return random.uniform(10, 60)


def forwards(apps, schema_editor):
    apply_contract(schema_editor.connection, time.sleep, backoff)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("usage", "0030_add_jev_evaluator_call_type")]
    operations = [migrations.RunPython(forwards, atomic=False)]
