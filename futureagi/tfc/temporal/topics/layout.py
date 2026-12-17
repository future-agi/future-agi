"""Temporal workflows that keep the conversation map's positions current.

- ``TopicLayoutWorkflow`` (id ``topics-layout-{project_id}-{lens}``,
  ``tasks_xl``): one full layout of a lens, started after the nightly refit,
  by ``starters.start_layout``, or by hand. With ``place_only`` it only
  places units read since the latest layout.
- ``TopicLayoutPlaceWorkflow`` (id ``topics-layout-place``, schedule
  ``layout-topics-place`` every 10 minutes, ``tasks_xl``): places new units
  for every live, map-enabled project lens that has a layout.

Both inputs are plain dicts (the Topics types module is frozen). Every run
re-checks the licence, the Topics switch and the map switch, and skips
quietly when any is off. No model calls and no billing.
"""

from __future__ import annotations

from datetime import timedelta
from typing import cast

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    import structlog

logger = structlog.get_logger(__name__)

LAYOUT_TIMEOUT = timedelta(minutes=30)
PLACE_TIMEOUT = timedelta(minutes=10)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
TARGETS_TIMEOUT = timedelta(minutes=2)
LAYOUT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=2,
    backoff_coefficient=2.0,
)
PLACE_RETRY = RetryPolicy(maximum_attempts=1)
MAX_TARGETS = 200
MAPPED = ("want", "short", "feel", "did")


def _skipped(reason: str) -> dict:
    return {"points": 0, "placed": 0, "layout_version": None, "skipped": reason}


def _licensed(organization_id: str) -> bool:
    """False when the organization may not use Topics; raises a retryable
    error while the entitlement service can't answer."""
    from tfc.ee_gating import (
        ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )

    try:
        check_ee_feature(EEFeature.TOPICS, org_id=str(organization_id))
    except FeatureUnavailable as exc:
        if entitlements_unavailable(exc):
            raise ApplicationError(
                ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE, type="CapabilityUnavailable"
            ) from None
        return False
    return True


def _map_job():
    try:
        from ee.agenthub.topics import map_job
    except ImportError:
        return None
    return map_job


def run_layout(input: dict) -> dict:
    """The layout activity's work, in a database thread."""
    from tracer.models.project import Project
    from tracer.services.topics import gate, map_gate

    project_id = str(input.get("project_id") or "")
    lens = str(input.get("lens") or "")
    project = (
        Project.no_workspace_objects.filter(id=project_id)
        .select_related("organization")
        .first()
    )
    if (
        project is None
        or project.deleted
        or lens not in MAPPED
        or (
            input.get("organization_id")
            and str(project.organization_id) != str(input["organization_id"])
        )
    ):
        return _skipped("off")
    organization = project.organization
    if not _licensed(str(organization.id)):
        return _skipped("license")
    if not gate.enabled_for(organization) or not map_gate.map_enabled(organization):
        return _skipped("off")
    map_job = _map_job()
    if map_job is None:
        return _skipped("not_in_build")
    if input.get("place_only"):
        return cast(dict, map_job.place_lens(project_id, lens))
    return cast(dict, map_job.layout_lens(project_id, lens))


def place_targets(limit: int = MAX_TARGETS) -> list[dict]:
    """The live, map-enabled project lenses that have a layout, the least
    recently laid out first."""
    from django.db.models import F

    from tracer.models.topics import TopicConfig, TopicConfigStatus, TopicMapLayout
    from tracer.services.topics import gate, map_gate

    configs = (
        TopicConfig.no_workspace_objects.filter(
            enabled=True, status=TopicConfigStatus.LIVE
        )
        .select_related("project__organization")
        .order_by(F("last_layout_at").asc(nulls_first=True), "created_at")
    )
    allowed: dict[str, bool] = {}
    targets: list[dict] = []
    for config in configs:
        organization = config.project.organization
        key = str(organization.id)
        if key not in allowed:
            allowed[key] = bool(
                gate.enabled_for(organization) and map_gate.map_enabled(organization)
            )
        if not allowed[key]:
            continue
        lenses = set(
            TopicMapLayout.no_workspace_objects.filter(
                project_id=config.project_id, lens__in=MAPPED
            )
            .values_list("lens", flat=True)
            .distinct()
        )
        for lens in MAPPED:
            if lens in lenses:
                targets.append(
                    {
                        "project_id": str(config.project_id),
                        "organization_id": key,
                        "lens": lens,
                    }
                )
                if len(targets) >= limit:
                    return targets
    return targets


@activity.defn
async def topics_layout_lens(input: dict) -> dict:
    from tfc.temporal.topics.activities import _in_thread

    try:
        return cast(dict, await _in_thread(run_layout, input))
    except ApplicationError:
        raise
    except Exception as exc:
        logger.exception(
            "topics_layout_lens_failed",
            project_id=str(input.get("project_id")),
            lens=input.get("lens"),
        )
        raise ApplicationError(
            "The map layout failed.", type="TopicsLayoutError"
        ) from exc


@activity.defn
async def topics_layout_place_targets(input: dict | None = None) -> list[dict]:
    from tfc.temporal.topics.activities import _in_thread

    return cast(list[dict], await _in_thread(place_targets))


@workflow.defn
class TopicLayoutWorkflow:
    @workflow.run
    async def run(self, input: dict) -> dict:
        body = {
            "project_id": input.get("project_id"),
            "organization_id": input.get("organization_id"),
            "lens": input.get("lens"),
            "place_only": bool(input.get("place_only", False)),
        }
        result: dict = await workflow.execute_activity(
            "topics_layout_lens",
            body,
            start_to_close_timeout=LAYOUT_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=LAYOUT_RETRY,
        )
        return result


@workflow.defn
class TopicLayoutPlaceWorkflow:
    @workflow.run
    async def run(self, input: dict | None = None) -> dict:
        targets = await workflow.execute_activity(
            "topics_layout_place_targets",
            {},
            start_to_close_timeout=TARGETS_TIMEOUT,
            retry_policy=PLACE_RETRY,
        )
        placed = 0
        for target in targets or []:
            try:
                result = await workflow.execute_activity(
                    "topics_layout_lens",
                    {**target, "place_only": True},
                    start_to_close_timeout=PLACE_TIMEOUT,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=PLACE_RETRY,
                )
            except ActivityError:
                workflow.logger.warning(
                    "topics_layout_place_skipped",
                    extra={
                        "project_id": target.get("project_id"),
                        "lens": target.get("lens"),
                    },
                )
                continue
            placed += int((result or {}).get("placed") or 0)
        return {"targets": len(targets or []), "placed": placed}
