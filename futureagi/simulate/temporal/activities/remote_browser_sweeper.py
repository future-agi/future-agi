from __future__ import annotations

from temporalio import activity

from simulate.temporal.activities.hosted_runner import _run_db
from simulate.temporal.types.remote_browser_sweeper import (
    SweepOrphanRemoteBrowserSessionsInput,
    SweepOrphanRemoteBrowserSessionsOutput,
)


@activity.defn(name="sweep_orphan_remote_browser_sessions")
async def sweep_orphan_remote_browser_sessions(
    input: SweepOrphanRemoteBrowserSessionsInput | None = None,
) -> SweepOrphanRemoteBrowserSessionsOutput:
    """Release cloud browser provider sessions belonging to terminal or expired jobs."""
    from simulate.services.remote_browser_ops import (
        sweep_orphan_remote_browser_sessions as _sweep_orphans,
    )

    params = input or SweepOrphanRemoteBrowserSessionsInput()

    def _sweep() -> dict[str, int]:
        return _sweep_orphans(
            tag_prefix=params.tag_prefix,
            max_session_age_s=params.max_session_age_s,
        )

    summary = await _run_db(_sweep)
    return SweepOrphanRemoteBrowserSessionsOutput(
        checked_sessions=int(summary["checked_sessions"]),
        released_sessions=int(summary["released_sessions"]),
        failed_sessions=int(summary["failed_sessions"]),
        skipped_active_sessions=int(summary["skipped_active_sessions"]),
    )
