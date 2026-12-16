"""Write services for human spot-check quality reviews on harness scenarios."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import transaction
from django.utils import timezone

from simulate.models.harness_named_suites import MAX_SCENARIO_KEY_LENGTH
from simulate.models.harness_quality_review import (
    MAX_BULK_QUALITY_REVIEW_KEYS,
    MAX_QUALITY_REVIEW_NOTE_LENGTH,
    HarnessScenarioQualityReview,
    QualityReviewStatus,
)
from simulate.models.hosted_harness import HostedHarnessJob
from simulate.selectors.harness_named_suites import current_scenario_revisions
from simulate.selectors.harness_quality_review import (
    ScenarioQualityReviewItem,
    serialize_quality_review,
)
from simulate.services.harness_scenario_tags import (
    hold_environment,
    require_known_scenarios,
)
from simulate.services.hosted_harness import HostedHarnessError


def _invalid(message: str) -> HostedHarnessError:
    return HostedHarnessError("quality_review_invalid", message, status_code=400)


def _validate_status(status: str) -> str:
    if status not in QualityReviewStatus.values:
        raise _invalid(f"Unsupported quality review status: {status}")
    return status


def _clean_note(note: str) -> str:
    cleaned = str(note or "").strip()
    if len(cleaned) > MAX_QUALITY_REVIEW_NOTE_LENGTH:
        raise _invalid(
            f"Review note can be at most {MAX_QUALITY_REVIEW_NOTE_LENGTH} characters"
        )
    return cleaned


def set_quality_review(
    *,
    environment: HostedHarnessJob,
    scenario_key: str,
    status: str,
    note: str | None = None,
    user: Any = None,
) -> ScenarioQualityReviewItem:
    """Record or update one scenario's human quality review status."""
    cleaned_key = str(scenario_key or "").strip()
    if not cleaned_key or len(cleaned_key) > MAX_SCENARIO_KEY_LENGTH:
        raise _invalid("Invalid scenario key")
    validated_status = _validate_status(status)
    cleaned_note = _clean_note(note) if note is not None else None
    require_known_scenarios(environment, [cleaned_key])

    is_unreviewed = validated_status == QualityReviewStatus.UNREVIEWED
    # shortcut: hash published revision before locking the environment to avoid holding row locks during hashing.
    revisions = (
        {}
        if is_unreviewed
        else current_scenario_revisions(
            environment=environment,
            scenario_keys=[cleaned_key],
        )
    )
    snapshot = revisions.get(cleaned_key)
    now = timezone.now()

    defaults: dict[str, Any] = {
        "organization_id": environment.organization_id,
        "workspace_id": environment.workspace_id,
        "status": validated_status,
        "reviewed_digest": (
            ""
            if is_unreviewed
            else (snapshot["digest"] if snapshot is not None else "")
        ),
        "reviewed_by": None if is_unreviewed else user,
        "reviewed_at": None if is_unreviewed else now,
    }
    if cleaned_note is not None:
        defaults["note"] = cleaned_note

    with transaction.atomic():
        hold_environment(environment)
        review, _ = HarnessScenarioQualityReview.no_workspace_objects.update_or_create(
            environment=environment,
            scenario_key=cleaned_key,
            defaults=defaults,
        )

    return ScenarioQualityReviewItem(
        scenario_key=cleaned_key,
        quality_review=serialize_quality_review(
            review=review,
            current_snapshot=snapshot,
        ),
    )


def bulk_set_quality_review(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
    status: str,
    note: str | None = None,
    user: Any = None,
) -> list[ScenarioQualityReviewItem]:
    """Record or update quality review status for up to 50 scenarios in one call."""
    cleaned_keys: list[str] = []
    seen: set[str] = set()
    for raw_key in scenario_keys:
        key = str(raw_key or "").strip()
        if not key or key in seen:
            continue
        if len(key) > MAX_SCENARIO_KEY_LENGTH:
            raise _invalid(
                f"A scenario key can be at most {MAX_SCENARIO_KEY_LENGTH} characters"
            )
        seen.add(key)
        cleaned_keys.append(key)

    if not cleaned_keys:
        raise _invalid("Pick at least one scenario")
    if len(cleaned_keys) > MAX_BULK_QUALITY_REVIEW_KEYS:
        raise _invalid(
            f"Review at most {MAX_BULK_QUALITY_REVIEW_KEYS} scenarios in one request"
        )

    validated_status = _validate_status(status)
    cleaned_note = _clean_note(note) if note is not None else None
    require_known_scenarios(environment, cleaned_keys)

    is_unreviewed = validated_status == QualityReviewStatus.UNREVIEWED
    # shortcut: hash published revisions before locking the environment to avoid holding row locks during hashing.
    revisions = (
        {}
        if is_unreviewed
        else current_scenario_revisions(
            environment=environment,
            scenario_keys=cleaned_keys,
        )
    )
    now = timezone.now()

    with transaction.atomic():
        hold_environment(environment)
        existing = {
            review.scenario_key: review
            for review in HarnessScenarioQualityReview.no_workspace_objects.filter(
                environment=environment,
                scenario_key__in=cleaned_keys,
            )
        }
        to_update: list[HarnessScenarioQualityReview] = []
        to_create: list[HarnessScenarioQualityReview] = []
        resolved: dict[str, HarnessScenarioQualityReview] = {}

        for key in cleaned_keys:
            snapshot = revisions.get(key)
            digest = (
                ""
                if is_unreviewed
                else (snapshot["digest"] if snapshot is not None else "")
            )
            reviewer = None if is_unreviewed else user
            reviewed_at = None if is_unreviewed else now
            if key in existing:
                review = existing[key]
                review.status = validated_status
                if cleaned_note is not None:
                    review.note = cleaned_note
                review.reviewed_digest = digest
                review.reviewed_by = reviewer
                review.reviewed_at = reviewed_at
                review.updated_at = now
                to_update.append(review)
                resolved[key] = review
            else:
                review = HarnessScenarioQualityReview(
                    organization_id=environment.organization_id,
                    workspace_id=environment.workspace_id,
                    environment=environment,
                    scenario_key=key,
                    status=validated_status,
                    note=cleaned_note if cleaned_note is not None else "",
                    reviewed_digest=digest,
                    reviewed_by=reviewer,
                    reviewed_at=reviewed_at,
                )
                to_create.append(review)
                resolved[key] = review

        if to_update:
            update_fields = [
                "status",
                "reviewed_digest",
                "reviewed_by",
                "reviewed_at",
                "updated_at",
            ]
            if cleaned_note is not None:
                update_fields.append("note")
            HarnessScenarioQualityReview.no_workspace_objects.bulk_update(
                to_update,
                update_fields,
            )
        if to_create:
            HarnessScenarioQualityReview.no_workspace_objects.bulk_create(to_create)

    return [
        ScenarioQualityReviewItem(
            scenario_key=key,
            quality_review=serialize_quality_review(
                review=resolved[key],
                current_snapshot=revisions.get(key),
            ),
        )
        for key in cleaned_keys
    ]
