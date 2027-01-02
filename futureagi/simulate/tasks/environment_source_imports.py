from __future__ import annotations

import re
from datetime import timedelta
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from temporalio import activity

from simulate.models import HarnessSourceReview, HostedHarnessJob
from simulate.services.harness_storage import remove_private
from tfc.temporal.drop_in import temporal_activity

_STAGING_KEY = re.compile(
    r"environment-source-imports/(?P<org>[^/]+)/(?P<owner>[^/]+)/(?P<digest>[0-9a-f]{64})\.json\Z"
)
_LIVE = frozenset(
    {
        HarnessSourceReview.State.READING,
        HarnessSourceReview.State.NEEDS_REPAIR,
        HarnessSourceReview.State.READY,
    }
)


@temporal_activity(time_limit=60, max_retries=20, retry_delay=60, queue="default")
def expire_environment_source_import(object_key: str) -> dict[str, bool]:
    match = _STAGING_KEY.fullmatch(object_key)
    if not match:
        raise ValueError("invalid environment source import key")
    owner_id = UUID(match["owner"])
    reviews = HarnessSourceReview.objects.filter(
        organization_id=match["org"],
        owner_id=owner_id,
        staged_digest=match["digest"],
    )
    with transaction.atomic():
        list(
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(pk=owner_id)
            .only("id")
        )
        rows = list(reviews.select_for_update())
        now = timezone.now()
        later = max(
            (row.expires_at for row in rows if row.expires_at > now), default=None
        )
        from simulate.services.harness_source_reviews import _expire
        from simulate.services.harness_sources import (
            IMPORT_REF_MAX_AGE_SECONDS,
            _schedule_staging_expiry_at,
        )

        if later is not None:
            _schedule_staging_expiry_at(object_key, later)
            return {"expired": False}
        expired = [_expire(row) for row in rows]
        if any(row.state in _LIVE for row in expired):
            _schedule_staging_expiry_at(
                object_key, now + timedelta(seconds=IMPORT_REF_MAX_AGE_SECONDS)
            )
            return {"expired": False}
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
# One sandbox prepare or apply (create 2 min + exec 4 min + download) with headroom.
_SOURCE_REVIEW_LIMIT_SECONDS = 900
# Long enough for a worker restart; an attempt not picked up by then fails without a retry.
_SOURCE_REVIEW_QUEUE_SECONDS = 600
_SOURCE_REVIEW_RETRY_DELAY = 30
# Each attempt may wait in the queue and run to its limit, with the retry policy's doubling
# backoff (capped at 5 min, tfc/temporal/drop_in/workflow.py) between them; 60 s is for
# starting the workflow and scheduling its tasks.
_SOURCE_REVIEW_RUN_SECONDS = (
    (_SOURCE_REVIEW_RETRIES + 1)
    * (_SOURCE_REVIEW_QUEUE_SECONDS + _SOURCE_REVIEW_LIMIT_SECONDS)
    + sum(
        min(_SOURCE_REVIEW_RETRY_DELAY * 2**retry, 300)
        for retry in range(_SOURCE_REVIEW_RETRIES)
    )
    + 60
)
# The run timeout closes the workflow, but an attempt already running still writes until its
# own limit: past this, no attempt of an acceptance can finish.
SOURCE_REVIEW_BUDGET_SECONDS = _SOURCE_REVIEW_RUN_SECONDS + _SOURCE_REVIEW_LIMIT_SECONDS
_SOURCE_REVIEW_ACTIVITY = {
    "time_limit": _SOURCE_REVIEW_LIMIT_SECONDS,
    "max_retries": _SOURCE_REVIEW_RETRIES,
    "retry_delay": _SOURCE_REVIEW_RETRY_DELAY,
    "schedule_to_start_timeout": _SOURCE_REVIEW_QUEUE_SECONDS,
    "workflow_run_timeout": _SOURCE_REVIEW_RUN_SECONDS,
    "queue": "simulation_runner",
}


@temporal_activity(**_SOURCE_REVIEW_ACTIVITY)
def prepare_environment_source_review(review_id: str) -> None:
    from simulate.services.harness_source_reviews import process_preparation

    if not activity.in_activity():
        return process_preparation(review_id)
    return process_preparation(review_id, retry_available=_retry_available())


@temporal_activity(**_SOURCE_REVIEW_ACTIVITY)
def accept_environment_source_review(review_id: str) -> None:
    from simulate.services.harness_source_refresh import finish_source_refresh
    from simulate.services.harness_source_reviews import process_acceptance

    if not activity.in_activity():
        process_acceptance(review_id)
    else:
        process_acceptance(review_id, retry_available=_retry_available())
    # A source refresh saves its versions once accepted; a retry after acceptance finishes it.
    finish_source_refresh(review_id)
