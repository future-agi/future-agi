"""Temporal activities for change explanations.

Each stage is a thin wrapper around ``tracer.services.why.explanations``; the
explanation row is the source of truth for the run, so a retried stage starts
over from what the stages before it kept. Unexpected errors are logged and
surface as a generic message, never as internals.

Change explanations are part of Insights. Its views check the licence on
every request, and each stage checks it again for the explanation's
organization, so a run whose licence lapsed fails with the refusal instead
of reading. An entitlement service that can't answer is retried, not taken
for a refusal. Nothing here imports Django models at module level: the
registry imports this module next to the workflow.

Two scheduled sweeps run on the same worker: one fails runs whose workflow is
gone, and one rechecks whether saved changes still hold, each explanation only
while its organization may still use Insights.
"""

from datetime import datetime

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.why.types import QUEUE, WhyFailInput, WhyRunInput

logger = structlog.get_logger(__name__)

# The run's error code for a refusal: the page offers the License settings,
# not a Retry that would be refused.
LICENSE_CODE = "license"
FAILED_MESSAGE = "The explanation could not be completed."
NOT_CONNECTED_MESSAGE = "This deployment has no analytics cluster to read from."
BUSY_MESSAGE = "The numbers could not be read right now. Try again shortly."
STOPPED_MESSAGE = "The explanation was stopped before it finished."


def asks_instant_eval(explanation_id: str) -> bool:
    """Whether the explanation reads an Ask answer's share, which is Instant
    eval data as well as Insights."""
    from tracer.models.why import WhyExplanation
    from tracer.services.why import series

    metric_type = (
        WhyExplanation.no_workspace_objects.filter(id=explanation_id)
        .values_list("request__metric__type", flat=True)
        .first()
    )
    return bool(metric_type == series.ASK_ANSWER)


def require_license(explanation_id: str) -> None:
    """Refuse a stage whose organization may not use Insights, or, for an
    Ask answer, Instant eval, for good and with LICENSE_CODE. Retry
    entitlement outages rather than treating them as denials."""
    from tfc.capabilities.service import refusal_message
    from tfc.ee_gates import INSIGHTS_DENIED_MESSAGE
    from tfc.ee_gating import (
        ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )
    from tfc.temporal.eval_tasks.activities import INSTANT_EVAL_DENIED_MESSAGE
    from tracer.models.why import WhyExplanation

    # Any workspace context: the explanation's own organization decides.
    org_id = (
        WhyExplanation.no_workspace_objects.filter(id=explanation_id)
        .values_list("organization_id", flat=True)
        .first()
    )
    if org_id is None:
        return  # The stage reports the missing explanation itself.
    needed = [(EEFeature.INSIGHTS, INSIGHTS_DENIED_MESSAGE)]
    if asks_instant_eval(explanation_id):
        needed.append((EEFeature.INSTANT_EVAL, INSTANT_EVAL_DENIED_MESSAGE))
    for feature, denied in needed:
        try:
            check_ee_feature(feature, org_id=str(org_id))
        except FeatureUnavailable as exc:
            if entitlements_unavailable(exc):
                raise ApplicationError(
                    ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
                    type="CapabilityUnavailable",
                ) from None
            raise ApplicationError(
                refusal_message(exc, denied),
                LICENSE_CODE,
                type="CapabilityDenied",
                non_retryable=True,
            ) from None


def _licensed(fn):
    def call(explanation_id, *args):
        require_license(explanation_id)
        return fn(explanation_id, *args)

    return call


def _stages():
    from tracer.services.why import explanations

    return explanations


async def _run(stage: str, fn, explanation_id: str, *args, licensed: bool = True):
    """Run a stage off the event loop. A refusal passes through as it is;
    the service's own failures become errors the workflow shows."""
    from channels.db import database_sync_to_async

    from tracer.services.clickhouse.read_budget import (
        is_clickhouse_api_read_unavailable_error,
    )
    from tracer.services.why.events import NotConnected
    from tracer.services.why.explanations import Stopped

    call = _licensed(fn) if licensed else fn
    try:
        return await database_sync_to_async(call, thread_sensitive=False)(
            explanation_id, *args
        )
    except ApplicationError:
        raise
    except NotConnected as exc:
        raise ApplicationError(
            NOT_CONNECTED_MESSAGE, type="WhyReadError", non_retryable=True
        ) from exc
    except Stopped as exc:
        raise ApplicationError(
            STOPPED_MESSAGE, type="WhyStopped", non_retryable=True
        ) from exc
    except Exception as exc:
        if is_clickhouse_api_read_unavailable_error(exc):
            raise ApplicationError(BUSY_MESSAGE, type="WhyReadError") from exc
        logger.exception("why_stage_failed", stage=stage)
        raise ApplicationError(FAILED_MESSAGE) from exc


@activity.defn
async def why_series(input: WhyRunInput) -> None:
    await _run("series", _stages().read_series, input.explanation_id)


@activity.defn
async def why_events(input: WhyRunInput) -> None:
    await _run("events", _stages().collect_events, input.explanation_id)


@activity.defn
async def why_compare(input: WhyRunInput) -> None:
    await _run("compare", _stages().compare_candidates, input.explanation_id)


@activity.defn
async def why_decompose(input: WhyRunInput) -> None:
    await _run("decompose", _stages().split_change, input.explanation_id)


@activity.defn
async def why_explain(input: WhyRunInput) -> None:
    await _run("explain", _stages().decide, input.explanation_id)


@activity.defn
async def why_behaviour(input: WhyRunInput) -> None:
    await _run("behaviour", _stages().summarise_behaviour, input.explanation_id)


@activity.defn
async def why_save(input: WhyRunInput) -> None:
    await _run("save", _stages().save, input.explanation_id)


@activity.defn
async def why_fail(input: WhyFailInput) -> None:
    # Recording the failure needs no licence: it is how a refused run ends.
    await _run(
        "fail",
        _stages().fail,
        input.explanation_id,
        input.message,
        input.code,
        licensed=False,
    )


@temporal_activity(time_limit=300, queue=QUEUE, max_retries=0)
def sweep_lost_why_explanations() -> None:
    # Settling needs no licence: it is how a lost run ends.
    _stages().settle_lost_runs()


def recheck_due(now: datetime | None = None) -> int:
    """Rechecks the saved explanations due a truth check, in the turns
    ``due_rechecks`` gives, until MAX_RECHECKED have been handed a read. The
    licence is asked once per sweep for each organization and kind (Ask
    answer or not): a refused or unanswerable answer skips all that kind's
    explanations this round at no read, and no cluster ends the sweep. Every
    explanation the sweep reaches is marked tried first, so one it skips
    gives up its turn and one it never reaches keeps it. Returns how many
    were rechecked."""
    from django.utils import timezone

    from tracer.services.clickhouse.read_budget import (
        is_clickhouse_api_read_unavailable_error,
    )
    from tracer.services.why import series
    from tracer.services.why.events import NotConnected

    stages = _stages()
    now = now or timezone.now()
    # By organization and whether the row is an Ask answer, which needs
    # Instant eval as well: one kind's answer never stands for the other's.
    licensed: dict[tuple[str, bool], bool] = {}
    read = rechecked = 0
    for explanation in stages.due_rechecks(now):
        if read >= stages.MAX_RECHECKED:
            break
        explanation_id = str(explanation.id)
        metric = (explanation.request or {}).get("metric") or {}
        ask = metric.get("type") == series.ASK_ANSWER
        key = (str(explanation.organization_id), ask)
        stages.mark_tried(explanation, now)
        if key not in licensed:
            try:
                require_license(explanation_id)
            except ApplicationError:
                licensed[key] = False
            else:
                licensed[key] = True
        if not licensed[key]:
            continue
        read += 1
        try:
            stages.recheck(explanation, now)
        except NotConnected:
            break
        except Exception as exc:
            if not is_clickhouse_api_read_unavailable_error(exc):
                logger.exception("why_recheck_failed", explanation_id=explanation_id)
            continue
        rechecked += 1
    return rechecked


# At most MAX_RECHECKED bounded reads, each capped at 20 seconds, plus at most
# MAX_TAKEN row marks and one licence check per organization and kind reached.
@temporal_activity(time_limit=300, queue=QUEUE, max_retries=0)
def recheck_why_explanations() -> None:
    recheck_due()


# Every activity the workflow schedules, by name.
ACTIVITIES = [
    why_series,
    why_events,
    why_compare,
    why_decompose,
    why_explain,
    why_behaviour,
    why_save,
    why_fail,
]
