"""The scheduled read of what Topics' units cost, for those stored without it."""

from __future__ import annotations

from tfc.temporal.drop_in import temporal_activity

__all__ = ["read_topic_usage"]

# One pass's own time, under the schedule's interval; the batch that starts at
# the end of it is why the activity's limit is longer.
PASS_SECONDS = 120


# No retry: a pass that stops leaves the rest, and the next goes on.
@temporal_activity(time_limit=240, max_retries=0, queue="tasks_xl")
def read_topic_usage() -> dict:
    """Reads the cost and tokens of the units whose stored numbers are not of
    all their spans (``tracer.services.topics.usage_refresh``)."""
    from tracer.services.topics import usage_refresh

    return usage_refresh.refresh_all(PASS_SECONDS)
