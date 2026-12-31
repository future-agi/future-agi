"""Billing for Topics (CONTRACT Q2): part of Insights, as AI credits, on its
own credit line (source ``topics``) and with its own monthly cap per project
(``TopicConfig.credit_cap``; none means only the organization's Insights cap
applies).

A batch of sessions is charged its actual model cost, like every Insights
charge, through Insights' billing with the source ``topics``; the event is
Insights' own, so Topics spend counts toward the organization's Insights
cap. Sessions read in basic mode (no model) cost nothing, and nothing is
billed off Cloud (OSS, self-hosted).

The project ledger uses the billing event ID as its unique key. Pending
events count toward the cap even while the billing system is unavailable.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import monotonic

import structlog
from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce

from ee.agenthub.insights import billing as insights_billing
from ee.agenthub.insights.llm import FAST, THINKING

logger = structlog.get_logger(__name__)

SOURCE = insights_billing.TOPICS_SOURCE
CreditCheckUnavailable = insights_billing.CreditCheckUnavailable

# Tokens one session read takes with the three built-in lenses, for
# estimates (the charge is always the actual cost): what real chats took on
# average, read whole, with the thinking before the reply.
READ_TOKENS = (3_600, 1_400)
# The same for a session as long as Insights sends (``units.SESSION_CHARS``),
# with the reply the longest chats took: the most the caps count one as
# (``_own_read_price``).
LONG_READ_TOKENS = (10_600, 2_000)
# How far back a project's own sessions say what its next ones take.
OWN_COST_DAYS = 7
# A reading model's tier, and how much more it writes than the fast one.
READING_MODELS = {
    "fast": (FAST, 1.0),
    "balanced": (THINKING, 1.5),
    "thorough": (THINKING, 2.0),
}
DEFAULT_READING_MODEL = "fast"
# The drain checks the caps before each batch of this many sessions.
BATCH = 50
# A recorded charge is sent within seconds of its batch. One not sent after
# the first of these is sent by the sweep, at most so many a pass; one older
# than the second is not looked for any more.
UNSENT_AFTER = timedelta(minutes=15)
UNSENT_FOR = timedelta(days=35)
UNSENT_AT_ONCE = 50
UNSENT_MAX_SECONDS = 30.0
_EVENT_NS = uuid.UUID("b8f1c4a2-3d6e-4f0b-9a57-6c2e1d8f4a93")
_COUNTED_STATUSES = ("live", "paused_credits", "backfilling")
PAUSED = "paused_credits"
LIVE = "live"
CREDITS = "credits"
# Tokens sorting one session into the topics of the three built-in lenses takes
# (``choose``), on the fast model whatever model reads: measured with Claude
# Haiku 5.5 on real chats, a third of which fell short, with 23 to 38 topics a
# lens and five sessions a question. One alone takes three times as much, 25
# together less than half.
SORT_TOKENS = (1_200, 320)


def _now() -> datetime:
    return datetime.now(UTC)


def _reading_model(value) -> str:
    return value if value in READING_MODELS else DEFAULT_READING_MODEL


def tier_of(reading_model) -> str:
    """The model tier a reading model reads on."""
    return READING_MODELS[_reading_model(reading_model)][0]


def tokens_of(reading_model, read=READ_TOKENS) -> tuple[int, int]:
    """The tokens one session read takes on a reading model, given what it
    takes on the fast one (``read``)."""
    factor = READING_MODELS[_reading_model(reading_model)][1]
    return read[0], int(read[1] * factor)


def _read_price(reading_model, read=READ_TOKENS) -> float:
    """One session read on ``reading_model``, in USD (an estimate)."""
    return insights_billing.price(
        tier_of(reading_model), tokens_of(reading_model, read)
    )


def _own_read_price(project, reading_model) -> float:
    """One of the project's sessions read on ``reading_model`` and sorted, in
    USD, for the caps: the usual estimate or, where its sessions took more
    than that this month and in the last OWN_COST_DAYS, what they did take
    (both are charged as one), as long ones do. Never more than the longest
    that is sent takes, so what an earlier reading model cost holds nothing
    back for long."""
    from tracer.models.topics import TopicCreditEntry

    usual = _read_price(reading_model) + _sort_price()
    now = _now()
    spent = TopicCreditEntry.objects.filter(
        project_id=project.pk,
        occurred_at__gte=max(_month_start(now), now - timedelta(days=OWN_COST_DAYS)),
    ).aggregate(credits=Sum("credits"), units=Sum("units"))
    expected = insights_billing.credits((spent["units"] or 0) * usual)
    if expected <= 0:
        return usual
    own = usual * float(spent["credits"]) / expected
    longest = _read_price(reading_model, LONG_READ_TOKENS) + _sort_price()
    return min(max(usual, own), longest)


def applies(organization) -> bool:
    """Whether Topics is billed for the organization: on Cloud only."""
    return organization is not None and insights_billing.applies()


def _sort_price() -> float:
    """One session sorted into its topics, in USD (an estimate)."""
    return insights_billing.price(FAST, SORT_TOKENS)


def price_per_1k(reading_model, org_id=None) -> float | None:
    """About what 1,000 sessions cost to read on ``reading_model`` and to
    sort, in the credits ``org_id``'s plan is billed; None where nothing is
    billed or the price is unknown. An estimate: the charge follows the
    actual model cost."""
    if not insights_billing.applies():
        return None
    usd = 1000 * (_read_price(reading_model) + _sort_price())
    credits = insights_billing.credits(usd, org_id)
    return round(credits, 1) if credits > 0 else None


def _config(project):
    from tracer.models.topics import TopicConfig

    return (
        TopicConfig._base_manager.filter(project_id=project.id, deleted=False)
        .order_by("-created_at")
        .first()
    )


def _month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def model_reads(project, since: datetime) -> int:
    """Sessions of the project read with the model since ``since`` (basic
    reads cost nothing)."""
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact._base_manager.filter(
        project_id=project.id, reading_mode="model", read_at__gte=since
    ).count()


def month_to_date(project) -> float:
    """Recorded credits in this UTC month, independent of cache eviction."""
    from tracer.models.topics import TopicCreditEntry

    start = _month_start(_now())
    end = (start + timedelta(days=32)).replace(day=1)
    amount = TopicCreditEntry.objects.filter(
        project_id=project.pk, occurred_at__gte=start, occurred_at__lt=end
    ).aggregate(total=Sum("credits"))["total"]
    return float(amount or 0)


def charge_units(organization, project, n_units: int, spend, source_id: str) -> float:
    """Charges a batch's model cost as Topics credits; ``n_units`` counts the
    sessions it read with the model. Returns the credits charged (0 off Cloud,
    for no model reads or no spend). The event id follows ``source_id``, so a
    retried batch is charged once. Never raises for a metering failure."""
    return owe_units(organization, project, n_units, spend, source_id)()


def _nothing_owed() -> float:
    return 0.0


def owe_units(
    organization, project, n_units: int, spend, source_id: str
) -> Callable[[], float]:
    """``charge_units`` in two steps, for a batch stored in a transaction that
    holds the project: what the batch owes is recorded with it, and the
    returned call sends the charge to the usage meter, over the network, once
    that transaction is over. What is recorded counts toward the project's cap
    from then on, and ``send_unsent`` sends it when that call never comes."""
    if not applies(organization) or not n_units or n_units <= 0 or spend is None:
        return _nothing_owed
    cost = float(getattr(spend, "cost_usd", 0) or 0)
    if cost <= 0:
        return _nothing_owed
    event_id = str(uuid.uuid5(_EVENT_NS, f"topics:{project.id}:{source_id}"))
    from tracer.models.topics import TopicCreditEntry

    if str(project.organization_id) != str(organization.pk):
        raise ValueError("Project does not belong to this organization")
    # What the plan is billed, as the project's cap counts it.
    estimate = insights_billing.credits(cost, organization.pk)
    if estimate <= 0:
        raise CreditCheckUnavailable("No credit conversion for the model spend")
    # Keep the pending amount durable before contacting the emitter. An
    # interrupted or failed emit can be retried with exactly the same ID.
    entry, _ = TopicCreditEntry.objects.get_or_create(
        event_id=event_id,
        defaults={
            "project": project,
            "credits": estimate,
            "units": n_units,
            "occurred_at": _now(),
        },
    )
    entry_id = entry.pk

    def send() -> float:
        return _settle(
            entry_id,
            organization.id,
            cost_usd=cost,
            source_id=str(source_id),
            spend=spend,
        )

    return send


def _settle(entry_id, organization_id, **charge) -> float:
    """Sends what one ledger entry owes, unless it was sent already, and notes
    it as sent. Returns the credits charged."""
    from tracer.models.project import Project
    from tracer.models.topics import TopicCreditEntry

    # Release the row lock before Redis I/O. A failed acknowledgement leaves
    # the durable ledger row pending for the replay worker.
    with transaction.atomic():
        owed = TopicCreditEntry.objects.select_for_update().get(pk=entry_id)
        if owed.emitted:
            return float(owed.credits)
        project_id = str(owed.project_id)
        units = owed.units

    # with_simulation: the other managers leave some projects out.
    workspace_id = (
        Project.with_simulation.filter(pk=project_id)
        .values_list("workspace_id", flat=True)
        .first()
    )

    amount = insights_billing.charge(
        organization_id,
        source=SOURCE,
        event_id=str(entry_id),
        properties={"project_id": project_id, "units": units},
        acknowledged=True,
        workspace_id=workspace_id,
        **charge,
    )
    if amount <= 0:
        return 0.0
    with transaction.atomic():
        updated = TopicCreditEntry.objects.filter(pk=entry_id, emitted=False).update(
            credits=amount, emitted=True
        )
        if not updated:
            return float(TopicCreditEntry.objects.get(pk=entry_id).credits)
    return amount


def send_unsent() -> int:
    """Sends the charges recorded with a batch that nothing sent: the worker
    was killed, or lost the database, between the two (``owe_units``). A
    repeat of the batch owes nothing, as its units are read already. Each goes
    under its own event id, which the meter counts once, and is dated when it
    was spent. Returns how many were sent."""
    if not insights_billing.applies():
        return 0
    from tracer.models.topics import TopicConfig, TopicCreditEntry

    now = _now()
    unsent = (
        TopicCreditEntry.objects.filter(
            # Every project with Topics, on or off: the index is by project.
            project__in=TopicConfig._base_manager.values("project"),
            occurred_at__gte=now - UNSENT_FOR,
            occurred_at__lt=now - UNSENT_AFTER,
            emitted=False,
        )
        .order_by("occurred_at")
        .values_list("pk", "project__organization_id", "credits", "occurred_at")
    )
    sent = 0
    started = monotonic()
    for entry_id, organization_id, credits, occurred_at in unsent[:UNSENT_AT_ONCE]:
        if monotonic() - started >= UNSENT_MAX_SECONDS:
            break
        amount = _settle(
            entry_id,
            organization_id,
            cost_usd=0.0,
            source_id=str(entry_id),
            recorded=(float(credits), occurred_at),
        )
        sent += amount > 0
        if amount <= 0:
            # Redis acknowledgement failed. Retrying the remaining rows in
            # this pass only burns the worker timeout while Redis is silent.
            break
    if sent:
        logger.warning("topics_unsent_charges_sent", sent=sent)
    return sent


def cap_reached(organization, project, *, n_units: int = BATCH) -> bool:
    """Whether the next batch would pass the project's Topics cap or the
    organization's Insights cap. False where nothing is billed. Raises
    CreditCheckUnavailable when billing can't answer: the caller retries,
    and neither reads unchecked nor pauses."""
    if not applies(organization):
        return False
    config = _config(project)
    reading_model = getattr(config, "reading_model", None)
    cap = getattr(config, "credit_cap", None)
    used = month_to_date(project) if cap is not None else 0.0
    if cap is not None and used >= float(cap) - 1e-9:
        return True
    estimate = max(1, n_units) * _own_read_price(project, reading_model)
    if estimate <= 0:
        raise CreditCheckUnavailable("No price for this reader")
    refused = insights_billing.check(organization, estimate, cap=cap, used=used)
    return refused is not None


def credits_summary(organization, project) -> dict:
    """The project's Topics credits for its settings (E01) and the pricing
    read (E38). Off Cloud every credit number is None."""
    config = _config(project)
    status = getattr(config, "status", "off")
    summary = {
        "per_1k_sessions": None,
        "month_to_date": None,
        "week_estimate": None,
        "cap": getattr(config, "credit_cap", None),
        "used": None,
        "paused": status == PAUSED,
        "billed": False,
    }
    if not applies(organization):
        return summary
    per_1k = price_per_1k(getattr(config, "reading_model", None), organization.pk)
    mtd = round(month_to_date(project), 6)
    week = None
    if status in _COUNTED_STATUSES and per_1k is not None:
        week = round(model_reads(project, _now() - timedelta(days=7)) * per_1k / 1000)
    summary.update(
        {
            "per_1k_sessions": per_1k,
            "month_to_date": mtd,
            "week_estimate": week,
            "used": mtd,
            "billed": True,
        }
    )
    return summary


def pause_for_credits(config) -> None:
    """Pauses a project whose credits ran out: the drain stops reading new
    sessions until ``resume_if_allowed`` lets it go on. A project turned off
    meanwhile stays off."""
    from tracer.models.topics import TopicConfig

    TopicConfig._base_manager.filter(pk=config.pk).exclude(status="off").update(
        status=PAUSED, paused_reason=CREDITS, updated_at=_now()
    )
    logger.info("topics_paused_for_credits", project_id=str(config.project_id))


def resume_if_allowed(config) -> bool:
    """Resumes a project paused for credits once the caps allow a batch
    again (a raised cap, a new month). Stays paused when billing can't
    answer. A first sort that was paused does not go on, so it ends here
    (``enabled_at``). Returns whether it resumed."""
    if getattr(config, "status", None) != PAUSED:
        return False
    if getattr(config, "paused_reason", "") != CREDITS:
        return False
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig

    project = Project._base_manager.select_related("organization").get(
        pk=config.project_id
    )
    try:
        if cap_reached(project.organization, project):
            return False
    except CreditCheckUnavailable:
        logger.warning(
            "topics_resume_credit_check_unavailable", project_id=str(project.id)
        )
        return False
    now = _now()
    resumed = TopicConfig._base_manager.filter(pk=config.pk, status=PAUSED).update(
        status=LIVE,
        paused_reason="",
        enabled_at=Coalesce("enabled_at", now),
        updated_at=now,
    )
    if resumed:
        logger.info("topics_resumed_after_credits", project_id=str(project.id))
    return bool(resumed)
