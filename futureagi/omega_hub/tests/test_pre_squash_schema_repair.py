"""Upgrades through omega_hub 0002_repair_pre_squash_schema.

A database that applied the early 0001_initial alone (tests/fixtures/pre_squash_0001_initial.py)
ends with exactly the schema a fresh database gets, keeping its rows. A fresh database, and one
that recorded the development migrations 0002-0006, run the repair without any DDL.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from omega_hub import pseudonym
from omega_hub.tests.helpers import make_person

APP = "omega_hub"
INITIAL = (APP, "0001_initial")
REPAIR = (APP, "0002_repair_pre_squash_schema")
SEMVER = "omega_hub_version_strict_semver"
DEVELOPMENT_NAMES = (
    "0002_version_strict_semver",
    "0003_erasure_and_email_verification",
    "0003_hub_operations",
    "0004_queue_age_and_bundle_locks",
    "0005_merge_hub_operations_and_erasure",
    "0006_checker_presence",
)
EARLY_INITIAL = Path(__file__).parent / "fixtures" / "pre_squash_0001_initial.py"
HUB_TABLES = r"omega\_hub\_%"

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _leaf():
    nodes = MigrationExecutor(connection).loader.graph.leaf_nodes(APP)
    assert len(nodes) == 1, nodes
    return nodes[0]


def _migrate(target):
    MigrationExecutor(connection).migrate([target])


def _catalog():
    """Every omega_hub column, constraint and index as PostgreSQL stores it (order-free)."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, "
            "column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name LIKE %s",
            [HUB_TABLES],
        )
        columns = set(cursor.fetchall())
        cursor.execute(
            "SELECT t.relname, c.conname, c.contype, pg_get_constraintdef(c.oid), c.convalidated "
            "FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
            "WHERE t.relnamespace = to_regnamespace(current_schema()) AND t.relname LIKE %s",
            [HUB_TABLES],
        )
        constraints = set(cursor.fetchall())
        cursor.execute(
            "SELECT tablename, indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = current_schema() AND tablename LIKE %s",
            [HUB_TABLES],
        )
        indexes = set(cursor.fetchall())
    return columns, constraints, indexes


def _without_validation(catalog, name):
    """The catalog with constraint `name` compared by definition only, validated or NOT VALID."""
    columns, constraints, indexes = catalog
    constraints = {
        (*row[:3], row[3].removesuffix(" NOT VALID")) if row[1] == name else row
        for row in constraints
    }
    return columns, constraints, indexes


def _hub_dependents():
    """Each other app's first migration that builds on omega_hub, with its own-app parent."""
    graph = MigrationExecutor(connection).loader.graph
    first = {}
    for key, node in graph.node_map.items():
        if key[0] != APP and any(parent.key[0] == APP for parent in node.parents):
            first[key[0]] = min(first.get(key[0], key), key)
    return [
        (key, next(p.key for p in graph.node_map[key].parents if p.key[0] == key[0]))
        for key in first.values()
    ]


def _drop_hub():
    """Remove every omega_hub table and migration record, first unapplying other apps' dependents."""
    for _first, parent in _hub_dependents():
        _migrate(parent)
    with connection.cursor() as cursor:
        tables = [
            t
            for t in connection.introspection.table_names(cursor)
            if t.startswith("omega_hub_")
        ]
    with connection.schema_editor() as editor:
        for table in tables:
            editor.execute(
                editor.sql_delete_table % {"table": editor.quote_name(table)}
            )
    MigrationRecorder(connection).migration_qs.filter(app=APP).delete()


def _restore():
    _drop_hub()
    _migrate(_leaf())
    loader = MigrationExecutor(connection).loader
    for (app, _name), _parent in _hub_dependents():
        _migrate(loader.graph.leaf_nodes(app)[0])


def _ddl(queries):
    return [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().split(" ", 1)[0].upper() in {"CREATE", "ALTER", "DROP"}
    ]


def _apply_early_initial():
    """Build the early 0001 tables by hand and record 0001_initial, as such databases have it."""
    spec = importlib.util.spec_from_file_location(
        "pre_squash_0001_initial", EARLY_INITIAL
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    early = module.Migration("0001_initial", APP)
    executor = MigrationExecutor(connection)
    user_app = settings.AUTH_USER_MODEL.split(".")[0]
    nodes = sorted(
        {executor.loader.graph.leaf_nodes(app)[0] for app in ("accounts", user_app)}
    )
    state = executor.loader.project_state(nodes, at_end=True)
    with connection.schema_editor(atomic=True) as editor:
        state = early.apply(state, editor)
    MigrationRecorder(connection).record_applied(*INITIAL)
    return state.apps


def _seed_early_rows(apps, user):
    Publisher = apps.get_model(APP, "Publisher")
    Entry = apps.get_model(APP, "Entry")
    Submission = apps.get_model(APP, "Submission")
    Version = apps.get_model(APP, "Version")
    CheckJob = apps.get_model(APP, "CheckJob")
    AuditEvent = apps.get_model(APP, "AuditEvent")
    Report = apps.get_model(APP, "Report")
    publisher = Publisher.objects.create(
        handle="early-pub", kind="user", display_name="Early", owner_user_id=user.pk
    )
    entry = Entry.objects.create(name="early-entry", kind="agent", publisher=publisher)
    submission = Submission.objects.create(
        channel="cli",
        raw_sha256="0" * 64,
        raw_bytes=1,
        publisher=publisher,
        status="approved",
    )
    # Not strict SemVer: rows like this predate the constraint and must survive the repair.
    version = Version.objects.create(
        version="1.0.03",
        semver_key="000001.000000.000003",
        manifest={},
        digest="sha256:early",
        bundle_key="early/bundle",
        bundle_sha256="0" * 64,
        bundle_bytes=1,
        disclosure={},
        rules_version=1,
        approved_at=timezone.now(),
        entry=entry,
        submission=submission,
    )
    job = CheckJob.objects.create(submission=submission)
    event = AuditEvent.objects.create(
        actor_kind="user",
        action="publisher.create",
        target_type="publisher",
        target_id=str(publisher.pk),
        actor_id=user.pk,
    )
    report = Report.objects.create(
        reason="spam", details="early", entry=entry, reporter_id=user.pk
    )
    return {
        "publisher": publisher.pk,
        "version": version.pk,
        "job": (job.pk, job.created_at),
        "event": event.pk,
        "report": report.pk,
    }


def test_early_initial_database_ends_with_the_fresh_schema_and_keeps_its_rows():
    from omega_hub.models import AuditEvent, CheckJob, Publisher, Report, Version

    leaf = _leaf()
    fresh = _catalog()
    # No Hub email record: the early schema has no table for it.
    user = make_person("early", email_verified=False).user
    _drop_hub()
    try:
        apps = _apply_early_initial()
        assert _catalog() != fresh  # the case this repair exists for
        rows = _seed_early_rows(apps, user)

        _migrate(leaf)

        assert _without_validation(_catalog(), SEMVER) == _without_validation(
            fresh, SEMVER
        )
        # Added NOT VALID: existing rows are not checked, new and updated ones are.
        assert Version._base_manager.get(pk=rows["version"]).version == "1.0.03"
        with pytest.raises(IntegrityError), transaction.atomic():
            Version._base_manager.filter(pk=rows["version"]).update(version="1.0.04")
        assert Publisher._base_manager.get(pk=rows["publisher"]).erased_at is None
        job_id, created_at = rows["job"]
        assert CheckJob._base_manager.get(pk=job_id).queued_at == created_at
        label = pseudonym.label_for(user)
        assert AuditEvent._base_manager.get(pk=rows["event"]).actor_label == label
        assert Report._base_manager.get(pk=rows["report"]).reporter_label == label
        # The deletion path needs a nullable reporter and the erased-publisher owner case.
        Report._base_manager.filter(pk=rows["report"]).update(reporter=None)
        Publisher._base_manager.filter(pk=rows["publisher"]).update(
            owner_user=None, erased_at=timezone.now()
        )

        # A second run finds nothing to do.
        executor = MigrationExecutor(connection)
        executor.migrate([INITIAL])
        repaired = _catalog()
        with CaptureQueriesContext(connection) as queries:
            _migrate(REPAIR)
        assert _ddl(queries.captured_queries) == []
        assert _catalog() == repaired
    finally:
        _restore()


def test_fresh_database_runs_the_repair_without_ddl():
    fresh = _catalog()
    _drop_hub()
    try:
        _migrate(INITIAL)
        with CaptureQueriesContext(connection) as queries:
            _migrate(REPAIR)
        assert _ddl(queries.captured_queries) == []
        _migrate(_leaf())
        assert _catalog() == fresh
    finally:
        _restore()


def test_database_that_recorded_the_development_migrations_runs_the_repair_without_ddl():
    fresh = _catalog()
    _drop_hub()
    try:
        _migrate(INITIAL)
        recorder = MigrationRecorder(connection)
        for name in DEVELOPMENT_NAMES:
            recorder.record_applied(APP, name)
        with CaptureQueriesContext(connection) as queries:
            _migrate(REPAIR)
        assert _ddl(queries.captured_queries) == []
        _migrate(_leaf())
        assert _catalog() == fresh
    finally:
        _restore()


def test_unknown_missing_table_stops_with_guidance_and_changes_nothing():
    _drop_hub()
    try:
        _migrate(INITIAL)
        with connection.schema_editor() as editor:
            editor.execute(
                editor.sql_delete_table % {"table": editor.quote_name("omega_hub_like")}
            )
        before = _catalog()
        with pytest.raises(RuntimeError, match="Nothing was changed"):
            _migrate(REPAIR)
        assert _catalog() == before
        assert (
            not MigrationRecorder(connection)
            .migration_qs.filter(app=APP, name=REPAIR[1])
            .exists()
        )
    finally:
        _restore()
