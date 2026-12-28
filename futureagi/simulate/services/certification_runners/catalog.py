"""Catalog runner: verifies prebuilt system releases are present and well-formed."""

from __future__ import annotations

from typing import Any

from django.utils import timezone

from simulate.services.certification_runners.base import CaseRunner, Submission


class CatalogRunner(CaseRunner):
    """Verify the prebuilt system release catalog via ``list_releases``."""

    kind = "catalog"

    def submit(self, case: Any, campaign: Any) -> Submission:
        from simulate.models import CertificationCase
        from simulate.services.harness_releases import list_releases

        flow = (case.spec or {}).get("flow") or {}
        min_releases = int(flow.get("min_system_releases", 9))

        releases = list_releases(campaign.organization, campaign.workspace)
        system_releases = [
            rel for rel in releases if isinstance(rel, dict) and rel.get("system")
        ]
        invalid: list[str] = []
        for rel in system_releases:
            suites = rel.get("suites") or []
            s0 = suites[0] if suites and isinstance(suites[0], dict) else {}
            if not (
                rel.get("id")
                and rel.get("digest")
                and suites
                and int(s0.get("scenario_count") or 0) > 0
            ):
                invalid.append(str(rel.get("name") or rel.get("id") or "unknown"))

        ok = len(system_releases) >= min_releases and not invalid
        detail = dict(case.failure_detail or {})
        detail["catalog"] = {
            "ok": ok,
            "system_releases_found": len(system_releases),
            "min_system_releases": min_releases,
            "invalid_releases": invalid,
        }
        case.failure_detail = detail
        case.state = CertificationCase.State.RUNNING
        if case.started_at is None:
            case.started_at = timezone.now()
        case.save(update_fields=["failure_detail", "state", "started_at", "updated_at"])
        return Submission(job=None, settled=True, run_after_build=False)

    def reconcile(self, case: Any, expected_terminal: str) -> dict[str, Any]:
        del expected_terminal
        info = (case.failure_detail or {}).get("catalog") or {}
        ok = bool(info.get("ok"))
        checks = {
            "system_releases": {
                "ok": ok,
                "detail": (
                    f"found={info.get('system_releases_found', 0)} "
                    f"min={info.get('min_system_releases', 0)} "
                    f"invalid={info.get('invalid_releases') or []}"
                ),
            }
        }
        return {
            "ok": ok,
            "checks": checks,
            "missing": [] if ok else ["system_releases"],
            "failure_class": None if ok else "environment",
        }
