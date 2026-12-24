"""Operator CLI to admit a manual production agent certification campaign.

Usage:
    python manage.py certification_campaign \\
        --organization <org-uuid> \\
        --suite production_agents_v2 \\
        --tier quick \\
        [--lane archive_agents] [--case-key strands_fastapi_mcp]
"""

from __future__ import annotations

import datetime
import hashlib
import json
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from accounts.models import Organization, Workspace
from simulate.services.certification import (
    CertificationError,
    compute_release_digest,
    create_campaign,
    is_org_allowlisted,
)


def _manual_deployment_identity(
    *,
    snapshot_name: str,
    snapshot_digest: str,
    nonce: str,
) -> tuple[str, dict]:
    identity_core = {
        "namespace": "manual-cli",
        "helm_release": {"name": "manual", "revision": 1},
        "components": [
            {
                "name": "futureagi-application-backend",
                "images": {"backend": f"manual/backend@sha256:{'0' * 64}"},
            },
            {
                "name": "futureagi-application-temporal-worker-simulation-runner",
                "images": {"runner": f"manual/runner@sha256:{'0' * 64}"},
            },
        ],
    }
    release_digest = compute_release_digest(identity_core)
    deployment_identity = {
        **identity_core,
        "release_digest": release_digest,
        "alk_snapshot": {"name": snapshot_name, "digest": snapshot_digest},
        "manual_nonce": nonce,
    }
    deployment_id = f"manual:{release_digest[:16]}:{snapshot_digest}:{nonce}"
    return deployment_id, deployment_identity


class Command(BaseCommand):
    help = "Admit a manual production agent certification campaign for an organization."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--organization",
            required=True,
            help="Organization UUID.",
        )
        parser.add_argument(
            "--workspace",
            default="",
            help="Optional workspace UUID (defaults to the org's first workspace).",
        )
        parser.add_argument(
            "--suite",
            default="production_agents_v2",
            help="Certification suite key (default: production_agents_v2).",
        )
        parser.add_argument(
            "--tier",
            choices=("quick", "full"),
            default="quick",
            help="Certification tier (quick or full).",
        )
        parser.add_argument(
            "--lane",
            action="append",
            dest="lanes",
            default=[],
            help="Limit campaign to one or more lanes (repeatable).",
        )
        parser.add_argument(
            "--case-key",
            action="append",
            dest="case_keys",
            default=[],
            help="Limit campaign to one or more case_keys (repeatable).",
        )
        parser.add_argument(
            "--nonce",
            default="",
            help="Optional manual deployment nonce (default: UTC timestamp).",
        )

    def handle(self, *args, **options) -> None:
        del args
        try:
            org = Organization.objects.get(id=options["organization"])
        except Exception as exc:
            raise CommandError(
                f"organization {options['organization']!r} not found"
            ) from exc

        if not is_org_allowlisted(org):
            raise CommandError(
                f"organization {org.id} is not in PRODUCTION_CERTIFICATION_ORG_ALLOWLIST"
            )

        workspace = None
        if options["workspace"]:
            workspace = Workspace.objects.filter(
                organization=org, id=options["workspace"]
            ).first()
            if workspace is None:
                raise CommandError(
                    f"workspace {options['workspace']!r} not found in organization {org.id}"
                )
        else:
            workspace = (
                Workspace.objects.filter(organization=org)
                .order_by("created_at", "id")
                .first()
            )

        snapshot_name = str(
            getattr(settings, "E2B_HARNESS_TEMPLATE", "")
            or getattr(settings, "ALK_HOSTED_TEMPLATE", "")
            or "alk-hosted-local"
        ).strip()
        snapshot_digest = str(
            getattr(settings, "E2B_HARNESS_TEMPLATE_DIGEST", "")
            or hashlib.sha256(snapshot_name.encode()).hexdigest()[:16]
        ).strip()
        nonce = options["nonce"].strip() or datetime.datetime.now(
            datetime.UTC
        ).strftime("%Y%m%dT%H%M%SZ")

        deployment_id, deployment_identity = _manual_deployment_identity(
            snapshot_name=snapshot_name,
            snapshot_digest=snapshot_digest,
            nonce=nonce,
        )
        try:
            campaign, created = create_campaign(
                org,
                workspace,
                deployment_id=deployment_id,
                deployment_identity=deployment_identity,
                suite_key=options["suite"],
                tier=options["tier"],
                lanes=options["lanes"] or None,
                case_keys=options["case_keys"] or None,
                requested_by="cli:certification_campaign",
                request_key=f"cli:{uuid.uuid4()}",
            )
        except CertificationError as exc:
            raise CommandError(f"{exc.code}: {exc.message}") from exc

        self.stdout.write(
            json.dumps(
                {
                    "campaign_id": str(campaign.id),
                    "created": created,
                    "state": campaign.state,
                    "tier": campaign.tier,
                    "suite_key": campaign.suite_key,
                    "cases_total": campaign.cases_total,
                    "max_active_cases": campaign.max_active_cases,
                    "deployment_id": campaign.deployment_id,
                },
                indent=2,
            )
        )
