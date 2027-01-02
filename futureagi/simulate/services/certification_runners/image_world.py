"""Container image world certification runner (Lane 6)."""

from __future__ import annotations

from typing import Any

from django.utils import timezone

from simulate.services.certification_runners.base import CaseRunner, Submission
from simulate.services.certification_runners.hosted_job import start_gateway_for_job


class ImageWorldRunner(CaseRunner):
    """Inspect a pinned container image, approve all review sections, claim, and build."""

    kind = "image_world"

    def submit(self, case: Any, campaign: Any) -> Submission:
        from simulate.models import CertificationCase, HostedHarnessJob
        from simulate.services.certification import (
            CertificationError,
            case_certification_metadata,
        )
        from simulate.services.harness_image_worlds import (
            REVIEW_SECTIONS,
            bind_image_world_build,
            claim_image_world_build,
            inspect_image_world,
            release_image_world_claim,
            review_image_world,
        )
        from simulate.services.harness_provider import admit_design_payload

        if case.hosted_harness_job_id is not None:
            case.state = CertificationCase.State.RUNNING
            if case.started_at is None:
                case.started_at = timezone.now()
            case.save(update_fields=["state", "started_at", "updated_at"])
            start_gateway_for_job(case.hosted_harness_job, allow_design_hold=True)
            return Submission(
                job=case.hosted_harness_job, settled=False, run_after_build=False
            )

        existing = HostedHarnessJob.no_workspace_objects.filter(
            organization=campaign.organization,
            idempotency_key=case.idempotency_key,
        ).first()
        if existing is not None:
            case.hosted_harness_job = existing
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
            start_gateway_for_job(existing, allow_design_hold=True)
            return Submission(job=existing, settled=False, run_after_build=False)

        flow = (case.spec or {}).get("flow") or {}
        image_ref = str(flow.get("image_ref") or "").strip()
        runtime = str(flow.get("runtime") or "sqlite_mcp").strip()
        if not image_ref:
            raise CertificationError(
                "image_ref_missing",
                f"case {case.case_key}: flow.image_ref is required",
                status_code=422,
            )
        name = str(flow.get("name") or f"cert-img-{str(campaign.id)[:8]}")

        inspection = inspect_image_world(
            campaign.organization,
            campaign.workspace,
            None,
            image_ref=image_ref,
            runtime=runtime,
            name=name,
            schema_sql=flow.get("schema_sql"),
            mcp_tools=flow.get("mcp_tools"),
            openapi_spec=flow.get("openapi_spec"),
        )
        for section in REVIEW_SECTIONS:
            inspection = review_image_world(inspection, section=section, approved=True)

        build = claim_image_world_build(inspection, name=name)
        if build.existing_job is not None:
            job = build.existing_job
        else:
            if build.payload is None:
                release_image_world_claim(
                    inspection, claim_updated_at=build.claim_updated_at
                )
                raise CertificationError(
                    "build_payload_missing",
                    "container image build payload was not prepared",
                    status_code=500,
                )
            payload = dict(build.payload)
            payload["metadata"] = {
                **(payload.get("metadata") or {}),
                "certification": case_certification_metadata(case, campaign),
            }
            try:
                job, _awaiting, _base_url = admit_design_payload(
                    campaign.organization,
                    campaign.workspace,
                    payload,
                    case.idempotency_key,
                )
                bind_image_world_build(inspection, job)
            except Exception:
                release_image_world_claim(
                    inspection, claim_updated_at=build.claim_updated_at
                )
                raise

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
