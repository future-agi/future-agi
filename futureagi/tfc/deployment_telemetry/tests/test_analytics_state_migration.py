import sys
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test.utils import isolate_apps
from django.utils import timezone

from tfc import deployment_telemetry
from tfc.deployment_telemetry.models import (
    DeploymentAnalyticsRetiredId,
    DeploymentAnalyticsState,
)

APP = "deployment_telemetry"
PREVIOUS = [(APP, "0002_boot_event")]
CURRENT = [(APP, "0003_analytics_state")]
TABLES = {"deployment_analytics_state", "deployment_analytics_retired_id"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("registration_kind", "telemetry_disabled"),
    [
        pytest.param(None, None, id="empty"),
        pytest.param("full", False, id="full"),
        pytest.param("minimal_disabled", True, id="minimal_disabled"),
    ],
)
def test_upgrade_creates_empty_tables_without_touching_legacy(
    registration_kind, telemetry_disabled
):
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate(PREVIOUS)
        assert TABLES.isdisjoint(connection.introspection.table_names())
        old_apps = executor.loader.project_state(PREVIOUS).apps
        legacy = old_apps.get_model(APP, "DeploymentTelemetryState")
        assert not legacy.objects.exists()
        if registration_kind is not None:
            legacy.objects.create(
                instance_id=uuid4(),
                instance_secret="a" * 64,
                telemetry_disabled=telemetry_disabled,
                registration_kind=registration_kind,
                registered_at=timezone.now(),
                registration_metadata={"fixture": "legacy"},
                boot_event_at=timezone.now(),
            )
        before = list(legacy.objects.values())

        upgraded = MigrationExecutor(connection).migrate(CURRENT).apps
        assert TABLES.issubset(connection.introspection.table_names())
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(
                cursor, "deployment_analytics_state"
            )
        nullable_columns = {column.name for column in columns if column.null_ok}
        expected_nullable = {
            "last_cycle_at",
            "opt_out_at",
            "opt_out_reason",
            "license_counts_at",
        }
        assert expected_nullable <= nullable_columns
        for name in ("DeploymentAnalyticsState", "DeploymentAnalyticsRetiredId"):
            assert not upgraded.get_model(APP, name).objects.exists()
        upgraded_legacy = upgraded.get_model(APP, "DeploymentTelemetryState")
        assert list(upgraded_legacy.objects.values()) == before
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.django_db
def test_singleton_starts_unminted_and_only_accepts_one_key():
    DeploymentAnalyticsState.objects.create()
    stored = DeploymentAnalyticsState.objects.values().get()
    assert stored.pop("singleton_key") == 1
    assert all(value is None for value in stored.values())
    for key in (1, 2):
        with pytest.raises(IntegrityError), transaction.atomic():
            DeploymentAnalyticsState.objects.create(singleton_key=key)


@pytest.mark.django_db
def test_retired_uuid_cannot_be_reused_even_without_a_credential():
    fields = {"instance_id": uuid4(), "retired_at": timezone.now(), "reason": "reset"}
    DeploymentAnalyticsRetiredId.objects.create(**fields)
    with pytest.raises(IntegrityError), transaction.atomic():
        DeploymentAnalyticsRetiredId.objects.create(**fields)


@pytest.mark.django_db
def test_model_import_and_ready_do_not_initialize_analytics(
    monkeypatch, django_assert_num_queries
):
    # Boot the app with a fresh models import, without re-registering models in
    # the test process's live registry or mistaking an import cache hit for boot.
    package = deployment_telemetry.__name__
    with isolate_apps() as registry, monkeypatch.context() as patch:
        patch.delitem(sys.modules, f"{package}.models")
        patch.delattr(deployment_telemetry, "models")
        with django_assert_num_queries(0):
            registry.set_installed_apps([package])
        imported_state = registry.get_model(APP, "DeploymentAnalyticsState")
        assert imported_state is not DeploymentAnalyticsState
    assert not DeploymentAnalyticsState.objects.exists()
    assert not DeploymentAnalyticsRetiredId.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_all_apps_ready_leave_analytics_tables_empty():
    assert not DeploymentAnalyticsState.objects.exists()
    assert not DeploymentAnalyticsRetiredId.objects.exists()

    # tfc.asgi calls django.setup() before lifespan starts the Temporal worker.
    # Pytest already populated the registry, so replay setup's ready hooks.
    for config in apps.get_app_configs():
        config.ready()

    assert not DeploymentAnalyticsState.objects.exists()
    assert not DeploymentAnalyticsRetiredId.objects.exists()
