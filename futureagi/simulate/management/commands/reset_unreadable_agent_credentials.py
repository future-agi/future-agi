"""Reset unreadable stored endpoint credential sets for one agent.

Dry-run by default; pass ``--apply`` (or ``--confirm``) to persist changes.
Never prints or logs any credential values.
"""

from __future__ import annotations

import json
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from simulate.services.reset_unreadable_credentials import (
    UnreadableCredentialsResetError,
    reset_unreadable_agent_credentials,
)


class Command(BaseCommand):
    help = (
        "Inspect and optionally clear unreadable runtime credential sets for a "
        "single agent. Dry-run by default; pass --apply or --confirm to write."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--agent-id",
            required=True,
            help="UUID of the AgentDefinition to inspect or reset.",
        )
        parser.add_argument(
            "--provider",
            default=None,
            help="Optional provider name check; defaults to the agent's provider.",
        )
        parser.add_argument(
            "--apply",
            "--confirm",
            action="store_true",
            dest="apply",
            help="Persist changes. Without this flag, runs in dry-run mode.",
        )
        parser.add_argument(
            "--allow-multi-agent",
            action="store_true",
            dest="allow_multi_agent",
            help=(
                "Allow writes even if other agents also have unreadable credential "
                "sets."
            ),
        )
        parser.add_argument(
            "--expected-runtime-ids",
            nargs="*",
            default=None,
            help="Optional list of expected unreadable runtime UUIDs to verify.",
        )

    def handle(self, *args, **options):
        try:
            agent_id = UUID(str(options["agent_id"]))
        except ValueError as exc:
            raise CommandError(f"Invalid --agent-id: {exc}") from exc

        try:
            result = reset_unreadable_agent_credentials(
                agent_id,
                provider=options["provider"],
                apply=bool(options["apply"]),
                allow_multi_agent=bool(options["allow_multi_agent"]),
                expected_runtime_ids=options["expected_runtime_ids"],
            )
        except UnreadableCredentialsResetError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(json.dumps(result))
