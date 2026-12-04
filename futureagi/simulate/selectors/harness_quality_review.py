"""Read-only selectors for human spot-check quality reviews on harness scenarios."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, TypedDict, TypeVar

from django.db.models import Count, QuerySet

from simulate.models.harness_quality_review import (
    HarnessScenarioQualityReview,
    QualityReviewStatus,
)
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario
from simulate.selectors.harness_named_suites import (
    ScenarioRevisionSnapshot,
    latest_scenario_digests,
)
from simulate.selectors.harness_scenario_batches import ActorRef, actor_ref

if TYPE_CHECKING:
    from simulate.services.harness_scenarios import ScenarioRows

_Rows = TypeVar("_Rows", "QuerySet[HostedHarnessScenario]", "ScenarioRows")


class QualityReviewView(TypedDict):
    status: str
    note: str
    reviewed_by: ActorRef | None
    reviewed_at: str | None
    stale: bool


class ScenarioQualityReviewItem(TypedDict):
    scenario_key: str
    quality_review: QualityReviewView


class QualityReviewCounts(TypedDict):
    total: int
    unreviewed: int
    looks_good: int
    flagged: int
    set_aside: int
    stale: int


def _is_stale(
    status: str,
    reviewed_digest: str,
    current_digest: str | None,
) -> bool:
    if status == QualityReviewStatus.UNREVIEWED:
        return False
    if not current_digest:
        return False
    if not reviewed_digest:
        return True
    return reviewed_digest != current_digest


def serialize_quality_review(
    *,
    review: HarnessScenarioQualityReview,
    current_snapshot: ScenarioRevisionSnapshot | None = None,
    current_digest: str | None = None,
) -> QualityReviewView:
    resolved_digest = (
        current_digest
        if current_digest is not None
        else (current_snapshot["digest"] if current_snapshot is not None else None)
    )
    return QualityReviewView(
        status=review.status,
        note=review.note,
        reviewed_by=actor_ref(review.reviewed_by),
        reviewed_at=review.reviewed_at.isoformat() if review.reviewed_at else None,
        stale=_is_stale(review.status, review.reviewed_digest, resolved_digest),
    )


def page_quality_reviews(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
) -> list[HarnessScenarioQualityReview]:
    """Persisted quality review rows for the requested scenario keys."""
    wanted = list(dict.fromkeys(str(key) for key in scenario_keys if key))
    if not wanted:
        return []
    return list(
        HarnessScenarioQualityReview.no_workspace_objects.filter(
            environment=environment,
            deleted=False,
            scenario_key__in=wanted,
        ).select_related("reviewed_by")
    )


def serialize_quality_reviews_by_scenario(
    *,
    reviews: Iterable[HarnessScenarioQualityReview],
    current_digests: Mapping[str, str],
) -> dict[str, QualityReviewView]:
    return {
        review.scenario_key: serialize_quality_review(
            review=review,
            current_digest=current_digests.get(review.scenario_key),
        )
        for review in reviews
    }


def quality_reviews_by_scenario(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
    current_revisions: Mapping[str, ScenarioRevisionSnapshot] | None = None,
    current_digests: Mapping[str, str] | None = None,
) -> dict[str, QualityReviewView]:
    """Persisted quality reviews for each requested scenario key, with staleness."""
    reviews = page_quality_reviews(
        environment=environment,
        scenario_keys=scenario_keys,
    )
    if not reviews:
        return {}

    reviewed_keys = [
        review.scenario_key
        for review in reviews
        if review.status != QualityReviewStatus.UNREVIEWED
    ]
    if current_digests is not None:
        digests = current_digests
    elif current_revisions is not None:
        digests = {
            key: snapshot["digest"] for key, snapshot in current_revisions.items()
        }
    else:
        digests = latest_scenario_digests(
            environment=environment,
            scenario_keys=reviewed_keys,
        )

    return serialize_quality_reviews_by_scenario(
        reviews=reviews,
        current_digests=digests,
    )


def quality_review_counts(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
) -> QualityReviewCounts:
    """Environment-wide quality review counts across all filtered scenario keys."""
    wanted = list(dict.fromkeys(str(key) for key in scenario_keys if key))
    total = len(wanted)
    if total == 0:
        return QualityReviewCounts(
            total=0,
            unreviewed=0,
            looks_good=0,
            flagged=0,
            set_aside=0,
            stale=0,
        )

    status_totals = {
        row["status"]: row["count"]
        for row in HarnessScenarioQualityReview.no_workspace_objects.filter(
            environment=environment,
            scenario_key__in=wanted,
        )
        .values("status")
        .annotate(count=Count("id"))
    }
    looks_good = status_totals.get(QualityReviewStatus.LOOKS_GOOD, 0)
    flagged = status_totals.get(QualityReviewStatus.FLAGGED, 0)
    set_aside = status_totals.get(QualityReviewStatus.SET_ASIDE, 0)
    unreviewed = max(0, total - looks_good - flagged - set_aside)

    stale_count = 0
    if looks_good + flagged + set_aside > 0:
        reviewed_rows = list(
            HarnessScenarioQualityReview.no_workspace_objects.filter(
                environment=environment,
                scenario_key__in=wanted,
            )
            .exclude(status=QualityReviewStatus.UNREVIEWED)
            .values_list("scenario_key", "status", "reviewed_digest")
        )
        digests = latest_scenario_digests(
            environment=environment,
            scenario_keys=[key for key, _, _ in reviewed_rows],
        )
        stale_count = sum(
            1
            for key, status_value, digest in reviewed_rows
            if _is_stale(status_value, digest, digests.get(key))
        )

    return QualityReviewCounts(
        total=total,
        unreviewed=unreviewed,
        looks_good=looks_good,
        flagged=flagged,
        set_aside=set_aside,
        stale=stale_count,
    )


def filter_by_quality_review(
    *,
    environment: HostedHarnessJob,
    rows: _Rows,
    statuses: Iterable[str],
) -> _Rows:
    """Filter scenario rows by quality review status; ``unreviewed`` includes unstored rows."""
    from simulate.services.harness_scenarios import ScenarioRows

    raw_values = [str(value).strip() for value in statuses if str(value or "").strip()]
    if not raw_values:
        return rows

    valid_statuses = {
        value for value in raw_values if value in QualityReviewStatus.values
    }
    if not valid_statuses:
        return ScenarioRows(()) if isinstance(rows, ScenarioRows) else rows.none()

    if QualityReviewStatus.UNREVIEWED in valid_statuses:
        excluded_keys = set(
            HarnessScenarioQualityReview.no_workspace_objects.filter(
                environment=environment
            )
            .exclude(status__in=valid_statuses)
            .values_list("scenario_key", flat=True)
        )
        if not excluded_keys:
            return rows
        if isinstance(rows, ScenarioRows):
            return ScenarioRows(
                row for row in rows if row.scenario_key not in excluded_keys
            )
        return rows.exclude(scenario_key__in=excluded_keys)

    matching_keys = set(
        HarnessScenarioQualityReview.no_workspace_objects.filter(
            environment=environment,
            status__in=valid_statuses,
        ).values_list("scenario_key", flat=True)
    )
    if not matching_keys:
        return ScenarioRows(()) if isinstance(rows, ScenarioRows) else rows.none()
    if isinstance(rows, ScenarioRows):
        return ScenarioRows(row for row in rows if row.scenario_key in matching_keys)
    return rows.filter(scenario_key__in=matching_keys)
