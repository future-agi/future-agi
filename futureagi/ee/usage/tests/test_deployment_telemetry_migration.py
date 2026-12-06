import hmac
import json
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from tfc.deployment_telemetry.config import is_cloud_deployment
from tfc.deployment_telemetry.schema import COUNT_FIELDS
from tfc.ee_loader import has_ee

INSTANCE = "usage_deploymenttelemetryinstance"
HEARTBEAT = "usage_deploymenttelemetryheartbeat"
CREDENTIAL = "usage_deploymenttelemetrycredential"
SUPPRESSION = "usage_deploymenttelemetrysuppression"
ACT_RECORD = "usage_deploymenttelemetryactrecord"
LEGACY = ("usage", "0026_deployment_telemetry")
CONTRACT = ("usage", "0032_telemetry_window_contract")
KEY_DDL = ("usage", "0034_telemetry_credential")
SUPPRESS = ("usage", "0035_telemetry_suppression")
ACT = ("usage", "0036_telemetry_act_record")
# Every constraint 0032 adds NOT VALID, pinned here. At the 0036 leaf each one
# stays NOT VALID and is still enforced for new rows.
NOT_VALID = (
    "deploy_hb_notice_hex",
    "deploy_hb_digest_hex",
    "deploy_hb_deployment_type",
    "deploy_hb_version",
    "deploy_hb_digest_deleted",
    "deploy_hb_instance_restrict",
)


def _module(key):
    return import_module("ee.usage.migrations." + key[1])


def _apply(executor, *keys):
    for key in keys:
        executor.apply_migration(ProjectState(), executor.loader.get_migration(*key))


@pytest.fixture
def isolated_executor(db, settings):
    # Do not downgrade the suite database through an irreversible migration.
    settings.MIGRATION_MODULES = {}
    schema = "telemetry_migration_" + uuid4().hex
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {schema}")
            cursor.execute(f"SET LOCAL search_path = {schema}")
        executor = MigrationExecutor(connection)
        executor.recorder.ensure_schema()
        yield executor
        transaction.set_rollback(True)


def test_deployment_telemetry_migration_rolls_back_cleanly(isolated_executor):
    executor = isolated_executor
    legacy = executor.loader.get_migration(*LEGACY)
    tables = {INSTANCE, HEARTBEAT}
    assert tables.isdisjoint(connection.introspection.table_names())
    executor.apply_migration(ProjectState(), legacy)
    assert tables.issubset(connection.introspection.table_names())
    executor.unapply_migration(ProjectState(), legacy)
    assert tables.isdisjoint(connection.introspection.table_names())


def _register(cursor):
    cursor.execute(
        f"""INSERT INTO {INSTANCE} (
                instance_id, telemetry_disabled, registration_kind, instance_secret,
                user_emails, user_domains, version_at_registration, current_version,
                deployment_type, first_seen_at, last_seen_at, created_at, updated_at
            ) VALUES (
                %s, false, 'full', 'legacy-fixture', '["old@example.invalid"]',
                '["example.invalid"]', '1.0.0', '1.0.0', 'docker',
                now(), now(), now(), now()
            ) RETURNING id""",
        [uuid4()],
    )
    return cursor.fetchone()[0]


def _heartbeat(cursor, parent, count):
    """The legacy intake's get-or-create of one window, as raw SQL."""
    window = (parent, "2026-01-01 00:00Z", "2026-01-01 06:00Z")
    cursor.execute(
        f"""SELECT * FROM {HEARTBEAT}
            WHERE instance_id = %s AND window_start = %s AND window_end = %s""",
        window,
    )
    existing = cursor.fetchone()
    if existing is not None:
        return existing, False

    cursor.execute(
        f"""INSERT INTO {HEARTBEAT} (
                instance_id, window_start, window_end, received_at,
                version, traces_count, features_used
            ) VALUES (%s, %s, %s, now(), '1.2.0', %s, '["trace"]')
            RETURNING *""",
        [*window, count],
    )
    row = cursor.fetchone()
    cursor.execute(
        f"""UPDATE {INSTANCE} SET current_version = '1.2.0',
            last_seen_at = statement_timestamp(),
            last_heartbeat_at = statement_timestamp(),
            updated_at = statement_timestamp() WHERE id = %s""",
        [parent],
    )
    return row, True


def _rows(cursor, table):
    cursor.execute(f"SELECT * FROM {table} ORDER BY id")
    return cursor.fetchall()


def _columns(cursor, table):
    cursor.execute(
        """SELECT attname, format_type(atttypid, atttypmod), attnotnull,
                  attidentity <> ''
           FROM pg_attribute
           WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped
           ORDER BY attnum""",
        [table],
    )
    return cursor.fetchall()


def _fks(cursor, table):
    cursor.execute(
        """SELECT conname, confdeltype, condeferrable, convalidated
           FROM pg_constraint
           WHERE conrelid = %s::regclass AND confrelid = %s::regclass
             AND contype = 'f'""",
        [table, INSTANCE],
    )
    return cursor.fetchall()


def _valid_flags(cursor):
    cursor.execute(
        "SELECT conname, convalidated FROM pg_constraint WHERE conrelid = %s::regclass",
        [HEARTBEAT],
    )
    return {name: valid for name, valid in cursor.fetchall() if name in NOT_VALID}


def _still_not_valid(cursor):
    """Every heartbeat constraint still NOT VALID, whatever its name."""
    cursor.execute(
        """SELECT conname FROM pg_constraint
           WHERE conrelid = %s::regclass AND NOT convalidated ORDER BY 1""",
        [HEARTBEAT],
    )
    return [name for (name,) in cursor.fetchall()]


def _catalog(cursor):
    tables = [INSTANCE, HEARTBEAT]
    queries = (
        """SELECT attrelid::regclass::text, attname, format_type(atttypid, atttypmod)
           FROM pg_attribute WHERE attrelid IN (%s::regclass, %s::regclass)
             AND attnum > 0 AND NOT attisdropped ORDER BY 1, attnum""",
        """SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
           FROM pg_constraint WHERE conrelid IN (%s::regclass, %s::regclass)
           ORDER BY 1, 2""",
        """SELECT tgrelid::regclass::text, tgname FROM pg_trigger
           WHERE tgrelid IN (%s::regclass, %s::regclass) ORDER BY 1, 2""",
    )
    result = []
    for query in queries:
        cursor.execute(query, tables)
        result.append(cursor.fetchall())
    return result


@pytest.fixture
def legacy(isolated_executor):
    """The 0026 schema with one legacy instance and window, as in a live region."""
    _apply(isolated_executor, LEGACY)
    with connection.cursor() as cursor:
        parent = _register(cursor)
        _, created = _heartbeat(cursor, parent, 12)
        assert created
        # An existing legacy label must survive the version CHECK.
        cursor.execute(f"UPDATE {HEARTBEAT} SET version = 'legacy-label'")
        # Drain 0026's deferred FK triggers before DDL in this test transaction.
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    return isolated_executor


@pytest.fixture
def migrated(legacy):
    """Every migration from 0032 to the 0036 leaf, over the legacy rows."""
    with connection.cursor() as cursor:
        instances = _rows(cursor, INSTANCE)
        windows = _rows(cursor, HEARTBEAT)
    # 0028 removed both models from usage state, not from the database.
    _apply(legacy, CONTRACT, KEY_DDL, SUPPRESS, ACT)
    with connection.cursor() as cursor:
        assert _rows(cursor, INSTANCE) == instances
        assert _rows(cursor, HEARTBEAT) == [windows[0] + (None,) * 4]
        for table in (CREDENTIAL, SUPPRESSION, ACT_RECORD):
            assert _rows(cursor, table) == []
    return legacy


def test_legacy_register_reregister_and_duplicate_heartbeat(migrated):
    # Primary admission evidence: CI runs the ee checkout's receiver tests
    # against the migrated schema. Here we exercise only its SQL contract.
    with connection.cursor() as cursor:
        parent = _register(cursor)
        cursor.execute(
            f"""SELECT instance_secret, version_at_registration, first_seen_at
                FROM {INSTANCE} WHERE id = %s FOR UPDATE""",
            [parent],
        )
        secret, version, first_seen = cursor.fetchone()
        cursor.execute(
            f"""UPDATE {INSTANCE} SET telemetry_disabled = false,
                registration_kind = 'full', instance_secret = %s,
                user_emails = '["test@example.invalid"]',
                user_domains = '["example.invalid"]', current_version = '1.1.0',
                deployment_type = 'kubernetes', last_seen_at = statement_timestamp(),
                updated_at = statement_timestamp() WHERE id = %s
                RETURNING instance_secret, version_at_registration, first_seen_at,
                          current_version""",
            [secret, parent],
        )
        assert cursor.fetchone() == (secret, version, first_seen, "1.1.0")
        row, created = _heartbeat(cursor, parent, 42)
        assert created
        instances = _rows(cursor, INSTANCE)
        windows = _rows(cursor, HEARTBEAT)
        assert len(windows) == 2  # pre-upgrade and post-upgrade windows
        assert windows[-1] == row
        assert row[-4:] == (None,) * 4
        with CaptureQueriesContext(connection) as replay, connection.cursor() as retry:
            assert _heartbeat(retry, parent, 99) == (row, False)
        assert replay.captured_queries
        assert all(q["sql"].startswith("SELECT ") for q in replay)
        # The schema, not only the get-or-create, refuses a second window row.
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            cursor.execute(
                f"""INSERT INTO {HEARTBEAT} (
                        instance_id, window_start, window_end, received_at,
                        version, features_used
                    ) VALUES (%s, %s, %s, now(), '1.2.0', '[]')""",
                [parent, "2026-01-01 00:00Z", "2026-01-01 06:00Z"],
            )
        diag = error.value.__cause__.diag
        assert diag.sqlstate == "23505"
        assert diag.constraint_name == "uniq_deploy_heartbeat_window"
        assert _rows(cursor, INSTANCE) == instances
        assert _rows(cursor, HEARTBEAT) == windows


@pytest.mark.skipif(not has_ee("ee.cloud"), reason="requires private receiver checkout")
def test_legacy_receiver_admission_after_migration(migrated, monkeypatch):
    from ee.cloud.telemetry import deployment_telemetry_rate_limit, views

    if is_cloud_deployment():
        for name in ("register", "heartbeat"):
            match = resolve(f"/telemetry/{name}/", urlconf="tfc.urls")
            assert match.func is getattr(views, name) and not match.namespaces

    # Keep the real serializers, HMAC check and persistence. The isolated DB
    # transaction rolls back, so integration on_commit callbacks never dispatch.
    monkeypatch.setattr(deployment_telemetry_rate_limit, "_increment", lambda *a: True)
    factory = APIRequestFactory()
    now = timezone.now()
    registration = {
        "instance_id": str(uuid4()),
        "timestamp": now.isoformat(),
        "telemetry_disabled": False,
        "version": "1.0.0",
        "deployment_type": "docker",
        "users": [],
    }

    def register():
        response = views.register(
            factory.post("/telemetry/register/", registration, format="json")
        )
        assert response.status_code == 200
        assert response.data["status"] == "ok"
        return response.data["instance_secret"]

    secret = register()
    assert secret
    registration["version"] = "1.1.0"
    assert register() == secret
    payload = {
        "instance_id": registration["instance_id"],
        "window_start": (now - timedelta(hours=6)).isoformat(),
        "window_end": now.isoformat(),
        "version": "1.2.0",
        **dict.fromkeys(COUNT_FIELDS, 0),
    }

    def heartbeat():
        body = json.dumps(payload).encode()
        signature = hmac.digest(secret.encode(), body, "sha256").hex()
        response = views.heartbeat(
            factory.post(
                "/telemetry/heartbeat/",
                body,
                content_type="application/json",
                HTTP_X_FAGI_TELEMETRY_SIGNATURE=signature,
            )
        )
        assert response.status_code == 200 and response.data == {"status": "ok"}

    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT current_version FROM {INSTANCE} WHERE instance_id = %s",
            [registration["instance_id"]],
        )
        assert cursor.fetchone() == ("1.1.0",)
        heartbeat()
        windows = _rows(cursor, HEARTBEAT)
        instances = _rows(cursor, INSTANCE)
        assert len(windows) == len(instances) == 2  # includes pre-upgrade fixtures
        payload["traces_count"] = 9
        heartbeat()
        assert _rows(cursor, HEARTBEAT) == windows
        assert _rows(cursor, INSTANCE) == instances
        assert _rows(cursor, CREDENTIAL) == []


def test_window_checks(migrated):
    # The constraints are NOT VALID at the leaf, yet enforced for new rows.
    notice, digest = "a0" * 32, "f9" * 32
    insert = f"""INSERT INTO {HEARTBEAT} (
                     instance_id, window_start, window_end, received_at, version,
                     features_used, notice_id, content_digest, deployment_type,
                     deleted_at
                 ) VALUES (%s, now() - interval '6 hours', now(), now(), '1.2.0', '[]',
                           %s, %s, %s, %s)"""
    deleted = "2026-02-01 12:00Z"
    with connection.cursor() as cursor:
        indexes = connection.introspection.get_constraints(cursor, HEARTBEAT)
        window_key = ["instance_id", "window_start", "window_end"]
        assert any(
            ix["unique"] and ix["columns"] == window_key for ix in indexes.values()
        )
        for kind in ("docker", "kubernetes", "bare_metal", "unknown", None):
            cursor.execute(insert, [_register(cursor), notice, digest, kind, None])
        parent = _register(cursor)
        for values, constraint in [
            ((notice.upper(), digest, None, None), "deploy_hb_notice_hex"),
            (("abc", digest, None, None), "deploy_hb_notice_hex"),
            ((notice, digest.upper(), None, None), "deploy_hb_digest_hex"),
            ((notice, "g" * 64, None, None), "deploy_hb_digest_hex"),
            ((notice, digest, "other", None), "deploy_hb_deployment_type"),
            ((notice, None, None, None), "deploy_hb_digest_deleted"),
            ((notice, digest, None, deleted), "deploy_hb_digest_deleted"),
        ]:
            with pytest.raises(IntegrityError) as error, transaction.atomic():
                cursor.execute(insert, [parent, *values])
            assert error.value.__cause__.diag.constraint_name == constraint
        cursor.execute(insert, [parent, notice, digest, "docker", None])
        cursor.execute(
            f"""UPDATE {HEARTBEAT} SET content_digest = NULL, deleted_at = now()
                WHERE instance_id = %s RETURNING deleted_at""",
            [parent],
        )
        assert cursor.fetchone()[0] is not None


def test_window_version_check_only_applies_to_noticed_inserts(migrated):
    insert = f"""INSERT INTO {HEARTBEAT} (
                     instance_id, window_start, window_end, received_at, version,
                     features_used, notice_id, content_digest
                 ) VALUES (%s, now() - interval '6 hours', now(), now(), %s,
                           '[]', %s, %s) RETURNING version"""
    notice, digest = "a" * 64, "b" * 64
    with connection.cursor() as cursor:
        for version in (
            "0.0.0",
            "v1.2.3",
            "1.2.3+source",
            "v9999.9999.9999+source",
            "prerelease",
            "source",
            "unknown",
        ):
            cursor.execute(insert, [_register(cursor), version, notice, digest])
            assert cursor.fetchone() == (version,)

        for version in (
            "1.64.0\n",
            "1.64.0\r",
            "db-host-7.corp",
            "1.2.3-rc1",
            "1.2.3+build",
            "deadbeef",
            "x" * 33,
            "01.2.3",
            "1.02.3",
            "1.2.03",
            "1.2.10000",
            "1.2." + chr(0xFF13),  # Fullwidth digit three is not ASCII.
            "1.2",
            "1.2.3.4",
            "vsource",
            "",
        ):
            parent = _register(cursor)
            with pytest.raises(IntegrityError) as error, transaction.atomic():
                cursor.execute(insert, [parent, version, notice, digest])
            assert error.value.__cause__.diag.constraint_name == "deploy_hb_version"
            cursor.execute(insert, [parent, version, None, None])
            assert cursor.fetchone() == (version,)


def test_constraints_stay_not_valid_at_the_leaf(migrated):
    constraints = _module(CONTRACT).CONSTRAINTS
    assert [name for name, _ in constraints] == list(NOT_VALID)
    assert all(body.endswith(" NOT VALID") for _, body in constraints)
    with connection.cursor() as cursor:
        assert _valid_flags(cursor) == dict.fromkeys(NOT_VALID, False)
        assert _still_not_valid(cursor) == sorted(NOT_VALID)
        assert _fks(cursor, HEARTBEAT) == [
            ("deploy_hb_instance_restrict", "r", False, False)
        ]


@pytest.mark.parametrize("key", [CONTRACT, KEY_DDL, SUPPRESS])
def test_contract_and_new_tables_are_non_atomic(key):
    # Under an atomic migration every attempt would be a savepoint of one
    # long transaction: 0032, 0034 and 0035 would sleep holding their locks.
    migration = _module(key).Migration
    assert migration.atomic is False
    (operation,) = migration.operations
    assert operation.atomic is False


def test_parent_delete_is_restricted(migrated):
    # The FK is NOT VALID at the leaf; its RESTRICT is enforced all the same.
    with connection.cursor() as cursor:
        assert _fks(cursor, HEARTBEAT) == [
            ("deploy_hb_instance_restrict", "r", False, False)
        ]
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            cursor.execute(f"DELETE FROM {INSTANCE}")
        assert (
            error.value.__cause__.diag.constraint_name == "deploy_hb_instance_restrict"
        )
        assert len(_rows(cursor, INSTANCE)) == len(_rows(cursor, HEARTBEAT)) == 1


def test_credential_schema(migrated):
    with connection.cursor() as cursor:
        assert _columns(cursor, CREDENTIAL) == [
            ("id", "bigint", True, True),
            ("instance_id", "bigint", True, False),
            ("key_version", "integer", True, False),
            ("secret_ciphertext", "bytea", True, False),
            ("notice_id", "character(64)", True, False),
            ("created_at", "timestamp with time zone", True, False),
            ("revoked_at", "timestamp with time zone", False, False),
        ]
        constraints = connection.introspection.get_constraints(cursor, CREDENTIAL)
        primary = [c["columns"] for c in constraints.values() if c["primary_key"]]
        assert primary == [["id"]]
        assert [(fk[1], fk[2]) for fk in _fks(cursor, CREDENTIAL)] == [("r", False)]
        # The live-credential count is served by a partial index.
        cursor.execute(
            """SELECT indexrelid::regclass::text, pg_get_expr(indpred, indrelid)
               FROM pg_index
               WHERE indrelid = %s::regclass AND indpred IS NOT NULL""",
            [CREDENTIAL],
        )
        assert cursor.fetchall() == [("deploy_cred_live_idx", "(revoked_at IS NULL)")]
        live = constraints["deploy_cred_live_idx"]
        assert live["index"] and not live["unique"]
        assert live["columns"] == ["instance_id"]


def test_credential_rejects_invalid_values_duplicate_and_parent_delete(migrated):
    insert = f"""INSERT INTO {CREDENTIAL}
                 (instance_id, key_version, secret_ciphertext, notice_id, created_at,
                  revoked_at)
                 VALUES (%s, %s, %s, %s, now(), %s) RETURNING id, revoked_at"""
    notice = "ab" * 32
    with connection.cursor() as cursor:
        parent = _register(cursor)  # no heartbeat FK to mask the credential FK
        for instance, version, tag, sqlstate in [
            (-1, 1, notice, "23503"),
            (parent, 0, notice, "23514"),
            (parent, 1, notice.upper(), "23514"),
            (parent, 1, "g" * 64, "23514"),
            (parent, 1, notice[:-1], "23514"),
        ]:
            with pytest.raises(IntegrityError) as error, transaction.atomic():
                cursor.execute(insert, [instance, version, b"fixture", tag, None])
            assert error.value.__cause__.diag.sqlstate == sqlstate
        values = [parent, 1, b"fixture", notice, None]
        cursor.execute(insert, values)
        assert cursor.fetchone()[1] is None
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            cursor.execute(insert, values)
        assert error.value.__cause__.diag.sqlstate == "23505"
        revoked = timezone.now()
        cursor.execute(insert, [_register(cursor), 1, b"fixture", notice, revoked])
        assert cursor.fetchone()[1] == revoked
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            cursor.execute(f"DELETE FROM {INSTANCE} WHERE id = %s", [parent])
        assert error.value.__cause__.diag.sqlstate == "23503"


def test_suppression_schema_and_constraints(migrated):
    insert = f"""INSERT INTO {SUPPRESSION}
                 (instance_id, suppression_id, kind, reason, created_at)
                 VALUES (%s, %s, %s, %s, now())"""
    sid = "0f" * 16
    with connection.cursor() as cursor:
        assert _columns(cursor, SUPPRESSION) == [
            ("id", "bigint", True, True),
            ("instance_id", "bigint", True, False),
            ("suppression_id", "character(32)", True, False),
            ("kind", "character varying(8)", True, False),
            ("reason", "character varying(24)", True, False),
            ("created_at", "timestamp with time zone", True, False),
        ]
        assert [(fk[1], fk[2]) for fk in _fks(cursor, SUPPRESSION)] == [("r", False)]
        parent = _register(cursor)
        for values, constraint in [
            ((sid.upper(), "stopped", "abuse"), "deploy_supp_id_hex"),
            ((sid[:-1], "stopped", "abuse"), "deploy_supp_id_hex"),
            (("g" * 32, "stopped", "abuse"), "deploy_supp_id_hex"),
            ((sid, "erased", "abuse"), "deploy_supp_kind"),
            ((sid, "stopped", "other"), "deploy_supp_reason"),
        ]:
            with pytest.raises(IntegrityError) as error, transaction.atomic():
                cursor.execute(insert, [parent, *values])
            assert error.value.__cause__.diag.constraint_name == constraint
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            cursor.execute(insert, [-1, sid, "stopped", "abuse"])
        assert error.value.__cause__.diag.sqlstate == "23503"
        for reason in ("operator_request", "abuse", "receiver_owner"):
            cursor.execute(insert, [_register(cursor), sid, "stopped", reason])
        cursor.execute(insert, [parent, sid, "stopped", "abuse"])
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            cursor.execute(insert, [parent, "1e" * 16, "stopped", "abuse"])
        assert error.value.__cause__.diag.sqlstate == "23505"
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            cursor.execute(f"DELETE FROM {INSTANCE} WHERE id = %s", [parent])
        assert error.value.__cause__.diag.sqlstate == "23503"


def test_act_record_is_append_only(migrated):
    insert = f"""INSERT INTO {ACT_RECORD} (region, step, recorded_by)
                 VALUES (%s, %s, %s) RETURNING id"""
    with connection.cursor() as cursor:
        assert _columns(cursor, ACT_RECORD) == [
            ("id", "bigint", True, True),
            ("region", "character varying(8)", True, False),
            ("step", "smallint", True, False),
            ("recorded_at", "timestamp with time zone", True, False),
            ("recorded_by", "character varying(64)", True, False),
        ]
        for values, constraint in [
            (("EU", 2, "operator"), "deploy_act_region"),
            (("", 2, "operator"), "deploy_act_region"),
            (("apac", 2, "operator"), "deploy_act_region"),
            (("eu", 0, "operator"), "deploy_act_step"),
            (("eu", 6, "operator"), "deploy_act_step"),
            (("eu", 2, ""), "deploy_act_recorded_by"),
        ]:
            with pytest.raises(IntegrityError) as error, transaction.atomic():
                cursor.execute(insert, list(values))
            assert error.value.__cause__.diag.constraint_name == constraint
        cursor.execute(insert, ["eu", 2, "operator"])
        (row,) = cursor.fetchone()
        rows = _rows(cursor, ACT_RECORD)
        for statement in (
            f"UPDATE {ACT_RECORD} SET step = 3 WHERE id = {row}",
            f"UPDATE {ACT_RECORD} SET recorded_by = recorded_by",
            f"DELETE FROM {ACT_RECORD} WHERE id = {row}",
            f"TRUNCATE {ACT_RECORD}",
        ):
            with (
                pytest.raises(IntegrityError, match="append-only") as error,
                transaction.atomic(),
            ):
                cursor.execute(statement)
            assert error.value.__cause__.diag.sqlstate == "23514"
        assert _rows(cursor, ACT_RECORD) == rows


def test_act_record_keeps_one_row_per_region_step(migrated):
    insert = f"""INSERT INTO {ACT_RECORD} (region, step, recorded_by)
                 VALUES ('us', 2, 'operator')"""
    with connection.cursor() as cursor:
        cursor.execute(insert)
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            cursor.execute(insert)
        assert error.value.__cause__.diag.constraint_name == "deploy_act_region_step"
        cursor.execute(insert + " ON CONFLICT DO NOTHING")
        assert cursor.rowcount == 0
        cursor.execute(f"SELECT count(*) FROM {ACT_RECORD} WHERE region = 'us'")
        assert cursor.fetchone() == (1,)


def test_act_record_cannot_be_backdated(migrated):
    with connection.cursor() as cursor:
        cursor.execute(
            f"""INSERT INTO {ACT_RECORD} (region, step, recorded_at, recorded_by)
                VALUES ('eu', 2, '2000-01-01T00:00:00Z', 'operator')
                RETURNING recorded_at = now()"""
        )
        assert cursor.fetchone() == (True,)


@pytest.mark.parametrize("key", [CONTRACT, KEY_DDL, SUPPRESS, ACT])
def test_reverse_refused_without_sql_or_history_changes(migrated, key):
    migration = migrated.loader.get_migration(*key)
    applied = migrated.recorder.applied_migrations()
    assert key in applied
    with connection.cursor() as cursor:
        windows = _rows(cursor, HEARTBEAT)
        with CaptureQueriesContext(connection) as queries:
            with pytest.raises(IrreversibleError):
                migrated.unapply_migration(ProjectState(), migration)
        # Not merely "rolled back": only schema-editor transaction control ran.
        control = ("SAVEPOINT ", "ROLLBACK ", "RELEASE ")
        assert all(q["sql"].startswith(control) for q in queries)
        assert _rows(cursor, HEARTBEAT) == windows
    assert migrated.recorder.applied_migrations().keys() == applied.keys()


def _fault(sqlstate):
    # The database itself raises the SQLSTATE, inside the attempt's transaction.
    return (
        "DO $$ BEGIN RAISE EXCEPTION 'injected fault' "
        f"USING ERRCODE = '{sqlstate}'; END $$"
    )


class Faults:
    """Execute wrapper: record every statement; fail the first `times` matches."""

    def __init__(self, prefix, sqlstate, times):
        self.prefix, self.sqlstate, self.left = prefix, sqlstate, times
        self.statements = []

    def __call__(self, execute, sql, params, many, context):
        self.statements.append(sql.strip())
        if self.left and sql.strip().startswith(self.prefix):
            self.left -= 1
            sql, params = _fault(self.sqlstate), None
        return execute(sql, params, many, context)

    def starting(self, prefix):
        return [i for i, s in enumerate(self.statements) if s.startswith(prefix)]


@pytest.mark.parametrize("sqlstate", ["55P03", "40P01"])
def test_contract_retries_lock_failures_then_applies(legacy, sqlstate):
    contract = _module(CONTRACT)
    faults = Faults("LOCK TABLE", sqlstate, times=2)
    sleeps = []
    with connection.execute_wrapper(faults):
        contract.apply_contract(connection, sleeps.append, lambda: 17)
    assert sleeps == [17, 17]
    attempts = faults.starting("SET LOCAL lock_timeout")
    assert len(attempts) == 3
    for start in attempts:
        # Timeouts first, then both table locks, before any DDL.
        assert faults.statements[start : start + 3] == [
            "SET LOCAL lock_timeout = '1s'",
            "SET LOCAL statement_timeout = '30s'",
            "LOCK TABLE usage_deploymenttelemetryheartbeat, "
            "usage_deploymenttelemetryinstance IN ACCESS EXCLUSIVE MODE",
        ]
    with connection.cursor() as cursor:
        assert _fks(cursor, HEARTBEAT) == [
            ("deploy_hb_instance_restrict", "r", False, False)
        ]
        assert [c[0] for c in _columns(cursor, HEARTBEAT)[-4:]] == [
            "notice_id",
            "content_digest",
            "deleted_at",
            "deployment_type",
        ]


def test_contract_gives_up_after_five_failures_with_nothing_changed(legacy):
    contract = _module(CONTRACT)
    drop = f"ALTER TABLE {HEARTBEAT} DROP CONSTRAINT"
    with connection.cursor() as cursor:
        before = _catalog(cursor)
    # Fail each attempt at its last statement, after the columns were added.
    faults = Faults(drop, "55P03", times=99)
    sleeps = []
    with pytest.raises(OperationalError) as error, connection.execute_wrapper(faults):
        contract.apply_contract(connection, sleeps.append, lambda: 17)
    assert error.value.__cause__.diag.sqlstate == "55P03"
    assert sleeps == [17] * 4
    assert len(faults.starting(drop)) == contract.ATTEMPTS == 5
    with connection.cursor() as cursor:
        assert _catalog(cursor) == before


def test_contract_does_not_retry_other_errors(legacy):
    contract = _module(CONTRACT)
    faults = Faults("LOCK TABLE", "57014", times=1)  # query_canceled
    sleeps = []
    with pytest.raises(OperationalError) as error, connection.execute_wrapper(faults):
        contract.apply_contract(connection, sleeps.append, lambda: 17)
    assert error.value.__cause__.diag.sqlstate == "57014"
    assert sleeps == []
    assert len(faults.starting("LOCK TABLE")) == 1


def test_contract_rerun_after_an_unrecorded_commit_takes_no_lock(legacy):
    # A crash after the attempt's commit, before django_migrations records it.
    contract = _module(CONTRACT)
    contract.apply_contract(connection, pytest.fail, lambda: 0)
    with connection.cursor() as cursor:
        after = _catalog(cursor)
    faults = Faults("LOCK TABLE", "55P03", times=0)  # record only
    with connection.execute_wrapper(faults):
        contract.apply_contract(connection, pytest.fail, lambda: 0)
    assert faults.statements
    assert faults.starting("LOCK TABLE") == faults.starting("ALTER TABLE") == []
    with connection.cursor() as cursor:
        assert _catalog(cursor) == after


def test_contract_retry_rereads_the_end_state_before_locking(legacy):
    # Another run completes the contract while this one backs off: the next
    # attempt finds the end state and takes no lock.
    contract = _module(CONTRACT)
    faults = Faults("LOCK TABLE", "55P03", times=1)
    with connection.execute_wrapper(faults):
        contract.apply_contract(
            connection, lambda s: contract._attempt(connection), lambda: 0
        )
    # The failed attempt's lock and the other run's; none after them.
    assert len(faults.starting("LOCK TABLE")) == 2
    with connection.cursor() as cursor:
        assert _fks(cursor, HEARTBEAT) == [
            ("deploy_hb_instance_restrict", "r", False, False)
        ]


def _record_jitter(module, monkeypatch):
    """Stub the module's sleep; return the list of random.uniform's args."""
    calls = []
    monkeypatch.setattr(
        module, "random", SimpleNamespace(uniform=lambda *a: calls.append(a) or 0)
    )
    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=lambda s: None))
    return calls


def test_contract_backoff_is_jittered_between_10_and_60_seconds(legacy, monkeypatch):
    contract = _module(CONTRACT)
    calls = _record_jitter(contract, monkeypatch)
    faults = Faults("LOCK TABLE", "55P03", times=1)
    with connection.execute_wrapper(faults):
        contract.forwards(None, SimpleNamespace(connection=connection))
    assert calls == [(10, 60)]


# Re-runs after a crash. Each attempt is one transaction, so a crash inside
# an attempt leaves nothing; the partial states below are built by hand and
# stand in for a crash after a commit (or a hand repair) before the history
# row was written.

NEW_TABLES = {KEY_DDL: CREDENTIAL, SUPPRESS: SUPPRESSION}


def _forwards(key):
    _module(key).forwards(None, SimpleNamespace(connection=connection))


def _table_catalog(cursor, table):
    cursor.execute(
        """SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
           WHERE conrelid = %s::regclass ORDER BY 1""",
        [table],
    )
    constraints = cursor.fetchall()
    cursor.execute(
        """SELECT indexrelid::regclass::text, pg_get_indexdef(indexrelid)
           FROM pg_index WHERE indrelid = %s::regclass ORDER BY 1""",
        [table],
    )
    return _columns(cursor, table), constraints, cursor.fetchall()


def _reference(run, read):
    """`read()` after `run()`, then roll both back."""
    with transaction.atomic():
        run()
        with connection.cursor() as cursor:
            result = read(cursor)
        transaction.set_rollback(True)
    return result


def test_contract_rerun_after_its_history_row_is_deleted(legacy):
    _apply(legacy, CONTRACT)
    legacy.recorder.record_unapplied(*CONTRACT)
    assert CONTRACT not in legacy.recorder.applied_migrations()
    with connection.cursor() as cursor:
        after = _catalog(cursor)
    faults = Faults("LOCK TABLE", "55P03", times=0)  # record only
    with connection.execute_wrapper(faults):
        _apply(legacy, CONTRACT)
    assert CONTRACT in legacy.recorder.applied_migrations()
    assert faults.starting("LOCK TABLE") == faults.starting("ALTER TABLE") == []
    with connection.cursor() as cursor:
        assert _catalog(cursor) == after


@pytest.mark.parametrize("columns, constraints", [(2, 0), (2, 2), (4, 6)])
def test_contract_completes_from_a_partial_state(legacy, columns, constraints):
    contract = _module(CONTRACT)
    # Trigger names carry OIDs, so compare columns and constraints only.
    reference = _reference(
        lambda: _forwards(CONTRACT), lambda cursor: _catalog(cursor)[:2]
    )
    with connection.cursor() as cursor:
        for name, kind in contract.COLUMNS[:columns]:
            cursor.execute(f"ALTER TABLE {HEARTBEAT} ADD COLUMN {name} {kind}")
        for name, body in contract.CONSTRAINTS[:constraints]:
            cursor.execute(f"ALTER TABLE {HEARTBEAT} ADD CONSTRAINT {name} {body}")
    faults = Faults("LOCK TABLE", "55P03", times=0)  # record only
    with connection.execute_wrapper(faults):
        contract.apply_contract(connection, pytest.fail, lambda: 0)
    assert len(faults.starting("LOCK TABLE")) == 1
    added = faults.starting(f"ALTER TABLE {HEARTBEAT} ADD CONSTRAINT")
    assert len(added) == len(contract.CONSTRAINTS) - constraints
    # The old FK is dropped in every case: it was still there.
    assert len(faults.starting(f"ALTER TABLE {HEARTBEAT} DROP CONSTRAINT")) == 1
    with connection.cursor() as cursor:
        assert _catalog(cursor)[:2] == reference
        assert _fks(cursor, HEARTBEAT) == [
            ("deploy_hb_instance_restrict", "r", False, False)
        ]


def test_contract_does_not_drop_a_restrict_fk(legacy):
    contract = _module(CONTRACT)
    contract.apply_contract(connection, pytest.fail, lambda: 0)
    with connection.cursor() as cursor:
        cursor.execute(f"ALTER TABLE {HEARTBEAT} DROP CONSTRAINT deploy_hb_notice_hex")
    faults = Faults("LOCK TABLE", "55P03", times=0)  # record only
    with connection.execute_wrapper(faults):
        contract.apply_contract(connection, pytest.fail, lambda: 0)
    assert faults.starting(f"ALTER TABLE {HEARTBEAT} DROP CONSTRAINT") == []
    assert len(faults.starting(f"ALTER TABLE {HEARTBEAT} ADD CONSTRAINT")) == 1
    with connection.cursor() as cursor:
        assert _fks(cursor, HEARTBEAT) == [
            ("deploy_hb_instance_restrict", "r", False, False)
        ]
        assert _valid_flags(cursor) == dict.fromkeys(NOT_VALID, False)


def test_old_fk_lookup_never_matches_a_restrict_fk(legacy):
    # Any RESTRICT FK on instance_id is kept, not only the new one by name.
    contract = _module(CONTRACT)
    contract.apply_contract(connection, pytest.fail, lambda: 0)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""ALTER TABLE {HEARTBEAT} ADD CONSTRAINT deploy_hb_other_restrict
                FOREIGN KEY (instance_id) REFERENCES {INSTANCE}(id)
                ON DELETE RESTRICT NOT VALID"""
        )
        cursor.execute(contract.OLD_FK)
        assert cursor.fetchall() == []


def test_new_tables_rerun_after_their_history_rows_are_deleted(legacy):
    _apply(legacy, CONTRACT, KEY_DDL, SUPPRESS)
    with connection.cursor() as cursor:
        before = [_table_catalog(cursor, t) for t in NEW_TABLES.values()]
    for key in NEW_TABLES:
        legacy.recorder.record_unapplied(*key)
    faults = Faults("LOCK TABLE", "55P03", times=0)  # record only
    with connection.execute_wrapper(faults):
        _apply(legacy, KEY_DDL, SUPPRESS)
    assert set(NEW_TABLES) <= legacy.recorder.applied_migrations().keys()
    # End state read first: no lock and no DDL.
    assert faults.starting("LOCK TABLE") == []
    assert faults.starting("CREATE") == faults.starting("ALTER") == []
    with connection.cursor() as cursor:
        assert [_table_catalog(cursor, t) for t in NEW_TABLES.values()] == before


@pytest.mark.parametrize("key", list(NEW_TABLES))
@pytest.mark.parametrize("kept", [0, 3, None])  # None: every constraint
def test_new_table_completes_from_a_partial_state(legacy, key, kept):
    table = NEW_TABLES[key]
    columns, constraints, indexes = _module(key).SPEC
    reference = _reference(
        lambda: _forwards(key), lambda cursor: _table_catalog(cursor, table)
    )
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE TABLE {table} ({columns})")
        for name, body in constraints[:kept]:
            cursor.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {body}")
    faults = Faults("LOCK TABLE", "55P03", times=0)  # record only
    with connection.execute_wrapper(faults):
        _forwards(key)
    # 0035 with every constraint kept is already its end state: no lock.
    partial = kept is not None or bool(indexes)
    assert len(faults.starting("LOCK TABLE")) == int(partial)
    added = faults.starting(f"ALTER TABLE {table} ADD CONSTRAINT")
    assert len(added) == len(constraints) - len(constraints[:kept])
    assert len(faults.starting("CREATE INDEX")) == len(indexes)
    with connection.cursor() as cursor:
        assert _table_catalog(cursor, table) == reference


def test_credential_completes_without_recreating_its_index(legacy):
    # The partial index exists but one constraint does not: the constraint
    # is added under the lock and the index is not created again.
    table = CREDENTIAL
    columns, constraints, indexes = _module(KEY_DDL).SPEC
    reference = _reference(
        lambda: _forwards(KEY_DDL), lambda cursor: _table_catalog(cursor, table)
    )
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE TABLE {table} ({columns})")
        for name, body in constraints[:-1]:
            cursor.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {body}")
        for _, create in indexes:
            cursor.execute(create)
    faults = Faults("LOCK TABLE", "55P03", times=0)  # record only
    with connection.execute_wrapper(faults):
        _forwards(KEY_DDL)
    assert len(faults.starting("LOCK TABLE")) == 1
    assert len(faults.starting(f"ALTER TABLE {table} ADD CONSTRAINT")) == 1
    assert faults.starting("CREATE INDEX") == []
    with connection.cursor() as cursor:
        assert _table_catalog(cursor, table) == reference


@pytest.mark.parametrize("key", list(NEW_TABLES))
def test_new_table_retry_rereads_the_end_state_before_locking(legacy, key):
    # Another run builds the table while this one backs off.
    module, table = _module(key), NEW_TABLES[key]
    faults = Faults("LOCK TABLE", "55P03", times=1)

    def other_run(seconds):
        module.a1._build_table(connection, table, *module.SPEC)

    with connection.execute_wrapper(faults):
        module.a1.create_table(connection, table, module.SPEC, other_run, lambda: 0)
    # The failed attempt's lock and the other run's; none after them.
    assert len(faults.starting("LOCK TABLE")) == 2


@pytest.mark.parametrize("key", list(NEW_TABLES))
def test_new_tables_use_the_contract_retry_rule(legacy, key):
    module, table = _module(key), NEW_TABLES[key]
    faults = Faults("LOCK TABLE", "55P03", times=2)
    sleeps = []
    with connection.execute_wrapper(faults):
        module.a1.create_table(
            connection, table, module.SPEC, sleeps.append, lambda: 17
        )
    assert sleeps == [17, 17]
    attempts = faults.starting("SET LOCAL lock_timeout")
    assert len(attempts) == 3
    for start in attempts:
        assert faults.statements[start : start + 3] == [
            "SET LOCAL lock_timeout = '1s'",
            "SET LOCAL statement_timeout = '30s'",
            f"LOCK TABLE {INSTANCE} IN SHARE ROW EXCLUSIVE MODE",
        ]
    with connection.cursor() as cursor:
        assert _rows(cursor, table) == []


@pytest.mark.parametrize("key", list(NEW_TABLES))
def test_new_tables_give_up_after_five_lock_failures(legacy, key):
    module, table = _module(key), NEW_TABLES[key]
    faults = Faults("LOCK TABLE", "40P01", times=99)
    sleeps = []
    with pytest.raises(OperationalError) as error, connection.execute_wrapper(faults):
        module.a1.create_table(
            connection, table, module.SPEC, sleeps.append, lambda: 17
        )
    assert error.value.__cause__.diag.sqlstate == "40P01"
    assert sleeps == [17] * 4
    assert len(faults.starting("LOCK TABLE")) == module.a1.ATTEMPTS == 5
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [table])
        assert cursor.fetchone() == (None,)


@pytest.mark.parametrize("key", list(NEW_TABLES))
def test_new_table_backoff_is_jittered_between_10_and_60_seconds(
    legacy, monkeypatch, key
):
    calls = _record_jitter(_module(CONTRACT), monkeypatch)
    # 0034 and 0035 pass their own time.sleep: stub that one too.
    sleeps = []
    monkeypatch.setattr(_module(key), "time", SimpleNamespace(sleep=sleeps.append))
    faults = Faults("LOCK TABLE", "55P03", times=1)
    with connection.execute_wrapper(faults):
        _forwards(key)
    assert calls == [(10, 60)]
    assert sleeps == [0]
