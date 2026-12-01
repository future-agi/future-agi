"""Background work for outside trainers' sessions: booting a sandbox, and the sweep."""

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = ["boot_rl_session", "sweep_rl_sessions"]


# No retry: a failed boot records its failure on the session, and the trainer opens another.
@temporal_activity(time_limit=900, max_retries=0, queue="default")
def boot_rl_session(session_id: str) -> None:
    from simulate.services.rl_sessions import boot

    close_old_connections()
    try:
        boot(session_id)
    finally:
        close_old_connections()


# No retry: the next pass picks up whatever this one could not finish.
@temporal_activity(time_limit=300, max_retries=0, queue="default")
def sweep_rl_sessions() -> dict[str, int]:
    """Expire idle trainer sessions and delete the sandboxes of ended ones."""
    from simulate.services.rl_sessions import sweep_sessions

    close_old_connections()
    try:
        return sweep_sessions()
    finally:
        close_old_connections()
