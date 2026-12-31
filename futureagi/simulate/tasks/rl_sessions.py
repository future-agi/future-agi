"""Background work for outside trainers' sessions: booting a sandbox, and the sweep."""

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = [
    "boot_rl_session",
    "delete_rl_session_sandbox",
    "discover_rl_tools",
    "fetch_rl_episode_log",
    "settle_rl_episode_usage",
    "sweep_rl_sessions",
]


# No retry: a failed boot records its failure on the session, and the trainer opens another.
# A minute past the sessions' own boot budget (BOOT_SECONDS, 900), so the sweep ends an
# overdue boot and records why before the activity is killed.
@temporal_activity(time_limit=960, max_retries=0, queue="default")
def boot_rl_session(session_id: str) -> None:
    from simulate.services.rl_sessions import boot

    close_old_connections()
    try:
        boot(session_id)
    finally:
        close_old_connections()


# Same budget shape as boot_rl_session: a minute past _DISCOVERY_WAIT_SECONDS + tool fetch
# so the activity can record its negative cache and close the discovery session before timeout.
@temporal_activity(time_limit=720, max_retries=0, queue="default")
def discover_rl_tools(
    locked_version_id: str | None,
    suite_release_id: str | None,
    organization_id: str | None,
    api_key_id: str | None,
) -> None:
    from simulate.services.rl_sessions import run_tools_discovery

    close_old_connections()
    try:
        run_tools_discovery(
            locked_version_id=locked_version_id,
            suite_release_id=suite_release_id,
            organization_id=organization_id,
            api_key_id=api_key_id,
        )
    finally:
        close_old_connections()


# Charges a finished episode what the gateway logged on its session's key. Retried: the settle
# is idempotent (one charge per session), and a lost one would leave the episode unbilled.
@temporal_activity(time_limit=120, max_retries=3, queue="default")
def settle_rl_episode_usage(
    session_id: str, hint, billable: bool, attempt: int = 1
) -> str:
    from simulate.services.rl_gateway_metering import settle_episode_usage

    close_old_connections()
    try:
        return settle_episode_usage(
            session_id, hint, billable=billable, attempt=attempt
        )
    finally:
        close_old_connections()


# No retry: the next pass picks up whatever this one could not finish.
@temporal_activity(time_limit=300, max_retries=0, queue="default")
def sweep_rl_sessions() -> dict[str, int]:
    """Expire idle trainer sessions, delete the sandboxes of ended ones, stop path-B runs
    whose key was disabled or whose environment was unlocked, forget the trainer keys
    of path-B runs that have ended, and close failed or idle training runs."""
    from simulate.services.rl_runs import forget_ended_policy_keys, stop_runs
    from simulate.services.rl_sessions import sweep_sessions
    from simulate.services.rl_training_runs import (
        sweep_failed_training_runs,
        sweep_idle_training_runs,
    )

    close_old_connections()
    try:
        stopped = stop_runs()
        return {
            **sweep_sessions(),
            "runs_stopped_key_revoked": stopped["rl_key_revoked"],
            "runs_stopped_unlocked": stopped["rl_unlocked"],
            "policy_keys_deleted": forget_ended_policy_keys(),
            "training_runs_closed_failed": sweep_failed_training_runs(),
            "training_runs_closed_idle": sweep_idle_training_runs(),
        }
    finally:
        close_old_connections()


@temporal_activity(time_limit=60, max_retries=0, queue="default")
def fetch_rl_episode_log(session_id: str) -> bool:
    """Fetch the episode log and failure sentences from the session's sandbox."""
    from simulate.services.rl_sessions import fetch_episode_log

    close_old_connections()
    try:
        return fetch_episode_log(session_id)
    finally:
        close_old_connections()


# No retry: the periodic sweep picks up any sandbox delete that could not finish here.
@temporal_activity(time_limit=150, max_retries=0, queue="default")
def delete_rl_session_sandbox(session_id: str) -> bool:
    """Delete a closed RL session's sandbox promptly to free organization capacity."""
    from simulate.services.rl_sessions import delete_session_sandbox

    close_old_connections()
    try:
        return delete_session_sandbox(session_id)
    finally:
        close_old_connections()
