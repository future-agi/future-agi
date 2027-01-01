"""Real schema forward/back rehearsal on pytest's seeded disposable database."""

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from simulate.models import HarnessEnvironmentVersion, HarnessSuiteVersion
from simulate.models import HarnessVersioningBackfillOutcome as Outcome
from simulate.models import HarnessVersioningBackfillProgress as Progress
from simulate.services.harness_versioning.backfill import backfill_environment
from simulate.services.harness_versioning.upgrade_runner import run_managed
from simulate.tests.test_harness_versioning_backfill import (
    _legacy,
    _RealisticStorage,
)

pytestmark = pytest.mark.django_db(transaction=True)

OLD = ("simulate", "0213_simulation_run_share_link")
NEW = ("simulate", "0214_harness_versioning_backfill_state")


def test_migration_graph_has_one_leaf_per_app_and_models_match():
    loader = MigrationExecutor(connection).loader
    leaves = Counter(app for app, _ in loader.graph.leaf_nodes())
    assert leaves
    assert all(count == 1 for count in leaves.values()), dict(leaves)
    assert not loader.detect_conflicts()
    # makemigrations also checks the applied history. Do that here, on the
    # already-isolated test connection: the subprocess below opens its own.
    # Never unblock all aliases or change the suite's database permissions.
    loader.check_consistent_history(connection)
    # Look for model drift in a fresh interpreter. Other tests on this worker
    # may have registered models that the application itself never loads.
    script = """
import django
django.setup()
from django.core.management import call_command
call_command("makemigrations", "--check", "--dry-run", verbosity=1)
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "tfc.settings.test"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_forward_and_rollback_preserve_seeded_versions(
    user, workspace, monkeypatch, settings
):
    from tfc.utils import storage_client

    settings.HARNESS_VERSIONING_ENABLED = True
    storage = _RealisticStorage()
    monkeypatch.setattr(storage_client, "_client", storage)
    environment = _legacy(user, workspace, "upgrade-schema-seed", storage)
    assert backfill_environment(environment.id).outcome == "versioned"
    environment.refresh_from_db()
    pins = (environment.environment_version_id, environment.suite_version_id)
    assert all(pins)
    tables = {Progress._meta.db_table, Outcome._meta.db_table}

    def move(target):
        MigrationExecutor(connection).migrate([target])

    def preserved():
        environment.refresh_from_db(
            fields=["environment_version_id", "suite_version_id"]
        )
        assert (
            environment.environment_version_id,
            environment.suite_version_id,
        ) == pins
        assert (
            HarnessEnvironmentVersion.no_workspace_objects.filter(
                job=environment
            ).count()
            == 1
        )
        assert (
            HarnessSuiteVersion.no_workspace_objects.filter(job=environment).count()
            == 1
        )

    try:
        move(OLD)
        assert not tables.intersection(connection.introspection.table_names())
        preserved()
        move(NEW)
        assert tables.issubset(connection.introspection.table_names())
        preserved()
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        report = run_managed([environment.id], automatic=True)
        assert report.state == "complete"
        assert (
            Progress.objects.get(organization_id=environment.organization_id).processed
            == 1
        )
        assert Outcome.objects.get(environment=environment).outcome_code == "current"
        preserved()
        move(OLD)
        assert not tables.intersection(connection.introspection.table_names())
        preserved()
    finally:
        # Restore the full schema, including migrations added after NEW, even if
        # an assertion fails, so later tests in this database see every table.
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
