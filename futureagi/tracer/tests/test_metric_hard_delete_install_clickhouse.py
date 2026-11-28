"""Hard-delete outbox recovery before, during and after Metrics installation."""

from contextlib import nullcontext
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.models.derived_metric import MetricErasureRequest
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.derived_metrics import erasure, schema_install
from tracer.services.derived_metrics.publication import ClickHousePublicationStore
from tracer.tests.test_derived_metric_clickhouse import SCHEMA

pytestmark = pytest.mark.django_db(transaction=True)


def apply_files(client, *names):
    for name in names:
        for statement in split_statements((SCHEMA / name).read_text()):
            client.execute(statement)


@pytest.fixture
def pre_metrics(settings, monkeypatch):
    monkeypatch.setenv("METRICS_ENABLED", "0")
    with (
        _ch_test_owned_database("test_erasure_install_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        settings.CLICKHOUSE_V2 = {"CH25_DATABASE": database}
        # The existing spans store and schema ledger, with no Metrics DDL.
        client.execute(
            "CREATE TABLE spans (created_at DateTime) ENGINE=MergeTree ORDER BY created_at"
        )
        apply_files(client, "004_metadata_tables.sql", "024_spans_created_at_index.sql")
        store = ClickHousePublicationStore(client)
        monkeypatch.setattr(erasure, "snapshot_store", lambda: nullcontext(store))
        yield store


def hard_delete(target, scope):
    key = target.pk
    type(target)._base_manager.filter(pk=key).delete()
    return MetricErasureRequest.objects.get(deletion_key=f"{scope}:{key}")


@pytest.mark.parametrize("parent", ["project", "organization"])
def test_uninstalled_hard_delete_certifies(pre_metrics, observe_project, parent):
    target = (
        observe_project
        if parent == "project"
        else Organization.objects.create(name="Empty organization")
    )
    request = hard_delete(target, parent)
    with patch.object(erasure.private_logger, "exception") as log:
        assert erasure.sweep() == 1
        assert erasure.sweep() == 0
        log.assert_not_called()
    request.refresh_from_db()
    assert request.status == "done" and request.attempt_count == 0
    assert request.store_payload.get("cleanup_failures", 0) == 0
    assert set(request.receipts) == set(MetricErasureRequest.Store.values)
    for receipt in request.receipts.values():
        assert receipt == {
            "remaining": 0,
            "never_installed": 1,
            "databases_verified": 1,
            "replicas_checked": 1,
            "metric_names_checked": len(schema_install.TABLES) + 1,
            "metric_names_present": 0,
            "schema_files_checked": len(schema_install.FILES) - 2,
            "schema_receipts_found": 0,
            "control_markers_found": 0,
        }


@pytest.mark.parametrize("parent", ["project", "organization"])
def test_installed_hard_delete_purges_only_its_scope(
    pre_metrics, observe_project, parent
):
    if parent == "project":
        target = observe_project
        org_id, project_id = target.organization_id, target.pk
    else:
        # No project cascade: only the organization intent can purge these rows.
        target = Organization.objects.create(name="Empty organization")
        org_id, project_id = target.pk, uuid4()
    request = hard_delete(target, parent)
    apply_files(pre_metrics.client, *schema_install.FILES)
    # A subsequent pass must actually purge the scope, not just certify it.
    keep = str(uuid4())
    pre_metrics.execute(
        "INSERT INTO derived_metric_inputs (org_id, project_id) VALUES "
        "(%(org)s, %(project)s), (%(other_org)s, %(other_project)s)",
        {
            "org": str(org_id),
            "project": str(project_id),
            "other_org": str(org_id) if parent == "project" else keep,
            "other_project": keep,
        },
    )
    assert erasure.sweep() >= 1
    request.refresh_from_db()
    assert request.status == "done" and request.attempt_count == 1
    assert set(request.receipts) == set(MetricErasureRequest.Store.values)
    rows = pre_metrics.execute("SELECT toString(project_id) FROM derived_metric_inputs")
    assert rows == [(keep,)]


@pytest.mark.parametrize(
    "condition", ["partial", "wrong_db", "unreachable", "prior_install", "writer"]
)
def test_uncertain_store_is_a_counted_failure(
    pre_metrics, observe_project, settings, monkeypatch, condition
):
    request = hard_delete(observe_project, "project")
    if condition == "partial":
        # A live store alone disproves absence even when ALL snapshot stores are missing.
        apply_files(pre_metrics.client, "031_metric_field_values.sql")
    elif condition == "wrong_db":
        settings.CLICKHOUSE_V2 = {"CH25_DATABASE": "other_database"}
    elif condition == "unreachable":
        monkeypatch.setattr(pre_metrics, "execute", Mock(side_effect=ConnectionError))
    elif condition == "prior_install":
        pre_metrics.execute(
            "INSERT INTO schema_versions (filename) VALUES ('028_derived_metrics.sql')"
        )
    else:
        MetricErasureRequest.objects.create(
            organization_key=request.organization_key,
            project_key=request.project_key,
            scope_kind="history",
            store_payload={"protocol": "metric_submission"},
        )
    assert erasure.sweep() == 0
    request.refresh_from_db()
    assert request.status == "failed"
    assert request.attempt_count == request.store_payload["cleanup_failures"] == 1
    assert not request.receipts
