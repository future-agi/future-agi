"""Users-view parity for collector spans: the scheduled resolver activity.

Spans the collector writes keep a NULL ``end_user_id`` where ingestion would
have given them one. ``resolve_collector_end_users`` runs one resolver pass
(``tracer.services.clickhouse.v2.collector_end_users.run_pass``) from the
``resolve-collector-end-users`` schedule on ``tasks_l``.

With ``TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED`` off, the activity returns
``{"skipped_flag_off": 1}`` before it touches any database, cache, ClickHouse
client or PII engine: everything else is imported only after the flag check.
It is never retried (``max_retries=0``), so one run is one writer, and its time
limit is a constant that settings import checks to sit between the pass
deadline and the lease.

The result holds integer counts and the value-free ledger only. An unexpected
error is re-raised as a value-free ``CollectorEndUserResolveError`` naming the
error class, with no cause or context attached.

Enable preconditions, per region. The schedule is created paused and the flag
ships off; neither is turned on until all of these hold:

* Alert rules exist, with a named owner, and each has fired once from
  staging. Until then every alarm the resolver raises is silent. The rules:

  - ``gap``: the gap gauge's ``collector_end_user_gap`` event reports
    ``would_stamp`` above 0 in two complete sweeps in a row;
  - ``gauge_blind``: that event reports ``unclassified_stalled`` or
    ``gauge_truncated`` above 0 (the resolver then also logs the
    ``gauge_blind`` alarm), or no sweep has completed for more than 6 h.
    ``unclassified`` is a progress figure, not an alarm: a project with more
    candidate keys than its classify budget reports it above 0 in every
    sweep while the classify cursor works through its keys, and it falls as
    the cursor converges. A rule on it would fire for every large tenant;
  - ``held``: a project has been held in the pending map for more than 1 h;
  - ``pending_expired``, ``pending_stalled``, ``lease_lost``,
    ``pending_full``, ``state_write_failed``, ``step_a_failed`` and
    ``replica_sync_failed``: any run returns the counter above 0. This
    activity logs each such run as one ``collector_end_user_alarm`` event
    with the counts (``ALARM_COUNTERS``), so a rule can key on that event.
    The resolver also logs ``collector_end_user_alarm`` with an ``alarm``
    field naming each one as it happens, including in a run that then fails.

  ``step_a_failed`` matters most of these: a project-discovery statement that
  keeps failing holds the watermark where it is, pass after pass.
  ``pending_stalled`` is its per-project counterpart: a project whose pending
  entry has not moved for an hour (a slice that cannot be read or written in
  a turn). ``step_a_partial`` (Step A stopped at its share of the pass with
  slices left) is logged on the resolver's alarm event at warning level but
  is not in ``ALARM_COUNTERS``: the watermark still moves each pass, and it
  is expected throughout a catch-up.
* The session graph's unfiltered sum metrics no longer read the per-session
  rollup in that region.
* The web, trace-ingestion and ``tasks_l`` processes run an image that
  publishes the id-signer fingerprint, and the command's dry run reports key
  parity ``ok``.
* The ClickHouse topology, index, engine-image and gauge-sizing checks are
  done, and the gauge settings are set from the sizing.

Turning on is two separate steps: the flag, then
``register_temporal_schedules --unpause resolve-collector-end-users``.
``--pause`` is always the first step back.

Once on, the first complete gauge sweep is reviewed: ``would_stamp`` is 0
(or is 0 by the second complete sweep after a catch-up run),
``unclassified_stalled`` and ``gauge_truncated`` are 0, and every ``held_*``,
``intentional_project`` and ``intentional_not_redacting_now`` count has a
known cause. ``unclassified`` may be above 0; it is checked only for falling
across sweeps.

Only projects that redact when the pass runs are resolved. The rows of a
project that does not redact now are left NULL on purpose: the pass counts
``skipped_not_redacting_now`` and keeps no pending entry for it, and the
gauge counts its rows as ``intentional_not_redacting_now``, never as
``would_stamp``.
"""

import structlog
from django.conf import settings

from tfc.settings.runtime_setting_specs import (
    COLLECTOR_END_USER_ACTIVITY_TIME_LIMIT_SECONDS,
)
from tfc.temporal import temporal_activity

logger = structlog.get_logger(__name__)

# Counters of a run's result that the enable preconditions require an alert
# rule for, and that ``collector_end_user_alarm`` reports. The gap, gauge_blind
# and held rules are built on the gauge event and the pending map instead.
ALARM_COUNTERS = (
    "pending_expired",
    "pending_stalled",
    "lease_lost",
    "pending_full",
    "state_write_failed",
    "step_a_failed",
    "replica_sync_failed",
)


@temporal_activity(
    name="tracer.resolve_collector_end_users",
    queue="tasks_l",
    time_limit=COLLECTOR_END_USER_ACTIVITY_TIME_LIMIT_SECONDS,
    schedule_to_start_timeout=120,
    max_retries=0,
)
def resolve_collector_end_users(payload: dict | None = None) -> dict:
    """Run one resolver pass; a no-op while the flag is off. *payload* is
    accepted for the schedule's call shape and not used."""
    if not settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED:
        return {"skipped_flag_off": 1}

    # Imported only once the flag is on: these pull in the ClickHouse clients,
    # the cache and, through derivation, the PII engines.
    from tracer.services.clickhouse.v2 import collector_end_users

    failure = None
    try:
        result = collector_end_users.run_pass()
    except collector_end_users.LeaseLost:
        # Another owner holds the state now; the pass stopped before its next
        # write. Reported as a count, not a failed run.
        result = {"lease_lost": 1}
    except collector_end_users.CollectorEndUserResolveError as exc:
        # Its message is a fixed code; the error is rebuilt below so that
        # nothing chained to it reaches Temporal.
        failure = str(exc)
    except Exception as exc:  # noqa: BLE001 - re-raised value-free below
        failure = f"collector_end_user_pass_failed:{type(exc).__name__}"
    if failure is not None:
        # Raised outside the handler, so the error carries no cause or context
        # that could quote a value.
        raise collector_end_users.CollectorEndUserResolveError(failure) from None
    _log_alarms(result)
    return result


def _log_alarms(result: dict) -> None:
    """Log one value-free event naming the alarm counters a run returned."""
    alarms = {
        name: count
        for name in ALARM_COUNTERS
        if isinstance(count := result.get(name), int)
        and not isinstance(count, bool)
        and count > 0
    }
    if alarms:
        logger.warning("collector_end_user_alarm", **alarms)
