"""Topics billing (CONTRACT Q2): part of Insights as AI credits, on its own
credit line (source "topics") and with its own monthly cap per project.

Nothing is billed off Cloud. On Cloud a batch is charged its model cost on
Insights' event, so it counts toward the organization's Insights cap; a
project's month so far is kept in an idempotent database ledger. The caps pause a project and let it go on again.
Insights' own billing calls behave exactly as before.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache

pytest.importorskip("ee.agenthub.insights")

from ee.agenthub.insights import billing as insights_billing  # noqa: E402
from ee.agenthub.insights.llm import FAST, THINKING, Spend  # noqa: E402
from ee.agenthub.topics import billing  # noqa: E402
from ee.usage.schemas.events import CheckResult  # noqa: E402
from tracer.models.topics import TopicConfig, TopicConfigStatus  # noqa: E402

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def project(organization, workspace):
    # tracer/tests/conftest.py's fixture does not reach this package.
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.objects.create(
        name="Support bot",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def cloud(monkeypatch):
    """Cloud, with a billing config, the organization's cap allowing every
    step, and fixed model prices (the thinking tier costs twice the fast)."""
    from ee.usage.deployment import DeploymentMode
    from ee.usage.schemas.billing_config import BillingConfigSchema
    from ee.usage.services.config import BillingConfig

    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    config = BillingConfig(
        BillingConfigSchema(
            plans={},
            dimensions={},
            pricing_tiers={},
            entitlements={},
            api_call_types={},
            ee_bands={},
            ai_credit_models={},
            ai_cost_markup=Decimal("1.2"),
            eval_per_run_fee=Decimal("0.0005"),
        )
    )
    monkeypatch.setattr(BillingConfig, "get", staticmethod(lambda: config))
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda org_id, event_type, amount=1: CheckResult(allowed=True),
    )

    def price(tier, tokens, models=None):
        rate = 2.0 if tier == THINKING else 1.0
        return rate * (tokens[0] * 1e-6 + tokens[1] * 4e-6)

    monkeypatch.setattr(insights_billing, "price", price)
    return config


@pytest.fixture
def off_cloud(monkeypatch):
    from ee.usage.deployment import DeploymentMode

    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: False))


@pytest.fixture
def emitted(monkeypatch):
    events = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    return events


def _config(project, **fields) -> TopicConfig:
    defaults = {"enabled": True, "status": TopicConfigStatus.LIVE}
    defaults.update(fields)
    return TopicConfig.objects.create(project=project, **defaults)


def _fact(project, unit_id: str, *, reading_mode="model", read_at=None):
    from tracer.models.topics import TopicSessionFact

    now = datetime.now(UTC)
    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=unit_id,
        user_id="",
        started_at=now - timedelta(hours=1),
        last_seen_at=now - timedelta(minutes=50),
        summary="Asked about a refund",
        lens_readings={},
        outcome="resolved",
        failure_present=False,
        signals={},
        no_tool=False,
        silent_failure=False,
        quotes=[],
        metrics={},
        attrs={},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode=reading_mode,
        read_at=read_at or now,
    )


def _spend(cost=0.05) -> Spend:
    return Spend(cost_usd=cost, calls=1, prompt_tokens=3400, completion_tokens=900)


# ─── Off Cloud ───────────────────────────────────────────────────────────────
def test_nothing_is_billed_off_cloud(off_cloud, organization, project, emitted):
    config = _config(project, credit_cap=10.0)

    assert billing.applies(organization) is False
    assert billing.price_per_1k("fast") is None
    assert billing.charge_units(organization, project, 50, _spend(), "batch-1") == 0.0
    assert emitted == []
    assert billing.cap_reached(organization, project) is False
    assert billing.credits_summary(organization, project) == {
        "per_1k_sessions": None,
        "month_to_date": None,
        "week_estimate": None,
        "cap": config.credit_cap,
        "used": None,
        "paused": False,
        "billed": False,
    }


def test_nothing_applies_without_an_organization(cloud):
    assert billing.applies(None) is False


# ─── Charging ────────────────────────────────────────────────────────────────
def test_a_batch_is_charged_on_insights_event_as_topics(
    cloud, organization, project, emitted
):
    _config(project)
    amount = billing.charge_units(organization, project, 42, _spend(), "drain:7")

    assert amount == pytest.approx(insights_billing.credits(0.05))
    [event] = emitted
    assert event.event_type == "insights_report"
    assert event.properties["source"] == "topics"
    assert event.properties["source_id"] == "drain:7"
    assert event.properties["project_id"] == str(project.id)
    assert event.properties["units"] == 42


def test_a_retried_batch_keeps_its_event_id(cloud, organization, project, emitted):
    _config(project)
    once = billing.charge_units(organization, project, 5, _spend(), "drain:1")
    billing.charge_units(organization, project, 5, _spend(), "drain:1")
    billing.charge_units(organization, project, 5, _spend(), "drain:2")

    first, other = emitted
    assert other.event_id != first.event_id
    # The retry is counted once in the month so far.
    assert billing.month_to_date(project) == pytest.approx(2 * once, abs=1e-3)


@pytest.mark.parametrize(
    "spend, units", [(Spend(), 10), (None, 10), (Spend(cost_usd=0.05), 0)]
)
def test_no_spend_or_no_model_reads_charge_nothing(
    cloud, organization, project, emitted, spend, units
):
    _config(project)
    assert billing.charge_units(organization, project, units, spend, "drain:1") == 0.0
    assert emitted == []


# ─── The month so far ────────────────────────────────────────────────────────
def test_the_ledger_adds_each_charge(cloud, organization, project, emitted):
    _config(project)
    first = billing.charge_units(organization, project, 5, _spend(0.05), "a")
    second = billing.charge_units(organization, project, 5, _spend(0.10), "b")

    assert billing.month_to_date(project) == pytest.approx(first + second, abs=1e-3)


def test_only_metered_spend_survives_cache_eviction(
    cloud, organization, project, emitted
):
    _config(project, reading_model="fast")
    for index in range(4):
        _fact(project, f"s-{index}")
    _fact(project, "basic-1", reading_mode="basic")
    _fact(project, "old", read_at=datetime.now(UTC) - timedelta(days=45))
    cache.clear()

    assert billing.month_to_date(project) == 0
    paid = billing.charge_units(organization, project, 4, _spend(), "day-one")
    cache.clear()
    billing.charge_units(organization, project, 4, _spend(), "day-one")
    assert len(emitted) == 1
    assert billing.month_to_date(project) == pytest.approx(paid)


# ─── Caps ────────────────────────────────────────────────────────────────────
# At the fixed prices a batch of 50 fast reads is estimated at 55.2 credits.
def _used(project, credits: float, when=None, units: int = 1) -> None:
    when = when or datetime.now(UTC)
    import uuid

    from tracer.models.topics import TopicCreditEntry

    TopicCreditEntry.objects.update_or_create(
        event_id=uuid.uuid5(project.pk, f"{when:%Y-%m}"),
        defaults={
            "project": project,
            "credits": credits,
            "units": units,
            "occurred_at": when,
            "emitted": True,
        },
    )


def test_the_project_cap_stops_the_next_batch(cloud, organization, project, emitted):
    _config(project, credit_cap=100.0)
    assert billing.cap_reached(organization, project) is False
    _used(project, 60.0)  # the next batch would pass 100
    assert billing.cap_reached(organization, project) is True
    _used(project, 100.0)  # used up
    assert billing.cap_reached(organization, project) is True


@pytest.mark.parametrize(
    ("used", "units", "batch"),
    [
        # Long sessions: 2 credits each, read and sorted, against 1.4 as usual.
        (400.0, 200, 100.0),
        # Short ones: the usual estimate is kept.
        (100.0, 200, 70.08),
        # A dearer reading model's past cost counts as the longest at most.
        (300.0, 1, 126.48),
    ],
)
def test_the_next_batch_is_counted_at_what_the_projects_own_sessions_take(
    cloud, organization, project, used, units, batch
):
    config = _config(project, credit_cap=used + batch + 1)
    _used(project, used, units=units)
    assert billing.cap_reached(organization, project) is False
    TopicConfig.objects.filter(pk=config.pk).update(credit_cap=used + batch - 1)
    assert billing.cap_reached(organization, project) is True
    # What is shown to someone choosing a model stays the usual price.
    assert billing.price_per_1k("fast") == 1401.6


def test_the_organization_cap_stops_the_next_batch(
    cloud, organization, project, monkeypatch
):
    _config(project)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda org_id, event_type, amount=1: CheckResult(
            allowed=False,
            error_code="FREE_TIER_LIMIT",
            reason="refused",
            current_usage=100,
            limit=100,
        ),
    )
    assert billing.cap_reached(organization, project) is True


def test_no_project_cap_asks_only_the_organization(cloud, organization, project):
    _config(project, credit_cap=None)
    assert billing.cap_reached(organization, project) is False


def test_an_unanswerable_cap_check_is_raised(cloud, organization, project, monkeypatch):
    _config(project)

    def unavailable(*args, **kwargs):
        raise ConnectionError("billing redis down")

    monkeypatch.setattr("ee.usage.services.metering.check_usage", unavailable)
    with pytest.raises(billing.CreditCheckUnavailable):
        billing.cap_reached(organization, project)


@pytest.mark.parametrize(
    ("first_sample", "sessions"),
    [
        # Before it finds the topics, a start needs those of its whole sample.
        (500, 500),
        # Then those of a batch before each one, after the three held as well.
        (2, 53),
    ],
)
def test_a_project_is_erased_only_with_the_credits_to_read_it_again(
    cloud, organization, project, monkeypatch, first_sample, sessions
):
    from tracer.models.topics import TopicSessionFact
    from tracer.services.topics import erasure

    monkeypatch.setattr(erasure, "FIRST_SAMPLE", first_sample, raising=False)
    credits = sessions * billing.price_per_1k("fast") / 1000
    config = _config(
        project, enabled=False, status=TopicConfigStatus.OFF, credit_cap=credits - 1
    )
    for n in range(3):
        _fact(project, f"s-{n}")
    held = TopicSessionFact._base_manager.filter(project=project)

    # Turning Topics on is let through: there are credits for a batch.
    assert billing.cap_reached(organization, project) is False
    with pytest.raises(erasure.NotReadAgain, match=f"credits for {sessions} sessions"):
        erasure.erase_project(project.id)
    assert held.count() == 3

    TopicConfig.objects.filter(pk=config.pk).update(credit_cap=credits + 1)
    assert erasure.erase_project(project.id) == 3
    assert not held.exists()


def test_the_summary_reads_the_month_and_the_cap(cloud, organization, project, emitted):
    _config(project, credit_cap=500.0, reading_model="balanced")
    _fact(project, "s-1")
    _fact(project, "s-2")
    cache.clear()
    summary = billing.credits_summary(organization, project)

    per_1k = billing.price_per_1k("balanced")
    assert summary["billed"] is True
    assert summary["per_1k_sessions"] == per_1k
    assert summary["cap"] == 500.0
    assert summary["paused"] is False
    assert summary["used"] == summary["month_to_date"]
    assert summary["week_estimate"] == round(2 * per_1k / 1000)


# ─── Pause and resume ────────────────────────────────────────────────────────
def test_a_paused_project_resumes_once_the_cap_is_raised(cloud, organization, project):
    config = _config(project, credit_cap=100.0)
    _used(project, 100.0)
    billing.pause_for_credits(config)
    config.refresh_from_db()
    assert (config.status, config.paused_reason) == (
        TopicConfigStatus.PAUSED_CREDITS,
        "credits",
    )

    assert billing.resume_if_allowed(config) is False
    TopicConfig.objects.filter(pk=config.pk).update(credit_cap=1000.0)
    config.refresh_from_db()

    assert billing.resume_if_allowed(config) is True
    config.refresh_from_db()
    assert (config.status, config.paused_reason) == (TopicConfigStatus.LIVE, "")


def test_a_paused_first_sort_ends_when_the_project_resumes(
    cloud, organization, project
):
    """Topics tells what the first sort found from what came later by when it
    ended. A project that was live before keeps its date."""
    config = _config(project)
    billing.pause_for_credits(config)
    config.refresh_from_db()
    assert config.enabled_at is None
    assert billing.resume_if_allowed(config) is True
    config.refresh_from_db()
    ended = config.enabled_at
    assert ended is not None

    billing.pause_for_credits(config)
    config.refresh_from_db()
    assert billing.resume_if_allowed(config) is True
    config.refresh_from_db()
    assert config.enabled_at == ended


def test_a_new_month_lets_a_paused_project_go_on(cloud, organization, project):
    config = _config(project, credit_cap=100.0)
    last_month = datetime.now(UTC).replace(day=1) - timedelta(days=1)
    _used(project, 100.0, when=last_month)
    billing.pause_for_credits(config)
    config.refresh_from_db()

    assert billing.resume_if_allowed(config) is True


def test_a_paused_project_stays_paused_when_billing_cant_answer(
    cloud, organization, project, monkeypatch
):
    config = _config(project, credit_cap=50.0)
    billing.pause_for_credits(config)
    config.refresh_from_db()

    def unavailable(*args, **kwargs):
        raise ConnectionError("billing redis down")

    monkeypatch.setattr("ee.usage.services.metering.check_usage", unavailable)
    assert billing.resume_if_allowed(config) is False
    config.refresh_from_db()
    assert config.status == TopicConfigStatus.PAUSED_CREDITS


def test_a_project_turned_off_is_never_paused(cloud, organization, project):
    config = _config(project, enabled=False, status=TopicConfigStatus.OFF)
    billing.pause_for_credits(config)
    config.refresh_from_db()
    assert config.status == TopicConfigStatus.OFF


# ─── Prices ──────────────────────────────────────────────────────────────────
def test_reading_models_cost_more_as_they_read_more(cloud):
    fast = billing.price_per_1k("fast")
    balanced = billing.price_per_1k("balanced")
    thorough = billing.price_per_1k("thorough")
    assert fast is not None
    assert fast < balanced < thorough
    assert billing.tier_of("fast") == FAST
    assert billing.tier_of("unknown") == FAST


def test_the_estimates_count_sorting_beside_reading(
    cloud, organization, project, monkeypatch
):
    """It is part of the charge, whichever model reads."""
    _config(project, reading_model="balanced")
    read = insights_billing.price(THINKING, billing.tokens_of("balanced"))
    sort = insights_billing.price(FAST, billing.SORT_TOKENS)
    assert 0 < sort < read
    per_1k = insights_billing.credits(1000 * (read + sort))
    assert billing.price_per_1k("balanced") == round(per_1k, 1)
    asked = []
    monkeypatch.setattr(
        insights_billing, "check", lambda org, usd, **kwargs: asked.append(usd)
    )
    assert billing.cap_reached(organization, project, n_units=10) is False
    assert asked == [pytest.approx(10 * (read + sort))]


# ─── Insights billing keeps its behaviour ────────────────────────────────────
def test_insights_check_is_unchanged_by_default(cloud, organization, monkeypatch):
    assert insights_billing.check(organization, 0.05) is None
    refusal = CheckResult(
        allowed=False,
        error_code="FREE_TIER_LIMIT",
        reason="refused",
        current_usage=100,
        limit=100,
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda org_id, event_type, amount=1: refusal,
    )
    result = insights_billing.check(organization, 0.05)
    assert result is not None
    assert result.error_code == "FREE_TIER_LIMIT"


def test_a_project_cap_refuses_before_the_organization_is_asked(
    cloud, organization, monkeypatch
):
    asked = []
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda org_id, event_type, amount=1: (
            asked.append(amount) or CheckResult(allowed=True)
        ),
    )
    refused = insights_billing.check(organization, 0.05, cap=1.0, used=1.0)

    assert isinstance(refused, insights_billing.ProjectCapRefusal)
    assert refused.allowed is False
    assert refused.error_code == "PROJECT_CAP"
    assert (refused.limit, refused.current_usage) == (1.0, 1.0)
    assert asked == []


def test_insights_charge_is_unchanged_without_properties(cloud, organization, emitted):
    amount = insights_billing.charge(
        organization.id,
        0.05,
        source="insights_report",
        source_id="run-1",
        spend=_spend(),
    )
    [event] = emitted
    assert amount > 0
    assert event.event_type == "insights_report"
    assert set(event.properties) == {
        "source",
        "source_id",
        "workspace_id",
        "raw_cost_usd",
        "fast_model",
        "thinking_model",
        "model_calls",
        "prompt_tokens",
        "completion_tokens",
    }


def test_extra_properties_never_override_the_built_in_ones(
    cloud, organization, emitted
):
    insights_billing.charge(
        organization.id,
        0.05,
        source="topics",
        source_id="drain:1",
        properties={"source": "spoofed", "project_id": "p1"},
    )
    [event] = emitted
    assert event.properties["source"] == "topics"
    assert event.properties["project_id"] == "p1"


def test_simulation_project_topics_charge_names_its_workspace(
    cloud, organization, workspace, emitted
):
    from model_hub.models.ai_model import AIModel
    from simulate.models import AgentDefinition
    from tracer.models.project import Project

    agent = AgentDefinition.objects.create(
        agent_name="Sim Topics Agent",
        organization=organization,
        workspace=workspace,
        inbound=True,
    )
    sim_project = Project.with_simulation.create(
        name="Sim Topics Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        simulation_agent=agent,
    )
    assert not Project.objects.filter(pk=sim_project.pk).exists()
    _config(sim_project)
    amount = billing.charge_units(
        organization, sim_project, 10, _spend(), "drain:sim-1"
    )
    assert amount > 0
    [event] = emitted
    assert event.properties["workspace_id"] == str(workspace.id)


def test_failed_emit_stays_against_cap_and_retries_once(
    cloud, organization, project, monkeypatch
):
    from tracer.models.topics import TopicCreditEntry

    _config(project, credit_cap=5.0)
    attempts = []

    def flaky(event):
        attempts.append(event.event_id)
        if len(attempts) == 1:
            raise ConnectionError("temporary outage")

    monkeypatch.setattr("ee.usage.services.emitter.emit", flaky)
    assert billing.charge_units(organization, project, 3, _spend(), "retry") == 0
    assert not TopicCreditEntry.objects.get().emitted
    assert billing.cap_reached(organization, project, n_units=1)
    first = billing.month_to_date(project)
    for _ in range(2):
        assert (
            billing.charge_units(organization, project, 3, _spend(), "retry") == first
        )
    assert len(attempts) == 2 and len(set(attempts)) == 1
    assert TopicCreditEntry.objects.get().emitted
    assert billing.month_to_date(project) == first


def test_failed_ack_keeps_ledger_pending_then_replays_with_same_event_id(
    cloud, organization, project, monkeypatch
):
    from tracer.models.topics import TopicCreditEntry

    _config(project, credit_cap=5.0)
    attempts = []

    def ack(event):
        attempts.append(str(event.event_id))
        return len(attempts) > 1

    monkeypatch.setattr("ee.usage.services.emitter.emit_with_ack", ack)
    assert billing.charge_units(organization, project, 3, _spend(), "ack-retry") == 0
    owed = TopicCreditEntry.objects.get()
    assert owed.emitted is False
    owed.occurred_at = datetime.now(UTC) - timedelta(hours=1)
    owed.save(update_fields=["occurred_at"])
    assert billing.send_unsent() == 1
    owed.refresh_from_db()
    assert owed.emitted is True
    assert attempts == [str(owed.pk), str(owed.pk)]


def test_unsent_older_than_two_days_is_replayed(
    cloud, organization, project, monkeypatch
):
    from tracer.models.topics import TopicCreditEntry

    _config(project)
    billing.owe_units(organization, project, 5, _spend(), "old-retry")
    owed = TopicCreditEntry.objects.get()
    owed.occurred_at = datetime.now(UTC) - timedelta(days=3)
    owed.save(update_fields=["occurred_at"])
    monkeypatch.setattr("ee.usage.services.emitter.emit_with_ack", lambda event: True)
    assert billing.send_unsent() == 1
    assert TopicCreditEntry.objects.get().emitted is True


# ─── A charge its batch never sent ───────────────────────────────────────────
def test_a_charge_left_behind_is_sent_once_as_it_was_recorded(
    cloud, organization, project, emitted
):
    """The worker was killed once its batch was stored: the charge is
    recorded, nothing sends it, and a repeat of the batch owes nothing, as its
    units are read. It is sent later, also when Topics was turned off since."""
    from tracer.models.topics import TopicCreditEntry

    _config(project, enabled=False, status=TopicConfigStatus.OFF)
    billing.owe_units(organization, project, 5, _spend(), "drain:1")
    assert billing.send_unsent() == 0, "its batch may still send it"

    spent_at = datetime.now(UTC) - timedelta(hours=1)
    TopicCreditEntry.objects.update(occurred_at=spent_at)
    owed = TopicCreditEntry.objects.get()

    assert [billing.send_unsent() for _ in range(2)] == [1, 0]
    [event] = emitted
    assert (event.event_id, event.org_id) == (str(owed.pk), str(organization.pk))
    assert event.event_type == "insights_report"
    assert event.amount == pytest.approx(insights_billing.credits(0.05))
    # In the month the credits were spent, whenever it is sent.
    assert event.timestamp == spent_at
    assert event.properties["source"] == "topics"
    assert event.properties["project_id"] == str(project.id)
    assert event.properties["units"] == 5
    assert "raw_cost_usd" not in event.properties
    sent = TopicCreditEntry.objects.get()
    assert sent.emitted and sent.credits == owed.credits


def test_a_charge_left_behind_waits_for_a_meter_that_is_down(
    cloud, organization, project, monkeypatch
):
    from tracer.models.topics import TopicCreditEntry

    _config(project)
    billing.owe_units(organization, project, 5, _spend(), "drain:1")
    TopicCreditEntry.objects.update(occurred_at=datetime.now(UTC) - timedelta(hours=1))
    attempts = []

    def flaky(event):
        attempts.append(event.event_id)
        if len(attempts) == 1:
            raise ConnectionError("temporary outage")

    monkeypatch.setattr("ee.usage.services.emitter.emit", flaky)
    assert [billing.send_unsent() for _ in range(3)] == [0, 1, 0]
    assert len(attempts) == 2 and len(set(attempts)) == 1


def test_nothing_left_behind_is_sent_off_cloud(
    cloud, organization, project, emitted, monkeypatch
):
    from ee.usage.deployment import DeploymentMode
    from tracer.models.topics import TopicCreditEntry

    _config(project)
    billing.owe_units(organization, project, 5, _spend(), "drain:1")
    TopicCreditEntry.objects.update(occurred_at=datetime.now(UTC) - timedelta(hours=1))
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: False))
    assert billing.send_unsent() == 0
    assert emitted == []
