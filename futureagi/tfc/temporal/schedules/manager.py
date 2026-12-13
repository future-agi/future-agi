"""
Temporal schedule manager.

Creates and manages Temporal schedules (replacing Celery Beat).

Pattern:
- Async functions prefixed with `a_` for direct async usage
- Sync wrappers using `@async_to_sync` from asgiref
- Helper functions: create, update, delete, pause, unpause, trigger, exists
"""

from asgiref.sync import async_to_sync
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleListSchedule,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleState,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.service import RPCError, RPCStatusCode

from tfc.logging.temporal import get_logger
from tfc.temporal.drop_in.workflow import TaskRunnerInput, TaskRunnerWorkflow
from tfc.temporal.schedules.config import ScheduleConfig

logger = get_logger(__name__)

# =============================================================================
# Core schedule operations
# =============================================================================


async def a_schedule_exists(client: Client, schedule_id: str) -> bool:
    """Check if a schedule exists."""
    try:
        handle = client.get_schedule_handle(schedule_id)
        await handle.describe()
        return True
    except Exception:
        return False


@async_to_sync
async def schedule_exists(client: Client, schedule_id: str) -> bool:
    """Sync wrapper for a_schedule_exists."""
    return await a_schedule_exists(client, schedule_id)


async def a_create_schedule(
    client: Client,
    schedule_id: str,
    schedule: Schedule,
    *,
    trigger_immediately: bool = False,
) -> None:
    """Create a new schedule."""
    await client.create_schedule(
        schedule_id,
        schedule,
        trigger_immediately=trigger_immediately,
    )
    logger.info("schedule_created", schedule_id=schedule_id)


@async_to_sync
async def create_schedule(
    client: Client,
    schedule_id: str,
    schedule: Schedule,
    *,
    trigger_immediately: bool = False,
) -> None:
    """Sync wrapper for a_create_schedule."""
    return await a_create_schedule(
        client, schedule_id, schedule, trigger_immediately=trigger_immediately
    )


async def a_update_schedule(
    client: Client,
    schedule_id: str,
    schedule: Schedule,
    *,
    keep_tz: bool = True,
    keep_state: bool = True,
) -> None:
    """Update an existing schedule.

    ``keep_state`` keeps the schedule's current state (paused, note, remaining
    actions) instead of the one in ``schedule``, so re-registering a definition
    updates what runs and when without undoing an operator's pause.
    """
    handle = client.get_schedule_handle(schedule_id)

    async def updater(input: ScheduleUpdateInput) -> ScheduleUpdate:
        if keep_tz and input.description.schedule.spec:
            # Preserve existing timezone
            schedule.spec.time_zone_name = (
                input.description.schedule.spec.time_zone_name
            )
        if keep_state:
            schedule.state = input.description.schedule.state
        return ScheduleUpdate(schedule=schedule)

    await handle.update(updater)
    logger.info("schedule_updated", schedule_id=schedule_id)


@async_to_sync
async def update_schedule(
    client: Client,
    schedule_id: str,
    schedule: Schedule,
    *,
    keep_tz: bool = True,
    keep_state: bool = True,
) -> None:
    """Sync wrapper for a_update_schedule."""
    return await a_update_schedule(
        client, schedule_id, schedule, keep_tz=keep_tz, keep_state=keep_state
    )


async def a_delete_schedule(client: Client, schedule_id: str) -> bool:
    """Delete a schedule."""
    try:
        handle = client.get_schedule_handle(schedule_id)
        await handle.delete()
        logger.info("schedule_deleted", schedule_id=schedule_id)
        return True
    except Exception as e:
        logger.warning("schedule_delete_failed", schedule_id=schedule_id, error=str(e))
        return False


@async_to_sync
async def delete_schedule(client: Client, schedule_id: str) -> bool:
    """Sync wrapper for a_delete_schedule."""
    return await a_delete_schedule(client, schedule_id)


async def a_pause_schedule(
    client: Client,
    schedule_id: str,
    note: str | None = None,
) -> None:
    """Pause a schedule."""
    handle = client.get_schedule_handle(schedule_id)
    await handle.pause(note=note or "Paused via API")
    logger.info("schedule_paused", schedule_id=schedule_id)


@async_to_sync
async def pause_schedule(
    client: Client,
    schedule_id: str,
    note: str | None = None,
) -> None:
    """Sync wrapper for a_pause_schedule."""
    return await a_pause_schedule(client, schedule_id, note=note)


async def a_unpause_schedule(
    client: Client,
    schedule_id: str,
    note: str | None = None,
) -> None:
    """Unpause a schedule."""
    handle = client.get_schedule_handle(schedule_id)
    await handle.unpause(note=note or "Unpaused via API")
    logger.info("schedule_unpaused", schedule_id=schedule_id)


@async_to_sync
async def unpause_schedule(
    client: Client,
    schedule_id: str,
    note: str | None = None,
) -> None:
    """Sync wrapper for a_unpause_schedule."""
    return await a_unpause_schedule(client, schedule_id, note=note)


async def a_trigger_schedule(
    client: Client,
    schedule_id: str,
    overlap: ScheduleOverlapPolicy = ScheduleOverlapPolicy.SKIP,
) -> None:
    """Trigger a schedule immediately."""
    handle = client.get_schedule_handle(schedule_id)
    await handle.trigger(overlap=overlap)
    logger.info("schedule_triggered", schedule_id=schedule_id)


@async_to_sync
async def trigger_schedule(
    client: Client,
    schedule_id: str,
    overlap: ScheduleOverlapPolicy = ScheduleOverlapPolicy.SKIP,
) -> None:
    """Sync wrapper for a_trigger_schedule."""
    return await a_trigger_schedule(client, schedule_id, overlap=overlap)


async def a_describe_schedule(client: Client, schedule_id: str):
    """Get schedule details."""
    handle = client.get_schedule_handle(schedule_id)
    return await handle.describe()


@async_to_sync
async def describe_schedule(client: Client, schedule_id: str):
    """Sync wrapper for a_describe_schedule."""
    return await a_describe_schedule(client, schedule_id)


async def a_list_schedules(client: Client) -> list[str]:
    """List all schedule IDs."""
    schedules = []
    schedules_iter = await client.list_schedules()
    async for schedule in schedules_iter:
        schedules.append(schedule.id)
    return schedules


@async_to_sync
async def list_schedules(client: Client) -> list[str]:
    """Sync wrapper for a_list_schedules."""
    return await a_list_schedules(client)


# =============================================================================
# Schedule Registration (for ScheduleConfig objects)
# =============================================================================


def _build_schedule_for_config(config: ScheduleConfig) -> Schedule:
    """Build a Temporal Schedule from a ScheduleConfig."""
    if config.cron_expression:
        spec = ScheduleSpec(
            cron_expressions=[config.cron_expression],
            jitter=config.jitter,
        )
    else:
        spec = ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=config.interval)],
            jitter=config.jitter,
        )

    policy_kwargs: dict = {"overlap": config.overlap_policy}
    if config.catchup_window is not None:
        policy_kwargs["catchup_window"] = config.catchup_window

    if config.workflow_class is not None:
        action = ScheduleActionStartWorkflow(
            config.workflow_class.run,
            id=f"scheduled-{config.schedule_id}",
            task_queue=config.queue,
        )
    else:
        from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

        activity_metadata = _ACTIVITY_REGISTRY.get(config.activity_name, {})
        action = ScheduleActionStartWorkflow(
            TaskRunnerWorkflow.run,
            TaskRunnerInput(
                activity_name=config.activity_name,
                args=list(config.activity_args),
                kwargs=dict(config.activity_kwargs),
                queue=config.queue,
                # Without these the workflow falls back to 12 h, so a hung
                # pass would hold the schedule (overlap SKIP) for that long.
                time_limit=activity_metadata.get("time_limit"),
                max_retries=activity_metadata.get("max_retries"),
                retry_delay=activity_metadata.get("retry_delay"),
                schedule_to_start_timeout=activity_metadata.get(
                    "schedule_to_start_timeout"
                ),
            ),
            id=f"scheduled-{config.schedule_id}",
            task_queue=config.queue,
        )

    return Schedule(
        action=action,
        spec=spec,
        policy=SchedulePolicy(**policy_kwargs),
        state=ScheduleState(
            note=config.description or f"Schedule for {config.activity_name}",
            paused=config.paused,
        ),
    )


async def a_create_or_update_schedule(
    client: Client,
    config: ScheduleConfig,
) -> None:
    """Create or update a schedule from config."""
    schedule = _build_schedule_for_config(config)

    if await a_schedule_exists(client, config.schedule_id):
        await a_update_schedule(client, config.schedule_id, schedule)
    else:
        await a_create_schedule(client, config.schedule_id, schedule)


async def a_cleanup_orphaned_schedules(
    client: Client,
    valid_schedule_ids: set[str],
) -> int:
    """
    Delete schedules that exist in Temporal but are not in the valid set.

    This cleans up orphaned schedules from previous deployments or
    manually created schedules that are no longer needed.

    Args:
        client: Temporal client
        valid_schedule_ids: Set of schedule IDs that should be kept

    Returns:
        Number of deleted schedules
    """
    existing_schedule_ids = await a_list_schedules(client)

    deleted_count = 0
    for schedule_id in existing_schedule_ids:
        if schedule_id not in valid_schedule_ids:
            logger.info("deleting_orphaned_schedule", schedule_id=schedule_id)
            if await a_delete_schedule(client, schedule_id):
                deleted_count += 1

    if deleted_count > 0:
        logger.info("orphaned_schedules_cleaned", count=deleted_count)

    return deleted_count


@async_to_sync
async def cleanup_orphaned_schedules(
    client: Client,
    valid_schedule_ids: set[str],
) -> int:
    """Sync wrapper for a_cleanup_orphaned_schedules."""
    return await a_cleanup_orphaned_schedules(client, valid_schedule_ids)


async def _listed_schedule(
    client: Client, schedule_id: str
) -> ScheduleListSchedule | None:
    # Iterating the SDK cursor fetches all pages, not just the first response.
    async for entry in await client.list_schedules():
        if entry.id == schedule_id:
            listed = entry.schedule
            if (
                listed is not None
                and listed.state is not None
                and listed.state.paused is not None
            ):
                return listed
            break
    return None


async def _recreate_failed_schedule(client: Client, config: ScheduleConfig) -> None:
    schedule_id = config.schedule_id
    schedule = _build_schedule_for_config(config)
    try:
        live = (await a_describe_schedule(client, schedule_id)).schedule
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            source = "config"
        else:
            # Describe queries the failed workflow; visibility reads its memo instead.
            try:
                listed = await _listed_schedule(client, schedule_id)
            except Exception as listing_error:  # noqa: BLE001 - listing RPC boundary; fail closed on any cursor error
                logger.warning(
                    "schedule_visibility_lookup_failed",
                    schedule_id=schedule_id,
                    error=str(listing_error),
                )
                listed = None
            if listed is None:
                # A missing/incomplete visibility entry isn't proof that deletion is safe.
                raise
            schedule.state.paused = listed.state.paused
            schedule.state.note = listed.state.note
            if listed.spec and listed.spec.time_zone_name:
                schedule.spec.time_zone_name = listed.spec.time_zone_name
            source = "visibility"
    else:
        source = "describe"
        schedule.state = live.state
        if live.spec:
            schedule.spec.time_zone_name = live.spec.time_zone_name

    state = schedule.state
    normalized_exhausted_limit = state.limited_actions and state.remaining_actions == 0
    if normalized_exhausted_limit:
        # The SDK cannot create a spent limit. Keep it non-firing after recreation.
        state.limited_actions = False
        state.paused = True
        reason = "paused by schedule registration: its action limit was used up"
        state.note = f"{state.note} ({reason})" if state.note else reason

    logger.warning(
        "schedule_failed_workflow_task",
        schedule_id=schedule_id,
        action="recreating",
        source=source,
        preserved_paused=state.paused if source != "config" else None,
        note=state.note,
        time_zone_name=schedule.spec.time_zone_name,
        normalized_exhausted_limit=normalized_exhausted_limit,
    )
    if source != "config":
        await a_delete_schedule(client, schedule_id)
    await a_create_schedule(client, schedule_id, schedule)


async def _register_schedule(client: Client, config: ScheduleConfig) -> None:
    try:
        await a_create_or_update_schedule(client, config)
    except ScheduleAlreadyRunningError:
        logger.info("schedule_already_running", schedule_id=config.schedule_id)
        try:
            await a_update_schedule(
                client, config.schedule_id, _build_schedule_for_config(config)
            )
        except RPCError as e:
            if "Workflow Task in failed state" not in str(e):
                raise
            await _recreate_failed_schedule(client, config)
    except RPCError as e:
        if "Workflow Task in failed state" not in str(e):
            raise
        await _recreate_failed_schedule(client, config)


async def a_register_schedules(
    client: Client,
    schedules: list[ScheduleConfig],
    cleanup_orphans: bool = False,
) -> None:
    """
    Register multiple schedules with Temporal, preserving unknown schedules by default.

    Args:
        client: Temporal client
        schedules: List of schedule configs to register
        cleanup_orphans: Explicitly delete schedules outside the provided full set
            (default: False). Legacy/operator schedules otherwise remain untouched.
    """
    from tfc.temporal.common.registry import _import_temporal_activity_modules

    _import_temporal_activity_modules()

    logger.info("registering_schedules", count=len(schedules))

    # Cleanup orphaned schedules first
    if cleanup_orphans:
        valid_schedule_ids = {config.schedule_id for config in schedules}
        await a_cleanup_orphaned_schedules(client, valid_schedule_ids)

    errors = []
    outage = None
    for config in schedules:
        try:
            await _register_schedule(client, config)
        except Exception as exc:  # noqa: BLE001 - report per-schedule failures together
            errors.append((config.schedule_id, exc))
            if isinstance(exc, RPCError) and exc.status in (
                RPCStatusCode.UNAVAILABLE,
                RPCStatusCode.DEADLINE_EXCEEDED,
            ):
                outage = exc
                break

    if errors:
        for schedule_id, error in errors:
            logger.error(
                "schedule_registration_failed",
                schedule_id=schedule_id,
                error=str(error),
            )
        raise outage or errors[0][1]

    logger.info("all_schedules_registered")


@async_to_sync
async def register_schedules(
    client: Client,
    schedules: list[ScheduleConfig],
    cleanup_orphans: bool = False,
) -> None:
    """Sync registration; preserve unknown schedules unless cleanup is explicit.

    cleanup_orphans defaults to False; True deletes schedules outside the full set.
    """
    return await a_register_schedules(
        client, schedules, cleanup_orphans=cleanup_orphans
    )


# Legacy aliases for backwards compatibility
register_schedules_async = a_register_schedules
delete_schedule_async = a_delete_schedule
list_schedules_async = a_list_schedules


__all__ = [
    # Async functions (a_ prefix)
    "a_schedule_exists",
    "a_create_schedule",
    "a_update_schedule",
    "a_delete_schedule",
    "a_pause_schedule",
    "a_unpause_schedule",
    "a_trigger_schedule",
    "a_describe_schedule",
    "a_list_schedules",
    "a_create_or_update_schedule",
    "a_register_schedules",
    "a_cleanup_orphaned_schedules",
    # Sync wrappers
    "schedule_exists",
    "create_schedule",
    "update_schedule",
    "delete_schedule",
    "pause_schedule",
    "unpause_schedule",
    "trigger_schedule",
    "describe_schedule",
    "list_schedules",
    "register_schedules",
    "cleanup_orphaned_schedules",
    # Legacy aliases
    "register_schedules_async",
    "delete_schedule_async",
    "list_schedules_async",
]


def _extract_task_runner_activity_name(schedule: Schedule) -> str | None:
    """Return the drop-in activity_name targeted by a TaskRunnerWorkflow schedule."""
    action = getattr(schedule, "action", None)
    if action is None:
        return None
    workflow_name = getattr(action, "workflow", None)
    if workflow_name != "TaskRunnerWorkflow":
        return None
    args = getattr(action, "args", None) or ()
    if not args:
        return None
    first = args[0]
    if isinstance(first, TaskRunnerInput):
        return first.activity_name
    if isinstance(first, dict):
        value = first.get("activity_name")
        return str(value) if value else None
    value = getattr(first, "activity_name", None)
    if value:
        return str(value)
    # Handle raw Temporal Payload objects from describe()
    data = getattr(first, "data", None)
    if isinstance(data, (bytes, bytearray)):
        import json

        try:
            decoded = json.loads(data.decode("utf-8"))
        except Exception:  # noqa: BLE001 - unreadable payload; leave schedule untouched
            return None
        if isinstance(decoded, dict) and decoded.get("activity_name"):
            return str(decoded["activity_name"])
    return None


async def a_pause_stale_product_schedules(
    client: Client,
    registered_schedules: list[ScheduleConfig],
    *,
    registered_activities: set[str] | None = None,
) -> list[str]:
    """Pause existing TaskRunnerWorkflow schedules whose activity is absent in this build.

    Preserves custom/operator schedules and registered schedules, stopping
    infinite NotFoundError worker tracebacks after an upgrade or branch switch
    without deleting schedule history (OME-2633).
    """
    if not hasattr(client, "list_schedules"):
        return []

    if registered_activities is None:
        from tfc.temporal.common.registry import _import_temporal_activity_modules
        from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

        _import_temporal_activity_modules()
        registered_activities = set(_ACTIVITY_REGISTRY.keys())

    valid_ids = {cfg.schedule_id for cfg in registered_schedules}
    existing_ids = await a_list_schedules(client)
    paused: list[str] = []

    for schedule_id in existing_ids:
        if schedule_id in valid_ids:
            continue
        try:
            description = await a_describe_schedule(client, schedule_id)
        except Exception as exc:  # noqa: BLE001 - best-effort stale check; skip unreadable schedule
            logger.debug(
                "stale_schedule_describe_skipped",
                schedule_id=schedule_id,
                error=str(exc),
            )
            continue
        live = getattr(description, "schedule", None)
        if live is None:
            continue
        state = getattr(live, "state", None)
        if state is not None and getattr(state, "paused", False):
            continue
        activity_name = _extract_task_runner_activity_name(live)
        if not activity_name or activity_name in registered_activities:
            continue
        note = (
            f"Paused by register_temporal_schedules: activity '{activity_name}' "
            "is not registered in this build"
        )
        await a_pause_schedule(client, schedule_id, note=note)
        logger.warning(
            "stale_product_schedule_paused",
            schedule_id=schedule_id,
            activity_name=activity_name,
        )
        paused.append(schedule_id)

    return paused
