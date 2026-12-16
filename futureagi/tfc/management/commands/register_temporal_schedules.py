"""
Django management command to register Temporal schedules.

Usage:
    python manage.py register_temporal_schedules
    python manage.py register_temporal_schedules --cleanup-orphans
    python manage.py register_temporal_schedules --list
    python manage.py register_temporal_schedules --delete-all
    python manage.py register_temporal_schedules --pause <schedule_id>
    python manage.py register_temporal_schedules --unpause <schedule_id>
    python manage.py register_temporal_schedules --trigger <schedule_id>

Registration creates missing schedules and updates the spec, action and policy
of existing ones, but keeps an existing schedule's paused state and note, so a
--pause lasts until --unpause, across every later deploy.
"""

import asyncio
import atexit
import os
import sys
import threading

from django.core.management.base import BaseCommand, CommandError

from tfc.temporal import (
    ALL_SCHEDULES,
    MODEL_HUB_SCHEDULES,
)
from tfc.temporal.common.client import get_client
from tfc.temporal.schedules import (
    a_delete_schedule,
    a_describe_schedule,
    a_list_schedules,
    a_pause_schedule,
    a_reconcile_stale_schedules,
    a_register_schedules,
    a_trigger_schedule,
    a_unpause_schedule,
    get_all_schedules,
)


class Command(BaseCommand):
    help = "Register and manage Temporal schedules (replacing Celery Beat)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--list",
            action="store_true",
            help="List all registered schedules",
        )
        parser.add_argument(
            "--delete-all",
            action="store_true",
            help="Delete all schedules",
        )
        parser.add_argument(
            "--model-hub-only",
            action="store_true",
            help="Only register model_hub schedules",
        )
        parser.add_argument(
            "--cleanup-orphans",
            action="store_true",
            help=(
                "Delete schedules outside the full registration set "
                "(explicit opt-in; incompatible with --model-hub-only or actions)"
            ),
        )
        parser.add_argument(
            "--pause",
            type=str,
            metavar="SCHEDULE_ID",
            help="Pause a specific schedule (later registrations keep it paused)",
        )
        parser.add_argument(
            "--unpause",
            type=str,
            metavar="SCHEDULE_ID",
            help="Unpause a specific schedule (later registrations keep it running)",
        )
        parser.add_argument(
            "--trigger",
            type=str,
            metavar="SCHEDULE_ID",
            help="Trigger a specific schedule immediately",
        )
        parser.add_argument(
            "--describe",
            type=str,
            metavar="SCHEDULE_ID",
            help="Describe a specific schedule",
        )

    def run_from_argv(self, argv):
        super().run_from_argv(argv)
        # The usual exit steps, minus the teardown that aborts under an SDK thread.
        threading._shutdown()
        atexit._run_exitfuncs()
        sys.stdout.flush()
        os._exit(0)

    def handle(self, *args, **options):
        asyncio.run(self._handle_async(options))

    async def _handle_async(self, options):
        id_actions = ("pause", "unpause", "trigger", "describe")
        has_action = (
            options["list"]
            or options["delete_all"]
            or any(options[name] is not None for name in id_actions)
        )
        if options["cleanup_orphans"] and (options["model_hub_only"] or has_action):
            raise CommandError(
                "--cleanup-orphans requires full registration without schedule actions"
            )
        if options["model_hub_only"] and has_action:
            raise CommandError(
                "registration scope flags cannot be combined with schedule actions"
            )
        if any(options[name] == "" for name in id_actions):
            raise CommandError("schedule actions require a non-empty schedule ID")

        if options["model_hub_only"]:
            schedules = MODEL_HUB_SCHEDULES
        else:
            schedules = get_all_schedules(base_schedules=ALL_SCHEDULES)

        client = await get_client()

        if options["list"]:
            await self._list_schedules(client)
            return

        if options["delete_all"]:
            await self._delete_all_schedules(client)
            return

        if options["pause"]:
            await self._pause_schedule(client, options["pause"])
            return

        if options["unpause"]:
            await self._unpause_schedule(client, options["unpause"])
            return

        if options["trigger"]:
            await self._trigger_schedule(client, options["trigger"])
            return

        if options["describe"]:
            await self._describe_schedule(client, options["describe"])
            return

        # Register schedules
        self.stdout.write(f"Registering {len(schedules)} schedules...")

        # Registration preserves unknown schedules unless cleanup is explicitly
        # requested for the full set. Upgrades must not imply legacy retirement.
        await a_register_schedules(
            client,
            schedules,
            cleanup_orphans=options["cleanup_orphans"],
        )

        if not options["model_hub_only"]:
            # Only the full set can tell which schedules this build defines.
            paused, resumed = await a_reconcile_stale_schedules(client, schedules)
            if paused:
                self.stdout.write(
                    self.style.WARNING(
                        f"Paused {len(paused)} schedule(s) whose activity this "
                        f"build does not register: {', '.join(paused)}. A build "
                        "without this check does not resume them: after rolling "
                        "back to one, run register_temporal_schedules --unpause "
                        "<id> for each"
                    )
                )
            if resumed:
                self.stdout.write(
                    f"Un-paused {len(resumed)} schedule(s) an earlier "
                    f"registration paused: {', '.join(resumed)}"
                )

        self.stdout.write(
            self.style.SUCCESS(f"Successfully registered {len(schedules)} schedules")
        )

        # List what was registered
        self.stdout.write("\nRegistered schedules:")
        for config in schedules:
            cadence = (
                f"cron '{config.cron_expression}'"
                if config.cron_expression
                else f"every {config.interval_seconds}s"
            )
            self.stdout.write(
                f"  - {config.schedule_id}: {config.activity_name} "
                f"({cadence} on queue '{config.queue}')"
            )

    async def _list_schedules(self, client):
        self.stdout.write("Listing all Temporal schedules...")
        schedule_ids = await a_list_schedules(client)

        if not schedule_ids:
            self.stdout.write("No schedules found.")
            return

        self.stdout.write(f"\nFound {len(schedule_ids)} schedules:")
        for schedule_id in schedule_ids:
            self.stdout.write(f"  - {schedule_id}")

    async def _delete_all_schedules(self, client):
        self.stdout.write("Deleting all Temporal schedules...")
        schedule_ids = await a_list_schedules(client)

        if not schedule_ids:
            self.stdout.write("No schedules to delete.")
            return

        deleted_count = 0
        for schedule_id in schedule_ids:
            if await a_delete_schedule(client, schedule_id):
                deleted_count += 1
                self.stdout.write(f"  Deleted: {schedule_id}")

        self.stdout.write(self.style.SUCCESS(f"Deleted {deleted_count} schedules"))

    async def _pause_schedule(self, client, schedule_id: str):
        self.stdout.write(f"Pausing schedule: {schedule_id}")
        await a_pause_schedule(
            client, schedule_id, note="Paused via management command"
        )
        self.stdout.write(self.style.SUCCESS(f"Paused: {schedule_id}"))

    async def _unpause_schedule(self, client, schedule_id: str):
        self.stdout.write(f"Unpausing schedule: {schedule_id}")
        await a_unpause_schedule(
            client, schedule_id, note="Unpaused via management command"
        )
        self.stdout.write(self.style.SUCCESS(f"Unpaused: {schedule_id}"))

    async def _trigger_schedule(self, client, schedule_id: str):
        self.stdout.write(f"Triggering schedule: {schedule_id}")
        await a_trigger_schedule(client, schedule_id)
        self.stdout.write(self.style.SUCCESS(f"Triggered: {schedule_id}"))

    async def _describe_schedule(self, client, schedule_id: str):
        self.stdout.write(f"Describing schedule: {schedule_id}")
        description = await a_describe_schedule(client, schedule_id)
        self.stdout.write(f"\nSchedule: {schedule_id}")
        self.stdout.write(
            f"  State: {'paused' if description.schedule.state.paused else 'running'}"
        )
        self.stdout.write(f"  Note: {description.schedule.state.note or 'N/A'}")
        if description.info.recent_actions:
            self.stdout.write(
                f"  Recent actions: {len(description.info.recent_actions)}"
            )
        if description.info.next_action_times:
            next_time = description.info.next_action_times[0]
            self.stdout.write(f"  Next run: {next_time}")
