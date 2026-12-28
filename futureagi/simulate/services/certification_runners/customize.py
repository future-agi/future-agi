"""Ready-environment customization runner with park-and-continue support (Lane 6)."""

from __future__ import annotations

from typing import Any

from django.utils import timezone

from simulate.services.certification_runners.base import CaseRunner, Submission
from simulate.services.certification_runners.hosted_agent import (
    resolve_system_release_suite,
)
from simulate.services.certification_runners.hosted_job import start_gateway_for_job

_MAX_CONTINUES = 2


class CustomizeRunner(CaseRunner):
    """Customize a prebuilt system release via ``admit_customization_job`` and ``continue_customization``."""

    kind = "customize"

    def submit(self, case: Any, campaign: Any) -> Submission:
        from simulate.models import CertificationCase
        from simulate.services.certification import case_certification_metadata
        from simulate.services.harness_provider import admit_customization_job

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
        suite = resolve_system_release_suite(
            campaign.organization, campaign.workspace, flow
        )
        name = str(flow.get("name") or f"cert-custom-{str(campaign.id)[:8]}")
        change = str(
            flow.get("change")
            or "Add a brief escalation rule requiring supervisor approval for wire transfers over $10,000."
        )
        job, _awaiting_review = admit_customization_job(
            campaign.organization,
            campaign.workspace,
            suite_id=str(suite.id),
            name=name,
            change=change,
            idempotency_key=case.idempotency_key,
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
        """Continue a parked customization copy through ``continue_customization``."""
        del campaign
        from simulate.models import HostedHarnessJob
        from simulate.services.harness_releases import (
            continuable_customization,
            continue_customization,
        )

        job = case.hosted_harness_job
        if job is None:
            return False
        job.refresh_from_db()
        if job.state != HostedHarnessJob.State.PARKED and not continuable_customization(
            job
        ):
            return False

        flow = (case.spec or {}).get("flow") or {}
        if not flow.get("auto_continue", True):
            return False
        detail = dict(case.failure_detail or {})
        continues = int(detail.get("continues") or 0)
        if continues >= int(flow.get("max_continues", _MAX_CONTINUES)):
            return False

        job, queued = continue_customization(job)
        if queued:
            start_gateway_for_job(job, allow_design_hold=True)
            detail["continues"] = continues + 1
            case.failure_detail = detail
            case.save(update_fields=["failure_detail", "updated_at"])
            return True
        return False
