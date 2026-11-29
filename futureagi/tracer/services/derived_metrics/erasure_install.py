"""Evidence for a hard delete whose native namespace has never existed."""

import os

from django.db.models import Q

from tracer.models.derived_metric import (
    DerivedMetric,
    DerivedMetricRun,
    MetricAttemptBatch,
    MetricAttemptLedgerChunk,
    MetricCompactionRange,
    MetricErasureRequest,
    MetricGenerationPin,
    MetricProjectRefresh,
    MetricReadManifest,
    MetricRefreshAttempt,
    MetricStateConflict,
)
from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.derived_metrics import schema_install
from tracer.services.derived_metrics.storage import SCHEMA_FILES, TABLES

# The proof covers every object the snapshot purge and the live-row purge touch.
NAMES = tuple(dict.fromkeys((*schema_install.TABLES, "derived_metrics", *TABLES)))
# 009/011 are shared prerequisites, not evidence of a Metrics install.
FILES = tuple(dict.fromkeys((*schema_install.FILES[2:], *SCHEMA_FILES)))
ABSENCE_RECEIPT = {"live_metric_rows": {"never_installed": 1}}


def writer_fences(org):
    """A certified empty parent remains fenced even after its request is done."""
    return MetricErasureRequest.objects.filter(
        ~Q(status="done") | Q(receipts__contains=ABSENCE_RECEIPT), organization_key=org
    )


def has_control_markers(org, project, *, using, exclude=None):
    """Check roots, not their FK-dependent versions, runs, batches and pins."""
    metrics = DerivedMetric._base_manager.using(using).filter(organization_id=org)
    jobs = MetricErasureRequest.objects.using(using).filter(organization_key=org)
    if project:
        metrics = metrics.filter(project_id=project)
        jobs = jobs.filter(Q(project_key=project) | Q(scope_kind="organization"))
    # A sibling/parent delete in the same cascade is not evidence of a write.
    # An ordinary receipt, a writer obligation or a deleted definition IS.
    jobs = (
        jobs.exclude(pk=exclude)
        .exclude(status="done", receipts__contains=ABSENCE_RECEIPT)
        .exclude(
            scope_kind__in=["project", "organization"],
            store_payload__contains={"metric_state_present": False},
            receipts={},
        )
    )
    if project:
        refresh_filter = {"project_id": project}
        run_filter = {"definition__metric__project_id": project}
        manifest_filter = {"project_id": project}
        pin_filter = {"project_id": project}
        attempt_filter = {"project_id": project}
        ledger_filter = {"attempt__project_id": project}
        batch_filter = {"attempt__project_id": project}
        range_filter = {"attempt__project_id": project}
    else:
        refresh_filter = {"project__organization_id": org}
        run_filter = {"definition__metric__organization_id": org}
        manifest_filter = {"project__organization_id": org}
        pin_filter = {"project__organization_id": org}
        attempt_filter = {"project__organization_id": org}
        ledger_filter = {"attempt__project__organization_id": org}
        batch_filter = {"attempt__project__organization_id": org}
        range_filter = {"attempt__project__organization_id": org}
    return (
        metrics.exists()
        or MetricProjectRefresh.objects.using(using).filter(**refresh_filter).exists()
        or DerivedMetricRun.objects.using(using).filter(**run_filter).exists()
        or MetricReadManifest.objects.using(using).filter(**manifest_filter).exists()
        or MetricGenerationPin.objects.using(using).filter(**pin_filter).exists()
        or MetricRefreshAttempt.objects.using(using).filter(**attempt_filter).exists()
        or MetricAttemptLedgerChunk.objects.using(using).filter(**ledger_filter).exists()
        or MetricAttemptBatch.objects.using(using).filter(**batch_filter).exists()
        or MetricCompactionRange.objects.using(using).filter(**range_filter).exists()
        or jobs.exists()
    )


def _inventory(store, database):
    [(actual,)] = store.execute("SELECT currentDatabase()")
    [(server,)] = store.execute("SELECT toString(serverUUID())")
    if actual != database:
        raise MetricStateConflict("erasure database does not match its target")
    names = {
        row[0]
        for row in store.execute(
            "SELECT name FROM system.tables "
            "WHERE database = %(database)s AND name IN %(names)s",
            {"database": database, "names": NAMES},
        )
    }
    present = names & set(NAMES)
    if present == set(NAMES):
        return server, True
    if present:
        raise MetricStateConflict("metric catalog is incomplete")
    spans = {
        row[0]
        for row in store.execute(
            "SELECT name FROM system.tables "
            "WHERE database = %(database)s AND name = 'spans'",
            {"database": database},
        )
    }
    if spans != {"spans"}:
        raise MetricStateConflict("base catalog visibility is unproven")
    # An empty access-filtered catalog, or a dropped install, is not absence.
    if store.execute("CHECK GRANT SHOW TABLES ON *") != [(1,)]:
        raise MetricStateConflict("metric catalog visibility is unproven")
    if store.execute(
        "SELECT 1 FROM schema_versions WHERE filename IN %(files)s LIMIT 1",
        {"files": FILES},
    ):
        raise MetricStateConflict("metric schema history is present")
    return server, False


def _replicas(store, cluster):
    return store.execute(
        "SELECT shard_num, replica_num, host_name, port, is_local FROM system.clusters "
        "WHERE cluster = %(cluster)s ORDER BY shard_num, replica_num",
        {"cluster": cluster},
    )


def _replica_inventories(store, database, cluster, replicas):
    """Read every replica through the local server's distributed connection."""
    table_rows = store.execute(
        "SELECT hostName(), serverUUID(), name "
        "FROM clusterAllReplicas(%(cluster)s, system.tables) "
        "WHERE database = %(database)s AND name IN %(names)s",
        {
            "cluster": cluster,
            "database": database,
            "names": (*NAMES, "spans"),
        },
    )
    schema_rows = store.execute(
        "SELECT hostName(), serverUUID(), filename "
        "FROM clusterAllReplicas(%(cluster)s, schema_versions) "
        "WHERE filename IN %(files)s",
        {"cluster": cluster, "files": FILES},
    )
    inventories = {}
    for host, server, name in table_rows:
        key = str(server)
        inventory = inventories.setdefault(
            key, {"host": str(host), "names": set(), "files": set()}
        )
        inventory["names"].add(name)
    for host, server, filename in schema_rows:
        key = str(server)
        inventory = inventories.setdefault(
            key, {"host": str(host), "names": set(), "files": set()}
        )
        inventory["files"].add(filename)

    hosts = {inventory["host"] for inventory in inventories.values()}
    if len(hosts) != len(replicas) or len(inventories) != len(replicas):
        raise MetricStateConflict("metric replica fan-out is incomplete")
    states = []
    for inventory in inventories.values():
        names = inventory["names"] & set(NAMES)
        if "spans" not in inventory["names"]:
            raise MetricStateConflict("base catalog visibility is unproven")
        if names == set(NAMES):
            states.append(True)
        elif names:
            raise MetricStateConflict("metric catalog is incomplete")
        elif inventory["files"]:
            raise MetricStateConflict("metric schema history is present")
        else:
            states.append(False)
    return inventories, states


def absence_proof(store, request):
    targets = {"project": request.project_key, "organization": request.organization_key}
    key = targets.get(request.scope_kind)
    if key is None or request.deletion_key != f"{request.scope_kind}:{key}":
        return None
    database = get_v2_config()["database"]
    local, installed = _inventory(store, database)
    cluster = os.environ.get("CH_CLUSTER_NAME") or "cluster"
    replicas = _replicas(store, cluster)
    servers = {local}
    if not replicas:
        # A configured cluster must be enumerable. The pinned default name with
        # no members is the single-node deployment; stock server configs list
        # unrelated sample clusters, so their members are not evidence here.
        if os.environ.get("CH_CLUSTER_NAME"):
            raise MetricStateConflict("metric erasure topology is unknown")
    else:
        if sum(row[4] for row in replicas) != 1:
            raise MetricStateConflict("metric erasure target is not a cluster member")
        inventories, states = _replica_inventories(store, database, cluster, replicas)
        if local not in inventories:
            raise MetricStateConflict("local server is absent from replica fan-out")
        if installed not in states or any(state != installed for state in states):
            raise MetricStateConflict("metric replica inventories disagree")
        servers.update(inventories)
        if replicas != _replicas(store, cluster):
            raise MetricStateConflict("metric erasure topology changed")
    if installed:
        return None  # Only the existing physical purge may acknowledge the stores.
    if (
        request.receipts
        or request.store_payload.get("metric_state_present") is not False
        or has_control_markers(
            request.organization_key,
            request.project_key,
            using=request._state.db,
            exclude=request.pk,
        )
    ):
        raise MetricStateConflict("prior metric state cannot be excluded")
    return {
        "remaining": 0,
        "never_installed": 1,
        "databases_verified": len(servers),
        "replicas_checked": len(servers),
        "metric_names_checked": len(NAMES),
        "metric_names_present": 0,
        "schema_files_checked": len(FILES),
        "schema_receipts_found": 0,
        "control_markers_found": 0,
    }
