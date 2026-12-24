"""Hosted-agent composition runner over a prebuilt system release."""

from __future__ import annotations

from typing import Any

from django.utils import timezone

from simulate.services.certification_runners.base import CaseRunner, Submission


def resolve_system_release_suite(
    organization: Any, workspace: Any, flow: dict[str, Any]
):
    """Select the target prebuilt system release suite for Lane-6 flows."""
    from simulate.services.certification import CertificationError
    from simulate.services.harness_releases import list_releases, visible_suite

    releases = list_releases(organization, workspace)
    preferred = str(flow.get("release_name") or "").strip().lower()
    chosen_suite_id: str | None = None
    for rel in releases:
        if not isinstance(rel, dict) or not rel.get("system"):
            continue
        suites = rel.get("suites") or []
        if not suites or not isinstance(suites[0], dict) or not suites[0].get("id"):
            continue
        if preferred and str(rel.get("name") or "").strip().lower() != preferred:
            continue
        chosen_suite_id = str(suites[0]["id"])
        break
    if not chosen_suite_id:
        raise CertificationError(
            "system_release_missing",
            f"no matching system release suite found (preferred={preferred or 'any'})",
            status_code=422,
        )
    return visible_suite(organization, chosen_suite_id, workspace)


class HostedAgentRunner(CaseRunner):
    """Compose a hosted agent onto a prebuilt system release via ``create_hosted_agent_composition``."""

    kind = "hosted_agent"

    def submit(self, case: Any, campaign: Any) -> Submission:
        from simulate.models import CertificationCase, HostedHarnessJob
        from simulate.services.harness_releases import create_hosted_agent_composition

        if case.hosted_harness_job_id is not None:
            job = case.hosted_harness_job
            return Submission(
                job=job,
                settled=job.state == HostedHarnessJob.State.COMPLETED,
                run_after_build=False,
            )

        flow = (case.spec or {}).get("flow") or {}
        suite = resolve_system_release_suite(
            campaign.organization, campaign.workspace, flow
        )
        name = str(flow.get("name") or f"cert-{case.case_key}-{str(campaign.id)[:8]}")
        instructions = str(
            flow.get("instructions")
            or (
                "You are a helpful banking customer support agent. "
                "Verify customer identity before making any account changes."
            )
        )
        model = str(flow.get("model") or "vertex_ai/gemini-3.7-flash")
        job = create_hosted_agent_composition(
            campaign.organization,
            campaign.workspace,
            suite=suite,
            name=name,
            instructions=instructions,
            model=model,
            idempotency_key=case.idempotency_key,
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
        return Submission(
            job=job,
            settled=job.state == HostedHarnessJob.State.COMPLETED,
            run_after_build=False,
        )

    def reconcile(self, case: Any, expected_terminal: str) -> dict[str, Any]:
        del expected_terminal
        from simulate.models import HostedHarnessJob

        job = case.hosted_harness_job
        ok = job is not None and job.state == HostedHarnessJob.State.COMPLETED
        checks = {
            "hosted_agent_composed": {
                "ok": ok,
                "detail": f"job_state={job.state if job else 'missing'}",
            }
        }
        return {
            "ok": ok,
            "checks": checks,
            "missing": [] if ok else ["hosted_agent_composed"],
            "failure_class": None if ok else "environment",
        }
