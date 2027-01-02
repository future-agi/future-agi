"""Freeze the corrections that v2 agent judges of one organization see as examples.

    manage.py build_calibration_set --template <id> --organization <id> [--publish]

Collects the organization's current corrections of one eval template, its own or a
built-in one, and stores their ids and vector revisions as a new version. Nothing
runs this by itself. Without --publish the set is a draft that no judge reads.

An installed product runs it as an operator job, in the backend container so that
it has the settings of the workers:

    SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator \\
    NO_STARTUP_DB_MUTATIONS=false python manage.py build_calibration_set ...
"""

from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from accounts.models.organization import Organization
from model_hub.models.agent_engine import EvalCalibrationSet
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, Feedback
from model_hub.services.eval_calibration import feedback_vector_revisions


class Command(BaseCommand):
    help = "Build a versioned calibration set; publish it only when asked."

    def add_arguments(self, parser):
        parser.add_argument("--template", required=True, type=uuid.UUID)
        parser.add_argument("--organization", required=True, type=uuid.UUID)
        parser.add_argument("--publish", action="store_true")
        parser.add_argument("--by", help="Email of the person who decided this.")

    def handle(self, *args, **options):
        template_id, organization_id = options["template"], options["organization"]
        if not Organization.objects.filter(id=organization_id).exists():
            raise CommandError("There is no organization with that id.")
        # Built-in templates belong to no organization; everybody corrects them.
        template = EvalTemplate.no_workspace_objects.filter(
            Q(organization_id=organization_id)
            | Q(organization__isnull=True, owner=OwnerChoices.SYSTEM.value),
            id=template_id,
        )
        if not template.exists():
            raise CommandError(
                "That template is neither built in nor owned by that organization."
            )
        person = None
        if options["by"]:
            users = get_user_model().objects.filter(email__iexact=options["by"])
            person = users.first()
            if person is None:
                raise CommandError("--by names nobody with an account here.")

        corrections = [
            str(feedback_id)
            for feedback_id in Feedback.no_workspace_objects.filter(
                eval_template_id=template_id, organization_id=organization_id
            )
            .order_by("created_at", "id")
            .values_list("id", flat=True)
        ]
        revisions = feedback_vector_revisions(
            corrections, eval_template_id=template_id, organization_id=organization_id
        )
        entries = [
            {"feedback_id": feedback_id, "revision": revisions[feedback_id]}
            for feedback_id in corrections
            if feedback_id in revisions
        ]
        with transaction.atomic():
            # Two builds at once get two versions.
            template.select_for_update(of=("self",)).get()
            last = EvalCalibrationSet.objects.filter(
                eval_template_id=template_id, organization_id=organization_id
            ).aggregate(version=Max("version"))["version"]
            calibration = EvalCalibrationSet(
                eval_template_id=template_id,
                organization_id=organization_id,
                version=(last or 0) + 1,
                entries=entries,
                created_by=person,
                published_at=timezone.now() if options["publish"] else None,
            )
            calibration.save()
        self.stdout.write(
            f"version={calibration.version} count={len(entries)}"
            # No vector holds their present text, so no judge could see them.
            f" without_vector={len(corrections) - len(entries)}"
            f" published={'yes' if options['publish'] else 'no'}"
        )
