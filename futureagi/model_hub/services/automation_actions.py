"""Webhook and add-tags actions for project automation rules.

Both actions share the dataset destination's selection: the rule's canonical
Observe filter over its project, minus durable receipts, then the stable
sampling policy. Neither action can be rolled back once it has reached the
outside world, so each item is receipted individually right after it succeeds;
a failed item stays unreceipted and is retried by the next run.
"""

import contextlib
import hashlib
import hmac
import json
import random
import time
import uuid
from datetime import timedelta
from typing import Any

import structlog
from django.db import transaction
from django.utils import timezone

from model_hub.models.annotation_queues import AutomationRuleReceipt
from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked
from tfc.utils.webhook_delivery import WebhookRejected, post_webhook

logger = structlog.get_logger(__name__)

SIGNATURE_HEADER = "X-FutureAGI-Signature"
DELIVERY_HEADER = "X-FutureAGI-Delivery"
EVENT_HEADER = "X-FutureAGI-Event"
EVENT = "automation_rule.matched"
WEBHOOK_TIMEOUT_SECONDS = 10
WEBHOOK_ATTEMPTS = 3
WEBHOOK_BACKOFF_SECONDS = (1, 4)
DEFAULT_RATE_LIMIT_PER_HOUR = 100
MAX_RATE_LIMIT_PER_HOUR = 10000
MAX_TAGS = 20
MAX_TAG_LENGTH = 100
SECRET_LABEL = "automation webhook secret"
_IO_LIMIT = 4096

# Patched in tests; real runs back off between attempts.
_sleep = time.sleep
# Stop starting new deliveries after this long; the rest wait for the next run.
RUN_BUDGET_SECONDS = 300
# The same for "Run now", whose answer a page is waiting for.
RUN_NOW_BUDGET_SECONDS = 15
# After this many items in a row that the receiver did not answer, the rest
# wait for the next run too.
MAX_UNANSWERED_ITEMS = 3
# A proxy's words for a receiver that is down. Any other status is an answer.
_RECEIVER_DOWN_STATUSES = frozenset({502, 503, 504})
# The hourly cap counts attempted items (success or failure) in minute buckets.
ATTEMPT_WINDOW_SECONDS = 3600
_ATTEMPT_BUCKET_SECONDS = 60


@contextlib.contextmanager
def rule_run_lock(rule_id):
    """Session-level PostgreSQL advisory lock for one rule (no transaction).

    The run commits a receipt after each delivery, so it cannot sit inside one
    transaction and use pg_advisory_xact_lock. A session lock needs lock and
    unlock on the same backend: connect Django to PostgreSQL directly or via
    PgBouncer session pooling. Under transaction pooling the unlock can land on
    another backend and leave the lock held until that server connection closes.
    """
    from django.db import connection

    if connection.vendor != "postgresql":
        yield True
        return
    key = int.from_bytes(
        hashlib.sha256(f"automation_rule:{rule_id}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        acquired = bool(cursor.fetchone()[0])
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


def encrypt_secret(secret):
    from model_hub.services.key_at_rest import encrypt

    return encrypt(secret)


def reveal_secret(rule):
    from model_hub.services.key_at_rest import reveal

    return reveal(rule.webhook_secret, SECRET_LABEL)


def signature(secret, timestamp, body):
    """Hex HMAC-SHA256 of ``"<timestamp>.<body bytes>"``."""
    return hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()


def _body(payload):
    # Byte-identical to tfc.utils.webhook_delivery.post_webhook's encoding,
    # so receivers verify the signature over exactly the bytes they receive.
    return json.dumps(payload, allow_nan=False).encode("utf-8")


def project_allows_io(project):
    """Content leaves only when the project has no PII/hide-I/O policy.

    Fails closed: an unreadable policy is treated as hiding I/O.
    """
    from tracer.utils.shared_trace_projection import _policy_mode

    return _policy_mode(project.pk) is None


def _scrubbed_io(key, value):
    """Per-value credential scrub, as the shared-trace projection applies even
    when the project has no privacy policy."""
    from tracer.utils.shared_trace_projection import _scrubbed_pair

    return _scrubbed_pair(key, value)[1]


def _text(value):
    if value is None:
        return None
    if not isinstance(value, str):
        value = json.dumps(value, default=str)
    return value[:_IO_LIMIT]


def load_source_summaries(rule, project, ids, include_io):
    """A minimal per-item summary keyed by the rule's source ID.

    Traces summarize their root span. Inputs/outputs are read only when
    ``include_io`` (already privacy-gated by the caller).
    """
    from model_hub.utils.annotation_queue_helpers import _CH_TRACE_ID_BATCH
    from tracer.services.clickhouse.v2 import get_reader

    ids = list(dict.fromkeys(str(value) for value in ids))
    if not ids:
        return {}
    scope = {"project_id": str(project.pk), "org_id": str(project.organization_id)}
    out: dict[str, dict[str, Any]] = {}
    with get_reader() as reader:
        # The hourly cap allows 10,000 items; that many ids inlined into one
        # statement exceed ClickHouse's max_query_size.
        for start in range(0, len(ids), _CH_TRACE_ID_BATCH):
            chunk = ids[start : start + _CH_TRACE_ID_BATCH]
            if rule.source_type == "trace":
                spans = reader.roots_by_trace_ids(chunk, **scope)
                key = "trace_id"
            else:
                spans = reader.list_by_ids(chunk, include_heavy=False, **scope)
                key = "id"
            _add_source_summaries(out, spans, key, set(chunk), include_io)
    return out


def _add_source_summaries(out, spans, key, ids, include_io):
    """Add the first span of each id in ``ids`` to ``out`` as its summary."""
    for span in spans:
        get = (
            span.get
            if isinstance(span, dict)
            else lambda f, s=span: getattr(s, f, None)
        )
        source_id = str(get(key))
        if source_id not in ids or source_id in out:
            continue
        start = get("start_time")
        summary = {
            "trace_id": str(get("trace_id")),
            "span_id": str(get("id")),
            "name": get("name"),
            "status": get("status"),
            "start_time": start.isoformat() if hasattr(start, "isoformat") else start,  # type: ignore[union-attr]
            "latency_ms": get("latency_ms"),
        }
        if include_io:
            summary["input"] = _text(_scrubbed_io("input", get("input")))
            summary["output"] = _text(_scrubbed_io("output", get("output")))
        out[source_id] = summary


def _delivery_id(rule, source_id):
    # Stable per rule and item, so a receiver can drop a duplicate delivery.
    return str(uuid.uuid5(rule.pk, f"{rule.source_type}:{source_id}"))


def build_payload(rule, project, source_id, summary, include_io):
    summary = dict(summary or {})
    io = {key: summary.pop(key, None) for key in ("input", "output")}
    payload = {
        "event": EVENT,
        "delivery_id": _delivery_id(rule, source_id),
        "rule": {"id": str(rule.pk), "name": rule.name},
        "project": {"id": str(project.pk), "name": project.name},
        "source_type": rule.source_type,
        "source_id": str(source_id),
        "trace_id": summary.get("trace_id"),
        "summary": {
            key: summary.get(key)
            for key in ("span_id", "name", "status", "start_time", "latency_ms")
        },
    }
    if include_io:
        payload.update(io)
    return payload


class ReceiverUnanswered(Exception):
    """The receiver did not answer an item: its host is not found, no connection,
    a timeout, or a proxy in front of it says that it is down."""


def deliver(rule, payload, secret, *, attempts=WEBHOOK_ATTEMPTS):
    """POST once per attempt with bounded retries; True when accepted.

    A refused destination (SSRF guard) is final and never retried. A timeout
    may have reached the receiver; X-FutureAGI-Delivery lets it deduplicate.
    Raises ReceiverUnanswered when the last attempt got no answer.
    """
    body = _body(payload)
    answered = True
    for attempt in range(attempts):
        timestamp = int(time.time())
        headers = {
            "Content-Type": "application/json",
            EVENT_HEADER: EVENT,
            DELIVERY_HEADER: payload["delivery_id"],
            SIGNATURE_HEADER: f"t={timestamp},v1={signature(secret, timestamp, body)}",
        }
        try:
            if not str(rule.webhook_url).startswith("https://"):
                raise SsrfBlocked("Automation webhooks require https URLs.")
            post_webhook(
                rule.webhook_url,
                json=payload,
                headers=headers,
                timeout=WEBHOOK_TIMEOUT_SECONDS,
                deadline=time.monotonic() + WEBHOOK_TIMEOUT_SECONDS,
            )
            return True
        except HostNotResolved:
            logger.warning("automation_webhook_host_not_found", rule_id=str(rule.pk))
            raise ReceiverUnanswered from None
        except SsrfBlocked:
            # Never the URL or exception text: either may carry credentials.
            logger.warning("automation_webhook_refused", rule_id=str(rule.pk))
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "automation_webhook_attempt_failed",
                rule_id=str(rule.pk),
                attempt=attempt + 1,
                error_type=type(exc).__name__,
            )
            answered = (
                isinstance(exc, WebhookRejected)
                and exc.status not in _RECEIVER_DOWN_STATUSES
            )
            if attempt + 1 < attempts:
                _sleep(WEBHOOK_BACKOFF_SECONDS[attempt])
    if not answered:
        raise ReceiverUnanswered
    return False


def _recent_deliveries(rule):
    return AutomationRuleReceipt.objects.filter(
        rule=rule, created_at__gte=timezone.now() - timedelta(hours=1)
    ).count()


def _attempt_cache():
    from django.core.cache import cache

    return cache


def _attempts_key(rule):
    return f"automation_webhook_attempts:{rule.pk}"


def _attempt_buckets(rule, now):
    """{minute bucket: attempted items} for the last hour; raises on cache errors."""
    buckets = _attempt_cache().get(_attempts_key(rule)) or {}
    oldest = int(now - ATTEMPT_WINDOW_SECONDS) // _ATTEMPT_BUCKET_SECONDS
    return {
        int(bucket): int(count)
        for bucket, count in dict(buckets).items()
        # The partly expired oldest bucket still counts (conservative).
        if int(bucket) >= oldest
    }


def _recent_attempts(rule):
    """Items attempted in the last hour, delivered or not.

    Runs of one rule are serialized by rule_run_lock, so this read and the
    per-item writes in _record_attempt do not race each other.
    """
    return sum(_attempt_buckets(rule, time.time()).values())


def _record_attempt(rule):
    now = time.time()
    buckets = _attempt_buckets(rule, now)
    bucket = int(now) // _ATTEMPT_BUCKET_SECONDS
    buckets[bucket] = buckets.get(bucket, 0) + 1
    _attempt_cache().set(
        _attempts_key(rule), buckets, timeout=ATTEMPT_WINDOW_SECONDS + 60
    )


def _used_capacity(rule):
    """Hourly capacity already used; the whole cap when it cannot be read.

    Receipts are a floor in case the attempt counter was evicted.
    """
    try:
        attempts = _recent_attempts(rule)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "automation_webhook_attempts_unavailable",
            rule_id=str(rule.pk),
            error_type=type(exc).__name__,
        )
        return rate_limit(rule)
    return max(attempts, _recent_deliveries(rule))


def rate_limit(rule):
    raw_limit = (rule.action_config or {}).get("rate_limit_per_hour")
    try:
        limit = int(raw_limit) if raw_limit is not None else DEFAULT_RATE_LIMIT_PER_HOUR
    except (TypeError, ValueError):
        limit = DEFAULT_RATE_LIMIT_PER_HOUR
    return max(1, min(limit, MAX_RATE_LIMIT_PER_HOUR))


def merge_tags(existing, tags):
    """Existing tags (strings or {name, color}) plus missing names, in order."""
    existing = list(existing or [])
    names = {tag.get("name") if isinstance(tag, dict) else tag for tag in existing}
    return existing + [tag for tag in tags if tag not in names]


def add_trace_tags(project, trace_id, tags):
    """Add tags where the trace API keeps them and where Observe shows them.

    A PostgreSQL trace saves its JSON tags first. Observe reads ClickHouse: the
    trace's saved-tags row when it has one, else its ``traces`` row. The tags are
    added to the one it shows. A ``traces`` row that is not added to itself is
    mirrored from the committed PostgreSQL trace, once and only when its tags
    changed. A failed read or write raises, so the trace gets no receipt and the
    next run adds what is still missing; only the mirror is best effort.
    """
    from tracer.models.trace import Trace
    from tracer.services import trace_tags
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.saved_tags_writer import (
        ENTITY_TRACE,
        write_saved_tags,
    )
    from tracer.services.clickhouse.v2.trace_writer import mirror_traces_to_clickhouse

    trace = (
        Trace.no_workspace_objects.filter(project=project, id=trace_id).first()
        if _is_uuid(trace_id)
        else None
    )
    analytics = V2AnalyticsQueryService()

    def shown_tags():
        """The saved tags, else those of the ``traces`` row; None for no row."""
        saved = _saved_trace_tags(analytics, project, trace_id)
        if saved is not None:
            return saved, None
        return None, trace_tags.read_collector_trace_tags(
            analytics, trace_id=str(trace_id), project_id=str(project.pk)
        )

    changed = False
    if trace is None:
        saved, current = shown_tags()
    else:
        # Re-read under a row lock so a concurrent tag edit is merged, not lost.
        with transaction.atomic():
            trace = (
                Trace.no_workspace_objects.select_for_update()
                .filter(pk=trace.pk)
                .first()
            )
            if trace is None:
                # Deleted since the first read: never fall through to the
                # collector copy of a trace the user just removed.
                raise trace_tags.TraceTagsNotFound
            # Before the save: a failed read leaves the trace as it was, so the
            # next run still sees a change to mirror.
            saved, current = shown_tags()
            merged = merge_tags(trace.tags, tags)
            if merged != list(trace.tags or []):
                trace.tags = merged
                trace.save(update_fields=["tags", "updated_at"])
                changed = True
    if changed and current is None:
        # The ``traces`` row is missing, or saved tags are shown over it: the
        # usual mirror writes the whole trace. It never raises and does nothing
        # while the mirror is switched off.
        assert trace is not None
        mirror_traces_to_clickhouse([trace.pk])
    if saved is not None:
        merged = merge_tags(saved, tags)
        if merged != saved:
            write_saved_tags(
                project_id=project.pk,
                entity_type=ENTITY_TRACE,
                entity_id=trace_id,
                tags=merged,
                organization_id=project.organization_id,
                workspace_id=project.workspace_id,
            )
        return
    if current is None:
        if trace is None:
            raise trace_tags.TraceTagsNotFound
        return
    merged = merge_tags(current, tags)
    if merged != current:
        trace_tags.update_collector_trace_tags(
            trace_id=str(trace_id), project_ids=[str(project.pk)], tags=merged
        )


def _saved_trace_tags(analytics, project, trace_id):
    """The trace's saved tags; None when Observe shows its ingested tags instead.

    Only a missing table reads as "no saved tags". Any other failed read raises:
    the tags could otherwise go to the ingested list while Observe shows the
    saved one.
    """
    from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
    from tracer.services.clickhouse.v2.saved_tags_guard import read_saved_tags_tolerant
    from tracer.services.clickhouse.v2.saved_tags_overlay import (
        build_saved_tags_query,
        saved_tags_from_rows,
    )
    from tracer.services.clickhouse.v2.saved_tags_writer import ENTITY_TRACE

    if not saved_tags_enabled():
        return None
    query, params = build_saved_tags_query(
        project_id=project.pk, entity_type=ENTITY_TRACE, entity_ids=[trace_id]
    )
    result = read_saved_tags_tolerant(
        lambda: analytics.execute_ch_query(
            query, params, timeout_ms=5000, settings={"max_threads": 1}
        ),
        default=None,
    )
    if result is None:
        return None
    saved = saved_tags_from_rows(
        (row["entity_id"], row["latest_tags"]) for row in result.data
    )
    return saved.get(str(trace_id))


def _is_uuid(value):
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def evaluate_action_rule(
    rule, user, *, dry_run=False, cap=10000, budget_seconds=RUN_BUDGET_SECONDS
):
    """Run a webhook or add_tags rule; the caller holds the rule row lock."""
    from model_hub.services import bulk_selection
    from model_hub.services.automation_destinations import (
        AutomationScopeError,
        resolve_project_scope,
        sample_rule_ids,
        select_unreceipted,
    )
    from model_hub.utils.annotation_queue_helpers import (
        AUTOMATION_RULE_MATCH_LIMIT_ERROR,
        _automation_rule_filter_error_message,
        _automation_scope_refusal,
        _update_rule_stats,
    )

    try:
        project, workspace = resolve_project_scope(rule, user)
        if rule.destination == "add_tags" and rule.source_type != "trace":
            raise AutomationScopeError("Tags can only be added to traces.")
        if rule.destination == "webhook" and not (
            rule.webhook_url and rule.webhook_secret
        ):
            raise AutomationScopeError("Webhook URL and secret are required.")
    except (AutomationScopeError, ValueError, TypeError):
        return _automation_scope_refusal(rule)
    empty = {"matched": 0, "added": 0, "duplicates": 0}
    if not rule.enabled:
        return empty
    if rule.sampling_rate == 0:
        if not dry_run:
            _update_rule_stats(rule, 0)
        return {**empty, "sampled": 0}
    try:
        result = select_unreceipted(rule, project, workspace, user, cap)
        if result.total_matching > len(result.ids):
            return {
                **empty,
                "matched": result.total_matching,
                "truncated": True,
                "error": AUTOMATION_RULE_MATCH_LIMIT_ERROR,
            }
        selected = sample_rule_ids(rule, result.ids)
    except (
        bulk_selection.BulkSelectionReadIncomplete,
        bulk_selection.BulkSelectionAmbiguousIdentity,
        TimeoutError,
        ValueError,
    ) as exc:
        logger.warning(
            "automation_rule_action_selection_failed",
            rule_id=str(rule.pk),
            error_type=type(exc).__name__,
        )
        return {**empty, "error": _automation_rule_filter_error_message(exc)}
    if dry_run:
        return {**empty, "matched": result.total_matching, "sampled": len(selected)}

    deferred = 0
    # A new order for each run, so items that the receiver never answers don't
    # keep the same other items waiting.
    random.shuffle(selected)
    if rule.destination == "webhook":
        allowed = max(0, rate_limit(rule) - _used_capacity(rule))
        deferred = max(0, len(selected) - allowed)
        selected = selected[:allowed]
    succeeded, failed, unstarted = _run_action(rule, project, selected, budget_seconds)
    deferred += unstarted
    selected = selected[: len(selected) - unstarted]
    _update_rule_stats(rule, len(succeeded))
    out = {
        "matched": result.total_matching,
        "sampled": len(selected) + deferred,
        "added": len(succeeded),
        "duplicates": 0,
        "failed": failed,
        "outcome": "partial" if failed or deferred else "complete",
    }
    if deferred:
        out["deferred"] = deferred
    return out


def _run_action(rule, project, selected, budget_seconds=RUN_BUDGET_SECONDS):
    """What succeeded, how many items failed, and how many wait for a later run."""
    succeeded: list[Any] = []
    failed = 0
    if not selected:
        return succeeded, failed, 0
    started = time.monotonic()
    if rule.destination == "webhook":
        try:
            secret = reveal_secret(rule)
            include_io = bool((rule.action_config or {}).get("include_io")) and (
                project_allows_io(project)
            )
            summaries = load_source_summaries(rule, project, selected, include_io)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "automation_webhook_prepare_failed",
                rule_id=str(rule.pk),
                error_type=type(exc).__name__,
            )
            return succeeded, len(selected), 0
        unanswered = 0
        for index, source_id in enumerate(selected):
            if index and time.monotonic() - started > budget_seconds:
                return succeeded, failed, len(selected) - index
            try:
                # Count the item before any POST, so a failing receiver still
                # uses up the hourly cap.
                _record_attempt(rule)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "automation_webhook_attempts_unavailable",
                    rule_id=str(rule.pk),
                    error_type=type(exc).__name__,
                )
                return succeeded, failed, len(selected) - index
            payload = build_payload(
                rule, project, source_id, summaries.get(source_id), include_io
            )
            try:
                # The first item without an answer was tried several times, so
                # the ones right after it are tried once.
                delivered = deliver(
                    rule,
                    payload,
                    secret,
                    attempts=1 if unanswered else WEBHOOK_ATTEMPTS,
                )
                unanswered = 0
            except ReceiverUnanswered:
                delivered = False
                unanswered += 1
            if delivered:
                _receipt(rule, source_id, project)
                succeeded.append(source_id)
            else:
                failed += 1
            if unanswered == MAX_UNANSWERED_ITEMS:
                return succeeded, failed, len(selected) - index - 1
        return succeeded, failed, 0
    tags = list((rule.action_config or {}).get("tags") or [])
    for index, trace_id in enumerate(selected):
        if index and time.monotonic() - started > budget_seconds:
            return succeeded, failed, len(selected) - index
        try:
            add_trace_tags(project, trace_id, tags)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            logger.warning(
                "automation_add_tags_failed",
                rule_id=str(rule.pk),
                error_type=type(exc).__name__,
            )
            continue
        _receipt(rule, trace_id, project)
        succeeded.append(trace_id)
    return succeeded, failed, 0


def _receipt(rule, source_id, project):
    from model_hub.services.automation_destinations import record_receipts

    record_receipts(rule, [source_id], project.pk)
