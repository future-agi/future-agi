"""Which stored gateway requests are a use: the rule of the ordinary count, for rows.

``log_ingestion._meter_requests`` counts a request when its log entry comes in. Staff can
count a month again from the stored rows. Both use the lists here, and
``tests/test_metered_requests.py`` sends every kind of request through both.

A row does not tell everything the entry told, so a second count can still differ:

* An organization without log storage has no rows (``requests_without_a_row``).
* Rows from before the column ``error_code`` was added do not say that usage had reached
  a limit (``maybe_refused``).
* A call of the platform that waited for credit and was sent again is one use, but its
  rows look like those of a customer with the same tag, and all of them are counted.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, NamedTuple

from django.db.models import Count, Q, QuerySet, Sum, TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Lower, NullIf, Trim, TruncMonth

from agentcc.services.key_metadata import (
    KEY_BILLING_METADATA,
    PLATFORM_FUNDED_BILLING,
    RL_SESSION_METERING_PURPOSE,
)

# The codes the gateway refuses a request with when the plan's own request
# allowance is used up or a usage budget has paused requests
# (plugins/quota/quota.go). It checks both before it calls a provider.
USAGE_REFUSAL_CODES = frozenset({"quota_exceeded", "usage_paused"})

# How the gateway and its older versions name an answer from the cache. Only the
# semantic ones are counted as cache hits; the others are requests.
SEMANTIC_HITS = ("hit_semantic", "semantic", "l2", "vector", "semantic_vector")
CONDITIONAL_HITS = ("hit_conditional", "conditional", "304")
EXACT_HITS = ("hit_exact", "exact", "l1", "prompt", "provider_prompt")
CACHE_MISS = "miss"

KEY_BILLING_LOG_METADATA = f"key_{KEY_BILLING_METADATA}"
# Marks a row that holds only a cost that came before its request.
COST_CAME_FIRST = "cost_came_first"


class MonthOfRequests(NamedTuple):
    organization_id: Any
    month: str  # "2026-12"
    requests: int
    semantic_hits: int


def counted_by_month(rows: QuerySet) -> Iterator[MonthOfRequests]:
    """The uses among ``rows``, request log rows of any organizations, by UTC month. A
    month that has rows and no use comes with zeros, so an older count does not stay."""
    empty = Value("", output_field=TextField())
    status = Lower(Trim(Coalesce(KeyTextTransform("cache_status", "metadata"), empty)))
    kind = Lower(
        Trim(
            Coalesce(
                NullIf(KeyTextTransform("cache_type", "metadata"), empty),
                KeyTextTransform("cache_tier", "metadata"),
                empty,
            )
        )
    )
    named = (*SEMANTIC_HITS, *CONDITIONAL_HITS, *EXACT_HITS, CACHE_MISS)
    semantic = Q(cache_named__in=SEMANTIC_HITS) | (
        ~Q(cache_named__in=named)
        & Q(cache_hit=True, cache_kind__in=SEMANTIC_HITS)
        & ~Q(status_code=304)
    )
    refused = Q(error_code__in=USAGE_REFUSAL_CODES, error_source="gateway") & ~Q(
        error_category="provider"
    )
    use = ~_not_metered()
    months = (
        rows.order_by()
        .annotate(
            month=TruncMonth("created_at", tzinfo=UTC),
            cache_named=status,
            cache_kind=kind,
        )
        .values("organization_id", "month")
        .annotate(
            requests=Count("id", filter=use & ~semantic & ~refused),
            semantic_hits=Count("id", filter=use & semantic),
        )
        .order_by("month")
    )
    for row in months.iterator():
        yield MonthOfRequests(
            row["organization_id"],
            row["month"].strftime("%Y-%m"),
            row["requests"],
            row["semantic_hits"],
        )


def _not_metered() -> Q:
    """Rows of the platform's own traffic, and rows that are no request."""
    from agentcc.models import AgentccAPIKey
    from simulate.models import RlSession

    # Also of keys that were deleted since.
    keys = AgentccAPIKey._base_manager.exclude(gateway_key_id="")
    episode_keys = RlSession._base_manager.exclude(metering_gateway_key_id="")
    return (
        Q(api_key_id__in=keys.filter(is_platform_key=True).values("gateway_key_id"))
        | Q(
            api_key_id__in=keys.filter(
                metadata__purpose=RL_SESSION_METERING_PURPOSE,
                gateway_key_id__in=episode_keys.values("metering_gateway_key_id"),
            ).values("gateway_key_id")
        )
        | Q(metadata__contains={KEY_BILLING_LOG_METADATA: PLATFORM_FUNDED_BILLING})
        | Q(metadata__contains={COST_CAME_FIRST: True})
        # A refused tool call stands in the log without having been a request.
        | Q(provider="mcp", metadata__has_key="mcp_tool_call_id")
    )


def maybe_refused(rows: QuerySet) -> int:
    """How many of ``rows`` were answered 429 without a stored reason. Usage could have
    reached a limit then, and the ordinary count leaves such a request out."""
    return rows.filter(
        status_code=429, error_code__isnull=True, error_source__isnull=True
    ).count()


def requests_without_a_row(organization_id: Any, start: datetime, end: datetime) -> int:
    """How many requests were counted from ``start`` until ``end`` while the
    organization's log storage was off."""
    from agentcc.models import AgentccRequestMetricBucket

    return (
        AgentccRequestMetricBucket.no_workspace_objects.filter(
            organization_id=organization_id,
            bucket_start__gte=start,
            bucket_start__lt=end,
        ).aggregate(total=Sum("request_count"))["total"]
        or 0
    )
