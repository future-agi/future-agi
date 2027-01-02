"""Topics setup preview: POST /tracer/topics/setup/preview/ and GET
/tracer/topics/setup/preview/<id>/.

Starting a preview needs the topics entitlement (402), Topics switched on
(404), the model gate (402), a place in the organization's hourly bound
(429), the credit check and write access (Viewers get 403). The preview runs
in a workflow, here started by hand: what it finds is kept for the setup
page without session text, a failure is shown with a fixed reason, and
either way Topics stays off. Previews of other organizations, and unknown or
expired ones, are not found.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from rest_framework import status

from accounts.models.organization import Organization
from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.services.topics import setup_preview
from tracer.tests._topics import (
    elsewhere,
    member,
    switch_on,
    viewer,
    without_workspace,
)
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics import setup as setup_views

pytestmark = pytest.mark.django_db

PREVIEW = "/tracer/topics/setup/preview/"
ERRORED = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}
SESSION_TEXT = "User: my card 4242 4242 4242 4242 was charged twice"
FOUND = {
    "population": 52_000,
    "sampled": 500,
    "summarised": 498,
    "topics": [
        {
            "lens": "want",
            "name": "Refunds",
            "description": f"Users saying “{SESSION_TEXT}”.",
            "sessions": 120,
            "outcomes": {"resolved": 80, "unresolved": 40},
            "session_ids": ["s1", "s2"],
            "summary": SESSION_TEXT,
            "subtopics": [
                {
                    "name": "Double charges",
                    "description": SESSION_TEXT,
                    "sessions": 30,
                    "outcomes": {"resolved": 10},
                    "session_ids": ["s2"],
                    "quotes": [SESSION_TEXT],
                }
            ],
        },
        {
            "lens": "feel",
            "name": "Annoyed",
            "description": "",
            "sessions": 60,
            "outcomes": {"unresolved": 60},
            "session_ids": ["s3"],
            "subtopics": [],
        },
    ],
}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    monkeypatch.setattr(setup_preview, "daily_population", lambda *a, **kw: [])
    return settings


@pytest.fixture(autouse=True)
def started(monkeypatch):
    """Workflows are started on Temporal; record what was asked instead."""
    inputs = []
    monkeypatch.setattr(setup_views, "_start", inputs.append)
    return inputs


def start(client, project, **body):
    return client.post(PREVIEW, {"project_id": str(project.id), **body}, format="json")


def read(client, preview_id):
    return client.get(f"{PREVIEW}{preview_id}/")


def discovering(found=None, error=None):
    """The discovery library with its sampling, reading and grouping
    replaced: it finds ``found``, or raises ``error``."""
    from ee.agenthub.topics import discover

    asked = []

    def run(project_id, **kwargs):
        asked.append((project_id, kwargs))
        if error is not None:
            raise error
        return found

    return SimpleNamespace(
        scope_with_window=discover.scope_with_window,
        EmbeddingsUnavailable=discover.EmbeddingsUnavailable,
        discover=run,
        asked=asked,
    )


# ─── Starting ────────────────────────────────────────────────────────────────
def test_a_preview_starts_with_the_projects_scope_and_reads_as_running(
    auth_client, observe_project, organization, started
):
    TopicConfig.objects.create(project=observe_project, scope_filters=[ERRORED])

    response = start(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    preview_id = response.json()["result"]["preview_id"]
    (asked,) = started
    assert asked.preview_id == preview_id
    assert asked.organization_id == str(organization.id)
    assert asked.project_id == str(observe_project.id)
    assert asked.sample_size == 500
    assert [item["column_id"] for item in asked.scope_filters] == ["status"]
    running = read(auth_client, preview_id)
    assert running.status_code == status.HTTP_200_OK, running.content
    assert running.json()["result"] == {
        "status": "running",
        "kind": "setup",
        "judged": False,
        "daily": [],
        "first_finding": None,
        "population": None,
        "sampled": None,
        "topics": [],
        "estimate": {
            "sessions_per_month": None,
            "credits_per_month": None,
            "credits_per_week": None,
            "credits_30_days": None,
        },
        "error": "",
    }
    # Previewing leaves Topics off.
    config = TopicConfig.objects.get(project=observe_project)
    assert config.status == TopicConfigStatus.OFF and config.enabled is False


@pytest.mark.requires_ee
def test_a_preview_reads_as_the_saved_settings_say(
    auth_client, observe_project, started
):
    """The setup page saves how to read, then asks for a sample: one read
    without a model before that is not shown for it."""
    from tfc.temporal.topics.activities import run_preview

    basic = start(auth_client, observe_project).json()["result"]["preview_id"]
    config = TopicConfig.objects.create(
        project=observe_project, basic_only=False, reading_model="thorough"
    )
    by_model = start(auth_client, observe_project).json()["result"]["preview_id"]
    assert by_model != basic
    # The same settings share one preview; others make another.
    again = start(auth_client, observe_project).json()["result"]["preview_id"]
    assert again == by_model
    library = discovering(FOUND)
    run_preview(started[1], library)
    ((_, asked),) = library.asked
    assert asked["basic_only"] is False
    assert asked["reading_model"] == "thorough"
    config.redact_pii = not config.redact_pii
    config.save(update_fields=["redact_pii"])
    other = start(auth_client, observe_project).json()["result"]["preview_id"]
    assert other not in (basic, by_model)


def test_a_preview_reads_the_scope_it_is_given(auth_client, observe_project, started):
    response = start(
        auth_client, observe_project, scope_filters=[ERRORED], sample_size=50
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    (asked,) = started
    assert asked.sample_size == 50
    assert [item["column_id"] for item in asked.scope_filters] == ["status"]
    # A preview saves no settings.
    assert not TopicConfig.objects.exists()


PRODUCTION = {
    "column_id": "deployment.environment",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "production",
        "col_type": "SPAN_ATTRIBUTE",
    },
}


def test_a_preview_reads_only_the_saved_environment(
    auth_client, observe_project, started
):
    TopicConfig.objects.create(
        project=observe_project, scope_filters=[ERRORED], environment="production"
    )

    response = start(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    preview_id = response.json()["result"]["preview_id"]
    (asked,) = started
    # The sample, and the counts read from the stored entry, both carry it.
    assert asked.scope_filters == [ERRORED, PRODUCTION]
    entry = setup_preview.get(preview_id)
    assert entry["scope_filters"] == [ERRORED, PRODUCTION]
    assert entry["environment"] == "production"


def test_a_scope_given_with_the_request_keeps_the_saved_environment(
    auth_client, observe_project, started
):
    TopicConfig.objects.create(project=observe_project, environment="production")

    response = start(auth_client, observe_project, scope_filters=[ERRORED])

    assert response.status_code == status.HTTP_200_OK, response.content
    (asked,) = started
    assert [item["column_id"] for item in asked.scope_filters] == [
        "status",
        "deployment.environment",
    ]
    assert asked.scope_filters[-1] == PRODUCTION


def test_a_new_environment_starts_a_new_preview(auth_client, observe_project, started):
    config = TopicConfig.objects.create(project=observe_project)
    every = start(auth_client, observe_project).json()["result"]["preview_id"]

    config.environment = "production"
    config.save(update_fields=["environment"])
    production = start(auth_client, observe_project).json()["result"]["preview_id"]
    again = start(auth_client, observe_project).json()["result"]["preview_id"]

    assert production != every
    # Unchanged, the same preview is found again.
    assert again == production
    assert len(started) == 2
    assert setup_preview.get(every)["environment"] == ""
    assert setup_preview.get(production)["environment"] == "production"
    assert started[1].scope_filters == [PRODUCTION]


@pytest.mark.parametrize(
    "body",
    [
        {"sample_size": 501},
        {"sample_size": 0},
        {"scope_filters": [{"column_id": "status"}]},
    ],
)
def test_a_preview_refuses_an_invalid_request(
    auth_client, observe_project, started, body
):
    response = start(auth_client, observe_project, **body)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert started == []


def test_a_preview_that_cannot_start_is_refused_and_leaves_topics_off(
    auth_client, observe_project, monkeypatch
):
    def unreachable(input):
        raise RuntimeError("temporal is down at 10.0.0.7")

    monkeypatch.setattr(setup_views, "_start", unreachable)
    TopicConfig.objects.create(project=observe_project)

    response = start(auth_client, observe_project)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "10.0.0.7" not in response.content.decode()
    config = TopicConfig.objects.get(project=observe_project)
    assert config.status == TopicConfigStatus.OFF and config.enabled is False


# ─── What a preview finds ────────────────────────────────────────────────────
@pytest.mark.requires_ee
def test_a_done_preview_shows_its_topics_and_keeps_no_session_text(
    auth_client, observe_project, started
):
    from tfc.temporal.topics.activities import run_preview

    preview_id = start(auth_client, observe_project).json()["result"]["preview_id"]
    library = discovering(FOUND)

    run_preview(started[0], library)

    ((project_id, asked),) = library.asked
    assert project_id == str(observe_project.id)
    # The project's lenses (the built-in three) and its settings.
    assert asked["lenses"] == ["want", "short", "feel"]
    assert asked["redact_pii"] is False
    assert asked["sample_size"] == 500
    response = read(auth_client, preview_id)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "status": "done",
        "kind": "setup",
        # A project with no settings yet is read without a model: nothing in
        # the preview says how a session ended.
        "judged": False,
        "daily": [],
        "first_finding": None,
        "population": 52_000,
        "sampled": 500,
        "topics": [
            {
                "lens": "want",
                "name": "Refunds",
                "sessions": 120,
                "outcomes": {"resolved": 80, "unresolved": 40},
            },
            {
                "lens": "feel",
                "name": "Annoyed",
                "sessions": 60,
                "outcomes": {"unresolved": 60},
            },
        ],
        # The scope had no dates of its own, so the sample came from a month.
        "estimate": {
            "sessions_per_month": 52_000,
            "credits_per_month": None,
            "credits_per_week": None,
            "credits_30_days": None,
        },
        "error": "",
    }
    entry = setup_preview.get(preview_id)
    assert SESSION_TEXT not in str(entry)
    assert "4242" not in str(entry)
    assert entry["topics"][0]["session_ids"] == ["s1", "s2"]
    assert entry["topics"][0]["subtopics"][0]["name"] == "Double charges"
    assert not TopicConfig.objects.exists()


@pytest.mark.requires_ee
def test_a_failed_preview_shows_a_fixed_reason_and_leaves_topics_off(
    auth_client, observe_project, started
):
    from temporalio.exceptions import ApplicationError

    from ee.agenthub.topics.discover import EmbeddingsUnavailable
    from tfc.temporal.topics.activities import PREVIEW_ERROR, run_preview

    TopicConfig.objects.create(project=observe_project, coverage_rate=0.5)
    preview_id = start(auth_client, observe_project).json()["result"]["preview_id"]

    failing = discovering(error=EmbeddingsUnavailable("at 10.0.0.7"))
    with pytest.raises(ApplicationError) as raised:
        run_preview(started[0], failing)
    assert raised.value.type == PREVIEW_ERROR
    assert raised.value.details == ("embeddings_unavailable",)
    # What the workflow's failure step records.
    setup_preview.fail(preview_id, raised.value.details[0])

    result = read(auth_client, preview_id).json()["result"]
    assert result["status"] == "failed"
    assert result["topics"] == []
    assert result["error"] == setup_preview.FAILURES["embeddings_unavailable"]
    assert "10.0.0.7" not in str(result)
    config = TopicConfig.objects.get(project=observe_project)
    assert config.status == TopicConfigStatus.OFF and config.enabled is False
    assert config.coverage_rate == 0.5


@pytest.mark.requires_ee
def test_a_preview_with_no_model_to_read_it_fails_at_once(
    auth_client, observe_project, started, monkeypatch
):
    """Read with a model this install can never reach (the managed models
    with no license key): the preview fails at once with the reason and its
    code, and no workflow starts. Basic reading needs no model."""
    from ee.agenthub.insights import llm

    monkeypatch.setattr(
        llm,
        "setup_refusal",
        lambda: llm.InsightModelSetupError("needs a license", llm.LICENSE),
    )
    config = TopicConfig.objects.create(project=observe_project)

    response = start(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert started == []
    preview_id = response.json()["result"]["preview_id"]
    result = read(auth_client, preview_id).json()["result"]
    assert result["status"] == "failed"
    assert result["error_code"] == "no_model"
    assert result["error"] == setup_preview.FAILURES["no_model"]

    config.basic_only = True
    config.save()
    assert start(auth_client, observe_project).status_code == status.HTTP_200_OK
    assert len(started) == 1


@pytest.mark.requires_ee
def test_models_that_refuse_this_install_end_the_preview_without_a_retry(
    auth_client, observe_project, started
):
    from temporalio.exceptions import ApplicationError

    from ee.agenthub.insights.llm import LICENSE, InsightModelSetupError
    from tfc.temporal.topics.activities import run_preview

    TopicConfig.objects.create(project=observe_project)
    start(auth_client, observe_project)
    refused = discovering(error=InsightModelSetupError("needs a license", LICENSE))

    with pytest.raises(ApplicationError) as raised:
        run_preview(started[0], refused)

    assert raised.value.details == ("no_model",)
    assert raised.value.non_retryable is True


# ─── New grouping's picks ────────────────────────────────────────────────────
def test_new_grouping_picks_count_the_languages_and_what_previews_found(
    observe_project, organization
):
    """The languages users wrote in (one with 1% of the units and 3 of them
    is a group), and each grouping previewed lately, by its question, with
    the groups (not Other) its sample found."""
    from datetime import timedelta

    from django.utils import timezone

    from tracer.tests.test_topics_map_1_read import fact

    now = timezone.now()
    for i, language in enumerate(["en"] * 10 + ["de"] * 5 + ["es"] + [""] * 3):
        fact(observe_project, f"u{i}", now - timedelta(days=1), language=language)
    window = (now - timedelta(days=7), now)

    picks = setup_preview.found_groupings(observe_project, "sessions", window)

    assert picks == [
        {"key": "language", "question": "", "groups": 2, "source": "readings"}
    ]
    preview_id = setup_preview.start(
        organization_id=organization.id,
        project_id=observe_project.id,
        kind=setup_preview.LENS,
        question="Which  product area is it about?",
    )
    found = {
        "population": 100,
        "sampled": 50,
        "topics": [
            {"lens": "preview", "name": name, "sessions": 10}
            for name in ("Billing", "Shipping", "Other")
        ],
    }
    setup_preview.finish(preview_id, found, sessions_per_month=None)

    picks = setup_preview.found_groupings(observe_project, "sessions", window)

    assert picks[1:] == [
        {
            "key": "",
            "question": "which product area is it about",
            "groups": 2,
            "source": "preview",
        }
    ]


def test_an_unknown_code_reads_as_a_failed_preview(auth_client, observe_project):
    preview_id = start(auth_client, observe_project).json()["result"]["preview_id"]
    setup_preview.fail(preview_id, "Traceback: secret")
    result = read(auth_client, preview_id).json()["result"]
    assert result["error"] == setup_preview.FAILURES["failed"]
    assert "secret" not in str(setup_preview.get(preview_id))


# ─── Reading a preview ───────────────────────────────────────────────────────
def test_an_unknown_or_expired_preview_is_not_found(auth_client, observe_project):
    assert read(auth_client, uuid.uuid4()).status_code == status.HTTP_404_NOT_FOUND
    preview_id = start(auth_client, observe_project).json()["result"]["preview_id"]
    cache.delete(setup_preview._key(preview_id))
    assert read(auth_client, preview_id).status_code == status.HTTP_404_NOT_FOUND


def test_previews_of_other_organizations_and_workspaces_are_not_found(
    auth_client, observe_project, organization, user
):
    foreign = Organization.objects.create(name="Elsewhere")
    theirs = setup_preview.start(
        organization_id=foreign.id, project_id=observe_project.id
    )
    assert read(auth_client, theirs).status_code == status.HTTP_404_NOT_FOUND
    hidden = elsewhere(organization, user)
    other_workspace = setup_preview.start(
        organization_id=organization.id, project_id=hidden.id
    )
    response = read(auth_client, other_workspace)
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert start(auth_client, hidden).status_code == status.HTTP_404_NOT_FOUND


def test_topics_preview_credit_check_includes_the_project_cap(
    organization, observe_project, monkeypatch
):
    import tracer.views.topics._common as _common
    from tracer.views import insights as insight_views

    TopicConfig.objects.create(
        project=observe_project,
        credit_cap=123.0,
        status=TopicConfigStatus.OFF,
    )
    monkeypatch.setattr(insight_views, "_billing", lambda: object())
    monkeypatch.setattr("ee.agenthub.topics.billing.month_to_date", lambda project: 4.5)
    checked = {}
    monkeypatch.setattr(
        insight_views,
        "_credits_refused",
        lambda gm, org, step, **kwargs: (
            checked.update({"org": org, "step": step, **kwargs}) or None
        ),
    )

    assert (
        _common.credits_refused(None, organization, observe_project, sample_size=37)
        is None
    )
    assert checked["step"] == "preview"
    assert checked["sample_size"] == 37
    assert checked["unit"] == "sessions"
    assert checked["project"] == observe_project
    assert checked["project_cap"] == 123.0
    assert checked["project_used"] == 4.5


def test_without_a_workspace_only_an_admin_reads_a_preview(
    monkeypatch, organization, observe_project, user
):
    preview_id = setup_preview.start(
        organization_id=organization.id, project_id=observe_project.id
    )
    client = without_workspace(monkeypatch, organization, member(organization))
    assert read(client, preview_id).status_code == status.HTTP_404_NOT_FOUND
    owner = without_workspace(monkeypatch, organization, user)
    assert read(owner, preview_id).status_code == status.HTTP_200_OK


# ─── Gates ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("switched_on", [True, False])
def test_both_routes_need_the_topics_feature(
    auth_client, observe_project, organization, topics_on, started, switched_on
):
    preview_id = setup_preview.start(
        organization_id=organization.id, project_id=observe_project.id
    )
    enterprise("turing_models")
    topics_on.TOPICS_TAB = switched_on
    responses = [start(auth_client, observe_project), read(auth_client, preview_id)]
    for response in responses:
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["error"]["detail"]["feature"] == "insights"
    assert started == []


def test_both_routes_are_not_found_while_topics_is_off(
    auth_client, observe_project, organization, topics_on, started
):
    preview_id = setup_preview.start(
        organization_id=organization.id, project_id=observe_project.id
    )
    topics_on.TOPICS_TAB = False
    assert start(auth_client, observe_project).status_code == 404
    assert read(auth_client, preview_id).status_code == 404
    assert started == []


@pytest.mark.requires_ee
def test_a_preview_needs_the_model_gate_only_when_reading_with_a_model(
    auth_client, observe_project, started
):
    enterprise("topics")
    # Basic preview (no config yet, or basic_only=True) uses local embeddings
    # only and needs no model gate.
    basic = start(auth_client, observe_project)
    assert basic.status_code == status.HTTP_200_OK, basic.content
    assert len(started) == 1

    config = TopicConfig.objects.create(project=observe_project, basic_only=True)
    cache.clear()
    still_basic = start(auth_client, observe_project)
    assert still_basic.status_code == status.HTTP_200_OK, still_basic.content
    assert len(started) == 2

    config.basic_only = False
    config.save(update_fields=["basic_only"])
    response = start(auth_client, observe_project)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["code"] == "CAPABILITY_DENIED"
    assert len(started) == 2


def test_previews_past_the_hourly_bound_are_refused(
    auth_client, observe_project, started, monkeypatch
):
    monkeypatch.setattr(setup_views, "PREVIEWS_PER_HOUR", 1)
    assert start(auth_client, observe_project).status_code == status.HTTP_200_OK
    # Re-opening the same preview reuses it without spending again.
    assert start(auth_client, observe_project).status_code == status.HTTP_200_OK
    refused = start(auth_client, observe_project, scope_filters=[ERRORED])
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    assert len(started) == 1


def on_cloud(monkeypatch, **verdict):
    """Cloud, with fixed model prices, whose usage check answers ``verdict``."""
    from decimal import Decimal

    from ee.agenthub.insights import billing
    from ee.usage.deployment import DeploymentMode
    from ee.usage.schemas.billing_config import BillingConfigSchema
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services.config import BillingConfig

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
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    monkeypatch.setattr(BillingConfig, "get", staticmethod(lambda: config))
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda org_id, event_type, amount=1: CheckResult(**verdict),
    )
    monkeypatch.setattr(
        billing,
        "price",
        lambda tier, tokens, models=None: tokens[0] * 1e-6 + tokens[1] * 4e-6,
    )


@pytest.mark.requires_ee
def test_a_preview_over_the_credit_cap_is_refused_only_when_reading_with_a_model(
    auth_client, observe_project, started, monkeypatch
):
    on_cloud(
        monkeypatch,
        allowed=False,
        error_code="FREE_TIER_LIMIT",
        reason="refused",
        current_usage=100,
        limit=100,
    )

    # Free Basic preview (no config yet, or basic_only=True) spends no credits.
    basic = start(auth_client, observe_project)
    assert basic.status_code == status.HTTP_200_OK, basic.content
    assert len(started) == 1

    config = TopicConfig.objects.create(project=observe_project, basic_only=True)
    cache.clear()
    still_basic = start(auth_client, observe_project)
    assert still_basic.status_code == status.HTTP_200_OK, still_basic.content
    assert len(started) == 2

    config.basic_only = False
    config.save(update_fields=["basic_only"])
    response = start(auth_client, observe_project)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "insights_credits"
    assert len(started) == 2


@pytest.mark.requires_ee
def test_a_sample_the_credits_left_do_not_cover_is_refused(
    auth_client, observe_project, started, monkeypatch
):
    """At the fixed prices 50 reads are about 42 credits, 500 about 420."""
    on_cloud(monkeypatch, allowed=True)
    config = TopicConfig.objects.create(
        project=observe_project, basic_only=False, credit_cap=100.0
    )

    refused = start(auth_client, observe_project)
    assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED, refused.content
    assert refused.json()["code"] == "credits_exhausted"
    assert started == []

    smaller = start(auth_client, observe_project, sample_size=50)
    assert smaller.status_code == status.HTTP_200_OK, smaller.content
    # Read without a model, the sample costs nothing.
    config.basic_only = True
    config.save(update_fields=["basic_only"])
    assert start(auth_client, observe_project).status_code == status.HTTP_200_OK
    assert [asked.sample_size for asked in started] == [50, 500]


@pytest.mark.requires_ee
def test_a_sample_read_with_the_model_is_charged_once(
    auth_client, observe_project, started, monkeypatch
):
    from ee.agenthub.topics import billing
    from tfc.temporal.topics import activities

    events = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    monkeypatch.setattr(activities, "require_license", lambda organization_id: None)
    on_cloud(monkeypatch, allowed=True)
    library = discovering(FOUND)
    found = library.discover

    def discover(project_id, **kwargs):
        if not kwargs["basic_only"]:
            kwargs["spend"].cost_usd = 0.05
        return found(project_id, **kwargs)

    library.discover = discover

    start(auth_client, observe_project)
    activities.run_preview(started[0], library)
    assert events == []

    TopicConfig.objects.create(project=observe_project, basic_only=False)
    preview_id = start(auth_client, observe_project).json()["result"]["preview_id"]
    finish = setup_preview.finish

    def lost(*args, **kwargs):
        raise ConnectionError("The cache is down.")

    # The step is run again when its result could not be kept, and once more
    # after it was.
    monkeypatch.setattr(setup_preview, "finish", lost)
    with pytest.raises(ConnectionError):
        activities.run_preview(started[1], library)
    monkeypatch.setattr(setup_preview, "finish", finish)
    for _ in range(2):
        assert activities.run_preview(started[1], library)["status"] == "done"

    [event] = events
    assert event.properties["source"] == "topics"
    assert event.properties["source_id"] == f"preview:{preview_id}"
    assert event.properties["project_id"] == str(observe_project.id)
    assert event.properties["units"] == FOUND["summarised"]
    # It counts toward the project's own cap.
    assert billing.month_to_date(observe_project) > 0


def test_a_viewer_cannot_start_a_preview(
    organization, workspace, observe_project, started
):
    response = start(viewer(organization, workspace), observe_project)
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert started == []
