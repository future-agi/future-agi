"""Request totals for gateway requests whose log is not stored.

With Gateway log storage off, ingestion stores no request-log row. The
requests are still added to per-minute counters here, so the analytics
overview and usage charts keep counting them. Only counters are kept: model,
provider, key, tokens, cost, latency and error and cache-hit counts.
"""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from datetime import UTC, timedelta
from decimal import Decimal
from typing import Any

import structlog
from django.db import connection, transaction
from django.utils import timezone

from agentcc.models.counted_request import AgentccCountedRequest
from agentcc.models.request_metric_bucket import AgentccRequestMetricBucket
from agentcc.services.cost_pricing import COST_SOURCE_UNPRICED, waits_for_cost

logger = structlog.get_logger(__name__)

# How long a counted request is remembered. The gateway resends a batch whose
# response it did not get in time; a request seen again inside this window is not
# counted twice.
SEEN_REQUEST_TTL = timedelta(days=1)
TIDY_EVERY_SECONDS = 5
TIDY_AT_MOST = 10_000
_tidied = {"at": float("-inf")}  # in this process

_COUNTERS = (
    "request_count",
    "unpriced_request_count",
    "error_count",
    "cache_hit_count",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost",
    "latency_ms_sum",
)


def settles_request(entry) -> bool:
    """Whether an entry is the late usage and cost of a request logged before.

    It has that request's ID, and is not one more request.
    """
    return isinstance(entry, dict) and entry.get("settles_request") is True


def request_id_of(entry) -> str:
    return str(entry.get("request_id") or "").strip()


def _counted_request_id(org_id, request_id: str, late_cost: bool) -> uuid.UUID:
    # ascii(): a request id may hold characters that no text encoding takes. It
    # ends with a quote, so no request id reads like the late cost of another.
    name = ascii(request_id) + (":late-cost" if late_cost else "")
    return uuid.uuid5(uuid.UUID(str(org_id)), name)


def first_sighting(org, entries):
    """The entries not counted before, by request id.

    The first insert of a request takes it, so the same request in a resent batch
    is dropped, also when both come at the same moment. This is remembered in the
    database: Redis can come back from an outage without its data, and its outage
    is what makes the gateway resend. When the database does not answer, nothing
    is counted and the gateway resends the batch. An entry without a request id
    is always new. The late cost of a request is remembered apart from it.
    """
    by_id: dict[uuid.UUID, dict[str, Any]] = {}
    without_id = []
    for entry in entries:
        request_id = request_id_of(entry)
        if request_id:
            late_cost = settles_request(entry)
            by_id.setdefault(_counted_request_id(org.id, request_id, late_cost), entry)
        else:
            without_id.append(entry)
    taken = _take(list(by_id))
    return without_id + [entry for key, entry in by_id.items() if key in taken]


def _take(ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Those of ``ids`` that nobody took before."""
    if not ids:
        return set()
    table = AgentccCountedRequest._meta.db_table
    now = timezone.now()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} (id, counted_at) SELECT unnest(%s::uuid[]), %s "  # noqa: S608 - the table name is an internal constant
            "ON CONFLICT (id) DO NOTHING RETURNING id",
            # In one order, so that two batches never wait for each other.
            [sorted(ids), now],
        )
        taken = {row[0] for row in cursor.fetchall()}
    _forget_old(now)
    return taken


def _forget_old(now) -> None:
    """Remove requests that are remembered long enough, every few seconds in each
    process, so the table stays small without a job of its own; never raises."""
    if time.monotonic() - _tidied["at"] < TIDY_EVERY_SECONDS:
        return
    _tidied["at"] = time.monotonic()
    try:
        with transaction.atomic():
            old = (
                AgentccCountedRequest.objects.select_for_update(skip_locked=True)
                .filter(counted_at__lt=now - SEEN_REQUEST_TTL)
                .order_by("counted_at")
                .values_list("pk", flat=True)[:TIDY_AT_MOST]
            )
            AgentccCountedRequest.objects.filter(pk__in=list(old)).delete()
    except Exception:  # noqa: BLE001 - tidying up must not break log ingestion
        logger.warning("counted_requests_not_tidied", exc_info=True)


def _int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _bucket_key(entry, parse_datetime, key_id):
    started = parse_datetime(entry.get("timestamp") or entry.get("started_at"))
    if started is None:
        started = timezone.now()
    elif started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    bucket = started.astimezone(UTC).replace(second=0, microsecond=0)
    return (
        bucket,
        str(key_id or "")[:255],
        str(entry.get("model") or "")[:255],
        str(entry.get("provider") or "")[:255],
    )


def _is_unpriced_entry(entry: dict[str, Any], cost: Decimal) -> bool:
    if cost != 0 or waits_for_cost(entry):
        return False
    raw_meta = entry.get("metadata")
    if not isinstance(raw_meta, dict):
        return False
    return raw_meta.get("cost_source") == COST_SOURCE_UNPRICED


def summarize(entries, *, parse_datetime, compute_cost, key_id_of):
    """Sum entries into per-minute counters keyed by (minute, key, model, provider)."""
    totals: defaultdict[tuple, dict[str, Any]] = defaultdict(
        lambda: dict.fromkeys(_COUNTERS, 0)
    )
    for entry in entries:
        try:
            key = _bucket_key(entry, parse_datetime, key_id_of(entry))
            status_code = _int(entry.get("status_code"))
            cost_val = Decimal(str(compute_cost(entry) or 0))
            row = totals[key]
            late = settles_request(entry)
            # Its request is counted, as unpriced unless it waited for this cost.
            was_unpriced = late and entry.get("settles_pending") is not True
            row["request_count"] += int(not late)
            row["unpriced_request_count"] += int(
                _is_unpriced_entry(entry, cost_val)
            ) - int(was_unpriced)
            row["error_count"] += int(
                (bool(entry.get("is_error", False)) or status_code >= 400)
                and status_code != 499
            )
            row["cache_hit_count"] += int(bool(entry.get("cache_hit", False)))
            row["input_tokens"] += _int(
                entry.get("prompt_tokens") or entry.get("input_tokens")
            )
            row["output_tokens"] += _int(
                entry.get("completion_tokens") or entry.get("output_tokens")
            )
            row["total_tokens"] += _int(entry.get("total_tokens"))
            row["cost"] += cost_val
            row["latency_ms_sum"] += 0 if late else _int(entry.get("latency_ms"))
        except Exception:  # noqa: BLE001 - isolate malformed entries so valid batch items still count
            logger.exception(
                "failed_to_count_unstored_request",
                request_id=str(entry.get("request_id", "")),
            )
    return totals


def add_to_buckets(org, totals):
    """Add summed counters to the organization's buckets in one statement.

    Concurrent ingestion adds to the same row: the upsert increments each
    counter in the database, never reads and writes it back.
    """
    if not totals:
        return
    table = AgentccRequestMetricBucket._meta.db_table
    now = timezone.now()
    columns = (
        "id, created_at, updated_at, deleted, organization_id, bucket_start, "
        "api_key_id, model, provider, " + ", ".join(_COUNTERS)
    )
    rows = []
    params = []
    for (bucket, key_id, model, provider), counters in totals.items():
        rows.append("(" + ", ".join(["%s"] * (9 + len(_COUNTERS))) + ")")
        params.extend(
            [uuid.uuid4(), now, now, False, org.id, bucket, key_id, model, provider]
        )
        params.extend(counters[name] for name in _COUNTERS)
    increments = ", ".join(f"{name} = t.{name} + EXCLUDED.{name}" for name in _COUNTERS)
    sql = (
        f"INSERT INTO {table} AS t ({columns}) VALUES {', '.join(rows)} "  # noqa: S608 - table and counter columns are internal constants
        "ON CONFLICT (organization_id, bucket_start, api_key_id, model, provider) "
        f"DO UPDATE SET {increments}, updated_at = EXCLUDED.updated_at"
    )
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(sql, params)


def record_unstored_requests(org, entries, *, parse_datetime, compute_cost, key_id_of):
    """Count requests the organization does not store; never raises."""
    if not entries:
        return
    try:
        add_to_buckets(
            org,
            summarize(
                entries,
                parse_datetime=parse_datetime,
                compute_cost=compute_cost,
                key_id_of=key_id_of,
            ),
        )
    except Exception:  # noqa: BLE001 - metric aggregation failure must not break log ingestion
        logger.exception(
            "unstored_request_metrics_failed",
            org_id=str(org.id),
            count=len(entries),
        )
