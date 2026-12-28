"""The scheduled recount of the Topics hours writes have changed."""

from __future__ import annotations

from tfc.temporal.drop_in import temporal_activity

__all__ = ["roll_topic_hour_counts"]

# One pass's own time: with the step that starts at the end of it (a day of
# one lens at most), under the schedule's minute, so that the next pass is
# not skipped. The activity's limit leaves room for a slow step, and no
# more: a pass lost with its worker holds the next one back until then.
PASS_SECONDS = 50


# No retry: a pass that stops leaves the rest marked, and the next goes on.
@temporal_activity(time_limit=180, max_retries=0, queue="tasks_xl")
def roll_topic_hour_counts() -> dict:
    """Recounts the hours marked since the last pass in every project
    (``tracer.services.topics.hour_counts.roll_up_all``). Until then a
    Topics read takes those hours from their units."""
    from tracer.services.topics import hour_counts

    return hour_counts.roll_up_all(PASS_SECONDS)
