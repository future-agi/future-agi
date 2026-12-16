"""
Temporal schedule manager.

Creates and manages Temporal schedules (replacing Celery Beat).

Pattern:
- Async functions prefixed with `a_` for direct async usage
- Sync wrappers using `@async_to_sync` from asgiref
- Helper functions: create, update, delete, pause, unpause, trigger, exists
"""

import dataclasses

from asgiref.sync import async_to_sync
from django.core.cache import cache
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleListSchedule,
    ScheduleListState,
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

_TASK_RUNNER_WORKFLOW = "TaskRunnerWorkflow"
STALE_TASK_RUNNER_PAUSE_MARKER = "[auto-paused:stale-task-runner-activity]"


def _stale_pause_note(activity_name: str) -> str:
    return (
        f"{STALE_TASK_RUNNER_PAUSE_MARKER} "
        f"activity {activity_name!r} is not registered on this build"
    )


def _is_marker_paused(state: ScheduleState | ScheduleListState | None) -> bool:
    return bool(
        state is not None
        and state.paused is True
        and isinstance(state.note, str)
        and STALE_TASK_RUNNER_PAUSE_MARKER in state.note
    )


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
            existing_state = input.description.schedule.state
            # Auto-unpause a schedule that was paused only for a missing TaskRunner
            # activity once re-registration restores an active schedule; never touch
            # operator-paused schedules.
            if not _is_marker_paused(existing_state) or (
                schedule.state is not None and schedule.state.paused
            ):
                schedule.state = existing_state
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


# =============================================================================
# Restore receipts
# =============================================================================
#
# Before registration deletes a schedule to recreate it, it saves the
# schedule's pause, note and time zone here. If both the create and the
# restore then fail, the schedule is gone; the next registration that
# creates it reads this receipt instead of using the code definition's state,
# so an operator's pause survives. Kept in the default Django cache (Redis in
# deployments) with no expiry; a locmem cache keeps it only for the process.


def _restore_receipt_key(schedule_id: str) -> str:
    return f"temporal-schedule-restore-receipt:{schedule_id}"


async def _save_restore_receipt(schedule_id: str, schedule: Schedule) -> None:
    receipt = {
        "paused": bool(schedule.state.paused),
        "note": schedule.state.note,
        "time_zone_name": schedule.spec.time_zone_name,
    }
    try:
        await cache.aset(_restore_receipt_key(schedule_id), receipt, timeout=None)
    except Exception as error:  # noqa: BLE001 - logged and re-raised
        logger.error(
            "schedule_restore_receipt_unsaved",
            schedule_id=schedule_id,
            error=str(error),
            remedy=(
                "Could not save the pre-delete state, so the schedule was not "
                "deleted or recreated. Re-run schedule registration once the "
                "cache answers."
            ),
        )
        raise


async def _read_restore_receipt(schedule_id: str) -> dict | None:
    try:
        receipt = await cache.aget(_restore_receipt_key(schedule_id))
    except Exception as error:  # noqa: BLE001 - logged and re-raised
        # Creating from the code definition could unpause a schedule an
        # operator paused, so do not create it until the receipt is readable.
        logger.error(
            "schedule_restore_receipt_unreadable",
            schedule_id=schedule_id,
            error=str(error),
            remedy=(
                "The schedule is missing and its restore receipt could not be "
                "read, so it was not created. Re-run schedule registration "
                "once the cache answers."
            ),
        )
        raise
    return receipt if isinstance(receipt, dict) else None


async def _clear_restore_receipt(schedule_id: str) -> None:
    try:
        await cache.adelete(_restore_receipt_key(schedule_id))
    except Exception as error:  # noqa: BLE001 - a stale receipt only re-pauses
        logger.warning(
            "schedule_restore_receipt_not_cleared",
            schedule_id=schedule_id,
            error=str(error),
        )


async def _create_from_definition(
    client: Client, schedule_id: str, schedule: Schedule
) -> None:
    """Create a missing schedule, with the state saved before a failed recreate."""
    receipt = await _read_restore_receipt(schedule_id)
    if receipt is not None:
        schedule.state.paused = receipt["paused"]
        schedule.state.note = receipt["note"]
        if receipt["time_zone_name"]:
            schedule.spec.time_zone_name = receipt["time_zone_name"]
        logger.warning(
            "schedule_restored_from_receipt",
            schedule_id=schedule_id,
            paused=receipt["paused"],
            note=receipt["note"],
            time_zone_name=receipt["time_zone_name"],
        )
    await a_create_schedule(client, schedule_id, schedule)
    if receipt is not None:
        await _clear_restore_receipt(schedule_id)


async def a_create_or_update_schedule(
    client: Client,
    config: ScheduleConfig,
) -> None:
    """Create or update a schedule from config."""
    schedule = _build_schedule_for_config(config)

    if await a_schedule_exists(client, config.schedule_id):
        await a_update_schedule(client, config.schedule_id, schedule)
    else:
        await _create_from_definition(client, config.schedule_id, schedule)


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


async def _try_listed_schedule(
    client: Client, schedule_id: str
) -> ScheduleListSchedule | None:
    try:
        return await _listed_schedule(client, schedule_id)
    except Exception as listing_error:  # noqa: BLE001 - fail closed on any cursor error
        logger.warning(
            "schedule_visibility_lookup_failed",
            schedule_id=schedule_id,
            error=str(listing_error),
        )
        return None


def _visible_state(listed: ScheduleListSchedule | None) -> tuple | None:
    if listed is None:
        return None
    time_zone_name = listed.spec.time_zone_name if listed.spec else None
    return (listed.state.paused, listed.state.note, time_zone_name)


def _described_version(description) -> tuple:
    schedule = description.schedule
    return (
        description.raw_description.conflict_token,
        dataclasses.replace(schedule.state),
        schedule.spec.time_zone_name if schedule.spec else None,
    )


def _check_action_limit(schedule_id: str, state: ScheduleState) -> None:
    # create_schedule requires limited_actions to match whether there are
    # remaining actions. A negative count is also rejected here, as an extra
    # conservative check. Checked before the delete so a bad pair fails while
    # the old schedule still exists.
    remaining = state.remaining_actions
    if remaining < 0 or bool(state.limited_actions) != bool(remaining):
        raise ValueError(
            f"Schedule {schedule_id!r} has limited_actions="
            f"{state.limited_actions} with remaining_actions={remaining}, which "
            "cannot be recreated. It was not deleted. Fix or delete it by hand, "
            "then re-run schedule registration."
        )


async def _delete_if_unchanged(
    client: Client, schedule_id: str, source: str, seen: tuple | None
) -> None:
    current: tuple | None
    try:
        if source == "describe":
            described = await a_describe_schedule(client, schedule_id)
            current = _described_version(described)
        else:
            current = _visible_state(await _listed_schedule(client, schedule_id))
    except Exception as read_error:  # noqa: BLE001 - logged and re-raised
        if not (
            isinstance(read_error, RPCError)
            and read_error.status == RPCStatusCode.NOT_FOUND
        ):
            # A read that failed is not a change; say so, so the operator
            # looks at Temporal's availability, not at the schedule.
            logger.error(
                "schedule_recreate_skipped_unreadable",
                schedule_id=schedule_id,
                source=source,
                error=str(read_error),
                remedy=(
                    "Could not read the schedule again before the delete, so it "
                    "was not deleted or recreated. Re-run schedule registration "
                    "once Temporal answers."
                ),
            )
            raise
        current = None
    if current != seen:
        message = (
            f"Schedule {schedule_id!r} changed or disappeared after registration "
            "read it (version, pause, note or time zone), so it was not deleted "
            "or recreated. Check the live schedule, then re-run schedule "
            "registration."
        )
        logger.error(
            "schedule_recreate_skipped_changed",
            schedule_id=schedule_id,
            source=source,
            error=message,
        )
        raise RuntimeError(message)
    # Residual: DeleteSchedule takes no conflict token, so a write that lands
    # between the read above and this delete (a pause or note change from the
    # UI or CLI) is lost. The schedule is recreated with the state read above
    # and the operator then sees it unpaused. The visibility path has no
    # version at all, and its listing can lag, so there only paused, note and
    # time zone are compared. Remedy: compare with the
    # schedule_failed_workflow_task log line and re-apply the pause or note.
    #
    # A delete error is logged (schedule_delete_failed) and the create still
    # runs: a timeout can hide a delete that did happen, and the create then
    # puts the schedule back with the preserved state. If the delete really
    # failed, the create fails with "already exists" and nothing is restored.
    await a_delete_schedule(client, schedule_id)


async def _restore_snapshot(
    client: Client, schedule_id: str, snapshot: Schedule, create_error: Exception
) -> None:
    state = snapshot.state
    fields = {
        "schedule_id": schedule_id,
        "paused": state.paused,
        "note": state.note,
        "time_zone_name": snapshot.spec.time_zone_name,
        "create_error": str(create_error),
    }
    try:
        await a_create_schedule(client, schedule_id, snapshot)
    except ScheduleAlreadyRunningError as restore_error:
        # The first create may have landed despite its error, or the delete
        # may not have happened, so which definition is live is unknown.
        await _clear_restore_receipt(schedule_id)
        logger.error(
            "schedule_restore_skipped_exists",
            error=str(restore_error),
            remedy=(
                "A schedule with this id exists, so nothing was restored. "
                "Compare it with the paused, note and time_zone_name shown "
                "here, fix any difference, then re-run schedule registration."
            ),
            **fields,
        )
        return
    except Exception as restore_error:  # noqa: BLE001 - caller re-raises
        logger.error(
            "schedule_restore_failed",
            error=str(restore_error),
            remedy=(
                "Schedule is deleted. The next registration recreates it from "
                "the code definition with the paused, note and time_zone_name "
                "shown here, read from its restore receipt. Check them once it "
                "is back."
            ),
            **fields,
        )
        return
    await _clear_restore_receipt(schedule_id)
    logger.error(
        "schedule_recreate_failed_restored",
        remedy=(
            "Previous definition and state were restored. Re-run schedule "
            "registration to apply the new definition."
        ),
        **fields,
    )


async def _recreate_failed_schedule(client: Client, config: ScheduleConfig) -> None:
    # Why not UpdateSchedule: registration always tries UpdateSchedule first
    # (a_update_schedule in _register_schedule). This runs only after that call
    # was refused with "Workflow Task in failed state": the schedule's own
    # workflow cannot apply any update, so no update, with or without a
    # conflict token, can express this change. Delete + create is the only
    # repair this code uses.
    schedule_id = config.schedule_id
    schedule = _build_schedule_for_config(config)
    # Pre-delete state to put back if the create after the delete fails.
    snapshot = schedule
    seen = None
    try:
        description = await a_describe_schedule(client, schedule_id)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            source = "config"
        else:
            # Describe queries the failed workflow; visibility reads its memo instead.
            listed = await _try_listed_schedule(client, schedule_id)
            if listed is None:
                # A missing/incomplete visibility entry isn't proof that deletion is safe.
                raise
            if (
                config.workflow_class is not None
                or config.paused
                or not _is_marker_paused(listed.state)
            ):
                schedule.state.paused = listed.state.paused
                schedule.state.note = listed.state.note
            if listed.spec and listed.spec.time_zone_name:
                schedule.spec.time_zone_name = listed.spec.time_zone_name
            source = "visibility"
            seen = _visible_state(listed)
    else:
        source = "describe"
        live = description.schedule
        seen = _described_version(description)
        if (
            config.workflow_class is not None
            or config.paused
            or not _is_marker_paused(live.state)
        ):
            schedule.state = dataclasses.replace(live.state)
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
    normalized_unlimited_count = (
        not state.limited_actions and state.remaining_actions > 0
    )
    if normalized_unlimited_count:
        # Temporal ignores the count on an unlimited schedule; drop it so the
        # create accepts the same behaviour.
        state.remaining_actions = 0
    _check_action_limit(schedule_id, state)
    if source == "describe":
        snapshot = Schedule(
            action=live.action,
            spec=live.spec,
            policy=live.policy,
            state=dataclasses.replace(state),
        )

    logger.warning(
        "schedule_failed_workflow_task",
        schedule_id=schedule_id,
        action="recreating",
        source=source,
        preserved_paused=state.paused if source != "config" else None,
        note=state.note,
        time_zone_name=schedule.spec.time_zone_name,
        normalized_exhausted_limit=normalized_exhausted_limit,
        normalized_unlimited_count=normalized_unlimited_count,
    )
    if source == "config":
        await _create_from_definition(client, schedule_id, schedule)
        return
    # Saved before the delete so that, if the create and the restore below
    # both fail, the next registration recreates the schedule with this
    # pause, note and time zone (see _create_from_definition).
    await _save_restore_receipt(schedule_id, schedule)
    try:
        await _delete_if_unchanged(client, schedule_id, source, seen)
    except Exception:
        # Nothing was deleted; the live schedule keeps its own state.
        await _clear_restore_receipt(schedule_id)
        raise
    try:
        await a_create_schedule(client, schedule_id, schedule)
    except Exception as create_error:
        # Already exists: the delete did not happen (see the
        # schedule_delete_failed log) or something else created the schedule
        # after it, so there is nothing to restore. The visibility path has no
        # full pre-delete schedule; its snapshot is this same config definition
        # with the listed pause, note and time zone. So a deterministic create
        # failure there (for example INVALID_ARGUMENT) fails the restore too:
        # the schedule stays deleted, and the next registration recreates it
        # from the restore receipt saved above.
        if isinstance(create_error, ScheduleAlreadyRunningError):
            await _clear_restore_receipt(schedule_id)
        else:
            await _restore_snapshot(client, schedule_id, snapshot, create_error)
        raise
    await _clear_restore_receipt(schedule_id)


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


async def _task_runner_activity_name(client: Client, action: object) -> str | None:
    if getattr(action, "workflow", None) != _TASK_RUNNER_WORKFLOW:
        return None
    args = getattr(action, "args", None) or ()
    if not args:
        return None
    payload = args[0]
    if isinstance(payload, TaskRunnerInput):
        return payload.activity_name
    payload_activity = getattr(payload, "activity_name", None)
    if isinstance(payload_activity, str):
        return payload_activity
    if isinstance(payload, dict):
        raw_activity = payload.get("activity_name")
        if isinstance(raw_activity, str):
            return raw_activity
    from temporalio.api.common.v1 import Payload
    from temporalio.converter import DataConverter

    if isinstance(payload, Payload):
        converter = getattr(client, "data_converter", None)
        if isinstance(converter, DataConverter):
            decoded = await converter.decode([payload])
        else:
            decoded = [DataConverter.default.payload_converter.from_payload(payload)]
        first = decoded[0] if decoded else None
        if isinstance(first, dict):
            decoded_activity = first.get("activity_name")
            if isinstance(decoded_activity, str):
                return decoded_activity
        first_activity = getattr(first, "activity_name", None)
        if isinstance(first_activity, str):
            return first_activity
    return None


async def a_reconcile_stale_task_runner_schedules(
    client: Client,
) -> dict[str, list[str]]:
    """Marker-pause running TaskRunner schedules whose activity is missing,
    and automatically unpause previously marker-paused ones whose activity
    is registered again. Operator-paused schedules are never modified.
    """
    from tfc.temporal.common.registry import _import_temporal_activity_modules
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

    _import_temporal_activity_modules()
    registered_activities = set(_ACTIVITY_REGISTRY)

    paused_ids: list[str] = []
    unpaused_ids: list[str] = []

    schedules_iter = await client.list_schedules()
    async for entry in schedules_iter:
        listed = getattr(entry, "schedule", None)
        listed_action = getattr(listed, "action", None)
        listed_workflow = getattr(listed_action, "workflow", None)
        if (
            isinstance(listed_workflow, str)
            and listed_workflow != _TASK_RUNNER_WORKFLOW
        ):
            continue

        handle = client.get_schedule_handle(entry.id)
        try:
            description = await handle.describe()
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                continue
            raise

        schedule = getattr(description, "schedule", None)
        if schedule is None:
            continue
        activity_name = await _task_runner_activity_name(client, schedule.action)
        if activity_name is None:
            continue

        state = getattr(schedule, "state", None)
        is_paused = bool(state and state.paused)
        has_marker = _is_marker_paused(state)

        if activity_name not in registered_activities:
            if is_paused:
                continue
            await handle.pause(note=_stale_pause_note(activity_name))
            paused_ids.append(entry.id)
            logger.warning(
                "stale_task_runner_schedule_paused",
                schedule_id=entry.id,
                activity_name=activity_name,
            )
        elif has_marker:
            await handle.unpause(
                note=f"Schedule for {activity_name} (activity registered)"
            )
            unpaused_ids.append(entry.id)
            logger.info(
                "stale_task_runner_schedule_unpaused",
                schedule_id=entry.id,
                activity_name=activity_name,
            )

    return {"paused": paused_ids, "unpaused": unpaused_ids}


@async_to_sync
async def reconcile_stale_task_runner_schedules(
    client: Client,
) -> dict[str, list[str]]:
    """Sync wrapper for a_reconcile_stale_task_runner_schedules."""
    return await a_reconcile_stale_task_runner_schedules(client)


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
    "STALE_TASK_RUNNER_PAUSE_MARKER",
    "a_cleanup_orphaned_schedules",
    "a_reconcile_stale_task_runner_schedules",
    "reconcile_stale_task_runner_schedules",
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
