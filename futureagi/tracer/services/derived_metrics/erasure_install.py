"""Evidence for a hard delete whose stored namespace has never existed."""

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
from tracer.services.derived_metrics import schema_install

# The proof covers every object the snapshot purge and the live-row purge touch.
NAMES = (*schema_install.TABLES, schema_install.VIEW)
# The other schema files are shared prerequisites, not evidence of Metrics.
FILES = ("004_derived_metrics.sql",)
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


def _installed(store) -> bool:
    """Whether the metric tables exist; an incomplete catalog proves nothing.

    A cluster replicates its catalog with the data, so one answer speaks for
    every node. Each name is described on its own: ``system.tables`` omits what
    a credential does not own, and an omission is not absence.
    """
    metric = {name for name in NAMES if store.stored_columns(name) is not None}
    if metric == set(NAMES):
        return True
    if metric:
        raise MetricStateConflict("metric catalog is incomplete")
    # A dropped install is not absence.
    if store.execute(
        "SELECT 1 FROM fi_schema_migrations WHERE filename IN %(files)s LIMIT 1",
        {"files": FILES},
    ):
        raise MetricStateConflict("metric schema history is present")
    return False


def absence_proof(store, request):
    targets = {"project": request.project_key, "organization": request.organization_key}
    key = targets.get(request.scope_kind)
    if key is None or request.deletion_key != f"{request.scope_kind}:{key}":
        return None
    if _installed(store):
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
        "databases_verified": 1,
        "metric_names_checked": len(NAMES),
        "metric_names_present": 0,
        "schema_files_checked": len(FILES),
        "schema_receipts_found": 0,
        "control_markers_found": 0,
    }
