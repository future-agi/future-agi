"""Erase Topics data for a customer's erasure request.

No general customer-erasure entry point exists (erase_metric_data only
queues derived-store cleanup), so Topics has its own: it removes for good
the Topics readings of the listed sessions, traces or end users of one
project, with their topic assignments, map points and the quotes citing
them. Subject ids come from a private JSON file, never the command line,
and are never echoed.

``--scope project`` takes no file. It removes every reading and every topic
of a project whose Topics is off, so that turning Topics on again finds its
topics anew and reads its last 30 days from the start, at most 20,000 sessions
of them. That is how sessions read by an earlier release get the present
release's reading, and it uses AI credits as the first time did. Where a start
would not read back what Topics holds of those days (it holds more, or the
credits left do not cover it), nothing is erased without ``--accept-loss``.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from tracer.services.private_boundary_log import PrivateBoundaryLogger

private_logger = PrivateBoundaryLogger(__name__)

PROJECT = "project"
SCOPES = ("sessions", "traces", "users", PROJECT)
NOT_IN_ORGANIZATION = "Project is not in the organization."
DID_NOT_RUN = "Erasure did not run. Check the project and the subjects file."
NEEDS_FILE = "Give --subjects-file with this scope."
TAKES_NO_FILE = "--scope project takes no --subjects-file."
TOPICS_ON = "Topics is on for this project. Turn it off first."
NOT_FINISHED = "Erasure did not finish. Run it again."
NOTHING_ERASED = "Nothing was erased. Add --accept-loss to erase it all the same."
ONLY_WITH_PROJECT = "--accept-loss goes with --scope project."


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
        "of one project. Subject ids come from a private JSON array file. With "
        "--scope project, erase every reading and topic of a project whose "
        "Topics is off, so that turning it on reads the project's last 30 days "
        "from the start, at most 20,000 sessions of them."
    )

    def add_arguments(self, parser):
        parser.add_argument("--organization", required=True)
        parser.add_argument("--project", required=True)
        parser.add_argument("--scope", required=True, choices=SCOPES)
        parser.add_argument(
            "--subjects-file",
            help=(
                "Private JSON array of subject ids; never place ids on the "
                "command line. Required except with --scope project."
            ),
        )
        parser.add_argument(
            "--accept-loss",
            action="store_true",
            help=(
                "With --scope project: erase also where turning Topics on would "
                "not read back what it holds of the last 30 days (more than "
                "20,000 readings, or too few AI credits left to read them again)."
            ),
        )

    def handle(self, *args, **options):
        from tracer.models.project import Project

        organization_id = options["organization"]
        project_id = options["project"]
        whole = options["scope"] == PROJECT
        if whole == bool(options["subjects_file"]):
            raise CommandError(TAKES_NO_FILE if whole else NEEDS_FILE)
        if options["accept_loss"] and not whole:
            raise CommandError(ONLY_WITH_PROJECT)
        try:
            in_organization = Project._base_manager.filter(
                pk=project_id, organization_id=organization_id
            ).exists()
        except Exception as exc:  # noqa: BLE001 - a malformed id; never echoed
            private_logger.exception("topics_erasure_failed", exc)
            raise CommandError(DID_NOT_RUN) from None
        if not in_organization:
            raise CommandError(NOT_IN_ORGANIZATION)
        from tracer.services.topics import erasure

        if whole:
            try:
                erased = erasure.erase_project(
                    project_id, accept_loss=options["accept_loss"]
                )
            except erasure.TopicsOn:
                raise CommandError(TOPICS_ON) from None
            except erasure.NotReadAgain as lost:
                raise CommandError(f"{lost} {NOTHING_ERASED}") from None
            except Exception as exc:  # noqa: BLE001 - details stay out of the output
                private_logger.exception("topics_erasure_failed", exc)
                raise CommandError(NOT_FINISHED) from None
            self.stdout.write(f"Erased {erased} Topics rows.")
            return
        try:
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
