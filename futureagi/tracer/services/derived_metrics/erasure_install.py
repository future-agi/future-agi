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
        or MetricAttemptLedgerChunk.objects.using(using)
        .filter(**ledger_filter)
        .exists()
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
    if not _catalog_visible(store, database):
        raise MetricStateConflict("metric catalog visibility is unproven")
    if store.execute(
        "SELECT 1 FROM schema_versions WHERE filename IN %(files)s LIMIT 1",
        {"files": FILES},
    ):
        raise MetricStateConflict("metric schema history is present")
    return server, False


_SHOW_GRANTS = ("ALL", "SHOW", "SHOW TABLES")
_USER_OR_ROLE = (
    "(user_name = currentUser() OR role_name IN "
    "(SELECT granted_role_name FROM system.role_grants WHERE user_name = currentUser()))"
)


def _catalog_visible(store, database):
    """Whether this user sees every table of ``database`` (version-safe).

    Read from ``system.grants`` rather than ``CHECK GRANT``, which older servers
    do not parse. A global grant or one on the whole database counts, direct or
    through a role; a table-scoped grant, or any revoke covering the database or
    one of its tables, does not.
    """
    params = {"database": database, "types": _SHOW_GRANTS}
    [(granted,)] = store.execute(
        f"SELECT count() FROM system.grants WHERE {_USER_OR_ROLE} "
        "AND access_type IN %(types)s AND is_partial_revoke = 0 "
        "AND table IS NULL AND (database IS NULL OR database = %(database)s)",
        params,
    )
    [(revoked,)] = store.execute(
        f"SELECT count() FROM system.grants WHERE {_USER_OR_ROLE} "
        "AND access_type IN %(types)s AND is_partial_revoke = 1 "
        "AND (database IS NULL OR database = %(database)s)",
        params,
    )
    return granted > 0 and revoked == 0


def _replicas(store, cluster):
    return store.execute(
        "SELECT shard_num, replica_num, host_name, port, is_local FROM system.clusters "
        "WHERE cluster = %(cluster)s ORDER BY shard_num, replica_num",
        {"cluster": cluster},
    )


def _pairs(replicas, *, local_only=False):
    return {(row[0], row[1]) for row in replicas if row[4] or not local_only}


def _replica_inventories(store, database, cluster, replicas):
    """Inventory every replica server-side; replica host names may not resolve here."""
    params = {"cluster": cluster, "db": database}
    tables: dict[str, set[str]] = {}
    for _host, server, name in store.execute(
        "SELECT hostName(), toString(serverUUID()), name "
        "FROM clusterAllReplicas(%(cluster)s, system.tables) "
        "WHERE database = %(db)s AND name IN %(names)s",
        {**params, "names": (*NAMES, "spans")},
    ):
        tables.setdefault(server, set()).add(name)
    files: dict[str, set[str]] = {}
    for _host, server, filename in store.execute(
        "SELECT hostName(), toString(serverUUID()), filename "
        "FROM clusterAllReplicas(%(cluster)s, %(db)s, 'schema_versions') "
        "WHERE filename IN %(files)s",
        {**params, "files": FILES},
    ):
        files.setdefault(server, set()).add(filename)
    # Each replica (shard, replica pair) must answer as a distinct server. Two
    # rows naming one pair are one replica: a Replicated database lists its own
    # implicit member beside the configured one. A silent replica, or two pairs
    # answering as one server, leaves the count short and proves nothing.
    servers = tables.keys() | files.keys()
    if len(servers) != len(_pairs(replicas)):
        raise MetricStateConflict("metric replica fan-out is incomplete")
    states: dict[str, bool] = {}
    for server in servers:
        names = tables.get(server, set())
        if "spans" not in names:
            raise MetricStateConflict("base catalog visibility is unproven")
        present = names & set(NAMES)
        if present == set(NAMES):
            states[server] = True
        elif present:
            raise MetricStateConflict("metric catalog is incomplete")
        elif files.get(server):
            raise MetricStateConflict("metric schema history is present")
        else:
            states[server] = False
    return states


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
        if len(_pairs(replicas, local_only=True)) != 1:
            raise MetricStateConflict("metric erasure target is not a cluster member")
        states = _replica_inventories(store, database, cluster, replicas)
        if local not in states:
            raise MetricStateConflict("local server is absent from replica fan-out")
        if any(state != installed for state in states.values()):
            raise MetricStateConflict("metric replica inventories disagree")
        servers.update(states)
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
