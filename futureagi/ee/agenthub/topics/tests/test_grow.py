"""More topics for a lens that leaves a large part of its sessions in none
(``grow``), and what the nightly suggestions look at (``emerging``). Facts,
assignments, topics and centroids are real rows; the models are stubs."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from time import monotonic

import numpy as np
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ee.agenthub.insights.llm import InsightModelError
from ee.agenthub.topics import assign, choose, design, emerging, grow, summarise
from ee.agenthub.topics.tests.test_sort_by_model import TOPIC, Picker
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicConfigStatus,
    TopicReviewItem,
    TopicStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import analytics, erasure, night, same, store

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


def add(
    project,
    count,
    want,
    vector,
    topic=None,
    *,
    by="centroid",
    lens="want",
    alike=False,
    ids=(),
    **kw,
):
    facts = []
    for n in range(count):
        at = timezone.now() - timedelta(days=1 + n % 6)
        answer = want if alike else f"{want} {n}"
        fact = store.upsert_fact(
            project,
            "sessions",
            f"{lens}-{want}-{by}-{n}",
            started_at=at,
            lens_readings={lens: {"label": "", "answer": answer}},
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
            ids=ids,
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


@pytest.mark.parametrize(
    ("lens", "said"), [("short", "None"), ("policy", " Not applicable. ")]
)
def test_a_lens_that_few_sessions_have_an_answer_for_grows_too(
    project, monkeypatch, lens, said
):
    """An agent that rarely falls short, or a question about something rare:
    a step's rows are answers, not the many sessions without one."""
    monkeypatch.setattr(grow, "MAX_UNITS", 60)
    TopicConfig.objects.filter(project=project).update(
        lenses=[{"id": "policy", "question": "Which policy came up?", "mode": "auto"}]
    )
    add(project, 400, said, E1, lens=lens, alike=True)
    add(project, 20, "", E1, lens=lens, alike=True)
    shown = {"lens": lens, "failure_present": True}
    add(project, 60, "Wrong date", E2, **shown)
    prompts = models(monkeypatch, {"date": "Wrong dates"}, [{"name": "Wrong dates"}])

    assert grow.grow(project.pk, lens) == 1

    assert "60 statements" in prompts[0]
    places = Counter(top for top, _ in where(project, lens).values())
    assert places == {"Wrong dates": 60, None: 420}


@pytest.mark.parametrize("lens", ["want", "short", "feel", "policy"])
def test_the_database_leaves_out_only_what_takes_no_part(project, lens):
    answers = ["", " ", ".", "none", "None.", "N/A", " Not Applicable.. ", "None of it"]
    shown = {**dict.fromkeys(answers, True), "Agent was slow": False}
    for answer, failed in shown.items():
        add(project, 1, answer, E1, lens=lens, alike=True, failure_present=failed)
    at = timezone.now()
    fact = store.upsert_fact(project, "sessions", "unread", started_at=at)
    store.assign(project, lens, fact, None, assigned_by="refit", taxonomy_version=1)
    rows = assign.taking_part(store.assignments(project, lens), lens)
    kept = {row.unit_id for row in rows}
    part = {
        f"{lens}-{answer}-centroid-0"
        for answer, failed in shown.items()
        if assign.takes_part(lens, answer, failed)
    }
    # "Nothing" in other words than the lens asks for is left to takes_part.
    otherwise = ("N/A", " Not Applicable.. ") if lens == "short" else ()
    assert part <= kept
    assert kept - part == {f"{lens}-{answer}-centroid-0" for answer in otherwise}


@pytest.mark.parametrize("how", ["hidden", "removed", "ignored", "open"])
def test_a_theme_a_person_turned_away_never_comes_back(
    project, refunds, monkeypatch, how
):
    said = {"description": "Copies of invoices."}
    if how in ("ignored", "open"):
        TopicReviewItem.objects.create(
            project=project, lens="want", proposed_name="Invoices", state=how, **said
        )
    else:
        ref = {"removed": True} if how == "removed" else {}
        Topic.objects.create(
            project=project,
            lens="want",
            name="Invoices",
            status="hidden",
            origin_ref=ref,
            **said,
        )
    # One split into parts is there still: its parts are.
    Topic.objects.create(
        project=project,
        lens="want",
        name="Cards and coins",
        status="hidden",
        origin_ref={"split_into": ["x"]},
    )
    add(project, 60, "invoice", E2)
    prompts = models(
        monkeypatch,
        {"invoice": "Invoices", "card": "Cards"},
        [{"name": "INVOICES"}, {"name": "Cards"}],
    )

    # All that is unsorted is about it: nothing to design a topic for.
    assert grow.grow(project.pk, "want") == 0 and not prompts
    assert set(where(project).values()) == {(None, None)}

    # Beside another theme, that one alone gets a topic.
    add(project, 70, "card", E3)
    monkeypatch.setattr(
        choose, "chat_json", _offered(choose.chat_json, "Invoices", "Cards")
    )
    assert grow.grow(project.pk, "want") == 1
    (prompt,) = prompts
    assert "- Invoices: Copies of invoices." in prompt and "invoice 1" not in prompt
    assert "Cards and coins" not in prompt
    places = Counter(top for top, _ in where(project).values())
    assert places == {"Cards": 70, None: 60}


@pytest.mark.parametrize("name", ["Invoices", "INVOICES"])
def test_a_theme_that_was_added_again_is_offered_once(
    project, refunds, monkeypatch, name
):
    removed = {"status": "hidden", "origin_ref": {"removed": True}}
    Topic.objects.create(project=project, lens="want", name=name, **removed)
    again = Topic.objects.create(project=project, lens="want", name="Invoices")
    add(project, 60, "invoice", E2)
    models(monkeypatch, {"invoice": "Invoices"}, [])

    assert grow.grow(project.pk, "want") == 0

    offered = [found for _, found in TOPIC.findall(choose.chat_json.prompts[0])]
    assert offered == ["Refunds", "Invoices"]
    held = store.assignments(project, "want", topic_ids=[str(again.pk)])
    assert held.count() == 60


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


def test_silence_gets_no_topic(project, refunds, monkeypatch):
    add(project, 60, "reaction", E2)
    add(project, 60, "card", E3)
    silent = {"name": "No reaction", "kind": design.SILENCE}
    prompts = models(
        monkeypatch,
        {"reaction": "No reaction", "card": "Cards"},
        [silent, {"name": "Cards"}],
    )
    monkeypatch.setattr(
        choose, "chat_json", _offered(choose.chat_json, "No reaction", "Cards")
    )
    assert grow.grow(project.pk, "want") == 1 and len(prompts) == 1
    places = Counter(top for top, _ in where(project).values())
    assert places == {"Cards": 60, None: 60}


def test_a_small_rest_beside_silence_gets_no_topics(project, refunds, monkeypatch):
    """Silence is no answer: without it, no large part is in no topic."""
    add(project, 210, "refund", E1, refunds)
    add(project, 100, "reaction", E2)
    add(project, 50, "card", E3)
    silent = {"name": "No reaction", "kind": design.SILENCE}
    prompts = models(
        monkeypatch,
        {"reaction": "No reaction", "card": "Cards"},
        [silent, {"name": "Cards"}],
    )
    monkeypatch.setattr(
        choose, "chat_json", _offered(choose.chat_json, "No reaction", "Cards")
    )
    assert grow.grow(project.pk, "want") == 0 and len(prompts) == 1
    places = Counter(top for top, _ in where(project).values())
    assert places == {"Refunds": 210, None: 150}
    # Nor is it asked about again the next night.
    monkeypatch.setattr(choose, "chat_json", None)
    assert grow.grow(project.pk, "want") == 0


def test_a_topic_added_meanwhile_is_not_added_again(project, refunds, monkeypatch):
    """By an attempt that was given up but went on, or by a person."""
    models(monkeypatch, {"card": "Cards"}, [])

    def slow(system, prompt, **kwargs):
        Topic.objects.create(project=project, lens="want", name="cards")
        return {"topics": [{"name": "Cards"}]}

    monkeypatch.setattr(design, "chat_json", slow)
    monkeypatch.setattr(choose, "chat_json", _offered(choose.chat_json, "Cards"))
    add(project, 60, "card", E3)
    assert grow.grow(project.pk, "want") == 0
    names = Topic.objects.filter(project=project).values_list("name", flat=True)
    assert sorted(names) == ["Refunds", "cards"]
    assert store.active_centroids(project, "want")[0] == 1


@pytest.mark.parametrize(
    "why", ["few", "small share", "no model", "basic", "paused", "no time"]
)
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
    allowed = {"model_allowed": why != "no model"}
    if why == "no time":
        # The refit before it took the night's time.
        allowed["began"] = monotonic() - grow.BEGIN_WITHIN_S - 1
    assert grow.grow(project.pk, "want", **allowed) == 0
    assert Topic.objects.filter(project=project).count() == 1


def test_growth_stops_when_the_credit_check_is_unavailable(
    project, refunds, monkeypatch
):
    from ee.agenthub.topics import billing

    add(project, 60, "invoice", E2)
    monkeypatch.setattr(choose, "chat_json", pytest.fail)

    def unavailable(*args, **kwargs):
        raise billing.CreditCheckUnavailable("billing is unavailable")

    monkeypatch.setattr(billing, "cap_reached", unavailable)

    assert grow.grow(project.pk, "want") == 0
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


@pytest.mark.parametrize("fails", ["the design", "sorting into it"])
def test_what_fits_a_topic_is_sorted_although_no_new_one_can_be_made(
    project, refunds, monkeypatch, fails
):
    """The next night asks about the rest alone."""
    prompts = models(
        monkeypatch,
        {"money": "Refunds", "invoice": "Invoices", "card": "Cards"},
        [BILLING],
    )
    designer = design.chat_json
    answering = _offered(choose.chat_json, "Refunds", "Invoices", "Cards")
    asked, down = [], [True]

    def designing(system, prompt, **kwargs):
        if down and fails == "the design":
            raise InsightModelError("Quota used up", unavailable=True)
        return designer(system, prompt, **kwargs)

    def pick(system, prompt, **kwargs):
        asked.append(prompt)
        if down and "(part of Billing)" in prompt:
            raise InsightModelError("Rate limited", unavailable=True)
        return answering(system, prompt, **kwargs)

    monkeypatch.setattr(choose, "chat_json", pick)
    monkeypatch.setattr(design, "chat_json", designing)
    add(project, 20, "money back", E1)
    add(project, 30, "invoice", E2)
    add(project, 30, "card", E3)

    assert grow.grow(project.pk, "want") == 0

    places = Counter(top for top, _ in where(project).values())
    assert places == {"Refunds": 20, None: 60}
    assert store.active_centroids(project, "want")[0] == 1
    down.clear()
    asked.clear()
    assert grow.grow(project.pk, "want") == 3
    assert not any("money back" in prompt for prompt in asked)
    assert len(prompts) == (1 if fails == "the design" else 2)


def test_sorting_into_a_topic_there_was_moves_the_stamp_the_kept_reads_rest_on(
    project, refunds, monkeypatch
):
    """No topic is touched and no edit made. A night that places nothing
    drops no copy."""
    models(monkeypatch, {"money": "Refunds"}, [])
    add(project, 60, "money back", E1)
    before = analytics.lens_stamp(project, "want")
    assert grow.grow(project.pk, "want") == 0
    assert set(where(project).values()) == {("Refunds", None)}
    after = analytics.lens_stamp(project, "want")
    assert after != before
    assert grow.grow(project.pk, "want") == 0
    assert analytics.lens_stamp(project, "want") == after


def test_a_night_of_many_steps_drops_the_kept_pages_once(project, refunds, monkeypatch):
    """After each step, a large project's pages were built again each time."""
    monkeypatch.setattr(grow, "MAX_UNITS", 50)
    models(monkeypatch, {"money": "Refunds"}, [])
    add(project, 150, "money back", E1)
    told, seen = [], []
    note_moved, step = analytics.note_moved, grow._step

    def said(project):
        told.append(len(seen))
        note_moved(project)

    def one(*args):
        found = step(*args)
        seen.append(analytics.lens_stamp(project, "want"))
        return found

    monkeypatch.setattr(analytics, "note_moved", said)
    monkeypatch.setattr(grow, "_step", one)
    before = analytics.lens_stamp(project, "want")
    assert grow.grow(project.pk, "want") == 0
    assert set(where(project).values()) == {("Refunds", None)}
    # Meanwhile the pages keep what they show; then they are told, once.
    assert seen == [before] * 3 and told == [3]


def test_sessions_that_fit_a_topic_there_was_wait_for_the_end_of_the_night(
    project, refunds, monkeypatch
):
    """The pages kept from before the night count them as Other all through it.
    For the sorting they are where they go: nothing is asked about them again,
    offered in their place, or suggested of them."""
    partial = Topic.objects.create(
        project=project, lens="want", name="Partial refunds", parent=refunds
    )
    models(monkeypatch, {"money": "Refunds", "part": "Partial refunds"}, [])
    ids = same.answer_ids(project, "want", "money back")
    add(project, 60, "money back", E1, alike=True, ids=ids)
    add(project, 40, "part of it back", E1)
    choices = assign.topic_choices(project, "want")
    parents = assign._parents(project, "want")
    spots = {("Refunds", None): 60, ("Refunds", "Partial refunds"): 40}
    seen = analytics.lens_stamp(project, "want")
    night.begin(project)

    assert grow.grow(project.pk, "want") == 0

    in_refunds = store.assignments(project, "want", topic_ids=[str(refunds.pk)])
    assert in_refunds.count() == 0
    assert analytics.lens_stamp(project, "want") == seen
    assert len(night.waiting_for(project, "want", refunds.pk)) == 2
    assert assign.topic_choices(project, "want") == choices
    assert assign._parents(project, "want") == parents
    # A session read meanwhile that says the same goes to the topic itself.
    before = same.sorted_before(project, {"want": {"money back"}})
    assert before == {"want": {"money back": (str(refunds.pk), None)}}
    window = (timezone.now() - timedelta(days=30), timezone.now())
    assert grow._unsorted(project, "want", window).facts == []
    # The next step finds them where the one before put them.
    monkeypatch.setattr(choose, "chat_json", None)
    assert grow.grow(project.pk, "want") == 0

    assert night.settle(project) and night.end(project) == 0
    assert Counter(where(project).values()) == spots
    assert in_refunds.count() == 100
    assert partial.sub_assignments.count() == 40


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


def test_a_project_read_from_the_start_is_looked_at_from_the_start(
    project, refunds, monkeypatch
):
    """The nights before looked at answers and topics that are erased now."""
    prompts = models(monkeypatch, {"odd": None}, [])
    add(project, 60, "odd one", E2)
    for _ in range(2):
        assert grow.grow(project.pk, "want") == 0 and len(prompts) == 1

    config = TopicConfig.objects.filter(project=project)
    config.update(enabled=False, status=TopicConfigStatus.OFF)
    erasure.erase_project(project.pk)
    config.update(enabled=True, status=TopicConfigStatus.LIVE)
    TopicTaxonomyVersion.objects.create(project=project, lens="want", version=1)
    add(project, 60, "odd one", E2)

    for _ in range(2):
        assert grow.grow(project.pk, "want") == 0 and len(prompts) == 2


@pytest.mark.parametrize(("steps", "nights"), [(1, 3), (2, 2), (4, 1)])
def test_every_unsorted_answer_is_looked_at_in_the_end(
    project, refunds, monkeypatch, steps, nights
):
    """More than one step looks at: the next step, or the next night, goes on
    behind the last one, also once the share in none is small."""
    monkeypatch.setattr(grow, "MAX_UNITS", 50)
    monkeypatch.setattr(grow, "STEPS", steps)
    prompts = models(monkeypatch, {"invoice": "Invoices", "card": "Cards"}, [BILLING])
    monkeypatch.setattr(
        choose, "chat_json", _offered(choose.chat_json, "Invoices", "Cards")
    )
    add(project, 200, "refund", E1, refunds)
    add(project, 60, "invoice", E2)
    add(project, 60, "card", E3)

    added = []
    for nth in range(1, nights + 1):
        added.append(grow.grow(project.pk, "want"))
        places = Counter(top for top, _ in where(project).values())
        assert places["Billing"] == min(120, 50 * steps * nth)

    assert added == [3, *[0] * (nights - 1)] and len(prompts) == 1
    # Nothing is left to ask about.
    monkeypatch.setattr(choose, "chat_json", None)
    assert grow.grow(project.pk, "want") == 0


def test_a_step_reads_only_what_it_uses(project, refunds):
    """It holds thousands of sessions at once."""
    add(project, 60, "invoice", [0.0, 2.0, 0.0], quotes=[{"quote": "My invoice"}])
    window = (timezone.now() - timedelta(days=30), timezone.now())
    with CaptureQueriesContext(connection) as asked:
        pool = grow._unsorted(project, "want", window)
    (read,) = [query["sql"] for query in asked if "LIMIT" in query["sql"]]
    unused = ("quotes", "evals", "attrs", "summary")
    assert not [column for column in unused if f'"{column}"' in read]
    assert len(pool.facts) == 60
    fact = pool.facts[0]
    assert fact.said["answer"].startswith("invoice") and fact.language == "English"
    assert fact.vector.tolist() == E2 and fact.vector.nbytes == 3 * 4


def test_an_answer_that_gets_a_topic_takes_every_session_that_gave_it(
    project, refunds, monkeypatch
):
    monkeypatch.setattr(grow, "MAX_UNITS", 60)
    monkeypatch.setattr(grow, "STEPS", 1)
    ids = same.answer_ids(project, "want", "invoice")
    add(project, 150, "invoice", E2, alike=True, ids=ids)
    add(project, 150, "card", E3, alike=True)
    add(project, 3, "invoice", E2, alike=True, by="human")
    models(monkeypatch, {"invoice": "Invoices", "card": "Cards"}, [BILLING])
    monkeypatch.setattr(
        choose, "chat_json", _offered(choose.chat_json, "Invoices", "Cards")
    )

    assert grow.grow(project.pk, "want") == 3

    places = Counter(where(project).values())
    assert places == {
        ("Billing", "Invoices"): 150,
        ("Billing", "Cards"): 150,
        (None, None): 3,
    }
    # And the sessions that give it from now on.
    sorted_now = same.sorted_before(project, {"want": {"invoice"}})["want"]
    names = {str(t.pk): t.name for t in Topic.objects.filter(project=project)}
    assert [names[key] for key in sorted_now["invoice"]] == ["Billing", "Invoices"]


@pytest.mark.parametrize("breaks_off", [False, True])
def test_a_page_read_while_a_new_topic_fills_is_not_found_again(
    project, refunds, monkeypatch, breaks_off
):
    """The topic is there with the sessions that were looked at first, and
    the others follow a day at a time."""
    monkeypatch.setattr(grow, "MAX_UNITS", 60)
    monkeypatch.setattr(grow, "STEPS", 1)
    add(project, 150, "invoice", E2, alike=True)
    models(monkeypatch, {"invoice": "Billing"}, [{"name": "Billing"}])
    monkeypatch.setattr(choose, "chat_json", _offered(choose.chat_json, "Billing"))
    read_meanwhile = []
    spread = grow._spread

    def spreading(*args):
        assert Counter(where(project).values())[("Billing", None)] == 60
        read_meanwhile.append(analytics.lens_stamp(project, "want"))
        if breaks_off:
            raise RuntimeError("the connection went")
        return spread(*args)

    monkeypatch.setattr(grow, "_spread", spreading)

    if breaks_off:
        with pytest.raises(RuntimeError):
            grow.grow(project.pk, "want")
    else:
        assert grow.grow(project.pk, "want") == 1
        assert Counter(where(project).values()) == {("Billing", None): 150}

    assert read_meanwhile
    assert analytics.lens_stamp(project, "want") not in read_meanwhile


@pytest.mark.django_db(transaction=True)
def test_the_topics_a_night_makes_take_sessions_at_once_and_appear_at_its_end(
    project, refunds, monkeypatch
):
    """Out of sight, each step and each new session goes on as if they were
    there, and what the pages are kept under does not move."""
    monkeypatch.setattr(grow, "MAX_UNITS", 60)
    monkeypatch.setattr(grow, "STEPS", 2)
    add(project, 150, "invoice", E2, alike=True)
    add(project, 120, "card", E3)
    monkeypatch.setattr(choose, "chat_json", Picker({"invoice": "Billing"}))
    asked = []
    step = grow._step

    def one(*args):
        asked.append(analytics.lens_stamp(project, "want"))
        return step(*args)

    designs = iter([[{"name": "Billing"}], [{"name": "Cards"}]])
    offered = []

    def designer(system, prompt, **kwargs):
        offered.append(prompt)
        return {"topics": next(designs)}

    picks = Picker({"invoice": "Billing", "card": "Cards"})
    monkeypatch.setattr(design, "chat_json", designer)
    monkeypatch.setattr(choose, "chat_json", _offered(picks, "Billing", "Cards"))
    monkeypatch.setattr(grow, "_step", one)
    before = analytics.lens_stamp(project, "want")

    night.begin(project)
    assert grow.grow(project.pk, "want") == 2

    assert asked == [before] * 2 and analytics.lens_stamp(project, "want") == before
    made = {t.name: t for t in Topic.objects.filter(project=project)}
    assert {made[n].status for n in ("Billing", "Cards")} == {TopicStatus.HIDDEN}
    # The second step knew of the first one's topic, and no person's it was.
    assert "- Billing" in offered[1]
    assert grow._turned_away(project, "want", []) == []
    # Its sessions are in no topic for every read, and noted as going there.
    assert Counter(where(project).values())[(None, "Billing")] == 150
    # Each keeps a centroid, through the next refit of the lens too.
    _, centroids = store.active_centroids(project, "want")
    assert {c.topic.name for c in centroids} == {"Refunds", "Billing", "Cards"}
    # A session that arrives meanwhile goes to it, by its answer or its vector.
    late = store.upsert_fact(
        project,
        "sessions",
        "late",
        started_at=timezone.now(),
        lens_readings={"want": {"label": "", "answer": "something else"}},
        embeddings={"want": E2},
        embed_model="hash-v1",
    )
    lenses = summarise.resolve_lenses(["want"])
    assert assign.assign_fact(project, late, lenses)["want"] == str(made["Billing"].pk)

    assert late.assignments.get().topic_id is None

    assert night.end(project) == 2
    names = {t.name for t in Topic.objects.filter(project=project, status="active")}
    assert names == {"Refunds", "Billing", "Cards"}
    # The second step looked at half of the cards.
    spots = {("Billing", None): 151, ("Cards", None): 60, (None, None): 60}
    assert Counter(where(project).values()) == spots
    assert analytics.lens_stamp(project, "want") != before


def test_only_a_session_that_shows_the_shortfall_goes_with_its_answer(
    project, monkeypatch
):
    monkeypatch.setattr(grow, "MAX_UNITS", 60)
    monkeypatch.setattr(grow, "STEPS", 1)
    add(project, 90, "Wrong date", E2, lens="short", alike=True, failure_present=True)
    add(
        project,
        5,
        "Wrong date",
        E2,
        lens="short",
        by="refit",
        alike=True,
        failure_present=False,
    )
    models(monkeypatch, {"date": "Wrong dates"}, [{"name": "Wrong dates"}])
    assert grow.grow(project.pk, "short") == 1
    places = Counter(top for top, _ in where(project, "short").values())
    assert places == {"Wrong dates": 90, None: 5}


def test_an_answer_that_is_in_a_topic_already_is_not_asked_about(
    project, refunds, monkeypatch
):
    ids = same.answer_ids(project, "want", "card")
    add(project, 1, "card", E1, refunds, alike=True, by="refit", ids=ids)
    add(project, 60, "card", E3, alike=True)
    monkeypatch.setattr(choose, "chat_json", None)
    monkeypatch.setattr(design, "chat_json", None)
    assert grow.grow(project.pk, "want") == 0
    assert set(where(project).values()) == {("Refunds", None)}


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
    # The counts stand for every unsorted shortfall, read or not, and for no
    # session without one.
    assert scale == 1.0
    monkeypatch.setattr(emerging, "MAX_POOL", 2)
    pool, scale = emerging._pool(project, "short", week, "hash-v1")
    assert len(pool) == 2 and scale == 2.0
