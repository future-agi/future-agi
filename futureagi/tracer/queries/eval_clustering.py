"""
DB helpers for eval result clustering.

Mirrors scan_clustering.py — same online incremental approach but for
EvalLogger rows instead of TraceScanIssue rows.

Partition key: eval name (CustomEvalConfig.name) — clusters only form
within the same eval, never across different evals.
"""

import hashlib
import json
import math
import re
from collections.abc import Collection
from datetime import timedelta
from typing import NamedTuple

import structlog
from django.db import DatabaseError, IntegrityError, ProgrammingError, transaction
from django.db.models import CharField, Exists, Max, Min, OuterRef, Q, QuerySet
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone

from agentic_eval.core.database.ch_vector import ClickHouseVectorDB
from agentic_eval.core.embeddings.embedding_manager import model_manager
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    FeedIssueStatus,
    TraceErrorGroup,
)
from tracer.services.clickhouse.clustering_tables import (
    CENTROIDS_TABLE,
    ensure_centroid_table,
)
from tracer.types.eval_cluster_types import ClusterableEvalResult, EvalClusterMeta

logger = structlog.get_logger(__name__)

COSINE_THRESHOLD = 0.45

# Only cluster recent eval failures — old results aren't actionable and
# bound the per-run work unit.
_CLUSTER_WINDOW_DAYS = 60
# Rows read per page while collecting a batch of unclustered failures.
_FETCH_PAGE = 2000

# Clustering is scoped to eval-TASK results — rows carrying an ``eval_task_id``.
# The (now-retired) eval-task cron was the sole clustering trigger, but the old
# query had no such filter, so a cron run for a project also swept that project's
# inline / continuous-span failures. This filter makes clustering eval-task-only
# by design: a deliberate product change (inline/continuous failures no longer
# cluster). The trigger now lives on the eval-task execution path itself
# (``run_entry`` dispatches per failing eval-task eval), so this filter keeps a
# same-project inline failure from riding in on that trigger. (Inline evals set
# no ``eval_task_id``; external evals never write EvalLogger at all.)
_FAILING_EVAL_Q = (
    Q(custom_eval_config__isnull=False)
    # ``output_str``/``output_str_list`` are included because choice-scored
    # templates are stored there; the final score check is deliberately done
    # in Python from the template config below.
    & (
        Q(output_bool=False)
        | Q(output_float__lt=1.0)
        | ~Q(output_str__isnull=True)
        | ~Q(output_str_list=[])
    )
    & ~Q(eval_explanation__isnull=True)
    & ~Q(eval_explanation="")
    & ~Q(eval_task_id__isnull=True)
    & ~Q(eval_task_id="")
)


def _numeric_score(value) -> float | None:
    """Return a finite numeric score, or ``None`` for an unscorable value."""
    if isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score if math.isfinite(score) else None


def _mapped_choice_score(value, choice_scores: dict) -> float | None:
    if not choice_scores:
        return None
    if isinstance(value, str):
        for label, score in choice_scores.items():
            if str(label).strip().lower() == value.strip().lower():
                return _numeric_score(score)
        return None
    if isinstance(value, list):
        scores = [_mapped_choice_score(item, choice_scores) for item in value]
        scores = [score for score in scores if score is not None]
        return sum(scores) / len(scores) if scores else None
    return None


def _is_built_in(template) -> bool:
    """Whether the seeder owns the evaluator, rather than an organization."""
    return bool(
        getattr(template, "eval_id", 0)
        and getattr(template, "organization_id", None) is None
    )


def _eval_result_score(entry: EvalLogger) -> float | None:
    """Resolve an eval's normalized score, including config-mapped choices."""
    score = _numeric_score(entry.output_float)
    if score is not None:
        return score

    template = getattr(
        getattr(entry, "custom_eval_config", None), "eval_template", None
    )
    if template is None:
        return None
    choice_scores = getattr(template, "choice_scores", None) or {}
    if _is_built_in(template):
        # An upgrade can give a built-in evaluator a score table. Every answer
        # graded with a table is stored with its score, so labels stored without
        # one predate the table and must not become failures because of it.
        choice_scores = {}

    raw = entry.output_str
    if raw:
        # A scalar label is often serialized as plain text (including numeric
        # labels such as ``"2"``). Resolve it before JSON/numeric coercion.
        score = _mapped_choice_score(raw, choice_scores)
        if score is not None:
            return score
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            pass
        if isinstance(raw, dict):
            score = _numeric_score(raw.get("score"))
            if score is not None:
                return score
            score = _mapped_choice_score(
                raw.get("choice", raw.get("choices")), choice_scores
            )
            if score is not None:
                return score
            raw = raw.get("choice", raw.get("choices"))
        # A numeric-looking choice label must be mapped before treating it as
        # a literal score (e.g. choice "2" can intentionally map to 0.0).
        score = _mapped_choice_score(raw, choice_scores)
        if score is not None:
            return score
        score = _numeric_score(raw)
        if score is not None:
            return score

    return _mapped_choice_score(entry.output_str_list, choice_scores)


def _eval_score_threshold(entry: EvalLogger) -> float:
    template = getattr(
        getattr(entry, "custom_eval_config", None), "eval_template", None
    )
    threshold = getattr(template, "pass_threshold", None)
    if isinstance(threshold, (int, float)) and not isinstance(threshold, bool):
        return threshold
    return 0.5


def is_clusterable_eval_failure(entry: EvalLogger) -> bool:
    """Whether a completed eval result is a failing, explainable result."""
    if not entry.eval_explanation:
        return False
    if entry.output_bool is False:
        return True
    score = _eval_result_score(entry)
    if score is None:
        return False
    return score < _eval_score_threshold(entry)


# ---------------------------------------------------------------------------
# Fetch unclustered failing eval results
# ---------------------------------------------------------------------------


def _instant_eval_task_ids():
    """The eval tasks Instant eval started, as the text ``eval_task_id``, or
    None when the Instant eval table doesn't exist yet.

    Workers can be deployed before migration 0117 is applied, and without
    the table there are no Instant eval runs to exclude. Only that case
    fails open: any other database error still fails the fetch, because
    Instant eval answers clustered by mistake stay in Error Feed, while a
    failed fetch only leaves its rows for a later drain.
    """
    from tracer.models.instant_eval import InstantEvalRun

    runs = InstantEvalRun.objects.all()
    try:
        # A savepoint, so a failed read can't break a surrounding transaction.
        with transaction.atomic(using=runs.db):
            runs.exists()
    except ProgrammingError as exc:
        # Only "no such table" (42P01) is the before-0117 case; an undefined
        # column or bad SQL must fail the fetch, not cluster Instant eval rows.
        cause = exc.__cause__
        code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
        if code != "42P01":
            raise
        logger.warning("instant_eval_runs_unreadable", exc_info=True)
        return None
    return runs.annotate(tid=Cast("eval_task_id", output_field=CharField())).values(
        "tid"
    )


def is_instant_eval_task(eval_task_id) -> bool:
    """Whether an eval task was started by Instant eval, whose answers stay
    out of Error Feed clustering.

    Every regular eval task asks this for each failing result, so a failed
    read (the Instant eval table not migrated yet, for one) answers "no"
    rather than failing the entry. That only starts a clustering run, and
    the fetch for that run excludes Instant eval answers again.
    """
    import uuid

    from tracer.models.instant_eval import InstantEvalRun

    try:
        task_id = uuid.UUID(str(eval_task_id))
    except (TypeError, ValueError):
        return False
    runs = InstantEvalRun.objects.filter(eval_task_id=task_id)
    try:
        # A savepoint, so a failed read can't break a surrounding transaction.
        with transaction.atomic(using=runs.db):
            return runs.exists()
    except DatabaseError:
        logger.warning(
            "instant_eval_task_check_failed",
            eval_task_id=str(task_id),
            exc_info=True,
        )
        return False


def get_unclustered_eval_results(
    project_id: str, limit: int | None = None, *, skip: Collection[str] = ()
) -> list[ClusterableEvalResult]:
    """
    Fetch EvalLogger rows that failed, have an explanation, and haven't
    been assigned to a cluster yet.

    "Failed" = output_bool is False OR a score resolved from the typed output,
    JSON output, or the template's ``choice_scores`` mapping is below the
    template's pass threshold. A built-in evaluator's mapping is not applied to
    answers stored without a score (see ``_eval_result_score``).
    Skips rows with null eval_explanation (deterministic evals without reasoning).
    Only the last _CLUSTER_WINDOW_DAYS of results are considered.

    ``limit`` bounds the returned batch (oldest-first). The caller drains a
    large backlog over successive bounded runs so a single clustering
    activity can never grow unbounded and time out. ``skip`` leaves out the
    eval results this drain could not store, so they don't fill its batches.
    """
    since = timezone.now() - timedelta(days=_CLUSTER_WINDOW_DAYS)

    # Project scope is the eval's *config* project — never the trace/session's.
    # Every candidate row has a config (``_FAILING_EVAL_Q`` requires it), the
    # config is always project-FK'd, and an eval only ever runs its own project's
    # config over that project's data, so ``custom_eval_config__project_id`` is
    # the exact, total project key for span / trace / session targets alike. It's
    # also the key the whole pipeline already trusts: the trigger dispatches per
    # ``config.project_id`` and clusters are created under that same id. Scoping
    # here the same way — rather than through ``trace__project_id`` /
    # ``trace_session__project_id`` — keeps this read off the PG ``tracer_trace``
    # / ``tracer_observation_span`` tables (empty post-CH-cutover, being dropped)
    # and drops the CH session pre-pass that only existed to resolve
    # session→project. ``trace_id`` / ``trace_session_id`` are read below from the
    # eval row's own FK columns (no join). Targets still never co-cluster: the
    # centroid family is keyed by (target_type, eval_name) downstream.
    # Primary: the anti-membership subquery below must see the junction rows
    # the previous drain batch just wrote, or the batch re-clusters them.
    evals = (
        EvalLogger.objects.using("default")
        .filter(
            _FAILING_EVAL_Q,
            custom_eval_config__project_id=project_id,
            created_at__gte=since,
        )
        .select_related("custom_eval_config", "custom_eval_config__eval_template")
    )
    # Instant eval answers never cluster, even when a regular eval's failure
    # starts the drain.
    instant_task_ids = _instant_eval_task_ids()
    if instant_task_ids is not None:
        evals = evals.exclude(eval_task_id__in=instant_task_ids)
    if skip:
        evals = evals.exclude(id__in=skip)
    evals = (
        evals.filter(
            ~Exists(
                ErrorClusterTraces.objects.filter(
                    eval_logger_id=OuterRef("pk"),
                    cluster__project_id=project_id,
                    deleted=False,
                )
            )
        )
        .only(
            "id",
            "created_at",
            "eval_explanation",
            "output_bool",
            "output_float",
            "output_str",
            "output_str_list",
            "target_type",
            "trace_id",
            "trace_session_id",
            "custom_eval_config_id",
            "custom_eval_config__name",
            "custom_eval_config__eval_template_id",
            "custom_eval_config__eval_template__eval_id",
            "custom_eval_config__eval_template__organization_id",
            "custom_eval_config__eval_template__choice_scores",
            "custom_eval_config__eval_template__pass_threshold",
        )
        .order_by("created_at")
    )

    results: list[ClusterableEvalResult] = []
    # Page through the backlog by (created_at, id) with a LIMIT in SQL, so
    # stopping at ``limit`` reads only the pages it needs. ``.iterator()``
    # can't promise that: with DISABLE_SERVER_SIDE_CURSORS (pgbouncer) it
    # fetches the whole result before yielding a row, which on a project with
    # a big backlog (an Instant eval run's "No" answers) held every failing
    # eval of the window in memory on each drain batch.
    after = None
    while True:
        page_q = evals.order_by("created_at", "id")
        if after is not None:
            page_q = page_q.filter(
                Q(created_at__gt=after[0]) | Q(created_at=after[0], id__gt=after[1])
            )
        page = list(page_q[:_FETCH_PAGE])
        if not page:
            break
        after = (page[-1].created_at, page[-1].id)
        for ev in page:
            if not is_clusterable_eval_failure(ev):
                continue
            results.append(
                ClusterableEvalResult(
                    eval_logger_id=str(ev.id),
                    project_id=project_id,
                    eval_name=ev.custom_eval_config.name,
                    eval_config_id=str(ev.custom_eval_config_id),
                    explanation=ev.eval_explanation,
                    target_type=ev.target_type,
                    trace_id=str(ev.trace_id) if ev.trace_id else None,
                    session_id=(
                        str(ev.trace_session_id) if ev.trace_session_id else None
                    ),
                    score=_eval_result_score(ev),
                )
            )
            if limit is not None and len(results) >= limit:
                break
        full = limit is not None and len(results) >= limit
        if full or len(page) < _FETCH_PAGE:
            break

    return results


# ---------------------------------------------------------------------------
# Embedding (reuses scanner's embed_texts pattern)
# ---------------------------------------------------------------------------


_EMBED_BATCH_SIZE = 64


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed texts via the serving client in bounded batches.

    Chunked rather than per-row or all-at-once: one request carries up to
    _EMBED_BATCH_SIZE texts (the single-worker serving process does one
    batched forward pass instead of N round-trips), and a failed chunk only
    costs re-embedding that chunk on the next idempotent clustering sweep —
    bounded blast radius, which is the fault-isolation the old per-row
    enqueue was reaching for, without the fan-out that overran serving.
    """
    if not texts:
        return []

    try:
        client = model_manager.serving_client
    except Exception:
        client = None

    if client is None:
        # Serving unavailable — preserve the previous per-item behaviour.
        text_embed = model_manager.text_model
        return [text_embed(t) for t in texts]

    embeddings: list[list[float]] = []
    for start in range(0, len(texts), _EMBED_BATCH_SIZE):
        chunk = texts[start : start + _EMBED_BATCH_SIZE]
        try:
            embeddings.extend(client.embed_text_batch(chunk))
        except Exception:
            # One bad chunk must not fail the whole project sweep — fall
            # back to per-item for this chunk only.
            logger.warning(
                "embed_batch_fallback_per_item",
                chunk_start=start,
                chunk_size=len(chunk),
                exc_info=True,
            )
            text_embed = model_manager.text_model
            embeddings.extend(text_embed(t) for t in chunk)
    return embeddings


# ---------------------------------------------------------------------------
# Centroid operations (shared ClickHouse table, eval-specific family)
# ---------------------------------------------------------------------------


def _eval_family(eval_name: str, target_type: str = "span") -> str:
    """Family key for eval centroids — keeps the three targets (and scanner)
    in separate centroid spaces.

    span keeps the legacy unprefixed ``eval:{name}`` key on purpose: every
    centroid created before trace/session targets existed was span-level, so
    leaving span unprefixed means those existing centroids keep matching with
    no ClickHouse backfill. trace/session get explicit prefixes.
    """
    if target_type == "span":
        return f"eval:{eval_name}"
    return f"eval:{target_type}:{eval_name}"


def _update_centroid(
    current: list[float], new_vector: list[float], count: int
) -> list[float]:
    """Incremental centroid update: (centroid * count + new) / (count + 1)."""
    if not current:
        return new_vector
    return [
        (c * count + n) / (count + 1) for c, n in zip(current, new_vector, strict=False)
    ]


def find_nearest_centroid(
    embedding: list[float],
    project_id: str,
    eval_name: str,
    target_type: str = "span",
) -> tuple[str, float] | None:
    """
    Find nearest cluster centroid for the given eval within threshold.

    Scoped to the (target_type, eval_name) family so a span result can never
    match a trace/session cluster. Returns (cluster_id, distance) or None.
    """
    db = ClickHouseVectorDB()
    try:
        ensure_centroid_table(db)
        vector_str = "[" + ",".join(map(str, embedding)) + "]"
        family = _eval_family(eval_name, target_type)
        # Every assignment inserts a new row for its cluster, and the older rows
        # stay until a background merge. Keep each cluster's current centroid
        # before sorting by distance, or a stale one can be the nearest.
        # last_updated has one-second precision; member_count only grows, so it
        # orders the updates inside one second.
        rows = db.execute_read(
            f"""
            SELECT
                cluster_id,
                cosineDistance(centroid, {vector_str}) AS distance
            FROM (
                SELECT cluster_id, centroid
                FROM {CENTROIDS_TABLE}
                WHERE project_id = %(project_id)s
                AND family = %(family)s
                ORDER BY last_updated DESC, member_count DESC
                LIMIT 1 BY cluster_id
            )
            ORDER BY distance ASC
            LIMIT 1
            """,
            {"project_id": project_id, "family": family},
            max_result_rows=1,
        )

        if rows and rows[0][1] < COSINE_THRESHOLD:
            return rows[0][0], rows[0][1]
        return None
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Impact from average score
# ---------------------------------------------------------------------------


def _score_to_impact(avg_score: float | None) -> str:
    """Map average eval score to impact level for the cluster."""
    if avg_score is None:
        return "MEDIUM"
    if avg_score < 0.3:
        return "HIGH"
    if avg_score < 0.6:
        return "MEDIUM"
    return "LOW"


def _compute_cluster_impact(cluster: "TraceErrorGroup") -> str:
    """Compute impact from average output_float across all eval_loggers in cluster."""
    from django.db.models import Avg

    avg = ErrorClusterTraces.objects.filter(
        cluster=cluster,
        eval_logger__isnull=False,
        eval_logger__output_float__isnull=False,
    ).aggregate(avg_score=Avg("eval_logger__output_float"))["avg_score"]
    return _score_to_impact(avg)


def _refresh_counts(cluster: TraceErrorGroup, *, session: bool) -> None:
    """Derive an eval issue's counters from its live junction rows.

    There is one row per eval result, so occurrences are the live rows and the
    distinct unit (trace or session) is the trace count. Deriving them, not
    incrementing, keeps a deleted eval from inflating the issue forever.
    Provenance rows have no unit, so they are left out of the distinct count.
    """
    unit = "trace_session" if session else "trace"
    cluster.error_count = cluster.total_events = cluster.clusters.filter(
        eval_logger__isnull=False
    ).count()
    cluster.unique_traces = (
        cluster.clusters.exclude(**{f"{unit}__isnull": True})
        .values(unit)
        .distinct()
        .count()
    )
    cluster.combined_impact = _compute_cluster_impact(cluster)


# An issue in one of these was not triaged by anybody.
_UNTRIAGED = (FeedIssueStatus.ESCALATING, FeedIssueStatus.FOR_REVIEW)


def _owned_by_a_person(cluster: TraceErrorGroup) -> bool:
    """Someone assigned, linked or triaged the issue (grouping's ``_protected``)."""
    return bool(
        cluster.assignee_id
        or cluster.external_issue_url
        or cluster.external_issue_id
        or cluster.status not in _UNTRIAGED
    )


# The issues no person owns, as ``_owned_by_a_person`` tells one.
_OWNED_BY_NOBODY = (
    Q(assignee__isnull=True, status__in=_UNTRIAGED)
    & (Q(external_issue_url__isnull=True) | Q(external_issue_url=""))
    & (Q(external_issue_id__isnull=True) | Q(external_issue_id=""))
)

# The issues that name what goes with an eval's answers, at most.
_CLOSED_NAMED = 20


class ClosedIssues(NamedTuple):
    """The issues that close: the first few by name, and how many in all."""

    names: list[str]
    total: int


def _held_by_these_alone(results: QuerySet[EvalLogger]) -> QuerySet[TraceErrorGroup]:
    """The live issues made of ``results``, where no other live result fails."""
    ids = results.values("id")
    others = ErrorClusterTraces.objects.filter(
        cluster=OuterRef("pk"), eval_logger__deleted=False
    ).exclude(eval_logger__in=ids)
    members = ErrorClusterTraces.objects.filter(eval_logger__in=ids)
    return TraceErrorGroup.objects.filter(
        ~Exists(others), pk__in=members.values("cluster_id")
    )


def closed_without(results: QuerySet[EvalLogger]) -> ClosedIssues:
    """The issues that close when ``results`` are deleted, named by the id Error
    Feed shows: every one that holds nothing else and that no person owns."""
    issues = _held_by_these_alone(results).filter(_OWNED_BY_NOBODY)
    names = list(
        issues.order_by("pk").values_list("cluster_id", flat=True)[: _CLOSED_NAMED + 1]
    )
    if len(names) <= _CLOSED_NAMED:
        return ClosedIssues(names, len(names))
    return ClosedIssues(names[:_CLOSED_NAMED], issues.count())


def _close_session_issues(results: QuerySet[EvalLogger]) -> None:
    """Close the session issues whose last live result is among ``results``.
    Their memberships stay (see ``retire_eval_memberships``)."""
    from tracer.services.feed_alerts.events import issue_snapshot, record_issue_event

    issues = (
        _held_by_these_alone(results)
        .filter(eval_target_type=EvalTargetType.SESSION)
        .select_for_update(of=("self",))
        .select_related("project")
        .order_by("pk")
    )
    now = timezone.now()
    for issue in issues:
        if _owned_by_a_person(issue):
            continue
        alert_before = issue_snapshot(issue)
        issue.deleted, issue.deleted_at = True, now
        issue.save(update_fields=["deleted", "deleted_at", "updated_at"])
        record_issue_event(
            cluster=issue,
            before=alert_before,
            source_key=f"eval-retire:{issue.pk}:{now.isoformat()}",
        )


def retire_eval_memberships(results: QuerySet[EvalLogger]) -> None:
    """Retire the Feed memberships of eval results that are being deleted.

    Call it before the results are flagged deleted: ``results`` is read as a
    subquery. Each touched issue is recounted from its live members. An issue
    left empty is soft-deleted unless a person owns it. Its centroid stays, so
    the same failure recurring revives it (see ``_lock_issue``).

    Session memberships are left alone. ``(cluster, trace_session)`` stays
    unique across deleted rows, so a retired session member would stop the
    next failure on that session from joining, and that eval would be
    re-fetched forever. A session issue closes with its last live result.
    """
    from tracer.services.feed_alerts.events import issue_snapshot, record_issue_event

    members = ErrorClusterTraces.objects.filter(
        eval_logger__in=results.values("id"), trace__isnull=False
    )
    with transaction.atomic():
        _close_session_issues(results)
        issues = list(
            TraceErrorGroup.objects.select_for_update(of=("self",))
            .filter(pk__in=members.values("cluster_id"))
            .select_related("project")
            .order_by("pk")
        )
        if not issues:
            return
        now = timezone.now()
        # Ids, not the subquery: a member a concurrent assign adds after the
        # locks must not be retired without its issue being recounted.
        member_ids = list(members.values_list("id", flat=True))
        ErrorClusterTraces.objects.filter(id__in=member_ids).update(
            deleted=True, deleted_at=now
        )
        for issue in issues:
            alert_before = issue_snapshot(issue)
            _refresh_counts(issue, session=False)
            fields = [
                "error_count",
                "total_events",
                "unique_traces",
                "combined_impact",
                "updated_at",
            ]
            occurred = Coalesce("occurred_at", "created_at")
            seen = issue.clusters.aggregate(first=Min(occurred), last=Max(occurred))
            if seen["first"] is not None:
                issue.first_seen, issue.last_seen = seen["first"], seen["last"]
                fields += ["first_seen", "last_seen"]
            empty = issue.error_count == 0 and issue.unique_traces == 0
            if empty and not _owned_by_a_person(issue):
                issue.deleted, issue.deleted_at = True, now
                fields += ["deleted", "deleted_at"]
            issue.save(update_fields=fields)
            record_issue_event(
                cluster=issue,
                before=alert_before,
                source_key=f"eval-retire:{issue.pk}:{now.isoformat()}",
            )


def _find_issue(
    cluster_id: str, project_id: str, *, lock: bool = False
) -> TraceErrorGroup | None:
    """The live issue, or the one retired when its last eval was deleted.

    A retired issue keeps its centroid, so the same failure recurring matches
    it again; reviving it keeps its ID, history and triage. A merged issue
    (``redirect_to`` set) is never revived.
    """
    issues = TraceErrorGroup.all_objects.filter(
        cluster_id=cluster_id, project_id=project_id
    )
    if lock:
        issues = issues.select_for_update()
    return (
        issues.filter(deleted=False).first()
        or issues.filter(deleted=True, redirect_to__isnull=True)
        .order_by("-deleted_at")
        .first()
    )


def _lock_issue(cluster_id: str, project_id: str) -> TraceErrorGroup:
    issue = _find_issue(cluster_id, project_id, lock=True)
    if issue is None:
        raise TraceErrorGroup.DoesNotExist(f"no eval issue {cluster_id}")
    return issue


def lock_live_eval(eval_logger_id: str) -> bool:
    """Lock the eval result's row and say whether it is still live.

    Clustering fetches a result, distills and embeds it, and only then assigns
    it, so the eval can be deleted in between. Taking the row lock before the
    issue lock matches ``soft_delete_eval_results``, so a delete either lands
    first (this returns False) or waits and retires the membership added here.
    """
    return EvalLogger.objects.select_for_update().filter(pk=eval_logger_id).exists()


# ---------------------------------------------------------------------------
# Title extraction
# ---------------------------------------------------------------------------


def _extract_title(explanation: str) -> str:
    """Extract first meaningful sentence from eval explanation for cluster title."""
    text = explanation.strip()
    # Split on sentence-ending punctuation followed by whitespace or end-of-string
    match = re.match(r"^(.+?[.!?])(?:\s|$)", text, re.DOTALL)
    if match:
        sentence = match.group(1).strip()
        if len(sentence) >= 15:
            return sentence[:200]
    # No clean sentence break — take up to first newline or 200 chars
    first_line = text.split("\n", 1)[0].strip()
    return first_line[:200] if first_line else text[:200]


# What an evaluator without a rationale says: the answer it picked, and how sure
# it was (ee.evals.llm.jev_evaluator, ``_reason``).
_BARE_ANSWER = re.compile(r'^\w+ chose "(.+)" \(probability [\d.]+\)$')


def _plain_title(eval_name: str, reasoning: str) -> str:
    """The title of an eval's issue without a model to write one: the first
    sentence of the reason, or, where the reason is the answer alone, the eval's
    name with it ("Refunds: handled right · No")."""
    answer = _BARE_ANSWER.match(reasoning.strip())
    if answer is None or not eval_name:
        return _extract_title(reasoning)
    return f"{eval_name[:180]} · {answer.group(1)}"[:200]


def _eval_cluster_meta(eval_name: str, reasoning: str) -> EvalClusterMeta:
    """Title + fix_layer + severity for an eval cluster via the cheap-LLM
    EE helper, with deterministic fallback.

    EE absent (OSS) or any LLM failure → ``_plain_title``, null
    fix_layer, null severity (caller defaults priority). Each field
    degrades independently; metadata is best-effort and must never break
    cluster creation.
    """
    from tracer.ee_boundary import generate_eval_cluster_meta

    plain = _plain_title(eval_name, reasoning)
    meta = generate_eval_cluster_meta(eval_name, reasoning)
    if not meta:
        return EvalClusterMeta(title=plain)
    return EvalClusterMeta(
        title=meta.title or plain,
        fix_layer=meta.fix_layer,
        severity=meta.severity,
    )


# ---------------------------------------------------------------------------
# Cluster creation
# ---------------------------------------------------------------------------


def _eval_name_in(field: str, eval_name: str | None) -> str:
    """The eval's name as ``TraceErrorGroup.<field>`` holds it. A name can be a
    whole question, longer than an issue's columns take; the issue shows its
    start, and ``eval_config`` says which eval it is."""
    room = getattr(TraceErrorGroup._meta.get_field(field), "max_length", None)
    return (eval_name or "")[:room]


def create_cluster(
    project_id: str,
    result: ClusterableEvalResult,
    embedding: list[float],
) -> str | None:
    """
    Create a new TraceErrorGroup cluster for an eval result + ClickHouse centroid.

    Returns the new cluster_id, or None when the eval was deleted meanwhile.
    """
    base = (
        f"{project_id}|eval|{result.target_type}|{result.eval_name}"
        f"|{result.explanation[:100]}"
    )
    h = hashlib.md5(base.encode(), usedforsecurity=False).hexdigest()[:8]
    cluster_id = f"E-{h.upper()}"
    issue_group = _eval_name_in("issue_group", result.eval_name)

    # A row already under this ID is almost always the SAME failure arriving
    # again, not an md5 collision: the ID hashes (project, target_type,
    # eval_name, explanation), so a repeat explanation repeats the hash by
    # construction. We land here when the centroid lookup missed a cluster it
    # should have matched. Minting a fresh ID produces two clusters with an
    # identical title; join the existing one instead. Compare on the stored
    # explanation rather than meta.title — title comes from _eval_cluster_meta,
    # which we have not computed yet at this point.
    # A retired issue counts: the same failure recurring revives it, keeping
    # its ID and history, instead of minting a second row under the same ID.
    existing = _find_issue(cluster_id, project_id)
    if existing is not None:
        same_failure = (
            existing.eval_target_type == result.target_type
            and existing.issue_group == issue_group
            and existing.combined_description == result.explanation
        )
        if same_failure:
            logger.info(
                "eval_cluster_join_on_existing_id",
                cluster_id=cluster_id,
                eval_logger_id=result.eval_logger_id,
                reason="centroid_lookup_missed",
            )
            assign_to_cluster(cluster_id, project_id, result, embedding)
            return cluster_id

        h2 = hashlib.md5(
            f"{base}|{result.eval_logger_id}".encode(), usedforsecurity=False
        ).hexdigest()[:8]
        cluster_id = f"E-{h2.upper()}"

    meta = _eval_cluster_meta(result.eval_name, result.explanation)
    # Lazy import avoids a query-module import cycle; severity_to_priority
    # returns "medium" when severity is None (the fallback default).
    from tracer.queries.feed import severity_to_priority
    from tracer.services.feed_escalation import request_evaluation
    from tracer.services.feed_escalation_publication import eval_occurrence_time

    # Outside the transaction: resolving the time may need an external lookup.
    at, provenance = eval_occurrence_time(project_id, result)
    try:
        # Savepoint so a unique-constraint violation here doesn't poison the
        # surrounding transaction/connection.
        with transaction.atomic():
            if not lock_live_eval(result.eval_logger_id):
                logger.info(
                    "eval_cluster_skip_deleted_eval",
                    eval_logger_id=result.eval_logger_id,
                )
                return None
            cluster = TraceErrorGroup.objects.create(
                project_id=project_id,
                cluster_id=cluster_id,
                source=ClusterSource.EVAL,
                eval_target_type=result.target_type,
                issue_group=issue_group,
                issue_category=None,
                fix_layer=meta.fix_layer,
                title=meta.title,
                combined_description=result.explanation,
                combined_impact=_score_to_impact(result.score),
                status=FeedIssueStatus.FOR_REVIEW,
                priority=severity_to_priority(meta.severity),
                error_type=_eval_name_in("error_type", result.eval_name),
                eval_config_id=result.eval_config_id,
                total_events=1,
                unique_traces=1,
                error_count=1,
                first_seen=at or timezone.now(),
                last_seen=at or timezone.now(),
            )
            # Create junction entry. Session evals anchor to the session (trace
            # NULL); span/trace evals anchor to the trace. In the same
            # transaction as the eval lock above.
            ErrorClusterTraces.objects.create(
                cluster=cluster,
                trace_id=result.trace_id,
                trace_session_id=result.session_id,
                eval_logger_id=result.eval_logger_id,
                occurred_at=at,
                occurrence_time_source=provenance,
            )
            from tracer.services.feed_alerts.events import record_issue_event

            record_issue_event(
                cluster=cluster,
                before=None,
                source_key=f"eval-create:{result.eval_logger_id}",
            )
            request_evaluation(cluster.pk)
    except IntegrityError:
        # Another concurrent run created this cluster between our .exists()
        # check and the insert (unique_project_cluster_if_not_deleted). Treat
        # this as an assignment so the trace is still linked and the centroid
        # still updated.
        logger.info(
            "eval_cluster_create_race_assigning",
            cluster_id=cluster_id,
            eval_logger_id=result.eval_logger_id,
        )
        assign_to_cluster(cluster_id, project_id, result, embedding)
        return cluster_id

    # Store centroid in ClickHouse
    family = _eval_family(result.eval_name, result.target_type)
    db = ClickHouseVectorDB()
    try:
        ensure_centroid_table(db)
        db.client.execute(
            f"""
            INSERT INTO {CENTROIDS_TABLE}
            (cluster_id, project_id, centroid, member_count, family, last_updated)
            VALUES
            (%(cluster_id)s, %(project_id)s, %(centroid)s, %(member_count)s, %(family)s, now())
            """,
            {
                "cluster_id": cluster_id,
                "project_id": project_id,
                "centroid": embedding,
                "member_count": 1,
                "family": family,
            },
        )
    finally:
        db.close()

    logger.info(
        "eval_cluster_created",
        cluster_id=cluster_id,
        eval_name=result.eval_name,
        title=(meta.title or "")[:80],
        fix_layer=meta.fix_layer,
        severity=meta.severity,
    )
    return cluster_id


# ---------------------------------------------------------------------------
# Cluster assignment
# ---------------------------------------------------------------------------


# What an issue that comes back has anew, besides its counts.
_REVIVED_FIELDS = [
    "deleted",
    "deleted_at",
    "first_seen",
    "title",
    "fix_layer",
    "eval_config",
]


def _new_words(
    cluster_id: str, project_id: str, result: ClusterableEvalResult
) -> EvalClusterMeta | None:
    """The title and fix layer for a retired issue that another eval finds
    again, or None: the same eval's issue keeps its words, and so does a live
    one."""
    issue = _find_issue(cluster_id, project_id)
    if issue is None or not issue.deleted:
        return None
    if str(issue.eval_config_id) == str(result.eval_config_id):
        return None
    return _eval_cluster_meta(result.eval_name, result.explanation)


def _retire_gone_members(cluster: TraceErrorGroup) -> None:
    """Retire what an issue that comes back still holds of deleted results: a
    session issue closes with its memberships (``retire_eval_memberships``), and
    would count and list them again. Each lets go of its session, which its
    result still names, so the session can join anew when it fails again:
    ``(cluster, trace_session)`` is unique across retired rows too."""
    ErrorClusterTraces.objects.filter(cluster=cluster).exclude(
        eval_logger__deleted=False
    ).update(deleted=True, deleted_at=timezone.now(), trace_session=None)


def assign_to_cluster(
    cluster_id: str,
    project_id: str,
    result: ClusterableEvalResult,
    embedding: list[float],
) -> None:
    """Assign an eval result to an existing cluster and update centroid."""
    from tracer.services.feed_alerts.events import issue_snapshot, record_issue_event

    # One junction row per eval result — ALWAYS. The row is what marks the eval
    # as processed: ``get_unclustered_eval_results`` excludes on the presence of
    # an ``eval_logger_id`` in the junction, so an eval that mutates the counters
    # without leaving a row is re-fetched by every subsequent batch, forever. It
    # sits at the head of the oldest-first window, so it also blocks the rows
    # behind it while re-inflating counters and re-shifting the centroid on each
    # pass. Counter + membership are written in one transaction so a mid-row
    # activity kill can't leave the +1 without its row and reopen that loop.
    from tracer.services.feed_escalation import request_evaluation
    from tracer.services.feed_escalation_publication import eval_occurrence_time

    at, provenance = eval_occurrence_time(project_id, result)
    # Before the transaction: the words may be a model's.
    meta = _new_words(cluster_id, project_id, result)
    with transaction.atomic():
        # The eval row first, then the issue: the order the delete takes them.
        if not lock_live_eval(result.eval_logger_id):
            logger.info(
                "eval_cluster_skip_deleted_eval",
                eval_logger_id=result.eval_logger_id,
                cluster_id=cluster_id,
            )
            return
        # Locked so a concurrent retire cannot interleave with the recount.
        cluster = _lock_issue(cluster_id, project_id)
        alert_before = issue_snapshot(cluster)
        revived = cluster.deleted
        if revived:
            cluster.deleted, cluster.deleted_at = False, None
            _retire_gone_members(cluster)
        if result.target_type == "session":
            # (cluster, trace_session) is a real unique constraint — both
            # columns non-null — so a second failing eval on a session already
            # in this cluster cannot carry the session. Record it as a
            # provenance-only row instead (every target FK left NULL, which both
            # unique keys treat as distinct): membership is unchanged, but the
            # eval is still marked processed and leaves the fetchable set.
            session_already_member = ErrorClusterTraces.objects.filter(
                cluster=cluster, trace_session_id=result.session_id
            ).exists()
            ErrorClusterTraces.objects.create(
                cluster=cluster,
                trace_session_id=None if session_already_member else result.session_id,
                eval_logger_id=result.eval_logger_id,
                occurred_at=at,
                occurrence_time_source=provenance,
            )
        else:
            # Unique key is (cluster, trace, span) with span NULL here, and
            # Postgres treats NULLs as distinct — so repeat failures on one trace
            # each get their own row. Reads are unit-aware already (they count
            # DISTINCT traces or dedup into sets), so the duplicates don't leak
            # into any membership figure.
            ErrorClusterTraces.objects.create(
                cluster=cluster,
                trace_id=result.trace_id,
                eval_logger_id=result.eval_logger_id,
                occurred_at=at,
                occurrence_time_source=provenance,
            )

        _refresh_counts(cluster, session=result.target_type == "session")
        seen_at = at or timezone.now()
        cluster.last_seen = (
            max(cluster.last_seen, seen_at) if cluster.last_seen else seen_at
        )
        if revived:
            # Every result it was made of is gone, so it begins with this one,
            # and is named by the eval that found it again.
            cluster.first_seen = cluster.last_seen = seen_at
            if meta is not None:
                cluster.title, cluster.fix_layer = meta.title, meta.fix_layer
                cluster.eval_config_id = result.eval_config_id
        fields = [
            "error_count",
            "total_events",
            "last_seen",
            "unique_traces",
            "combined_impact",
            "updated_at",
        ]
        cluster.save(update_fields=fields + (_REVIVED_FIELDS if revived else []))
        record_issue_event(
            cluster=cluster,
            before=alert_before,
            source_key=f"eval-assign:{result.eval_logger_id}:{cluster.pk}",
        )

        request_evaluation(cluster.pk)

    # Incrementally update centroid in ClickHouse
    family = _eval_family(result.eval_name, result.target_type)
    db = ClickHouseVectorDB()
    try:
        # The current row, by the order find_nearest_centroid uses: member_count
        # is the weight of the running mean, so a stale one skews every later
        # update. GROUP BY keeps "no stored centroid" at zero rows; without it an
        # aggregate returns one row of defaults.
        rows = db.execute_read(
            f"""
            SELECT
                argMax(centroid, (last_updated, member_count)),
                argMax(member_count, (last_updated, member_count))
            FROM {CENTROIDS_TABLE}
            WHERE project_id = %(project_id)s AND cluster_id = %(cluster_id)s
            GROUP BY cluster_id
            """,
            {"project_id": project_id, "cluster_id": cluster_id},
            max_result_rows=1,
        )

        if rows:
            old_centroid, old_count = rows[0]
            new_centroid = _update_centroid(old_centroid, embedding, old_count)
            new_count = old_count + 1
        else:
            new_centroid = embedding
            new_count = 1

        db.client.execute(
            f"""
            INSERT INTO {CENTROIDS_TABLE}
            (cluster_id, project_id, centroid, member_count, family, last_updated)
            VALUES
            (%(cluster_id)s, %(project_id)s, %(centroid)s, %(member_count)s, %(family)s, now())
            """,
            {
                "cluster_id": cluster_id,
                "project_id": project_id,
                "centroid": new_centroid,
                "member_count": new_count,
                "family": family,
            },
        )
    finally:
        db.close()

    logger.info(
        "eval_result_assigned_to_cluster",
        cluster_id=cluster_id,
        eval_logger_id=result.eval_logger_id,
    )
