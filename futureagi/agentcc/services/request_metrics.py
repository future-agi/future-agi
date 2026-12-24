"""Request totals for gateway requests whose log is not stored.

With Gateway log storage off, ingestion stores no request-log row. The
requests are still added to per-minute counters here, so the analytics
overview and usage charts keep counting them. Only counters are kept: model,
provider, key, tokens, cost, latency and error and cache-hit counts.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC
from decimal import Decimal
from typing import Any

import structlog
from django.core.cache import cache
from django.db import connection, transaction
from django.utils import timezone

from agentcc.models.request_metric_bucket import AgentccRequestMetricBucket
from agentcc.services.cost_pricing import COST_SOURCE_UNPRICED

logger = structlog.get_logger(__name__)

# How long a counted request id is remembered. The gateway resends a batch
# whose response it did not get in time; a request seen again inside this
# window is not counted twice.
SEEN_REQUEST_TTL_SECONDS = 24 * 60 * 60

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


def _claim(org_id, request_id: str, claim: str) -> bool:
    """Whether the request is this claim's to count. Raises when the cache does not
    answer; asking again gives the same answer, also after a lost one."""
    key = f"agentcc:unstored-request:{org_id}:{request_id}"
    return (
        cache.add(key, claim, timeout=SEEN_REQUEST_TTL_SECONDS)
        or cache.get(key) == claim
    )


def claimed(org_id, request_ids, claim: str) -> list[str]:
    """Those of ``request_ids`` that are this claim's to count."""
    return [
        request_id for request_id in request_ids if _claim(org_id, request_id, claim)
    ]


def request_id_of(entry) -> str:
    return str(entry.get("request_id") or "").strip()


def first_sighting(org, entries, claim: str):
    """The entries not counted before, by request id, and those of which that is
    not known, because the cache could not be reached.

    A request id is claimed with an atomic cache add, so the same request in a
    resent batch is dropped. An entry without a request id is always new.
    """
    new, unknown, seen = [], [], set()
    for entry in entries:
        request_id = request_id_of(entry)
        if not request_id:
            new.append(entry)
            continue
        if request_id in seen:
            continue
        seen.add(request_id)
        # Once the cache is silent, the rest is not asked for: waiting for each
        # would make the answer so late that the gateway sends the batch again.
        if not unknown:
            try:
                if _claim(org.id, request_id, claim):
                    new.append(entry)
                continue
            except Exception:  # noqa: BLE001 - whatever it is, the request was made
                logger.warning(
                    "unstored_request_dedupe_unavailable",
                    org_id=str(org.id),
                    exc_info=True,
                )
        unknown.append(entry)
    return new, unknown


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
    if cost != 0:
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
            row["request_count"] += 1
            row["unpriced_request_count"] += int(_is_unpriced_entry(entry, cost_val))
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
            row["latency_ms_sum"] += _int(entry.get("latency_ms"))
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
