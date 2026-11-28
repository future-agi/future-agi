"""Evidence for a hard delete whose native namespace has never existed."""

import os

from django.db.models import Q

from tracer.models.derived_metric import (
    DerivedMetric,
    MetricErasureRequest,
    MetricProjectRefresh,
    MetricRefreshAttempt,
    MetricStateConflict,
)
from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.derived_metrics import schema_install
from tracer.services.derived_metrics.snapshots import snapshot_store

NAMES = (*schema_install.TABLES, "derived_metrics")
FILES = schema_install.FILES[2:]  # The two earlier files are shared prerequisites.
ABSENCE_RECEIPT = {"live_metric_rows": {"never_installed": 1}}


def has_control_markers(org, project, *, using, exclude=None):
    """Check roots, not their FK-dependent versions, runs, batches and pins."""
    scope = {"project_id": project} if project else {"project__organization_id": org}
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
    return (
        metrics.exists()
        or MetricProjectRefresh.objects.using(using).filter(**scope).exists()
        or MetricRefreshAttempt.objects.using(using).filter(**scope).exists()
        or jobs.exists()
    )


def _inventory(store, database):
    [(actual, server, names)] = store.execute(
        "SELECT currentDatabase(), toString(serverUUID()), groupArray(name) "
        "FROM system.tables WHERE database = %(database)s AND name IN %(names)s",
        {"database": database, "names": (*NAMES, "spans")},
    )
    if actual != database:
        raise MetricStateConflict("erasure database does not match its target")
    present = set(names) & set(NAMES)
    if present == set(NAMES):
        return server, True
    if present or set(names) != {"spans"}:
        raise MetricStateConflict("metric catalog is incomplete")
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
        if os.environ.get("CH_CLUSTER_NAME") or store.execute(
            "SELECT 1 FROM system.clusters WHERE NOT is_local LIMIT 1"
        ):
            raise MetricStateConflict("metric erasure topology is unknown")
    else:
        if sum(row[4] for row in replicas) != 1:
            raise MetricStateConflict("metric erasure target is not a cluster member")
        for _shard, _replica, host, port, is_local in replicas:
            if not is_local:
                with snapshot_store(endpoint=(host, port)) as remote:
                    server, remote_installed = _inventory(remote, database)
                if server in servers or installed != remote_installed:
                    raise MetricStateConflict("metric replica inventories disagree")
                servers.add(server)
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
