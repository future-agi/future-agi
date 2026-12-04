"""Replay a scripted fake ALK guest against a hosted harness job.

Usage:
    python manage.py simulate_fake_guest --job <uuid> --script voice_vapi_happy --speed 10
    python manage.py simulate_fake_guest --job <uuid> --script voice_provider_429 --speed 5 --base-url http://127.0.0.1:8000
    python manage.py simulate_fake_guest --list-scripts
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from simulate.models import HostedHarnessJob
from simulate.testing.fake_guest import (
    FakeGuestDriverForbiddenError,
    FakeGuestReplayError,
    ScriptValidationError,
    ensure_fake_guest_allowed,
    list_scripts,
    replay_fake_guest,
)


class Command(BaseCommand):
    help = "Replay a scripted fake ALK guest run against a HostedHarnessJob."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--job",
            dest="job_id",
            help="UUID of the HostedHarnessJob to drive.",
        )
        parser.add_argument(
            "--script",
            dest="script_name",
            help="Bundled script name (without .yaml) or path to a YAML script.",
        )
        parser.add_argument(
            "--speed",
            type=float,
            default=1.0,
            help="Playback speed multiplier for script delays (0 for instant / no sleeps).",
        )
        parser.add_argument(
            "--base-url",
            dest="base_url",
            default=None,
            help="Optional HTTP base URL (e.g. http://127.0.0.1:8000). Uses in-process Django test client when omitted.",
        )
        parser.add_argument(
            "--cancel-timeout",
            dest="cancel_timeout",
            type=float,
            default=None,
            help=(
                "Seconds to wait at await_cancel steps for an external Stop request "
                "(defaults to 300 when --base-url is set, 0 otherwise)."
            ),
        )
        parser.add_argument(
            "--auto-provision",
            action="store_true",
            default=False,
            help="Automatically provision synthetic scenarios if the job has no pre-allocated executions.",
        )
        parser.add_argument(
            "--list-scripts",
            action="store_true",
            default=False,
            help="List available bundled fake-guest scripts and exit.",
        )

    def handle(self, *args, **options) -> None:
        if options["list_scripts"]:
            for name in list_scripts():
                self.stdout.write(name)
            return

        job_id = options["job_id"]
        script_name = options["script_name"]
        speed = options["speed"]
        if not job_id:
            raise CommandError("--job is required")
        if not script_name:
            raise CommandError("--script is required")
        if speed < 0:
            raise CommandError("--speed must be >= 0")
        cancel_timeout = options["cancel_timeout"]
        if cancel_timeout is None:
            cancel_timeout = 300.0 if options["base_url"] else 0.0
        if cancel_timeout < 0:
            raise CommandError("--cancel-timeout must be >= 0")

        try:
            ensure_fake_guest_allowed(require_explicit_test_flag=False)
            report = replay_fake_guest(
                job_id,
                script_name,
                base_url=options["base_url"],
                speed=speed,
                poll_db_cancel=bool(options["base_url"]),
                cancel_wait_timeout_s=cancel_timeout,
                auto_provision_if_empty=bool(options["auto_provision"]),
            )
        except (
            FakeGuestDriverForbiddenError,
            FakeGuestReplayError,
            ScriptValidationError,
            HostedHarnessJob.DoesNotExist,
            FileNotFoundError,
            ValueError,
        ) as exc:
            raise CommandError(str(exc)) from exc

        summary = {
            "script": report.script_name,
            "job_id": report.job_id,
            "attempt_id": report.attempt_id,
            "attempt_number": report.attempt_number,
            "events_sent": report.events_sent,
            "events_accepted": report.events_accepted,
            "events_rejected": len(report.rejected_events),
            "receipts_sent": report.receipts_sent,
            "artifacts_uploaded": report.artifacts_uploaded,
            "manifest_sent": report.manifest_sent,
            "final_job_state": report.final_job_state,
            "final_cancel_status": report.final_cancel_status,
            "cancel_received": report.cancel_received,
            "simulated_elapsed_s": round(report.simulated_elapsed_s, 3),
        }
        self.stdout.write(json.dumps(summary))
