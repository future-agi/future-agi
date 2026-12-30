"""
Service logic for the trace scanner pipeline.

Orchestrates:
  - Scan: config check → sampling → fetch → scan → write
  - Cluster: fetch unclustered → embed → cosine match → assign/create
Queries live in tracer/queries/trace_scanner.py and tracer/queries/scan_clustering.py.
"""

from enum import StrEnum
from typing import List

import structlog

from agentic_eval.core.embeddings.serving_client import serving_available
from evaluations.usage_step import (
    activity_event_id,
    scheduled_activity,
    usage_event_id_kwargs,
)

# Activity-aware stub: used inside Temporal trace-scanner activities.
from tfc.ee_stub import _ee_activity_stub as _ee_stub

try:
    from ee.agenthub.trace_scanner import ScanResult, TraceScanner
except ImportError:
    ScanResult = _ee_stub("ScanResult")
    TraceScanner = _ee_stub("TraceScanner")
from tracer.ee_boundary import distill_scan_briefs
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.queries.scan_baseline import (
    find_nearest_success_trace,
    get_cluster_trace_embeddings,
)
from tracer.queries.scan_clustering import (
    assign_to_cluster,
    create_cluster,
    delete_centroid,
    embed_texts,
    find_nearest_centroid,
    get_trace_input_data,
    get_unclustered_issues,
    merge_duplicate_clusters,
    store_trace_input_embeddings,
)
from tracer.queries.trace_scanner import (
    apply_sampling,
    content_refusal_is_terminal,
    fetch_trace_data,
    filter_already_scanned,
    get_scan_config,
    mark_traces_failed,
    write_scan_results,
)
from tracer.types.scan_types import ClusteringSummary, SuccessTraceMatch

logger = structlog.get_logger(__name__)

# Scan + write in sub-chunks of this many traces so partial progress survives an
# activity timeout (the scanner makes one LLM call per trace, serially).
_SCAN_WRITE_CHUNK = 5

# The terminal reason for a trace whose span content could not be read.
CONTENT_UNAVAILABLE_REASON = "scan: content_unavailable"


def _content_refusal_is_terminal() -> bool:
    """Whether a trace refused for unreadable content may get a terminal row.

    Same rule the sweep's max-lag abandon uses in ``mark_traces_failed``: not
    while the trajectory store is KILLED, nor when the read state is unknown.
    """
    return content_refusal_is_terminal()


def _resolve_scanner_org_id(project_id: str) -> str | None:
    """Look up the organization id for a project without workspace scoping."""
    from tracer.models.project import Project

    row = (
        Project.no_workspace_objects.filter(id=project_id)
        .values_list("organization_id", flat=True)
        .first()
    )
    return str(row) if row else None


class ScannerAdmission(StrEnum):
    """Whether an org may run Error Feed scans. Compare with ``is``: every member
    is truthy."""

    ALLOWED = "allowed"
    # The platform answered no: feature not included, pause, unpaid invoice, quota.
    DENIED = "denied"
    # Nobody answered (Redis, database or entitlement service away). Says nothing
    # about the org, so its traces must stay due for a later sweep.
    ERROR = "error"


# ``check_usage`` refuses with these when it could not read a pause.
_UNANSWERED_USAGE_CODES = frozenset(
    {"BUDGET_CHECK_UNAVAILABLE", "PAUSE_CHECK_UNAVAILABLE"}
)


def check_scanner_admission(org_id: str, *, project_id: str) -> ScannerAdmission:
    """Say whether the org may run Error Feed trace scans.

    Verifies both the ``ERROR_FEED`` feature entitlement and
    ``TRACE_ERROR_ANALYSIS`` usage admission (budget pause, unpaid invoice,
    exhausted balance/allowance). Only ALLOWED may scan. A check that failed is
    ERROR, never DENIED, and does not raise.
    """
    from tfc.ee_gating import (
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )

    try:
        check_ee_feature(EEFeature.ERROR_FEED, org_id=org_id)
    except FeatureUnavailable as exc:
        if entitlements_unavailable(exc):
            logger.warning(
                "trace_scanner_admission_unavailable",
                project_id=project_id,
                org_id=org_id,
                check="feature",
                reason=str(getattr(exc, "detail", exc)),
            )
            return ScannerAdmission.ERROR
        logger.info(
            "trace_scanner_feature_denied",
            project_id=project_id,
            org_id=org_id,
            reason=str(getattr(exc, "detail", exc)),
        )
        return ScannerAdmission.DENIED
    except Exception:  # noqa: BLE001 - a failed check is an outcome of its own
        logger.exception(
            "trace_scanner_admission_unavailable",
            project_id=project_id,
            org_id=org_id,
            check="feature",
        )
        return ScannerAdmission.ERROR

    try:
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.services.metering import check_usage
    except ImportError:
        return ScannerAdmission.ALLOWED

    try:
        usage_check = check_usage(org_id, BillingEventType.TRACE_ERROR_ANALYSIS.value)
    except Exception:  # noqa: BLE001 - a failed check is an outcome of its own
        logger.exception(
            "trace_scanner_admission_unavailable",
            project_id=project_id,
            org_id=org_id,
            check="usage",
        )
        return ScannerAdmission.ERROR
    if not usage_check.allowed:
        if usage_check.error_code in _UNANSWERED_USAGE_CODES:
            logger.warning(
                "trace_scanner_admission_unavailable",
                project_id=project_id,
                org_id=org_id,
                check="usage",
                error_code=usage_check.error_code,
                reason=usage_check.reason,
            )
            return ScannerAdmission.ERROR
        logger.info(
            "trace_scanner_usage_denied",
            project_id=project_id,
            org_id=org_id,
            error_code=getattr(usage_check, "error_code", None),
            reason=getattr(usage_check, "reason", None),
        )
        return ScannerAdmission.DENIED

    return ScannerAdmission.ALLOWED


def scan_and_write(
    trace_ids: List[str], project_id: str, mark_unresolved: bool = False
) -> List[ScanResult]:
    """
    Full scan pipeline for a batch of traces.

    Returns list of ScanResults (including failed ones).
    Returns empty list if scanning is disabled or all traces filtered out.

    ``mark_unresolved`` writes a terminal FAILED marker for requested traces that
    resolve no spans. The sweep sets it — its candidates are CH-confirmed roots,
    so an empty resolve is a real disagreement (deletion race) and the marker
    stops that trace from pinning the watermark. The inline path leaves it off:
    an as-yet-unreplicated trace may simply be lagging, and the sweep will pick
    it up once it lands.
    """
    # Config
    config = get_scan_config(project_id)
    if config is None:
        logger.info("scanning_disabled", project_id=project_id)
        return []

    # Sampling
    trace_ids = apply_sampling(trace_ids, config.sampling_rate)
    if not trace_ids:
        logger.info("all_traces_sampled_out", project_id=project_id)
        return []

    # Dedup
    trace_ids = filter_already_scanned(trace_ids)
    if not trace_ids:
        logger.info("all_traces_already_scanned", project_id=project_id)
        return []

    # Admission: verify ERROR_FEED entitlement and usage allowance before fetching
    # spans or invoking the scanner model.
    org_id = getattr(config, "org_id", None) or _resolve_scanner_org_id(project_id)
    if (
        org_id is None
        or check_scanner_admission(org_id, project_id=project_id)
        is not ScannerAdmission.ALLOWED
    ):
        return []

    # Fetch
    refused: list[str] = []
    traces_data = fetch_trace_data(trace_ids, project_id, refused=refused)

    if mark_unresolved:
        resolved = {td.trace_id for td in traces_data}
        held = set(refused)
        unresolved = [
            t for t in map(str, trace_ids) if t not in resolved and t not in held
        ]
        if unresolved:
            mark_traces_failed(unresolved, project_id, "scan: no span data resolved")
        # A trace refused because a span's full content could not be read gets
        # a terminal row with that reason, unless the refusal is temporary: under
        # the kill switch every compacted side reads as unavailable, and a FAILED
        # row written then would retire the trace for good once the switch is
        # released. Those traces are left for a later sweep.
        if refused and _content_refusal_is_terminal():
            mark_traces_failed(
                list(dict.fromkeys(refused)), project_id, CONTENT_UNAVAILABLE_REASON
            )

    if not traces_data:
        logger.warning("no_trace_data_found", trace_ids=trace_ids)
        return []

    # Scan + write in small sub-chunks so partial progress is persisted even if
    # the surrounding activity hits its time limit mid-batch. Writing only after
    # scanning the whole batch (the old behavior) meant a large/slow batch that
    # exceeded the activity time_limit wrote NOTHING — silent data loss under
    # high sampling/volume.
    # Each sub-chunk is billed as soon as it is written, with a scanner of its own
    # for its cost: what an earlier try has written is not scanned again, so usage
    # reported only at the end would be lost with a batch that does not finish.
    results: List[ScanResult] = []
    written = 0
    for i in range(0, len(traces_data), _SCAN_WRITE_CHUNK):
        if (
            i > 0
            and check_scanner_admission(org_id, project_id=project_id)
            is not ScannerAdmission.ALLOWED
        ):
            logger.info(
                "trace_scanner_stopped_mid_batch",
                project_id=project_id,
                org_id=org_id,
                scanned_so_far=len(results),
                remaining=len(traces_data) - i,
            )
            break
        chunk = traces_data[i : i + _SCAN_WRITE_CHUNK]
        scanner = TraceScanner()
        chunk_results = scanner.scan_batch([t.to_dict() for t in chunk])
        stored: list[str] = []
        written += write_scan_results(
            chunk_results, project_id, config.scan_version, stored=stored
        )
        _emit_scanner_billing(scanner, project_id, chunk_results, stored)
        results.extend(chunk_results)

    logger.info(
        "scan_pipeline_completed",
        traces_scanned=len(results),
        issues_found=sum(len(r.issues) for r in results),
        written=written,
        failed=sum(1 for r in results if r.error),
        project_id=project_id,
    )

    return results


def _emit_scanner_billing(
    scanner: TraceScanner, project_id: str, results: list, stored: list[str]
) -> None:
    """Emit one TRACE_ERROR_ANALYSIS usage event for these scanned traces.

    ``traces_scanned`` is the quantity where Error Feed is priced per trace: the
    traces in ``stored``, whose result was written. A scan that could not be
    completed writes nothing and is made again, so it does not count.

    ``amount`` is the quantity on the plans that count AI credits: the cost from
    the agentcc gateway (`x-agentcc-cost` response header), aggregated on the
    scanner. It is 0 when the gateway names no cost; the traces count all the same.

    Emits unconditionally across deployment modes — matches the existing
    pattern used by tracer/tasks/error_analysis.py. The emitter is Redis-
    backed and fire-and-forget, safe to call in any env. Billing failures never
    break the scan pipeline.
    """
    try:
        cost_usd = float(getattr(scanner, "total_cost_usd", 0.0) or 0.0)
        if cost_usd <= 0 and not stored:
            return

        from tracer.models.project import Project

        try:
            from ee.usage.schemas.event_types import BillingEventType
            from ee.usage.schemas.events import UsageEvent
            from ee.usage.services.config import BillingConfig
            from ee.usage.services.emitter import emit
            from ee.usage.utils.event_properties import token_usage_properties
        except ImportError:
            return

        project = (
            Project.objects.select_related("organization").filter(id=project_id).first()
        )
        if not project or not project.organization:
            return

        # calculate_ai_credits answers 1 credit for a cost of 0.
        credits = (
            BillingConfig.get().calculate_ai_credits(cost_usd) if cost_usd > 0 else 0.0
        )
        # The traces belong to the id. A scan that stored nothing has one of its own:
        # when a second try stores the same traces, that is not the same usage.
        counted = stored or [
            "none_stored",
            *(str(result.trace_id) for result in results),
        ]
        event_id = activity_event_id(
            scheduled_activity(), "trace_scanner", project_id, *sorted(counted)
        )
        emit(
            UsageEvent(
                org_id=str(project.organization.id),
                event_type=BillingEventType.TRACE_ERROR_ANALYSIS,
                amount=credits,
                properties={
                    "source": "trace_scanner",
                    "source_id": str(project_id),
                    "traces_scanned": len(stored),
                    "issues_found": sum(len(r.issues) for r in results),
                    "raw_cost_usd": str(cost_usd),
                    "model": scanner.model_config.model_name,
                    **token_usage_properties(getattr(scanner, "token_usage", {})),
                },
                **usage_event_id_kwargs(event_id),
            )
        )
    except Exception:
        logger.exception("scanner_billing_emit_failed", project_id=project_id)


def cluster_issues(project_id: str) -> ClusteringSummary:
    """
    Cluster all unclustered scanner issues for a project.

    Online incremental: embed each issue → cosine match against centroids →
    assign to existing cluster or create new one.
    """
    issues = get_unclustered_issues(project_id)
    if not issues:
        logger.info("no_unclustered_issues", project_id=project_id)
        return ClusteringSummary()

    # Checked before distillation so no LLM call is spent on issues that
    # cannot be embedded; they stay unclustered for a later pass.
    if not serving_available():
        logger.info(
            "cluster_issues_skipped_serving_unavailable",
            project_id=project_id,
            unclustered=len(issues),
        )
        return ClusteringSummary()

    # Distill each brief to a canonical failure phrase before embedding — briefs
    # name this trace's ticker, client and feature, and those entities dominate
    # the embedding, so one bug seeds a cluster per occurrence. Best-effort: a
    # failed batch leaves ``distilled`` None and the raw brief is embedded.
    distill_scan_briefs(issues)

    # Embed all issue texts in one batch
    texts = [issue.embedding_text for issue in issues]
    embeddings = embed_texts(texts)

    summary = ClusteringSummary()

    def _create_counting(issue, embedding) -> None:
        """Create a cluster for ``issue``, crediting a join as an assignment.

        create_cluster returns an EXISTING cluster's id when the issue turns out
        to be a repeat the centroid lookup failed to match. Counting that as a
        new cluster hides exactly the signal this fix exists to expose, so
        on_join reclassifies it.
        """
        joined = False

        def _on_join() -> None:
            nonlocal joined
            joined = True

        create_cluster(project_id, issue, embedding, on_join=_on_join)
        if joined:
            summary.assigned += 1
        else:
            summary.new_clusters += 1

    for issue, embedding in zip(issues, embeddings):
        try:
            match = find_nearest_centroid(embedding, project_id, issue.category)

            if match:
                cluster_id, distance = match
                try:
                    assign_to_cluster(cluster_id, project_id, issue, embedding)
                except TraceErrorGroup.DoesNotExist:
                    # The centroid outlived its cluster. Nothing deletes
                    # centroids when a cluster goes away, so the store keeps
                    # rows pointing at clusters that no longer exist; matching
                    # one used to raise straight into the handler below and the
                    # issue was dropped for good. Drop the stale centroid so the
                    # store self-heals, then cluster the issue normally.
                    logger.warning(
                        "orphaned_centroid_matched",
                        cluster_id=cluster_id,
                        issue_id=issue.issue_id,
                        distance=round(distance, 4),
                    )
                    delete_centroid(cluster_id, project_id)
                    _create_counting(issue, embedding)
                    continue
                summary.assigned += 1
                logger.debug(
                    "issue_matched",
                    issue_id=issue.issue_id,
                    cluster_id=cluster_id,
                    distance=round(distance, 4),
                )
            else:
                _create_counting(issue, embedding)
        except Exception:
            logger.exception(
                "cluster_issue_failed",
                issue_id=issue.issue_id,
                project_id=project_id,
            )

    summary.clustered = summary.new_clusters + summary.assigned
    logger.info(
        "cluster_issues_completed",
        project_id=project_id,
        clustered=summary.clustered,
        new_clusters=summary.new_clusters,
        assigned=summary.assigned,
    )
    return summary


def embed_trace_inputs(trace_ids: List[str], project_id: str) -> int:
    """
    Kevinify + embed root span inputs for a batch of traces, store in ClickHouse.

    Runs for ALL traces (success and failure) so KNN has both sides.
    Returns number of embeddings stored.
    """
    inputs = get_trace_input_data(trace_ids, project_id)
    if not inputs:
        logger.info("no_root_inputs_found", project_id=project_id)
        return 0

    # Kevinify, then drop anything that reduced to nothing before embedding.
    # The embedder raises on an empty string, and one such trace would take the
    # whole batch down with it — losing the embedding for every OTHER trace in
    # the call, silently, since the caller only sees a count. kevinified_text
    # also returns None when the compression module isn't installed, so this
    # guards both.
    pairs = [(inp, inp.kevinified_text) for inp in inputs]
    usable = [(inp, text) for inp, text in pairs if text and text.strip()]
    skipped = len(pairs) - len(usable)
    if not usable:
        logger.info("no_embeddable_root_inputs", project_id=project_id, skipped=skipped)
        return 0

    embeddable = [inp for inp, _ in usable]
    texts = [text for _, text in usable]
    embeddings = embed_texts(texts)

    stored = store_trace_input_embeddings(embeddable, embeddings)
    if stored:
        try:
            from tracer.services.embedding_projection import (
                invalidate_projection,
            )

            for target_project_id in {str(inp.project_id) for inp in embeddable} or {
                str(project_id)
            }:
                invalidate_projection(target_project_id)
        except Exception:
            # The insert already succeeded; a cache error must not fail it.
            logger.warning("embedding_projection_invalidate_failed", exc_info=True)
    logger.info(
        "trace_inputs_embedded",
        project_id=project_id,
        traces_with_input=len(inputs),
        skipped_empty=skipped,
        stored=stored,
    )
    return stored


def match_success_traces(
    project_id: str, cluster_ids: List[str]
) -> List[SuccessTraceMatch]:
    """
    For each cluster, find the nearest success trace via KNN on root input embeddings.

    Updates TraceErrorGroup.success_trace FK for each match found.
    """
    matches = []

    for cluster_id in cluster_ids:
        try:
            # Get a representative failing trace's root input embedding
            rep = get_cluster_trace_embeddings(cluster_id, project_id)
            if not rep:
                logger.debug("no_embedding_for_cluster", cluster_id=cluster_id)
                continue

            rep_trace_id, rep_embedding = rep

            # KNN: nearest success trace
            result = find_nearest_success_trace(rep_embedding, project_id)
            if not result:
                logger.debug("no_success_trace_found", cluster_id=cluster_id)
                continue

            success_trace_id, distance = result

            # Update the cluster's success_trace FK
            TraceErrorGroup.objects.filter(
                cluster_id=cluster_id,
                project_id=project_id,
            ).update(success_trace_id=success_trace_id)

            match = SuccessTraceMatch(
                cluster_id=cluster_id,
                success_trace_id=success_trace_id,
                distance=distance,
            )
            matches.append(match)

            logger.info(
                "success_trace_matched",
                cluster_id=cluster_id,
                success_trace_id=success_trace_id,
                distance=round(distance, 4),
            )
        except Exception:
            logger.exception(
                "match_success_trace_failed",
                cluster_id=cluster_id,
                project_id=project_id,
            )

    return matches
