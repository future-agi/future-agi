"""Case runner registry for production agent certification."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from simulate.services.certification_runners.base import CaseRunner, Submission
from simulate.services.certification_runners.catalog import CatalogRunner
from simulate.services.certification_runners.checks import (
    CHECKS_BY_VERIFY,
    authored_scenarios,
    classify_job_failure,
    cleanup,
    execution_evidence,
    job_checks,
)
from simulate.services.certification_runners.customize import CustomizeRunner
from simulate.services.certification_runners.design import DesignRunner
from simulate.services.certification_runners.expectations import (
    EXPECTATIONS,
    reconcile_expectation,
)
from simulate.services.certification_runners.hosted_agent import HostedAgentRunner
from simulate.services.certification_runners.hosted_job import (
    SOURCE_BUILDERS,
    HostedJobRunner,
    build_case_job_payload,
    materialize_agent,
    start_gateway_for_job,
)
from simulate.services.certification_runners.image_world import ImageWorldRunner

RUNNERS: dict[str, CaseRunner] = {
    runner.kind: runner
    for runner in (
        HostedJobRunner(),
        CatalogRunner(),
        HostedAgentRunner(),
        DesignRunner(),
        CustomizeRunner(),
        ImageWorldRunner(),
    )
}


def runner_for(spec: Mapping[str, Any]) -> CaseRunner:
    """Resolve the registered ``CaseRunner`` for a normalized case spec."""
    kind = str((spec or {}).get("runner") or "hosted_job")
    if kind not in RUNNERS:
        from simulate.services.certification import CertificationError

        raise CertificationError(
            "unknown_runner",
            f"unsupported certification runner {kind!r}",
            status_code=422,
        )
    return RUNNERS[kind]


__all__ = [
    "CHECKS_BY_VERIFY",
    "EXPECTATIONS",
    "RUNNERS",
    "SOURCE_BUILDERS",
    "CaseRunner",
    "CatalogRunner",
    "CustomizeRunner",
    "DesignRunner",
    "HostedAgentRunner",
    "HostedJobRunner",
    "ImageWorldRunner",
    "Submission",
    "authored_scenarios",
    "build_case_job_payload",
    "classify_job_failure",
    "cleanup",
    "execution_evidence",
    "job_checks",
    "materialize_agent",
    "reconcile_expectation",
    "runner_for",
    "start_gateway_for_job",
]
