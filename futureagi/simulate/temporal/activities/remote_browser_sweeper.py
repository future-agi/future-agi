from __future__ import annotations

from dataclasses import dataclass

from temporalio import activity

from simulate.constants.remote_browser import HARD_SESSION_CEILING_S
from simulate.temporal.activities.hosted_runner import _run_db


@dataclass(frozen=True)
class SweepOrphanRemoteBrowserSessionsInput:
    """Optional parameters for the periodic remote browser orphan-session sweep."""

    tag_prefix: str = "alk_job="
    max_session_age_s: int = HARD_SESSION_CEILING_S


@dataclass(frozen=True)
class SweepOrphanRemoteBrowserSessionsOutput:
    """Structured summary emitted by ``sweep_orphan_remote_browser_sessions``."""

    checked_sessions: int
    released_sessions: int
    failed_sessions: int
    skipped_active_sessions: int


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
