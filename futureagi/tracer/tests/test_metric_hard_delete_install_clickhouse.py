"""Hard-delete outbox recovery before, during and after Metrics installation."""

import socket
from contextlib import nullcontext
from unittest.mock import patch
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.models.derived_metric import (
    MetricErasureRequest,
    MetricProjectRefresh,
    MetricStateConflict,
)
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.derived_metrics import erasure, schema_install
from tracer.services.derived_metrics.lease import project_lease
from tracer.services.derived_metrics.publication import ClickHousePublicationStore
from tracer.services.derived_metrics.refresh import RefreshWriter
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
    "condition",
    [
        "partial",
        "partial_retired_parts",
        "partial_list_facts",
        "wrong_db",
        "unreachable",
        "prior_install",
        "writer",
        "refresh",
    ],
)
def test_uncertain_store_is_a_counted_failure(
    pre_metrics, observe_project, settings, monkeypatch, condition
):
    if condition == "refresh":
        MetricProjectRefresh.for_project(observe_project.pk)
    request = hard_delete(observe_project, "project")
    if condition == "partial":
        # A live store alone disproves absence even when ALL snapshot stores are missing.
        apply_files(pre_metrics.client, "031_metric_field_values.sql")
    elif condition == "partial_retired_parts":
        apply_files(pre_metrics.client, "035_metric_bucket_retired_parts.sql")
    elif condition == "partial_list_facts":
        apply_files(pre_metrics.client, "036_list_current_root_facts.sql")
    elif condition == "wrong_db":
        settings.CLICKHOUSE_V2 = {"CH25_DATABASE": "other_database"}
    elif condition == "unreachable":
        execute = pre_metrics.execute

        def interrupted(sql, *args):
            if "FROM schema_versions" in sql:
                raise ConnectionError
            return execute(sql, *args)

        monkeypatch.setattr(pre_metrics, "execute", interrupted)
    elif condition == "prior_install":
        pre_metrics.execute(
            "INSERT INTO schema_versions (filename, applied_by, notes) VALUES "
            "('028_derived_metrics.sql', 'unknown', '')"
        )
    elif condition == "writer":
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
    if condition == "refresh":
        assert not MetricProjectRefresh.objects.filter(project_id=request.project_key)
        assert request.store_payload["metric_state_present"]
    if condition == "unreachable":
        monkeypatch.setattr(pre_metrics, "execute", execute)
        assert erasure.sweep() == 1
        request.refresh_from_db()
        assert request.attempt_count == 1  # Only the interrupted claim counted.


@pytest.mark.parametrize(
    "remote_shape",
    ["absent", "missing", "same_server", "partial", "offline", "ledger"],
)
def test_all_configured_members_must_prove_absence(
    pre_metrics, observe_project, monkeypatch, remote_shape
):
    from tracer.services.derived_metrics import erasure_install

    request = hard_delete(observe_project, "project")
    execute = pre_metrics.execute
    [(local_server,)] = execute("SELECT toString(serverUUID())")
    remote_server = local_server if remote_shape == "same_server" else str(uuid4())
    monkeypatch.setenv("CH_CLUSTER_NAME", "metric_test")
    # Member names as the cluster lists them: they do not resolve from here.
    members = [(1, 1, "replica-a", 9000, 1), (1, 2, "replica-b", 9000, 0)]
    table_rows = [("replica-a", local_server, "spans")]
    if remote_shape != "missing":
        table_rows.append(("replica-b", remote_server, "spans"))
    if remote_shape == "partial":
        table_rows.append(("replica-b", remote_server, "derived_metrics"))
    schema_rows = []
    if remote_shape == "ledger":
        schema_rows.append(("replica-b", remote_server, erasure_install.FILES[0]))
    fan_out = []

    def cluster_store(sql, params=None):
        if "FROM system.clusters" in sql:
            assert params == {"cluster": "metric_test"}
            return members
        if "clusterAllReplicas" in sql:
            fan_out.append(sql)
            if remote_shape == "offline":
                raise ConnectionError
            return table_rows if "system.tables" in sql else schema_rows
        return execute(sql, params)

    resolved = []
    getaddrinfo = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        if host in {"replica-a", "replica-b"}:
            resolved.append(host)
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(pre_metrics, "execute", cluster_store)
    assert erasure.sweep() == int(remote_shape == "absent")
    assert not resolved
    assert fan_out and all("toString(serverUUID())" in sql for sql in fan_out)
    assert not any("applied_by" in sql or "topology" in sql for sql in fan_out)
    request.refresh_from_db()
    if remote_shape == "absent":
        assert len(fan_out) == 2
        assert request.status == "done"
        assert request.receipts["live_metric_rows"]["replicas_checked"] == 2
    else:
        assert not request.receipts and request.status == "failed"


@pytest.mark.parametrize(
    ("shape", "cluster", "members", "certifies"),
    [
        # Hosted EU today: CH_CLUSTER_NAME unset, so the pinned "cluster" name
        # lists the one local replica.
        (
            "eu_cluster_1x1",
            None,
            [(1, 1, "chi-futureagi-clickhouse-cluster-cluster-0-0", 9000, 1)],
            True,
        ),
        # A Replicated database lists its implicit member beside the configured
        # one: two rows, one shard/replica pair, one server.
        (
            "replicated_database_two_rows",
            "default",
            [
                (1, 1, "localhost", 9000, 1),
                (1, 1, "chi-futureagi-clickhouse-0-0.clickhouse.svc", 9000, 1),
            ],
            True,
        ),
        # Two distinct pairs both claiming to be this server is not a topology.
        (
            "two_local_pairs",
            "metric_test",
            [(1, 1, "replica-a", 9000, 1), (1, 2, "replica-b", 9000, 1)],
            False,
        ),
    ],
)
def test_replicas_are_counted_by_shard_and_replica(
    pre_metrics, observe_project, monkeypatch, shape, cluster, members, certifies
):
    request = hard_delete(observe_project, "project")
    execute = pre_metrics.execute
    [(local_server,)] = execute("SELECT toString(serverUUID())")
    if cluster is None:
        monkeypatch.delenv("CH_CLUSTER_NAME", raising=False)
    else:
        monkeypatch.setenv("CH_CLUSTER_NAME", cluster)
    expected = {"cluster": cluster or "cluster"}

    def cluster_store(sql, params=None):
        if "FROM system.clusters" in sql:
            assert params == expected
            return members
        if "clusterAllReplicas" in sql:
            if "system.tables" not in sql:
                return []
            # Every listed row answers from the local server.
            return [(host, local_server, "spans") for _s, _r, host, *_ in members]
        return execute(sql, params)

    monkeypatch.setattr(pre_metrics, "execute", cluster_store)
    assert erasure.sweep() == int(certifies)
    request.refresh_from_db()
    if certifies:
        assert request.status == "done"
        assert request.receipts["live_metric_rows"]["replicas_checked"] == 1
    else:
        assert not request.receipts and request.status == "failed"


@pytest.mark.parametrize(
    ("grants", "certifies"),
    [
        ("global", True),
        ("database", True),
        ("table_only", False),
        ("partial_revoke", False),
    ],
)
def test_catalog_visibility_is_read_from_grants(
    pre_metrics, observe_project, monkeypatch, grants, certifies
):
    request = hard_delete(observe_project, "project")
    execute = pre_metrics.execute
    seen = []

    def grant_store(sql, params=None):
        if "FROM system.grants" in sql:
            seen.append(sql)
            assert params["types"] == ("ALL", "SHOW", "SHOW TABLES")
            assert "role_grants" in sql
            if "is_partial_revoke = 1" in sql:
                return [(int(grants == "partial_revoke"),)]
            return [(int(grants != "table_only"),)]
        return execute(sql, params)

    monkeypatch.setattr(pre_metrics, "execute", grant_store)
    assert erasure.sweep() == int(certifies)
    assert seen and not any("CHECK GRANT" in sql for sql in seen)
    request.refresh_from_db()
    if certifies:
        assert request.status == "done"
    else:
        assert not request.receipts and request.status == "failed"


def test_fan_out_query_runs_on_a_real_cluster(
    pre_metrics, observe_project, monkeypatch
):
    clusters = pre_metrics.execute(
        "SELECT cluster FROM system.clusters GROUP BY cluster "
        "HAVING max(shard_num) = 1 AND count() = 1 AND max(is_local) = 1 "
        "ORDER BY cluster LIMIT 1"
    )
    if not clusters:
        pytest.skip("no one-node cluster that resolves to this server")
    monkeypatch.setenv("CH_CLUSTER_NAME", clusters[0][0])
    request = hard_delete(observe_project, "project")
    assert erasure.sweep() == 1
    request.refresh_from_db()
    assert request.status == "done"
    assert request.receipts["live_metric_rows"]["replicas_checked"] == 1


def test_absence_proof_covers_both_purge_paths_without_native_delete(
    pre_metrics, observe_project, monkeypatch
):
    request = hard_delete(observe_project, "project")
    execute = pre_metrics.execute
    statements = []

    def observed(sql, params=None):
        statements.append(sql)
        return execute(sql, params)

    monkeypatch.setattr(pre_metrics, "execute", observed)
    assert erasure.sweep() == 1
    request.refresh_from_db()
    assert request.status == "done"
    assert not any("ALTER TABLE" in sql for sql in statements)
    assert not any(
        "FROM derived_metric_" in sql or "FROM metric_" in sql for sql in statements
    )


@pytest.mark.parametrize("purpose", ["incremental", "backfill"])
def test_certified_absence_is_a_writer_tombstone(
    pre_metrics, observe_project, workspace, purpose
):
    # Model a certified parent whose row is still visible to a late worker.
    request = MetricErasureRequest.objects.create(
        organization_key=observe_project.organization_id,
        project_key=observe_project.pk,
        scope_kind="project",
        deletion_key=f"project:{observe_project.pk}",
        store_payload={"metric_state_present": False},
    )
    assert erasure.sweep() == 1
    request.refresh_from_db()
    assert request.status == "done"
    assert request.receipts["live_metric_rows"]["never_installed"] == 1

    apply_files(pre_metrics.client, *schema_install.FILES)
    with project_lease(observe_project.pk, holder="late-install") as lease:
        writer = RefreshWriter(
            lease,
            pre_metrics,
            org_id=observe_project.organization_id,
            workspace_id=workspace.id,
        )
        with pytest.raises(MetricStateConflict, match="erasure is in progress"):
            writer.begin(purpose=purpose)
    for table in schema_install.TABLES:
        rows = pre_metrics.execute(
            f"SELECT count() FROM {table} WHERE project_id = toUUID(%(project)s)",
            {"project": str(observe_project.pk)},
        )
        assert rows == [(0,)]


def test_newer_subject_erasure_is_not_starved_by_pending_parent_deletes(
    observe_project, monkeypatch
):
    org_id = observe_project.organization_id
    for _ in range(11):
        MetricErasureRequest.objects.create(
            organization_key=org_id,
            project_key=uuid4(),
            scope_kind="project",
            deletion_key=f"project:{uuid4()}",
            store_payload={"metric_state_present": False},
        )
    subject = MetricErasureRequest.objects.create(
        organization_key=org_id,
        project_key=observe_project.pk,
        scope_kind="users",
        subject_ids=["subject"],
        subject_count=1,
        deletion_key=f"users:{uuid4()}",
    )
    calls = []

    def record(request_id, **kwargs):
        calls.append(request_id)
        return request_id == subject.id

    monkeypatch.setattr(erasure, "process_erasure", record)
    assert erasure.sweep(limit=10) == 1
    assert calls and calls[0] == subject.id
