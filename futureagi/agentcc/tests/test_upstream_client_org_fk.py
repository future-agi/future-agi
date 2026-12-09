"""The per-app upstream client's organization reference survives an image rollback.

Migration 0108 adds ``AgentccMCPUpstreamClient.app_organization``. Django creates
that foreign key with no ON DELETE in the database (DEFERRABLE INITIALLY DEFERRED,
NO ACTION): Django's own collector does the cascade. After a rollback to the
previous image, that image's Organization hard erase does not know the field, so
it deletes the organization without the per-app clients and the deferred check
refuses its commit. The database itself must cascade, still deferred, so the old
erase commits and takes the organization's own clients with it while the shared
clients (no organization) stay.
"""

import uuid
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor

from accounts.models import Organization
from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient
from mcp_server.tests.test_database_probe import test_database_connection

MIGRATION = ("prism", "0108_mcp_upstream_client_per_app")
TABLE = "agentcc_mcp_upstream_client"
COLUMN = "app_organization_id"


def app_organization_fk():
    """(confdeltype, condeferrable, condeferred, referenced table) of the one
    foreign key on the app_organization column."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.confdeltype, c.condeferrable, c.condeferred,
                   c.confrelid::regclass::text
              FROM pg_constraint c
              JOIN pg_attribute a
                ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
             WHERE c.conrelid = %s::regclass
               AND c.contype = 'f'
               AND a.attname = %s
            """,
            [TABLE, COLUMN],
        )
        rows = cursor.fetchall()
    assert len(rows) == 1, f"one foreign key on {TABLE}.{COLUMN}, found {rows}"
    return rows[0]


@pytest.mark.django_db
def test_the_app_organization_fk_cascades_in_the_database_and_stays_deferred():
    deltype, deferrable, deferred, target = app_organization_fk()
    assert target == "accounts_organization"
    assert deltype == "c", (
        f"confdeltype is {deltype!r}, not 'c' (CASCADE): the previous image's "
        "organization erase cannot remove the per-app clients it does not know"
    )
    assert deferrable and deferred, "DEFERRABLE INITIALLY DEFERRED, like Django's"


def _organization(name):
    return Organization.objects.create(name=name)


def _client(issuer, organization=None):
    return AgentccMCPUpstreamClient.objects.create(
        issuer=issuer,
        redirect_uri="https://connect.synthetic.example.test/connect/callback/",
        client_id=f"synthetic-{uuid.uuid4().hex}",
        app_organization=organization,
    )


@pytest.mark.django_db(transaction=True)
def test_an_old_code_hard_erase_commits_and_takes_the_apps_own_clients():
    erased = _organization("Synthetic Erased App")
    kept = _organization("Synthetic Kept App")
    issuer = "https://vendor.synthetic.example.test"
    own = [
        _client(issuer, erased).pk,
        _client(issuer + "/other", erased).pk,
    ]
    other_app = _client(issuer, kept).pk
    shared = _client(issuer).pk

    # The previous image's erase reaches the database from its own process,
    # without knowing the field: to PostgreSQL it is a plain DELETE of the
    # organization row, in its own transaction, which must commit. A separate
    # native connection to the test database, outside this process's Django
    # wrappers, is that process. It is in autocommit, so the DELETE is its own
    # transaction: a refused deferred check would raise here, at its commit.
    previous_image = test_database_connection()
    try:
        previous_image.execute(
            "DELETE FROM accounts_organization WHERE id = %s", [str(erased.pk)]
        )
    finally:
        previous_image.close()

    assert not Organization.objects.filter(pk=erased.pk).exists()
    assert not AgentccMCPUpstreamClient.objects.filter(pk__in=own).exists()
    assert AgentccMCPUpstreamClient.objects.filter(pk=other_app).exists()
    assert AgentccMCPUpstreamClient.objects.filter(
        pk=shared, app_organization__isnull=True
    ).exists(), "the shared client (no organization) is untouched"


def _run_alone(method):
    """0108 unapplied or re-applied by itself through the migration executor,
    the recorded history left at the leaf (see test_mcp_cleanup_migration)."""
    executor = MigrationExecutor(connections["default"])
    migration = executor.loader.get_migration(*MIGRATION)
    state = executor.loader.project_state(MIGRATION, at_end=False)
    with (
        patch.object(executor, "record_migration"),
        patch.object(executor.recorder, "record_unapplied"),
    ):
        getattr(executor, method)(state, migration)


def _app_organization_column_exists():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = %s AND column_name = %s",
            [TABLE, COLUMN],
        )
        return cursor.fetchone() is not None


def _put_the_leaf_schema_back():
    """Re-apply 0108 if, and only if, its column is gone; the error if that fails.

    Each executor step is atomic, so a failed step leaves the schema as it was
    before that step: the column is either there (nothing to do) or not.
    """
    if _app_organization_column_exists():
        return None
    try:
        _run_alone("apply_migration")
    except Exception as error:  # reported on the test's own failure, never raised
        return error
    return None


@pytest.mark.django_db(transaction=True)
def test_0108_reverses_and_reapplies_with_the_cascading_fk():
    _run_alone("unapply_migration")
    try:
        assert not _app_organization_column_exists(), "the reverse drops the column"
        _run_alone("apply_migration")
    except BaseException as failure:
        # The failure itself is what the test reports. Cleanup only puts the
        # leaf schema back for the tests that follow, and if it cannot, says so
        # on that same failure instead of replacing it.
        leftover = _put_the_leaf_schema_back()
        if leftover is not None:
            failure.add_note(
                f"cleanup could not re-apply {MIGRATION[1]} either ({leftover!r}); "
                f"the test database is left without {TABLE}.{COLUMN}"
            )
        raise
    assert _app_organization_column_exists(), "the re-apply adds the column back"
    assert app_organization_fk() == ("c", True, True, "accounts_organization")
