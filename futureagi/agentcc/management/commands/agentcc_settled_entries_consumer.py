"""Provision a settled-entries consumer, or move its contract revision.

    manage.py agentcc_settled_entries_consumer provision --org <fa org id> \
        --subject-org-id <EE org alias> --consumer-id <id> \
        [--workspace <fa workspace id> --subject-workspace-id <EE workspace id>]
    manage.py agentcc_settled_entries_consumer set-revision \
        --consumer-id <id> --revision r2.1c|r2.1d
    manage.py agentcc_settled_entries_consumer quarantine --org <fa org id>

A new consumer is recorded at r2.1b. ``set-revision`` is the explicit
re-provisioning step; nothing else changes a consumer's revision, and a change
starts a new epoch (the consumer bootstraps again from sequence 0). ``quarantine`` lists the settled ledger rows the
stream cannot carry (counts by reason, entry ids): they are never streamed.
"""

import json

from django.core.management.base import BaseCommand, CommandError

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.models.settled_entries import (
    AgentccSettledEntriesConsumer,
    AgentccSettledEntryQuarantine,
    SettledEntriesRevision,
)
from agentcc.services import settled_entries as stream


def _describe(consumer) -> dict:
    return {
        "consumer_id": consumer.consumer_id,
        "organization": str(consumer.organization_id),
        "subject_org_id": consumer.subject_org_id,
        "contract_revision": consumer.contract_revision,
        "workspace": str(consumer.workspace_id) if consumer.workspace_id else None,
        "epoch": consumer.epoch,
    }


class Command(BaseCommand):
    help = "Provision a settled-entries consumer or move its contract revision."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        provision = sub.add_parser("provision")
        provision.add_argument("--org", required=True)
        provision.add_argument("--subject-org-id", required=True)
        provision.add_argument("--consumer-id", required=True)
        provision.add_argument("--workspace")
        provision.add_argument("--subject-workspace-id", default="")
        quarantine = sub.add_parser("quarantine")
        quarantine.add_argument("--org", required=True)
        revision = sub.add_parser("set-revision")
        revision.add_argument("--consumer-id", required=True)
        revision.add_argument(
            "--revision", required=True, choices=SettledEntriesRevision.values
        )

    def handle(self, *args, **options):
        if options["action"] == "quarantine":
            return self._quarantine(options)
        try:
            if options["action"] == "provision":
                consumer = self._provision(options)
            else:
                consumer = AgentccSettledEntriesConsumer.objects.get(
                    consumer_id=options["consumer_id"]
                )
                consumer = stream.set_contract_revision(consumer, options["revision"])
        except (
            ValueError,
            Organization.DoesNotExist,
            Workspace.DoesNotExist,
            AgentccSettledEntriesConsumer.DoesNotExist,
        ) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(_describe(consumer), sort_keys=True))

    def _provision(self, options):
        organization = Organization.objects.get(pk=options["org"])
        workspace = None
        if options["workspace"]:
            workspace = Workspace.no_workspace_objects.get(
                pk=options["workspace"], organization=organization
            )
        return stream.provision_consumer(
            organization,
            subject_org_id=options["subject_org_id"],
            consumer_id=options["consumer_id"],
            workspace=workspace,
            subject_workspace_id=options["subject_workspace_id"],
        )

    def _quarantine(self, options):
        try:
            organization = Organization.objects.get(pk=options["org"])
        except (Organization.DoesNotExist, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        rows = list(
            AgentccSettledEntryQuarantine.objects.filter(
                organization=organization
            ).order_by("created_at", "id")
        )
        by_reason: dict = {}
        for row in rows:
            by_reason[row.reason] = by_reason.get(row.reason, 0) + 1
        self.stdout.write(
            json.dumps(
                {
                    "organization": str(organization.pk),
                    "count": len(rows),
                    "by_reason": by_reason,
                    "entries": [
                        {"entry_id": str(row.entry_id), "reason": row.reason}
                        for row in rows
                    ],
                },
                sort_keys=True,
            )
        )
