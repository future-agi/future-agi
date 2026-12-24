"""Operator command: give one organization the demo workspace a new sign-up gets.

Sign-up records a ``DemoSeedRequest`` for each new organization and the
seeding activity fills it in (``accounts.demo_seeding``). An organization that
never went through that path, such as one minted for end-to-end tests, starts
empty. This command records the same request for one organization and hands it
to the same seeding, so the data are the same synthetic demo fixtures. It never
seeds an organization twice.
"""

import argparse
import contextlib
import json
import logging
import sys
import time
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.demo_seed import DemoSeedRequest
from accounts.models.organization_membership import OrganizationMembership
from tfc.constants.levels import Level

COMMAND = "seed_demo_workspace"
POLL_SECONDS = 1

QUEUED = "queued"
IN_FLIGHT = "in_flight"
COMPLETED = "completed"
STOPPED = "stopped"

ADMIN_ROLE_NAMES = [
    name for level, name in Level.LEVEL_TO_ORG_STRING.items() if level >= Level.ADMIN
]


def _seconds(value):
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number of seconds") from None
    if seconds < 0:
        raise argparse.ArgumentTypeError("must be 0 or more seconds")
    return seconds


def _active_admins():
    """Active admin memberships of active people, earliest account first."""
    return (
        OrganizationMembership.no_workspace_objects.filter(
            is_active=True,
            deleted=False,
            removed_at__isnull=True,
            user__is_active=True,
        )
        .filter(
            Q(level__gte=Level.ADMIN) | Q(level__isnull=True, role__in=ADMIN_ROLE_NAMES)
        )
        .select_related("organization", "user")
        .order_by("user__created_at", "joined_at", "pk")
    )


def _earlier_demo_data(organization):
    """Which demo stages an earlier release already seeded without a request.

    Before seed requests existed, sign-up seeded inline and recorded nothing.
    Rows the owner deleted since still count: they are never seeded again.
    """
    from model_hub.models.develop_dataset import Dataset
    from tracer.models.project import Project, ProjectSourceChoices

    demo = ProjectSourceChoices.DEMO.value
    traces = Project._base_manager.filter(
        organization=organization, source=demo
    ).exists()
    datasets = Dataset._base_manager.filter(
        organization=organization, source=demo
    ).exists()
    return traces, datasets


@contextlib.contextmanager
def _logs_to_stderr():
    """Keep stdout for the JSON line: log handlers on stdout write to stderr."""
    moved = []
    loggers = [logging.getLogger()] + [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    ]
    for logger in loggers:
        for handler in logger.handlers:
            if (
                isinstance(handler, logging.StreamHandler)
                and handler.stream is sys.stdout
            ):
                moved.append(handler)
                handler.setStream(sys.stderr)
    try:
        yield
    finally:
        for handler in moved:
            handler.setStream(sys.stdout)


def _status(request):
    if request.completed_at is None:
        return IN_FLIGHT
    if request.traces_seeded and request.datasets_seeded:
        return COMPLETED
    return STOPPED


class Command(BaseCommand):
    help = (
        "Seeds the demo workspace (the demo project, traces and dataset a new "
        "sign-up gets, from the same synthetic fixtures) for one organization: "
        "the one given with --org, the one of the account given with "
        "--admin-email, or the one of the earliest active admin with "
        "--first-admin. It records the organization's demo seed request and "
        "hands it to the seeding worker; the recovery schedule retries it if "
        "the worker is not reachable yet. It never seeds an organization twice: "
        "an organization whose seed is in flight, finished or stopped is "
        "reported and left unchanged. Runs only where database changes are "
        "authorized, like bootstrap_install."
    )

    def add_arguments(self, parser):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument(
            "--org",
            metavar="UUID",
            help="Seed this organization (its id).",
        )
        target.add_argument(
            "--admin-email",
            metavar="EMAIL",
            help=(
                "Seed the organization whose default workspace this active "
                "Owner or Admin works in; the account owns the demo data."
            ),
        )
        target.add_argument(
            "--first-admin",
            action="store_true",
            help=(
                "Seed the organization of the earliest active Owner or Admin, "
                "the install's first admin."
            ),
        )
        parser.add_argument(
            "--wait",
            type=_seconds,
            default=0,
            metavar="SECONDS",
            help=(
                "Wait up to SECONDS for the seed to finish; exit non-zero if it "
                "stops or is still running then. 0 (the default) only queues it."
            ),
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help='Print only {"org_id", "request_id", "status"} as one JSON line.',
        )

    def handle(self, *args, **options):
        from model_hub.apps import explicit_management_mutation_authorized

        if not explicit_management_mutation_authorized(["manage.py", COMMAND]):
            raise CommandError(
                "Database changes are not authorized in this process. Run it "
                "with NO_STARTUP_DB_MUTATIONS=false outside a hosted deployment, "
                "or as a one-shot operator job (SERVICE_TYPE=bootstrap and "
                "STARTUP_DB_MUTATION_MODE=operator), as for bootstrap_install.",
                returncode=1,
            )
        with _logs_to_stderr() if options["json"] else contextlib.nullcontext():
            self._seed(options)

    def _seed(self, options):
        organization, user = self._target(options)

        with transaction.atomic():
            request = (
                DemoSeedRequest.objects.select_for_update()
                .filter(organization=organization)
                .first()
            )
            if request is not None:
                status = _status(request)
            else:
                if user is None:
                    user = self._owner(organization)
                traces, datasets = _earlier_demo_data(organization)
                request, created = DemoSeedRequest.objects.get_or_create(
                    organization=organization,
                    defaults={
                        "user": user,
                        "traces_seeded": traces,
                        "datasets_seeded": datasets,
                        "completed_at": timezone.now() if traces and datasets else None,
                    },
                )
                status = _status(request)
                if created and status == IN_FLIGHT:
                    organization_id = organization.id
                    transaction.on_commit(
                        lambda: _dispatch(organization_id), robust=True
                    )
                    status = QUEUED

        if options["wait"] and status in (QUEUED, IN_FLIGHT):
            status = self._wait(organization.id, options["wait"])

        self._report(organization.id, request.pk, status, options["json"])

        if options["wait"] and status == STOPPED:
            raise CommandError(
                "The demo seed stopped after a lasting failure. Fix the cause, "
                f"then run manage.py restart_demo_seeding --organization "
                f"{organization.id}.",
                returncode=1,
            )
        if options["wait"] and status != COMPLETED:
            raise CommandError(
                f"The demo seed is still running after {options['wait']} "
                "seconds; the recovery schedule keeps running it.",
                returncode=1,
            )

    @staticmethod
    def _owner(organization):
        """The account a new request records as the demo data's owner."""
        admin = _active_admins().filter(organization=organization).first()
        if admin is None:
            raise CommandError(
                f"Organization {organization.id} has no active Owner or Admin "
                "to own the demo data.",
                returncode=1,
            )
        return admin.user

    def _target(self, options):
        """The organization to seed and the account that owns its demo data."""
        if options["org"] is not None:
            try:
                organization_id = uuid.UUID(str(options["org"]))
            except ValueError:
                raise CommandError(
                    "The --org value is not an organization id (a UUID).",
                    returncode=2,
                ) from None
            organization = Organization.objects.filter(pk=organization_id).first()
            if organization is None:
                raise CommandError(
                    f"No organization has the id {organization_id}.", returncode=1
                )
            return organization, None

        if options["admin_email"] is not None:
            email = options["admin_email"].strip()
            user = User.objects.filter(email__iexact=email, is_active=True).first()
            if user is None:
                raise CommandError(
                    "No active user has the email address given with --admin-email.",
                    returncode=1,
                )
            organization = self._default_workspace_organization(user)
            if organization is None:
                raise CommandError(
                    "The user given with --admin-email is not an active Owner or "
                    "Admin of an organization whose default workspace they work in.",
                    returncode=1,
                )
            return organization, user

        admin = _active_admins().first()
        if admin is None:
            raise CommandError(
                "No active admin exists yet. Create the first one (manage.py "
                "create_user), then run this again.",
                returncode=1,
            )
        return admin.organization, admin.user

    @staticmethod
    def _default_workspace_organization(user):
        """The earliest-joined organization the user administers and whose
        default workspace they work in."""
        from accounts.models.workspace import WorkspaceMembership

        default_workspace_orgs = WorkspaceMembership.no_workspace_objects.filter(
            user=user,
            is_active=True,
            workspace__is_default=True,
            workspace__is_active=True,
            workspace__deleted=False,
        ).values("workspace__organization_id")
        admin = (
            _active_admins()
            .filter(user=user, organization_id__in=default_workspace_orgs)
            .order_by("joined_at", "pk")
            .first()
        )
        if admin is not None:
            return admin.organization
        # Freshly-signed-up orgs may not have initialized a default workspace
        # row yet; fall back to active admin orgs unless the user has an
        # inactive default-workspace membership there.
        inactive_default_orgs = WorkspaceMembership.no_workspace_objects.filter(
            user=user,
            is_active=False,
            workspace__is_default=True,
        ).values("workspace__organization_id")
        fallback = (
            _active_admins()
            .filter(user=user)
            .exclude(organization_id__in=inactive_default_orgs)
            .order_by("joined_at", "pk")
            .first()
        )
        return fallback.organization if fallback else None

    @staticmethod
    def _wait(organization_id, seconds):
        from tfc.routers import force_primary

        deadline = time.monotonic() + seconds
        while True:
            with force_primary():
                request = DemoSeedRequest.objects.get(organization_id=organization_id)
            status = _status(request)
            if status != IN_FLIGHT or time.monotonic() >= deadline:
                return status
            time.sleep(POLL_SECONDS)

    def _report(self, organization_id, request_id, status, as_json):
        if as_json:
            self.stdout.write(
                json.dumps(
                    {
                        "org_id": str(organization_id),
                        "request_id": str(request_id),
                        "status": status,
                    }
                )
            )
            return
        messages = {
            QUEUED: (
                f"Queued the demo workspace seed for organization "
                f"{organization_id}; the seeding worker fills it in the background."
            ),
            IN_FLIGHT: (
                f"The demo workspace seed for organization {organization_id} is "
                "already in flight; nothing new was queued."
            ),
            COMPLETED: (
                f"The demo workspace for organization {organization_id} is "
                "already seeded; nothing to do."
            ),
            STOPPED: (
                f"The demo workspace seed for organization {organization_id} "
                "stopped after a lasting failure; nothing was queued. Fix the "
                "cause, then run manage.py restart_demo_seeding --organization "
                f"{organization_id}."
            ),
        }
        self.stdout.write(messages[status])


def _dispatch(organization_id):
    from accounts.utils import _dispatch_demo_seeding

    _dispatch_demo_seeding(organization_id)
