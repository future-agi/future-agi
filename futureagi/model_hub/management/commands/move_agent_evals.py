"""Move one eval task or dataset evaluation to another kind of grading, on purpose.

    manage.py move_agent_evals --kind eval_task --id <task id> [--by <email>]

A task or column with old results keeps legacy grading when its organization is
switched to a v2 engine, so that its scores stay comparable. This command ends that:
its next results are graded with the profile of the organization's current setting.

An installed product runs it as an operator job, in the backend container so that
it has the settings of the workers:

    SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator \\
    NO_STARTUP_DB_MUTATIONS=false python manage.py move_agent_evals ...
"""

from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ee.agent_runtime.selection import resolve_engine
from model_hub.models.agent_engine import AgentEngineGroup
from model_hub.services.agent_engine_groups import group_organization


class Command(BaseCommand):
    help = "Move an eval task or a dataset evaluation to the current grading profile."

    def add_arguments(self, parser):
        parser.add_argument(
            "--kind", required=True, choices=AgentEngineGroup.Kind.values
        )
        parser.add_argument("--id", required=True, type=uuid.UUID, dest="object_id")
        parser.add_argument(
            "--profile",
            choices=AgentEngineGroup.Profile.values,
            help="Default: the profile of the organization's current setting.",
        )
        parser.add_argument("--by", help="Email of the person who decided this.")

    def handle(self, *args, **options):
        kind, object_id = options["kind"], options["object_id"]
        organization_id = group_organization(kind, object_id)
        if organization_id is None:
            raise CommandError(f"There is no {kind} with the id {object_id}.")
        choice = resolve_engine(organization_id, "eval")
        profile = options["profile"] or choice.profile
        if not options["profile"] and not choice.v2:
            # Also what a one-shot process sees that does not have the settings of
            # the workers.
            raise CommandError(
                "This process sees the engine 'python' for that organization. "
                "Set AGENT_ENGINE_EVAL or AGENT_ENGINE_ORGS as the workers have it, "
                "or ask for the old grading with --profile legacy."
            )
        person = None
        if options["by"]:
            users = get_user_model().objects.filter(email__iexact=options["by"])
            person = users.first()
            if person is None:
                raise CommandError("--by names nobody with an account here.")

        now = timezone.now()
        with transaction.atomic():
            # No row: nobody has asked since the switch. Its old results do not have
            # to be read for a decision that a person has made.
            group, created = AgentEngineGroup.objects.select_for_update().get_or_create(
                kind=kind,
                object_id=object_id,
                defaults={
                    "organization_id": organization_id,
                    "profile": profile,
                    "moved_at": now,
                    "moved_by": person,
                },
            )
            before = "undecided" if created else group.profile
            if group.profile != profile:
                group.profile = profile
                group.moved_at = now
                group.moved_by = person
                group.save(update_fields=["profile", "moved_at", "moved_by"])
        self.stdout.write(
            f"{kind} {object_id}: {before} -> {profile}"
            f" (engine {choice.name}, {choice.reason})"
        )
