"""Rehearse the release SQL on both bodies of the recorded prism 0108."""

from hashlib import sha1
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from psycopg.errors import ForeignKeyViolation

from accounts.models import Organization
from accounts.services.hard_erase_sql import sql_authority
from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient
from mcp_server.tests.test_database_probe import test_database_connection

MIGRATION = ("prism", "0108_mcp_upstream_client_per_app")
TABLE = "agentcc_mcp_upstream_client"
COLUMN = "app_organization_id"
FIRST_BODY = Path(__file__).with_name("data") / "prism_0108_first_body_431d16eb.py.txt"
REMEDY = (
    Path(__file__).resolve().parents[3]
    / "docs/release/sql/0108_app_organization_fk_cascade.sql"
)
pytestmark = pytest.mark.django_db(transaction=True)


def _first_body():
    body = FIRST_BODY.read_bytes()
    blob = f"blob {len(body)}\0".encode("ascii") + body
    if sha1(blob, usedforsecurity=False).hexdigest() != (
        "aed7a753eaf15255d7a94df685002bb3405f452a"
    ):
        raise AssertionError("the fixture must be the exact first body from 431d16eb")
    namespace = {}
    exec(compile(body, str(FIRST_BODY), "exec"), namespace)
    return namespace["Migration"](MIGRATION[1], MIGRATION[0])


def _run_0108(method, migration=None):
    executor = MigrationExecutor(connection)
    if migration is None:
        migration = executor.loader.get_migration(*MIGRATION)
    state = executor.loader.project_state(MIGRATION, at_end=False)
    # The two bodies use the same recorder entry in deployed databases.
    with (
        patch.object(executor, "record_migration"),
        patch.object(executor.recorder, "record_unapplied"),
    ):
        getattr(executor, method)(state, migration)


def _snapshot():
    """Schema independent of recreated object OIDs, plus the FK identity."""
    with test_database_connection() as native:
        columns = native.execute(
            """
            SELECT a.attname, format_type(a.atttypid, a.atttypmod),
                   NOT a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
              FROM pg_attribute a
              LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
             WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attname
            """,
            (TABLE,),
        ).fetchall()
        constraints = native.execute(
            """
            SELECT conname, contype, confdeltype, confupdtype, confmatchtype,
                   condeferrable, condeferred, convalidated, pg_get_constraintdef(oid)
              FROM pg_constraint
             WHERE conrelid = %s::regclass
            """,
            (TABLE,),
        ).fetchall()
        indexes = native.execute(
            """
            SELECT c.relname, pg_get_indexdef(i.indexrelid)
              FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
             WHERE i.indrelid = %s::regclass
             ORDER BY c.relname
            """,
            (TABLE,),
        ).fetchall()
        [(fk_oid, fk_name)] = native.execute(
            """
            SELECT c.oid, c.conname
              FROM pg_constraint c
              JOIN pg_attribute a
                ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
             WHERE c.conrelid = %s::regclass AND c.contype = 'f' AND a.attname = %s
            """,
            (TABLE, COLUMN),
        ).fetchall()
        # RI trigger names contain OIDs. Keep their behavior and owning table,
        # including the delete/update triggers on the referenced organization.
        triggers = native.execute(
            """
            SELECT tgrelid::regclass::text, tgfoid::regproc::text, tgtype,
                   tgdeferrable, tginitdeferred
              FROM pg_trigger
             WHERE tgconstraint = %s AND tgisinternal
             ORDER BY 1, 2, 3, 4, 5
            """,
            (fk_oid,),
        ).fetchall()
    return {
        "columns": columns,
        "constraints": {
            name: dict(
                zip(
                    (
                        "contype",
                        "confdeltype",
                        "confupdtype",
                        "confmatchtype",
                        "condeferrable",
                        "condeferred",
                        "convalidated",
                        "definition",
                    ),
                    values,
                    strict=True,
                )
            )
            for name, *values in constraints
        },
        "indexes": indexes,
        "triggers": triggers,
    }, fk_oid, fk_name


def _run_remedy():
    # Send the complete transaction, including the DO block, without Django's cursor.
    with test_database_connection() as native:
        assert native.autocommit
        native.execute(REMEDY.read_text(encoding="utf-8"), prepare=False)


def _delete_organization(pk):
    # The previous image does not have the ORM field: it sends this delete on
    # its own connection. The autocommit statement includes the deferred check.
    with test_database_connection() as native:
        assert native.autocommit
        return native.execute(
            "DELETE FROM accounts_organization WHERE id = %s", (pk,)
        ).rowcount


def _assert_first_body_snapshot(old, new, fk_name):
    new_fk = new["constraints"][fk_name]
    assert new_fk["confdeltype"] == "c"
    assert " ON DELETE CASCADE" in new_fk["definition"]
    assert old["constraints"][fk_name]["confdeltype"] == "a"

    # PostgreSQL changes the organization-side delete trigger as well as the
    # two FK catalog fields. The cascading action trigger itself isn't deferred.
    cascade = ("accounts_organization", '"RI_FKey_cascade_del"', 9, False, False)
    no_action = ("accounts_organization", '"RI_FKey_noaction_del"', 9, True, True)
    triggers = new["triggers"].copy()
    triggers.remove(cascade)
    triggers.append(no_action)
    assert old == new | {
        "constraints": new["constraints"]
        | {
            fk_name: new_fk
            | {
                "confdeltype": "a",
                "definition": new_fk["definition"].replace(" ON DELETE CASCADE", ""),
            }
        },
        "triggers": sorted(triggers),
    }


def _seed_client(issuer, app, client_ids):
    pk = AgentccMCPUpstreamClient.objects.create(
        issuer=issuer,
        redirect_uri="https://connect.synthetic.example.test/connect/callback/",
        client_id=f"synthetic-{len(client_ids)}",
        app_organization=app,
    ).pk
    client_ids.append(pk)
    return pk


def _put_the_leaf_schema_back(expected, applied_body, client_ids):
    # A failed executor step is atomic. If the step left the first body in
    # place, remove only our fixtures before reversing: their shared issuer and
    # redirect would otherwise collide with the pre-0108 unique constraint.
    if applied_body is not None:
        with transaction.atomic(), sql_authority(connection.alias, "erase"):
            AgentccMCPUpstreamClient.objects.filter(pk__in=client_ids).delete()
        _run_0108("unapply_migration", applied_body)
    _run_0108("apply_migration")
    assert _snapshot()[0] == expected


def test_0108_remedy_is_a_noop_on_the_current_body():
    before = _snapshot()
    schema, _, fk_name = before
    assert schema["constraints"][fk_name]["confdeltype"] == "c"
    for _ in range(2):
        _run_remedy()
        assert _snapshot() == before


def test_0108_first_body_refuses_erase_until_the_remedy_cascades():
    new, _, fk_name = _snapshot()
    first = _first_body()
    applied_body = None
    client_ids = []
    _run_0108("unapply_migration")
    try:
        _run_0108("apply_migration", first)
        applied_body = first
        old, old_oid, old_fk_name = _snapshot()
        assert old_fk_name == fk_name
        _assert_first_body_snapshot(old, new, fk_name)

        erased = Organization.objects.create(name="Synthetic Erased App")
        kept = Organization.objects.create(name="Synthetic Kept App")
        issuer = "https://vendor.synthetic.example.test"
        _seed_client(issuer, erased, client_ids)
        _seed_client(f"{issuer}/other", erased, client_ids)
        other_app = _seed_client(issuer, kept, client_ids)
        shared = _seed_client(issuer, None, client_ids)

        with pytest.raises(ForeignKeyViolation) as blocked:
            _delete_organization(erased.pk)
        assert blocked.value.diag.constraint_name == fk_name
        orgs = Organization.objects.filter(pk__in=(erased.pk, kept.pk))
        clients = AgentccMCPUpstreamClient.objects.filter(pk__in=client_ids)
        assert set(orgs.values_list("pk", flat=True)) == {erased.pk, kept.pk}
        assert set(clients.values_list("pk", flat=True)) == set(client_ids)

        _run_remedy()
        repaired, repaired_oid, repaired_fk_name = _snapshot()
        assert repaired["constraints"][fk_name]["confdeltype"] == "c", (
            "R4: the release SQL must change the first body's FK to ON DELETE CASCADE"
        )
        assert repaired == new
        assert repaired_fk_name == fk_name
        assert repaired_oid != old_oid
        _run_remedy()
        assert _snapshot() == (repaired, repaired_oid, repaired_fk_name)

        assert _delete_organization(erased.pk) == 1
        assert set(orgs.values_list("pk", flat=True)) == {kept.pk}
        assert dict(clients.values_list("pk", "app_organization_id")) == {
            other_app: kept.pk,
            shared: None,
        }
    except BaseException as failure:
        try:
            _put_the_leaf_schema_back(new, applied_body, client_ids)
        except BaseException as cleanup_error:
            failure.add_note(
                f"cleanup could not restore current prism 0108: {cleanup_error!r}"
            )
        raise
