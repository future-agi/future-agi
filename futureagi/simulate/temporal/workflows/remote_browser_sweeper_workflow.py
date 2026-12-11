"""Periodic Temporal workflow for sweeping orphaned remote browser sessions."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from simulate.temporal.types.remote_browser_sweeper import (
    SweepOrphanRemoteBrowserSessionsInput,
    SweepOrphanRemoteBrowserSessionsOutput,
)


@workflow.defn
class SweepOrphanRemoteBrowserSessionsWorkflow:
    """Run one orphan remote-browser session sweep pass."""

    @workflow.run
    async def run(
        self, input: SweepOrphanRemoteBrowserSessionsInput | None = None
    ) -> SweepOrphanRemoteBrowserSessionsOutput:
        params = input or SweepOrphanRemoteBrowserSessionsInput()
        result: SweepOrphanRemoteBrowserSessionsOutput = await workflow.execute_activity(
            "sweep_orphan_remote_browser_sessions",
            params,
            start_to_close_timeout=timedelta(minutes=5),
            # One attempt per scheduled pass: the next tick picks up anything missed.
            retry_policy=RetryPolicy(maximum_attempts=1),
            result_type=SweepOrphanRemoteBrowserSessionsOutput,
        )
        return result


__all__ = ["SweepOrphanRemoteBrowserSessionsWorkflow"]
