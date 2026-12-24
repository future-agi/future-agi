"""More topics for a lens that leaves a large part of its sessions in none
(``grow``), and what the nightly suggestions look at (``emerging``). Facts,
assignments, topics and centroids are real rows; the models are stubs."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pytest
from django.utils import timezone

from ee.agenthub.insights.llm import InsightModelError
from ee.agenthub.topics import assign, choose, design, emerging, grow, summarise
from ee.agenthub.topics.tests.test_sort_by_model import Picker
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicConfigStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import store

pytestmark = pytest.mark.django_db

E1, E2, E3 = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]


@pytest.fixture
def project(organization, workspace):
    made = Project.objects.create(
        name="Support bot",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    TopicConfig.objects.create(
        project=made,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        embed_model="hash-v1",
    )
    return made


@pytest.fixture
def refunds(project):
    topic = Topic.objects.create(project=project, lens="want", name="Refunds")
    TopicTaxonomyVersion.objects.create(project=project, lens="want", version=1)
    rows = [{"topic_id": str(topic.pk), "vector": E1, "member_count": 9}]
    store.write_centroids(project, "want", 1, rows, "hash-v1")
    return topic


def add(project, count, want, vector, topic=None, *, by="centroid", lens="want", **kw):
    facts = []
    for n in range(count):
        at = timezone.now() - timedelta(days=1 + n % 6)
        fact = store.upsert_fact(
            project,
            "sessions",
            f"{lens}-{want}-{by}-{n}",
            started_at=at,
            lens_readings={lens: {"label": "", "answer": f"{want} {n}"}},
            embeddings={lens: vector},
            embed_model="hash-v1",
            language="English",
            **kw,
        )
        store.assign(
            project,
            lens,
            fact,
            str(topic.pk) if topic else None,
            assigned_by=by,
            taxonomy_version=1,
        )
        facts.append(fact)
    return facts


def models(monkeypatch, picks, topics):
    picker = Picker(picks)
    prompts = []

    def designer(system, prompt, **kwargs):
        prompts.append(prompt)
        return {"topics": topics}

    monkeypatch.setattr(choose, "chat_json", picker)
    monkeypatch.setattr(design, "chat_json", designer)
    return prompts


def where(project, lens="want"):
    names = {t.pk: t.name for t in Topic.objects.filter(project=project)}
    rows = store.assignments(project, lens)
    return {r.unit_id: (names.get(r.topic_id), names.get(r.sub_topic_id)) for r in rows}


BILLING = {
    "name": "Billing",
    "description": "Invoices and cards.",
    "subtopics": [{"name": "Invoices"}, {"name": "Cards"}],
}


def test_a_large_unsorted_part_gets_topics_of_its_own(project, refunds, monkeypatch):
    add(project, 40, "refund", E1, refunds)
    add(project, 30, "invoice", E2)
    add(project, 30, "card", E3)
    add(project, 10, "money back", E1)
    add(project, 5, "invoice", E2, by="human")
    prompts = models(
        monkeypatch,
        {"money": "Refunds", "invoice": "Invoices", "card": "Cards"},
        [BILLING, {"name": "Weather", "description": "Nobody asks."}],
    )
    # The stub names no topic it is not offered yet.
    monkeypatch.setattr(
        choose, "chat_json", _offered(choose.chat_json, "Refunds", "Invoices", "Cards")
    )

    assert grow.grow(project.pk, "want") == 3

    (prompt,) = prompts
    assert "- Refunds" in prompt and "money back" not in prompt
    found = where(project)
    assert found["want-invoice-centroid-0"] == ("Billing", "Invoices")
    assert found["want-card-centroid-7"] == ("Billing", "Cards")
    # What fits a topic there was goes to it; what was sorted stays.
    assert found["want-money back-centroid-3"] == ("Refunds", None)
    assert found["want-refund-centroid-0"] == ("Refunds", None)
    # A person said it belongs in no topic.
    assert found["want-invoice-human-0"] == (None, None)
    assert not Topic.objects.filter(project=project, name="Weather").exists()
    version, centroids = store.active_centroids(project, "want")
    assert version == 2
    vectors = {c.topic.name: c.vector for c in centroids}
    assert set(vectors) == {"Refunds", "Billing", "Invoices", "Cards"}
    assert vectors["Refunds"] == E1 and np.allclose(vectors["Invoices"], E2)
    written = TopicTaxonomyVersion.objects.get(project=project, lens="want", version=2)
    assert written.centroid_count == 4
    billing = Topic.objects.get(project=project, name="Billing")
    assert billing.created_version == 2 and billing.origin == "discovered"


def test_a_lens_that_began_without_topics_gets_its_first(project, monkeypatch):
    """None of the sessions there were when Topics was turned on fell short;
    many did later."""
    TopicTaxonomyVersion.objects.create(project=project, lens="short", version=1)
    lenses = summarise.resolve_lenses(["short"])
    for n in range(60):
        fact = store.upsert_fact(
            project,
            "sessions",
            f"s{n}",
            started_at=timezone.now() - timedelta(days=1),
            lens_readings={
                "short": {"answer": f"Wrong {'date' if n % 2 else 'price'}"}
            },
            failure_present=True,
            embeddings={"short": E1},
            embed_model="hash-v1",
        )
        assign.assign_fact(project, fact, lenses)
    dates = {"name": "Wrong dates"}
    prompts = models(
        monkeypatch,
        {"date": "Wrong dates", "price": "Prices"},
        [dates, {"name": "Prices"}],
    )

    assert grow.grow(project.pk, "short") == 2

    assert "exist already" not in prompts[0]
    found = where(project, "short")
    assert found["s0"] == ("Prices", None) and found["s1"] == ("Wrong dates", None)
    assert store.active_centroids(project, "short")[0] == 2


def _offered(picker, *names):
    def reply(system, prompt, **kwargs):
        every = dict(picker.picks)
        picker.picks = {
            word: name if f": {name}." in prompt else None
            for word, name in every.items()
        }
        try:
            return picker(system, prompt, **kwargs)
        finally:
            picker.picks = every

    return reply


@pytest.mark.parametrize("why", ["few", "small share", "no model", "basic", "paused"])
def test_nothing_grows(project, refunds, monkeypatch, why):
    monkeypatch.setattr(choose, "chat_json", None)
    monkeypatch.setattr(design, "chat_json", None)
    count = {"few": grow.MIN_UNITS - 1, "small share": 50}.get(why, 60)
    add(project, count, "invoice", E2)
    if why == "small share":
        add(project, 210, "refund", E1, refunds)
    if why == "basic":
        TopicConfig.objects.filter(project=project).update(basic_only=True)
    if why == "paused":
        TopicConfig.objects.filter(project=project).update(status="paused_credits")
    assert grow.grow(project.pk, "want", model_allowed=why != "no model") == 0
    assert Topic.objects.filter(project=project).count() == 1


def test_a_model_that_is_down_leaves_the_lens_as_it_is(project, refunds, monkeypatch):
    def down(*args, **kwargs):
        raise InsightModelError("Down", unavailable=True)

    monkeypatch.setattr(choose, "chat_json", down)
    monkeypatch.setattr(design, "chat_json", down)
    add(project, 60, "invoice", E2)
    assert grow.grow(project.pk, "want") == 0
    assert set(where(project).values()) == {(None, None)}


@pytest.mark.parametrize("silent_after_the_design", [False, True])
def test_a_sorting_model_that_is_silent_says_nothing_of_the_topics(
    project, refunds, monkeypatch, silent_after_the_design
):
    """Only the fast model is down: that no topic fits is not what it said,
    so nothing is designed from it, stored or remembered."""
    prompts = models(monkeypatch, {"invoice": "Invoices", "card": "Cards"}, [BILLING])
    answering = _offered(choose.chat_json, "Invoices", "Cards")
    down = [True]

    def pick(system, prompt, **kwargs):
        if down and silent_after_the_design == ("(part of Billing)" in prompt):
            raise InsightModelError("Rate limited", unavailable=True)
        return answering(system, prompt, **kwargs)

    monkeypatch.setattr(choose, "chat_json", pick)
    add(project, 30, "invoice", E2)
    add(project, 30, "card", E3)

    assert grow.grow(project.pk, "want") == 0

    assert len(prompts) == silent_after_the_design
    assert set(where(project).values()) == {(None, None)}
    # The next night the model is back.
    down.clear()
    assert grow.grow(project.pk, "want") == 3
    assert where(project)["want-card-centroid-7"] == ("Billing", "Cards")


def test_what_no_topic_fits_is_not_asked_about_every_night(
    project, refunds, monkeypatch
):
    prompts = models(monkeypatch, {"odd": None}, [])
    add(project, 60, "odd one", E2)
    assert grow.grow(project.pk, "want") == 0 and len(prompts) == 1
    # The next nights find the same answers, or a few more.
    assert grow.grow(project.pk, "want") == 0
    add(project, 10, "odd two", E2)
    assert grow.grow(project.pk, "want") == 0 and len(prompts) == 1
    # A quarter more may be enough for a topic.
    add(project, 10, "odd three", E2)
    assert grow.grow(project.pk, "want") == 0 and len(prompts) == 2


def test_sessions_without_a_shortfall_are_not_unsorted(project, monkeypatch):
    """Most sessions fall short of nothing: that is no part of the lens
    without a topic, and no group to suggest."""
    monkeypatch.setattr(choose, "chat_json", None)
    monkeypatch.setattr(design, "chat_json", None)
    add(project, 90, "none", E1, lens="short", failure_present=False)
    # Named, but the session does not show it.
    add(project, 30, "Agent was slow", E2, lens="short", failure_present=False)
    assert grow.grow(project.pk, "short") == 0
    week = (timezone.now() - timedelta(days=7), timezone.now())
    assert emerging._pool(project, "short", week, "hash-v1") == ([], 1.0)
    shown = add(project, 4, "Agent was wrong", E3, lens="short", failure_present=True)
    pool, scale = emerging._pool(project, "short", week, "hash-v1")
    assert {fact.pk for fact, _ in pool} == {fact.pk for fact in shown}
    # The counts stand for every unsorted unit read, not only those kept.
    assert scale == 1.0
