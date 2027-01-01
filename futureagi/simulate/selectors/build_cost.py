"""What building an environment costs a workspace, read from its own past builds."""

from __future__ import annotations

import logging
from collections import defaultdict
from decimal import Decimal
from typing import Any
from uuid import UUID

from simulate.models import (
    HarnessAuthoringKey,
    HarnessAuthoringRequest,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.services.harness_usage import authoring_is_uncharged, shown_credits
from simulate.services.run_limit_unit import shown_credit_places

logger = logging.getLogger(__name__)

MAX_BASIS_BUILDS = 5
_CANDIDATE_BUILDS = 20
_BATCH_SIZE = MAX_BASIS_BUILDS
# Authoring records count AI credits of $0.01.
_AI_CREDIT_USD = Decimal("0.01")


def build_estimate_unavailable(reason: str) -> dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "low": None,
        "high": None,
        "basis_builds": 0,
    }


def _credits(report: dict[str, Any] | None) -> Decimal:
    records = (report or {}).get("records") or ()
    return sum(
        (
            Decimal(str(item.get("credits") or 0))
            for item in records
            if isinstance(item, dict)
        ),
        Decimal(0),
    )


def _shown_nonzero(usd: Decimal) -> float:
    """Format a positive build cost at the caller's precision, floored to one
    display step ($0.01 for $1 credits) so a real charged build never shows 0.00."""
    shown = shown_credits(usd)
    if shown <= 0:
        shown = Decimal(1).scaleb(-shown_credit_places())
    return float(shown)


def _batch_build_usd(batch_ids: list[UUID]) -> list[Decimal]:
    credits: dict[UUID, Decimal] = defaultdict(Decimal)
    unpriced: set[UUID] = set()
    # Chat about an environment has keys of its own ("lease:") and is no part of
    # the build.
    keys = {
        key.id: key
        for key in HarnessAuthoringKey.no_workspace_objects.filter(
            job_id__in=batch_ids, scope__startswith="attempt:"
        )
        .select_related("attempt")
        .only(
            "id",
            "job_id",
            "attempt_id",
            "billable",
            "attempt__failure_attribution",
            "attempt__terminal_failure",
        )
    }
    if keys:
        for key_id, report in HarnessAuthoringRequest.no_workspace_objects.filter(
            key_id__in=keys
        ).values_list("key_id", "report"):
            key = keys[key_id]
            if not key.billable or (
                key.attempt is not None and authoring_is_uncharged(key.attempt)
            ):
                # Free, so a price still missing from it says nothing about the build.
                continue
            if report is None:
                unpriced.add(key.job_id)
            else:
                credits[key.job_id] += _credits(report)
    # An attempt the gateway did not meter is billed from its own report.
    metered = {key.attempt_id for key in keys.values() if key.attempt_id is not None}
    for attempt in (
        HostedHarnessAttempt.no_workspace_objects.filter(
            job_id__in=batch_ids, authoring_usage_report__isnull=False
        )
        .exclude(id__in=metered)
        .only(
            "id",
            "job_id",
            "failure_attribution",
            "terminal_failure",
            "authoring_usage_report",
        )
    ):
        if not authoring_is_uncharged(attempt):
            credits[attempt.job_id] += _credits(attempt.authoring_usage_report)
    # A build with no charge was not authored here, for example an upload.
    return [
        credits[build_id] * _AI_CREDIT_USD
        for build_id in batch_ids
        if build_id not in unpriced and credits[build_id] > 0
    ]


def _recent_build_usd(organization_id: UUID, workspace_id: UUID) -> list[Decimal]:
    """The AI cost of the workspace's latest charged builds, newest first."""
    build_ids = list(
        HostedHarnessJob.no_workspace_objects.filter(
            organization_id=organization_id,
            workspace_id=workspace_id,
            # A job with an environment runs one; a job without builds one.
            environment__isnull=True,
            fix_run__isnull=True,
            state=HostedHarnessJob.State.COMPLETED,
            terminal_at__isnull=False,
        )
        .order_by("-terminal_at")
        .values_list("id", flat=True)[:_CANDIDATE_BUILDS]
    )
    if not build_ids:
        return []
    # Walk newest-first in small batches and stop once five priced builds are
    # found, avoiding loading request reports for older builds that will never
    # be used.
    costs: list[Decimal] = []
    for offset in range(0, len(build_ids), _BATCH_SIZE):
        costs.extend(_batch_build_usd(build_ids[offset : offset + _BATCH_SIZE]))
        if len(costs) >= MAX_BASIS_BUILDS:
            return costs[:MAX_BASIS_BUILDS]
    return costs


def estimate_build(organization_id: UUID, workspace_id: UUID) -> dict[str, Any]:
    """The range the workspace's last builds cost, or why there is none. The caller has
    checked that billing is on. Never raises: the policy it is answered with matters
    more."""
    try:
        costs = _recent_build_usd(organization_id, workspace_id)
        if not costs:
            return build_estimate_unavailable("no_history")
        return {
            "available": True,
            "reason": None,
            "low": _shown_nonzero(min(costs)),
            "high": _shown_nonzero(max(costs)),
            "basis_builds": len(costs),
        }
    except Exception:
        logger.exception("build_estimate_failed workspace_id=%s", workspace_id)
        return build_estimate_unavailable("unavailable")
