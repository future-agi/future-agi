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

logger = logging.getLogger(__name__)

MAX_BASIS_BUILDS = 5
_CANDIDATE_BUILDS = 20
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
    credits: dict[UUID, Decimal] = defaultdict(Decimal)
    unpriced: set[UUID] = set()
    # Chat about an environment has keys of its own ("lease:") and is no part of
    # the build.
    keys = {
        key.id: key
        for key in HarnessAuthoringKey.no_workspace_objects.filter(
            job_id__in=build_ids, scope__startswith="attempt:"
        ).select_related("attempt")
    }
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
    for attempt in HostedHarnessAttempt.no_workspace_objects.filter(
        job_id__in=build_ids, authoring_usage_report__isnull=False
    ).exclude(id__in=metered):
        if not authoring_is_uncharged(attempt):
            credits[attempt.job_id] += _credits(attempt.authoring_usage_report)
    # A build with no charge was not authored here, for example an upload.
    return [
        credits[build_id] * _AI_CREDIT_USD
        for build_id in build_ids
        if build_id not in unpriced and credits[build_id] > 0
    ][:MAX_BASIS_BUILDS]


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
            "low": float(shown_credits(min(costs))),
            "high": float(shown_credits(max(costs))),
            "basis_builds": len(costs),
        }
    except Exception:
        logger.exception("build_estimate_failed workspace_id=%s", workspace_id)
        return build_estimate_unavailable("unavailable")
