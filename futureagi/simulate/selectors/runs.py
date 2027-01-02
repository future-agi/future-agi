"""The runs a user sees and acts on.

A fix's check runs and a coding agent's verify runs are ordinary runs of the
environment's run test that only the platform reads, and a pairing's validation job
certifies and runs nothing. Every user-facing list, count, comparison and action starts
from these selectors, so none of them reaches such a run. Internal paths (ingestion,
teardown, cleanup, billing, the fix and the verify read) query the models directly and
keep them.
"""

from collections.abc import Iterable
from typing import Any

from django.db.models import Q, QuerySet

from simulate.models import AgentVersion, HostedHarnessJob, TestExecution


def user_executions() -> QuerySet[TestExecution]:
    """Every TestExecution a user may see or act on. Narrow it with ``filter``."""
    return TestExecution.objects.filter(user_runs("hosted_harness_job__"))


def comparable_executions() -> QuerySet[TestExecution]:
    """A user's runs plus "Fix my agent" check runs: Compare may read both."""
    return TestExecution.objects.filter(
        user_runs("hosted_harness_job__") | Q(hosted_harness_job__fix_run__isnull=False)
    )


def user_environment_runs(environment: HostedHarnessJob) -> QuerySet[HostedHarnessJob]:
    """The environment's Runs a user may see. Tenancy is the caller's: it resolved
    ``environment`` already."""
    return HostedHarnessJob.no_workspace_objects.filter(
        user_runs(), execution_not_deleted(), environment=environment
    )


def planned_scenario_count(test_execution_id) -> int | None:
    """How many scenarios a hosted run's job runs; None for a run no hosted job made.

    Reads across workspaces: callers pass the id of a run they already resolved within the user's workspace."""
    return (
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=test_execution_id
        )
        .values_list("scenario_count", flat=True)
        .first()
    )


def execution_not_deleted(path: str = "") -> Q:
    """Leaves out a run whose TestExecution was deleted. A run not begun yet has no
    TestExecution and stays. ``path`` is as for ``user_runs``."""
    execution = f"{path}test_execution__"
    return Q(**{f"{execution}isnull": True}) | Q(**{f"{execution}deleted": False})


def user_runs(path: str = "") -> Q:
    """The same rule for an aggregate over a join, where a queryset cannot go.
    ``path`` leads from the queried model to the run's HostedHarnessJob (for example
    ``simulation_runs__`` from an environment). Anything else uses the selectors
    above.
    """
    from model_hub.services.skills_hub.r3.native_evidence import (
        ordinary_simulation_jobs,
    )

    # A bare/SDK TestExecution has no HostedHarnessJob (LEFT OUTER JOIN -> NULL
    # payload), so SQL ``NOT (NULL @> ...)`` evaluates to NULL (falsy) and drops it.
    no_payload = Q(**{f"{path}payload__isnull": True})
    return (
        Q(
            **{
                f"{path}fix_run__isnull": True,
                f"{path}verify_of__isnull": True,
                # An evidence import's drafting job holds a chat turn only, never a run.
                f"{path}evidence_drafting__isnull": True,
                # Private reproduce check runs are read only by their evidence import.
                f"{path}evidence_reproducing__isnull": True,
            }
        )
        & ordinary_simulation_jobs(path)
        & (
            no_payload
            | (
                ~validation_jobs(path)
                & ~benchmark_worker_jobs(path)
                # has_key keeps SQL params scalar; the metadata guard stops NULL dropping rows.
                & ~Q(
                    **{
                        f"{path}payload__metadata__isnull": False,
                        f"{path}payload__metadata__has_key": "env_hub_job",
                    }
                )
            )
        )
    )


def benchmark_worker_jobs(path: str = "") -> Q:
    """Internal public-benchmark parity/seal worker jobs are never user runs."""
    return Q(
        **{
            f"{path}payload__contains": {
                "metadata": {
                    "benchmark_job": {
                        "schema_version": "futureagi.benchmark-job.v1",
                    }
                }
            }
        }
    )


def validation_jobs(path: str = "") -> Q:
    """A pairing's validation jobs: their payload marks them certify-only. Every query that keeps or leaves out
    validation jobs uses this one form; ``validation.certify_only`` is its in-memory twin."""
    return Q(**{f"{path}payload__contains": {"metadata": {"certify_only": True}}})


def run_agent_version(execution: TestExecution) -> AgentVersion | None:
    """The agent version a run names: the one it recorded, else its run test's,
    else its agent's latest. The runs list, the run page and compare all read it."""
    return run_agent_versions([execution])[execution.id]


def run_agent_versions(
    executions: Iterable[TestExecution],
) -> dict[Any, AgentVersion | None]:
    """``run_agent_version`` for many runs, reading their agents' latest versions
    in one query."""
    executions = list(executions)
    named = {
        one.id: one.agent_version or one.run_test.agent_version for one in executions
    }
    agent_ids = {
        one.agent_definition_id for one in executions if named[one.id] is None
    } - {None}
    if not agent_ids:
        return named
    latest: dict[Any, AgentVersion] = {
        version.agent_definition_id: version
        for version in AgentVersion.objects.filter(agent_definition_id__in=agent_ids)
        .order_by("agent_definition_id", "-version_number")
        .distinct("agent_definition_id")
    }
    return {
        one.id: named[one.id] or latest.get(one.agent_definition_id)
        for one in executions
    }
