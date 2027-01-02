"""The database trigger that owns each API key's sync_version (migration 0057).

Every writer goes through it: the ORM, raw SQL, the admin, an older release.
A change to a column the gateway loads, or to whether it serves the key at
all, raises the version above every version the key's gateway ID has had;
nothing lowers it; a change never marks itself confirmed; and two writers of
one gateway ID never take the same version.

Transactional: several tests run two database connections at once, and the
rest read what the trigger committed.
"""

import importlib
import re
import threading
import time
from datetime import timedelta

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.models import F
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.services import auth_bridge, key_notices

guard_migration = importlib.import_module(
    "agentcc.migrations.0057_agentccapikey_version_guard"
)

# The longest a thread or lock wait in these tests may take. Each is joined,
# waited on or polled against it, never slept on.
WAIT_SECONDS = 20

pytestmark = pytest.mark.django_db(transaction=True)


def _key(organization, workspace, gateway_key_id, **fields):
    """A live key the gateway loads, allowed one model."""
    fields.setdefault("key_hash", "a" * 64)
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        name=gateway_key_id,
        organization=organization,
        workspace=workspace,
        key_prefix="sk-guard",
        allowed_models=["gpt-4o"],
        **fields,
    )


def _rows():
    """Every key row, deleted ones included, with no workspace filter."""
    return AgentccAPIKey._base_manager.using("default")


def _versions(pk):
    """(sync_version, gateway_notified_version) of row ``pk`` as committed."""
    row = _rows().get(pk=pk)
    return row.sync_version, row.gateway_notified_version


def _confirm(pk):
    """Mark row ``pk`` confirmed at its version, as an ack does."""
    _rows().filter(pk=pk).update(gateway_notified_version=F("sync_version"))


class _Reads:
    """Stands in for a key and records the name of each attribute read."""

    def __init__(self, key):
        self.__dict__["_key"] = key
        self.__dict__["names"] = set()

    def __getattr__(self, name):
        self.names.add(name)
        return getattr(self._key, name)


def _columns_the_gateway_reads(key):
    """The columns behind what the gateway is sent of ``key`` (its payload)
    and behind whether a walk serves it at all (the loadable filter)."""
    reads = _Reads(key)
    auth_bridge.gateway_key_payload(reads)
    sql = str(auth_bridge.gateway_loadable_keys().order_by().query)
    where = sql.split(" WHERE ", 1)[1]
    filtered = set(re.findall(r'"agentcc_api_key"\."(\w+)"', where))
    return (reads.names | filtered) - {"sync_version", "gateway_notified_version"}


def test_version_guard_trigger_is_installed():
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT t.tgname, t.tgenabled, p.proname
              FROM pg_trigger t
              JOIN pg_proc p ON p.oid = t.tgfoid
             WHERE t.tgrelid = 'agentcc_api_key'::regclass
               AND NOT t.tgisinternal
            """
        )
        triggers = cursor.fetchall()

    assert (
        "agentcc_api_key_version_guard",
        "O",
        "agentcc_api_key_version_guard",
    ) in triggers


def test_trigger_columns_cover_the_gateway_payload(organization, workspace, user):
    key = _key(organization, workspace, "gw-guard-columns")
    other_org = Organization.objects.create(name="Guard Other Org")
    project = AgentccProject.no_workspace_objects.create(
        organization=organization, name="guard-project"
    )
    now = timezone.now()
    raises = {
        "gateway_key_id": "gw-guard-columns-moved",
        "key_hash": "e" * 64,
        "key_prefix": "sk-moved",
        "name": "renamed",
        "owner": "another-owner",
        "allowed_models": ["gpt-4o-mini"],
        "allowed_providers": ["openai"],
        "metadata": {"env": "prod"},
        "metadata_enforcement": "reject",
        "user_id": user.id,
        "is_platform_key": True,
        "workspace_id": None,
        "created_at": now - timedelta(days=2),
        "organization_id": other_org.id,
        "expires_at": now + timedelta(days=30),
        "previous_key_hash": "f" * 64,
        "previous_key_expires_at": now + timedelta(hours=1),
        "status": AgentccAPIKey.REVOKED,
        "deleted": True,
    }
    keeps = {
        "project_id": project.id,
        "last_used_at": now,
        "updated_at": now - timedelta(days=1),
        "deleted_at": now,
        "encrypted_raw_key": b"sealed",
        "previous_key_prefix": "sk-before",
        "secret_rotated_at": now,
    }

    # Every column the gateway is sent, or that decides whether a walk
    # serves the key, must be one the trigger watches, and the trigger's
    # list is exactly the columns this test raises.
    assert _columns_the_gateway_reads(key) <= set(raises)
    assert set(guard_migration.GATEWAY_LOADED_COLUMNS) == set(raises)

    for column, value in keeps.items():
        before = _versions(key.pk)[0]
        _rows().filter(pk=key.pk).update(**{column: value})
        assert _versions(key.pk)[0] == before, column
    # Equal JSON content written again, in another key order, changes nothing.
    _rows().filter(pk=key.pk).update(metadata={})
    before = _versions(key.pk)[0]
    _rows().filter(pk=key.pk).update(allowed_models=["gpt-4o"], metadata={})
    assert _versions(key.pk)[0] == before

    for column, value in raises.items():
        before = _versions(key.pk)[0]
        _rows().filter(pk=key.pk).update(**{column: value})
        assert _versions(key.pk)[0] == before + 1, column


def test_the_bulk_rows_carry_no_field_the_trigger_misses():
    # BULK_KEY_VALUE_FIELDS is what a key sync row is built from; each of
    # them but the primary key is a column the trigger watches.
    columns = {
        AgentccAPIKey._meta.get_field(name).column
        for name in auth_bridge.BULK_KEY_VALUE_FIELDS
        if name != "id"
    }
    assert columns <= set(guard_migration.GATEWAY_LOADED_COLUMNS)


def test_jsonb_content_in_another_key_order_keeps_the_version(organization, workspace):
    key = _key(organization, workspace, "gw-guard-jsonb", metadata={"a": 1, "b": 2})
    before = _versions(key.pk)[0]

    _rows().filter(pk=key.pk).update(metadata={"b": 2, "a": 1})

    assert _versions(key.pk)[0] == before


def test_stale_full_save_never_lowers_version(organization, workspace):
    key = _key(organization, workspace, "gw-guard-stale-full")
    # A copy read before the change, as a request in flight has it.
    stale = AgentccAPIKey.no_workspace_objects.get(pk=key.pk)
    _rows().filter(pk=key.pk).update(name="renamed")
    assert _versions(key.pk)[0] == 2

    stale.save()

    # The stale copy's content is written back, and that is a change too: it
    # goes out at a version above both, never at the copy's.
    stored = _rows().get(pk=key.pk)
    assert (stored.name, stored.sync_version) == ("gw-guard-stale-full", 3)


def test_stale_update_fields_save_never_lowers_version(organization, workspace):
    key = _key(organization, workspace, "gw-guard-stale-fields")
    stale = AgentccAPIKey.no_workspace_objects.get(pk=key.pk)
    _rows().filter(pk=key.pk).update(name="renamed")

    stale.save(update_fields=["sync_version"])
    stale.save(update_fields=["owner", "sync_version", "gateway_notified_version"])

    assert _versions(key.pk) == (2, 0)


def test_stale_soft_delete_bumps_and_stays_pending(organization, workspace):
    key = _key(organization, workspace, "gw-guard-stale-delete")
    stale = AgentccAPIKey.no_workspace_objects.get(pk=key.pk)
    _rows().filter(pk=key.pk).update(owner="someone")
    _confirm(key.pk)
    assert _versions(key.pk) == (2, 2)

    # A soft delete is a full save of a copy read before the last change.
    stale.delete()

    stored = _rows().get(pk=key.pk)
    assert stored.deleted is True
    assert (stored.sync_version, stored.gateway_notified_version) == (3, 2)


def test_raw_sql_status_change_bumps_version(organization, workspace):
    key = _key(organization, workspace, "gw-guard-raw")
    _confirm(key.pk)

    # As an older release, or a shell, would write it.
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE agentcc_api_key SET status = %s, updated_at = now() WHERE id = %s",
            [AgentccAPIKey.REVOKED, key.pk],
        )

    assert _versions(key.pk) == (2, 1)


def test_last_used_at_and_ack_writes_keep_version(organization, workspace):
    key = _key(organization, workspace, "gw-guard-last-used", sync_version=3)

    _rows().filter(pk=key.pk).update(last_used_at=timezone.now())
    assert _versions(key.pk) == (3, 0)
    key_notices._ack(key.pk, 3)
    assert _versions(key.pk) == (3, 3)


def test_content_change_never_marks_itself_notified(organization, workspace):
    key = _key(organization, workspace, "gw-guard-self-ack", sync_version=2)
    _confirm(key.pk)

    _rows().filter(pk=key.pk).update(
        name="renamed", gateway_notified_version=F("sync_version") + 1
    )
    assert _versions(key.pk) == (3, 2)

    # An insert can be confirmed at most at the version it is given.
    inserted = _key(
        organization,
        workspace,
        "gw-guard-self-ack-new",
        gateway_notified_version=99,
    )
    assert _versions(inserted.pk) == (1, 1)


def test_an_ack_above_the_version_is_kept_at_the_version(organization, workspace):
    key = _key(organization, workspace, "gw-guard-ack-cap", sync_version=3)

    _rows().filter(pk=key.pk).update(gateway_notified_version=7)

    assert _versions(key.pk) == (3, 3)


def test_insert_after_deleted_row_starts_above_it(organization, workspace):
    deleted = _key(organization, workspace, "gw-guard-reinsert", sync_version=4)
    deleted.delete()
    assert _versions(deleted.pk)[0] == 5

    # Even an insert that names a version starts above every earlier row.
    inserted = _key(organization, workspace, "gw-guard-reinsert", sync_version=1)

    assert _versions(inserted.pk) == (6, 0)


def test_a_raise_goes_above_every_row_of_the_gateway_id(organization, workspace):
    deleted = _key(organization, workspace, "gw-guard-siblings", sync_version=4)
    deleted.delete()
    live = _key(organization, workspace, "gw-guard-siblings")
    assert (_versions(deleted.pk)[0], _versions(live.pk)[0]) == (5, 6)

    # A change to the older, deleted row goes above the live one; the live
    # row's next change goes above that.
    _rows().filter(pk=deleted.pk).update(name="edited-after-delete")
    _rows().filter(pk=live.pk).update(owner="someone")
    _rows().filter(pk=deleted.pk).update(sync_version=F("sync_version") + 1)

    assert _versions(deleted.pk)[0] == 9
    assert _versions(live.pk)[0] == 8


def test_migration_backfill_marks_existing_rows_notified(organization, workspace):
    first = _key(organization, workspace, "gw-guard-backfill-1", sync_version=3)
    second = _key(organization, workspace, "gw-guard-backfill-2")
    assert _versions(first.pk) == (3, 0)

    with connection.cursor() as cursor:
        cursor.execute(guard_migration.BACKFILL_NOTIFIED_SQL)

    assert _versions(first.pk) == (3, 3)
    assert _versions(second.pk) == (1, 1)


def test_the_migration_reverses_to_dropping_the_trigger_and_function():
    backfill, guard = guard_migration.Migration.operations

    assert backfill.reverse_sql == guard_migration.migrations.RunSQL.noop
    assert guard.reverse_sql == [
        guard_migration.DROP_TRIGGER_SQL,
        guard_migration.DROP_FUNCTION_SQL,
    ]


def _backend_pid():
    """The Postgres backend of this thread's database connection."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


def _waits_on_this_connection(pid, thread):
    """Whether backend ``pid`` comes to wait for a lock this thread's
    connection has, before ``thread`` ends or WAIT_SECONDS pass."""
    own_pid = _backend_pid()
    deadline = time.monotonic() + WAIT_SECONDS
    with connection.cursor() as cursor:
        while thread.is_alive() and time.monotonic() < deadline:
            cursor.execute(
                "SELECT %s = ANY(pg_blocking_pids(%s)), "
                "(SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s)",
                [own_pid, pid, pid],
            )
            blocked, wait_event_type = cursor.fetchone()
            if blocked and wait_event_type == "Lock":
                return True
            thread.join(0.05)
    return False


def _on_another_connection(work):
    """Start ``work`` in a thread, on that thread's own database connection.
    Returns the thread and a dict that gets the thread's backend "pid" and
    the work's "result", or its "error"."""
    box = {}
    started = threading.Event()

    def run():
        try:
            box["pid"] = _backend_pid()
            started.set()
            box["result"] = work()
        except Exception as error:  # noqa: BLE001 - reported by the test
            box["error"] = error
        finally:
            started.set()
            connection.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert started.wait(WAIT_SECONDS)
    return thread, box


def _deleted_row_at_version_five(organization, workspace, gateway_key_id):
    """A soft-deleted row at version 5 that the gateway confirmed."""
    row = _key(organization, workspace, gateway_key_id, deleted=True, sync_version=5)
    _confirm(row.pk)
    assert _versions(row.pk) == (5, 5)
    return row


def _insert(organization, workspace, gateway_key_id):
    """Insert a live row for ``gateway_key_id``; returns its primary key."""
    return _key(organization, workspace, gateway_key_id).pk


def _repair_bump(pk):
    """Raise row ``pk``'s version with no other change, as sync_keys does."""
    _rows().filter(pk=pk).update(sync_version=F("sync_version") + 1)


@pytest.mark.parametrize("outcome", ["commit", "rollback"])
def test_insert_waits_for_open_bump_of_deleted_row(organization, workspace, outcome):
    deleted = _deleted_row_at_version_five(organization, workspace, "gw-race-1")

    with transaction.atomic():
        _repair_bump(deleted.pk)
        thread, box = _on_another_connection(
            lambda: _insert(organization, workspace, "gw-race-1")
        )
        waited = _waits_on_this_connection(box["pid"], thread)
        if outcome == "rollback":
            transaction.set_rollback(True)
    thread.join(WAIT_SECONDS)

    assert not thread.is_alive()
    assert "error" not in box, box.get("error")
    assert waited
    if outcome == "commit":
        assert (_versions(deleted.pk)[0], _versions(box["result"])[0]) == (6, 7)
    else:
        assert (_versions(deleted.pk)[0], _versions(box["result"])[0]) == (5, 6)


@pytest.mark.parametrize("outcome", ["commit", "rollback"])
def test_bump_of_deleted_row_waits_for_open_insert(organization, workspace, outcome):
    deleted = _deleted_row_at_version_five(organization, workspace, "gw-race-2")

    with transaction.atomic():
        inserted = _insert(organization, workspace, "gw-race-2")
        thread, box = _on_another_connection(lambda: _repair_bump(deleted.pk))
        waited = _waits_on_this_connection(box["pid"], thread)
        if outcome == "rollback":
            transaction.set_rollback(True)
    thread.join(WAIT_SECONDS)

    assert not thread.is_alive()
    assert "error" not in box, box.get("error")
    assert waited
    if outcome == "commit":
        assert (_versions(inserted)[0], _versions(deleted.pk)[0]) == (6, 7)
    else:
        assert not _rows().filter(pk=inserted).exists()
        assert _versions(deleted.pk)[0] == 6


def test_a_second_live_insert_of_a_gateway_id_is_refused(organization, workspace):
    with transaction.atomic():
        first = _insert(organization, workspace, "gw-race-live")
        thread, box = _on_another_connection(
            lambda: _insert(organization, workspace, "gw-race-live")
        )
        waited = _waits_on_this_connection(box["pid"], thread)
    thread.join(WAIT_SECONDS)

    assert waited
    assert isinstance(box.get("error"), IntegrityError)
    rows = _rows().filter(gateway_key_id="gw-race-live")
    assert list(rows.values_list("pk", flat=True)) == [first]


@pytest.mark.parametrize(("first", "second"), [(3, 2), (2, 3), (3, 3)])
def test_acks_at_the_same_time_end_at_the_highest(
    organization, workspace, first, second
):
    # The fast path and the sweeper can confirm one row at once, at equal or
    # adjacent versions, in either order.
    key = _key(organization, workspace, "gw-race-ack", sync_version=3)

    with transaction.atomic():
        key_notices._ack(key.pk, first)
        thread, box = _on_another_connection(lambda: key_notices._ack(key.pk, second))
        _waits_on_this_connection(box["pid"], thread)
    thread.join(WAIT_SECONDS)

    assert "error" not in box, box.get("error")
    assert _versions(key.pk) == (3, 3)
