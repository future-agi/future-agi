from __future__ import annotations

import re
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from temporalio import activity

from simulate.models import HarnessSourceReview
from simulate.services.harness_storage import remove_private
from tfc.temporal.drop_in import temporal_activity

_STAGING_KEY = re.compile(
    r"environment-source-imports/(?P<org>[^/]+)/(?P<owner>[^/]+)/(?P<digest>[0-9a-f]{64})\.json\Z"
)


@temporal_activity(time_limit=60, max_retries=20, retry_delay=60, queue="default")
def expire_environment_source_import(object_key: str) -> dict[str, bool]:
    match = _STAGING_KEY.fullmatch(object_key)
    if not match:
        raise ValueError("invalid environment source import key")
    reviews = HarnessSourceReview.objects.filter(
        organization_id=match["org"],
        owner_id=UUID(match["owner"]),
        staged_digest=match["digest"],
    )
    with transaction.atomic():
        rows = list(reviews.select_for_update())
        if any(row.expires_at > timezone.now() for row in rows):
            return {"expired": False}
        from simulate.services.harness_source_reviews import _expire

        for row in rows:
            _expire(row)
    remove_private(object_key)
    return {"expired": True}


_GENERATION_RETRIES = 3


@temporal_activity(
    time_limit=14400,
    max_retries=_GENERATION_RETRIES,
    retry_delay=60,
    queue="simulation_runner",
)
def generate_environment_source_scenarios(generation_id: str) -> dict:
    from simulate.services.harness_source_generation import process

    if not activity.in_activity():
        return process(generation_id)
    info = activity.info()
    attempts = (
        info.retry_policy.maximum_attempts
        if info.retry_policy is not None
        else _GENERATION_RETRIES + 1
    )
    return process(
        generation_id, retry_available=attempts == 0 or info.attempt < attempts
    )


def _retry_available() -> bool:
    info = activity.info()
    attempts = (
        info.retry_policy.maximum_attempts
        if info.retry_policy is not None
        else _SOURCE_REVIEW_RETRIES + 1
    )
    return attempts == 0 or info.attempt < attempts


_SOURCE_REVIEW_RETRIES = 3
_SOURCE_REVIEW_LIMIT_SECONDS = 900
# Every attempt of a source review activity, with its retry delays: past this, none is still running.
SOURCE_REVIEW_BUDGET_SECONDS = (_SOURCE_REVIEW_RETRIES + 1) * (
    _SOURCE_REVIEW_LIMIT_SECONDS + 30
)


# One sandbox prepare (create 2 min + exec 4 min + download) with headroom.
@temporal_activity(
    time_limit=_SOURCE_REVIEW_LIMIT_SECONDS,
    max_retries=_SOURCE_REVIEW_RETRIES,
    retry_delay=30,
    queue="simulation_runner",
)
def prepare_environment_source_review(review_id: str) -> None:
    from simulate.services.harness_source_reviews import process_preparation

    if not activity.in_activity():
        return process_preparation(review_id)
    return process_preparation(review_id, retry_available=_retry_available())


@temporal_activity(
    time_limit=_SOURCE_REVIEW_LIMIT_SECONDS,
    max_retries=_SOURCE_REVIEW_RETRIES,
    retry_delay=30,
    queue="simulation_runner",
)
def accept_environment_source_review(review_id: str) -> None:
    from simulate.services.harness_source_reviews import process_acceptance

    if not activity.in_activity():
        return process_acceptance(review_id)
    return process_acceptance(review_id, retry_available=_retry_available())
