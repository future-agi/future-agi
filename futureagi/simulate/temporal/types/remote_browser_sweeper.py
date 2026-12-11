"""Sandbox-safe Temporal input/output types for the remote browser orphan sweeper."""

from __future__ import annotations

from dataclasses import dataclass

# Mirrors simulate.constants.remote_browser.HARD_SESSION_CEILING_S without importing Django.
REMOTE_BROWSER_HARD_SESSION_CEILING_S = 1800


@dataclass(frozen=True)
class SweepOrphanRemoteBrowserSessionsInput:
    """Optional parameters for the periodic remote browser orphan-session sweep."""

    tag_prefix: str = "alk_job="
    max_session_age_s: int = REMOTE_BROWSER_HARD_SESSION_CEILING_S


@dataclass(frozen=True)
class SweepOrphanRemoteBrowserSessionsOutput:
    """Structured summary emitted by ``sweep_orphan_remote_browser_sessions``."""

    checked_sessions: int
    released_sessions: int
    failed_sessions: int
    skipped_active_sessions: int


__all__ = [
    "REMOTE_BROWSER_HARD_SESSION_CEILING_S",
    "SweepOrphanRemoteBrowserSessionsInput",
    "SweepOrphanRemoteBrowserSessionsOutput",
]
