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
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario
from simulate.selectors.harness_named_suites import (
    ScenarioRevisionSnapshot,
    current_scenario_revisions,
    scenario_content_digest,
)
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


def _scenario_row_content(row: HostedHarnessScenario) -> dict[str, Any]:
    """Build a canonical scenario content dict from an indexed HostedHarnessScenario row."""
    from simulate.services.harness_versioning.release_versions import ROW_MEMBER_FIELDS
    from simulate.services.harness_versioning.versions import OPTIONAL_MEMBER_FIELDS

    content: dict[str, Any] = {}
    for field in (*ROW_MEMBER_FIELDS, "sources", "surface_task"):
        value = getattr(row, field, None)
        if field in OPTIONAL_MEMBER_FIELDS and not value:
            continue
        content[field] = value
    return content


def _draft_digests(
    environment: HostedHarnessJob, keys: Iterable[str]
) -> dict[str, str]:
    """Resolve scenario content digests from an open suite draft, when present."""
    from simulate.services.harness_versioning import drafts
    from simulate.services.harness_versioning.versions import _member_content

    wanted = set(keys)
    if not wanted or not drafts.drafts_apply(environment):
        return {}
    head = drafts.environment_head(environment)
    draft = drafts.fresh_draft(head, "suite") if head is not None else None
    if draft is None:
        return {}
    documents = draft.documents or {}
    docs_by_token = {
        drafts.document_token(doc): doc
        for doc in documents.get("scenarios") or []
        if isinstance(doc, dict)
    }
    digests: dict[str, str] = {}
    for pair in documents.get("pairs") or []:
        key = str(pair.get("key") or "")
        if key not in wanted:
            continue
        doc = docs_by_token.get(
            drafts.document_token({"scenario_key": pair.get("doc_key")})
        )
        if doc is not None:
            digests[key] = scenario_content_digest(_member_content(doc))
    return digests


def _resolve_review_digests(
    *,
    environment: HostedHarnessJob,
    scenario_keys: list[str],
    published_revisions: dict[str, ScenarioRevisionSnapshot],
) -> dict[str, str]:
    """Resolve non-empty scenario content digests across published versions, drafts, and indexed rows."""
    digests: dict[str, str] = {
        key: snapshot["digest"]
        for key, snapshot in published_revisions.items()
        if snapshot.get("digest")
    }
    missing = [key for key in scenario_keys if key not in digests]
    if missing:
        digests.update(_draft_digests(environment, missing))
        missing = [key for key in scenario_keys if key not in digests]
    if missing:
        rows = HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, scenario_key__in=missing
        )
        for row in rows:
            digests[row.scenario_key] = scenario_content_digest(
                _scenario_row_content(row)
            )
        missing = [key for key in scenario_keys if key not in digests]
    if missing:
        raise HostedHarnessError(
            "quality_review_digest_unavailable",
            f"Cannot record a quality review without a scenario content digest for {missing[0]}.",
            status_code=409,
        )
    return digests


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
    digests = (
        {}
        if is_unreviewed
        else _resolve_review_digests(
            environment=environment,
            scenario_keys=[cleaned_key],
            published_revisions=revisions,
        )
    )
    snapshot = revisions.get(cleaned_key)
    now = timezone.now()

    defaults: dict[str, Any] = {
        "organization_id": environment.organization_id,
        "workspace_id": environment.workspace_id,
        "status": validated_status,
        "reviewed_digest": "" if is_unreviewed else digests[cleaned_key],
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
    digests = (
        {}
        if is_unreviewed
        else _resolve_review_digests(
            environment=environment,
            scenario_keys=cleaned_keys,
            published_revisions=revisions,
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
            digest = "" if is_unreviewed else digests[key]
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
