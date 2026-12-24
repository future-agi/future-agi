"""Build-from-scratch environment design runner (Lane 6)."""

from __future__ import annotations

import hashlib
from typing import Any

from django.utils import timezone

from simulate.services.certification_runners.base import CaseRunner, Submission
from simulate.services.certification_runners.hosted_job import start_gateway_for_job

_MAX_ADVANCES = 3


class DesignRunner(CaseRunner):
    """Admit a build-from-scratch environment design and auto-approve its proposal."""

    kind = "design"

    def submit(self, case: Any, campaign: Any) -> Submission:
        from simulate.models import CertificationCase
        from simulate.services.certification import case_certification_metadata
        from simulate.services.harness_provider import admit_design_job

        if case.hosted_harness_job_id is not None:
            case.state = CertificationCase.State.RUNNING
            if case.started_at is None:
                case.started_at = timezone.now()
            case.save(update_fields=["state", "started_at", "updated_at"])
            start_gateway_for_job(case.hosted_harness_job, allow_design_hold=True)
            return Submission(
                job=case.hosted_harness_job, settled=False, run_after_build=False
            )

        flow = (case.spec or {}).get("flow") or {}
        name = str(flow.get("name") or f"cert-design-{str(campaign.id)[:8]}")
        requirements = str(flow.get("requirements") or "")
        job, _created = admit_design_job(
            campaign.organization,
            campaign.workspace,
            name=name,
            requirements=requirements,
            idempotency_key=case.idempotency_key,
            modality=flow.get("modality"),
            personal_data_mode=flow.get("personal_data_mode"),
            template_suite_id=flow.get("template_suite_id"),
            extra_metadata={
                "certification": case_certification_metadata(case, campaign)
            },
        )
        case.hosted_harness_job = job
        case.state = CertificationCase.State.RUNNING
        if case.started_at is None:
            case.started_at = timezone.now()
        case.save(
            update_fields=[
                "hosted_harness_job",
                "state",
                "started_at",
                "updated_at",
            ]
        )
        start_gateway_for_job(job, allow_design_hold=True)
        return Submission(job=job, settled=False, run_after_build=False)

    def advance(self, case: Any, campaign: Any) -> bool:
        """Auto-approve an open design proposal in the job's conversation."""
        del campaign
        from simulate.models import HostedHarnessConversation, HostedHarnessJob
        from simulate.services.hosted_harness_conversation import enqueue_message
        from simulate.services.hosted_harness_ingress import _public_base_url

        job = case.hosted_harness_job
        if job is None:
            return False
        job.refresh_from_db()
        if job.state in {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }:
            return False

        detail = dict(case.failure_detail or {})
        advances = int(detail.get("advances") or 0)
        if advances >= _MAX_ADVANCES:
            return False

        conversation = HostedHarnessConversation.no_workspace_objects.filter(
            job=job, deleted=False
        ).first()
        if conversation is None:
            return False
        blocking = (
            conversation.messages.filter(
                kind__in=("propose_design", "ask_user_question", "request_approval"),
            )
            .order_by("-sequence")
            .first()
        )
        if blocking is None:
            return False
        seen_ids = set(detail.get("answered_message_ids") or [])
        msg_id = str(blocking.id)
        if msg_id in seen_ids:
            return False

        key_hash = hashlib.sha256(
            str(case.idempotency_key).encode("utf-8")
        ).hexdigest()[:40]
        enqueue_message(
            job,
            content="Looks good, proceed with this design.",
            client_request_id=f"cert-adv:{key_hash}:{advances + 1}",
            kind="user_message",
            reply_to=blocking.id,
            base_url=_public_base_url(),
        )
        seen_ids.add(msg_id)
        detail["advances"] = advances + 1
        detail["answered_message_ids"] = sorted(seen_ids)
        case.failure_detail = detail
        case.save(update_fields=["failure_detail", "updated_at"])
        return True
