"""The providers that failed a request before another one answered it.

A log row names the provider that answered. The ones tried before it are in the
request's attempts (AgentccRequestAttempt).
"""

from datetime import datetime, timedelta
from typing import Any

from django.db.models import (
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Sum,
)

from accounts.models import Organization
from agentcc.models import AgentccRequestAttempt, AgentccRequestLog
from agentcc.services.provider_label import MANAGED

_FAILED_OUTCOMES = (
    AgentccRequestAttempt.Outcome.ERROR,
    AgentccRequestAttempt.Outcome.TIMEOUT,
    AgentccRequestAttempt.Outcome.CIRCUIT_OPEN,
    AgentccRequestAttempt.Outcome.HOLLOW,
)
# An attempt is stored after its request started. The two times come from two
# machines, whose clocks may differ.
_CLOCK_DIFFERENCE = timedelta(hours=1)


def failed_provider_matches(
    text: str, organization: Organization | None, since: datetime | None
) -> Q:
    """Requests with a failed attempt at a provider whose name holds ``text``.

    Only rows of more than one attempt are looked up: a request with one names
    that provider itself. ``organization`` and ``since``, the start of the
    searched time, keep the database from reading other attempts.
    """
    attempts = AgentccRequestAttempt.objects.filter(
        organization=organization,
        request_id=OuterRef("request_id"),
        outcome__in=_FAILED_OUTCOMES,
        provider__icontains=text,
    )
    if since and since.year > datetime.min.year:  # year 1 has no hour before it
        attempts = attempts.filter(created_at__gte=since - _CLOCK_DIFFERENCE)
    return Q(attempt_count__gt=1) & Q(Exists(attempts))


def failures_saved_by_another_provider(
    logs: QuerySet[AgentccRequestLog], recent: datetime
) -> list[dict[str, Any]]:
    """The requests of ``logs`` that failed at a provider and went on to another.

    One row per provider and workspace. A request counts once for a provider,
    however often it was tried there; ``recent_calls`` are those since
    ``recent``. A try on Future AGI credits says nothing about the
    organization's own provider, and one of the same name on credits is another
    provider: a failure that it saved counts. Nor does a call that the gateway
    refused because all places of the provider were taken: it records that one as
    a 5xx of its own.
    """
    rows = (
        AgentccRequestAttempt.objects.filter(
            request_log__in=logs.filter(attempt_count__gt=1),
            outcome__in=_FAILED_OUTCOMES,
        )
        .exclude(credential_type=MANAGED)
        .exclude(error_origin="gateway", error_class="upstream_5xx")
        .exclude(
            Q(provider=F("request_log__provider"))
            & ~Q(request_log__billing_mode=MANAGED)
        )
        .values("provider", workspace_id=F("request_log__workspace_id"))
        .annotate(
            request_count=Count("request_log_id", distinct=True),
            recent_calls=Count(
                "request_log_id",
                distinct=True,
                filter=Q(request_log__started_at__gte=recent),
            ),
            latency_sum=Sum("latency_ms"),
            latency_count=Count("latency_ms"),
        )
    )
    return [
        {
            **row,
            "error_count": row["request_count"],
            "recent_failures": row["recent_calls"],
        }
        for row in rows
    ]


def with_failed_attempts(
    logs: QuerySet[AgentccRequestLog],
) -> QuerySet[AgentccRequestLog]:
    """``logs`` read with what failed_attempts() needs, in one query per chunk."""
    return logs.prefetch_related(
        Prefetch(
            "attempts",
            queryset=AgentccRequestAttempt.objects.filter(
                outcome__in=_FAILED_OUTCOMES
            ).order_by("index"),
            to_attr="failed_attempt_rows",
        )
    )


def failed_attempts(log: Any) -> list[dict[str, Any]]:
    """The failed attempts of a log read through with_failed_attempts()."""
    return [
        {
            "provider": attempt.provider,
            "model": attempt.model,
            "status_code": attempt.status_code,
            "error_class": attempt.error_class,
        }
        for attempt in log.failed_attempt_rows
    ]


def failed_attempts_text(log: Any) -> str:
    """The same on one line: ``provider/model (error class)``, in order."""
    return "; ".join(
        f"{a['provider']}/{a['model']} ({a['error_class'] or a['status_code'] or 'error'})"
        for a in failed_attempts(log)
    )
