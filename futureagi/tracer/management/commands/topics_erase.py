"""Erase Topics data for a customer's erasure request.

No general customer-erasure entry point exists (erase_metric_data only
queues derived-store cleanup), so Topics has its own: it removes for good
the Topics readings of the listed sessions, traces or end users of one
project, with their topic assignments, map points and the quotes citing
them. Subject ids come from a private JSON file, never the command line,
and are never echoed.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from tracer.services.private_boundary_log import PrivateBoundaryLogger

private_logger = PrivateBoundaryLogger(__name__)

SCOPES = ("sessions", "traces", "users")
NOT_IN_ORGANIZATION = "Project is not in the organization."
DID_NOT_RUN = "Erasure did not run. Check the project and the subjects file."


def _subjects(path: str) -> list[str]:
    subjects = json.loads(Path(path).read_text())
    if not isinstance(subjects, list):
        raise ValueError("The subjects file holds a JSON array.")
    return [
        str(subject).strip()
        for subject in subjects
        if isinstance(subject, (str, int)) and str(subject).strip()
    ]


class Command(BaseCommand):
    help = (
        "Erase the Topics readings of the listed sessions, traces or end users "
        "of one project. Subject ids come from a private JSON array file."
    )

    def add_arguments(self, parser):
        parser.add_argument("--organization", required=True)
        parser.add_argument("--project", required=True)
        parser.add_argument("--scope", required=True, choices=SCOPES)
        parser.add_argument(
            "--subjects-file",
            required=True,
            help=(
                "Private JSON array of subject ids; never place ids on the "
                "command line."
            ),
        )

    def handle(self, *args, **options):
        from tracer.models.project import Project

        organization_id = options["organization"]
        project_id = options["project"]
        try:
            in_organization = Project._base_manager.filter(
                pk=project_id, organization_id=organization_id
            ).exists()
        except Exception as exc:  # noqa: BLE001 - a malformed id; never echoed
            private_logger.exception("topics_erasure_failed", exc)
            raise CommandError(DID_NOT_RUN) from None
        if not in_organization:
            raise CommandError(NOT_IN_ORGANIZATION)
        try:
            from tracer.services.topics import erasure

            subjects = _subjects(options["subjects_file"])
            if options["scope"] == "users":
                unit_ids = erasure.unit_ids_for_users(project_id, subjects)
            else:
                unit_ids = subjects
            erased = erasure.erase_for_request(project_id, unit_ids)
        except Exception as exc:  # noqa: BLE001 - details stay out of the output
            private_logger.exception("topics_erasure_failed", exc)
            raise CommandError(DID_NOT_RUN) from None
        self.stdout.write(f"Erased {erased} Topics rows.")
