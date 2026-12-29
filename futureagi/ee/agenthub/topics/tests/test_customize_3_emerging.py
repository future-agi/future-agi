"""Possible new topics, found once a night (C5): ``find_emerging``.

Vectors are synthetic clusters around fixed directions; facts and their
unsorted ("Other") assignments are real rows written through the store. The
embedding model and the naming model are stubbed."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pytest
from django.utils import timezone

from ee.agenthub.topics import emerging
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicCentroid,
    TopicConfig,
    TopicConfigStatus,
    TopicReviewItem,
    TopicReviewState,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
)
from tracer.services.topics import erasure, store

pytestmark = pytest.mark.django_db

LENS = "want"
DIM = 6
REFUND = 1  # the direction new refund questions sit in
PASSWORD = 3


def direction(axis, wobble=0.0):
    vector = np.zeros(DIM)
    vector[axis] = 1.0
    vector[(axis + 1) % DIM] = wobble
    return (vector / np.linalg.norm(vector)).tolist()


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
        project=made, enabled=True, status=TopicConfigStatus.LIVE
    )
    return made


@pytest.fixture(autouse=True)
def embedder(monkeypatch):
    monkeypatch.setattr(
        emerging.embed,
        "embed_texts",
        lambda texts: (np.zeros((len(texts), DIM)), "hash-v1"),
    )


@pytest.fixture
def namer(monkeypatch):
    from ee.agenthub.topics import naming

    calls = []

    def name_group(inside, outside, *, context, spend):
        calls.append({"inside": inside, "outside": outside, "context": context})
        return "Refund status questions", "Asks where a refund is.", "model"

    monkeypatch.setattr(naming, "name_group", name_group)
    return calls


_counter = {"n": 0}


def group(
    project,
    axis,
    count,
    *,
    days_ago=(1, 6),
    text="Refund status. where is my refund status",
    language="English",
    quote="Where is my refund?",
    lens=LENS,
    failed=False,
):
    """``count`` unsorted units near ``axis``, spread over ``days_ago``."""
    first, last = days_ago
    facts = []
    for i in range(count):
        _counter["n"] += 1
        at = timezone.now() - timedelta(days=first + (i % (last - first + 1)))
        fact = store.upsert_fact(
            project,
            "sessions",
            f"u-{_counter['n']}",
            started_at=at,
            last_seen_at=at,
            summary=text,
            lens_readings={lens: {"label": text.split(".")[0], "answer": text}},
            outcome="unresolved",
            failure_present=failed,
            # A tight arc of distinct points (cosine > 0.999 to the axis).
            embeddings={lens: direction(axis, wobble=0.001 * i)},
            embed_model="hash-v1",
            reading_mode="model",
            read_at=at,
            language=language,
            quotes=[{"quote": quote, "turn": 0}],
        )
        store.assign(
            project, lens, fact, None, assigned_by="centroid", taxonomy_version=1
        )
        facts.append(fact)
    return facts


def test_sessions_with_no_problem_are_no_new_shortfall(project, namer):
    """A reading stored with the word 'none' has a vector for it, and those
    are the most alike of all: they are never a group of shortfalls."""
    group(project, 5, 60, text="No shortfall. none", lens="short")
    assert emerging.find_emerging(str(project.id), "short") == []
    group(project, REFUND, 40, text="Refused. refused", lens="short", failed=True)
    (found,) = emerging.find_emerging(str(project.id), "short")
    assert found.sessions == 40


def topics_with_centroids(project):
    refunds = Topic.objects.create(project=project, lens=LENS, name="Refunds")
    billing = Topic.objects.create(project=project, lens=LENS, name="Billing")
    TopicTaxonomyVersion.objects.create(
        project=project,
        lens=LENS,
        version=1,
        source=TopicTaxonomySource.SETUP,
        frozen_at=timezone.now(),
        centroid_count=2,
    )
    for topic, axis in ((refunds, REFUND), (billing, 5)):
        TopicCentroid.objects.create(
            project=project,
            lens=LENS,
            taxonomy_version=1,
            topic=topic,
            vector=direction(axis, wobble=0.3),
            member_count=50,
            embed_model="hash-v1",
            frozen_at=timezone.now(),
        )
    return refunds, billing


def test_a_small_group_is_not_proposed(project, namer):
    group(project, REFUND, 15)
    assert emerging.find_emerging(str(project.id), LENS) == []
    assert not TopicReviewItem.objects.exists()


def test_a_group_is_measured_against_the_units_with_an_answer(
    project, namer, monkeypatch
):
    """Its share is of the week's units the question applies to: the many it
    does not apply to hide no group."""
    monkeypatch.setattr(emerging, "MIN_SHARE", 0.5)
    group(project, REFUND, 40)
    group(project, PASSWORD, 60, text="")
    (item,) = emerging.find_emerging(str(project.id), LENS)
    assert item.sessions == 40


def test_a_group_that_did_not_grow_is_not_proposed(project, namer):
    group(project, REFUND, 30)
    group(project, REFUND, 30, days_ago=(8, 13))
    assert emerging.find_emerging(str(project.id), LENS) == []


def test_a_group_that_grew_is_proposed(project, namer):
    refunds, _ = topics_with_centroids(project)
    this_week = group(project, REFUND, 40)
    group(project, REFUND, 2, days_ago=(9, 10))

    found = emerging.find_emerging(str(project.id), LENS)

    assert len(found) == 1
    item = TopicReviewItem.objects.get(id=found[0].id)
    assert item.state == TopicReviewState.OPEN
    assert item.proposed_name == "Refund status questions"
    assert item.description == "Asks where a refund is."
    assert item.sessions == 40
    assert len(item.daily) == 14
    assert sum(item.daily) == 42  # this week and the two last week
    assert item.daily[-1] > 0  # yesterday is the last day
    assert 1 <= len(item.quotes) <= 2
    assert all(
        q["session_id"] and q["quote"] == "Where is my refund?" for q in item.quotes
    )
    assert item.first_seen == min(f.started_at for f in this_week)
    assert item.merge_suggestion_id == refunds.id
    assert item.embed_model == "hash-v1"
    assert np.isclose(np.linalg.norm(item.centroid), 1.0)
    assert item.centroid_ref.startswith("hash-v1:")


def test_benjamini_hochberg_runs_over_every_cluster(project, namer, monkeypatch):
    group(project, REFUND, 40)
    group(project, PASSWORD, 40, text="Reset password. cannot reset my password")
    seen = []

    def no_discovery(pvalues):
        seen.append(list(pvalues))
        return [1.0] * len(pvalues)

    monkeypatch.setattr(emerging, "_bh", no_discovery)

    assert emerging.find_emerging(str(project.id), LENS) == []
    assert len(seen) == 1 and len(seen[0]) == 2


@pytest.mark.parametrize(("ignored_sessions", "proposed"), [(30, False), (15, True)])
def test_an_ignored_group_comes_back_only_when_it_doubled(
    project, namer, ignored_sessions, proposed
):
    TopicReviewItem.objects.create(
        project=project,
        lens=LENS,
        proposed_name="Refund status",
        sessions=ignored_sessions,
        centroid=direction(REFUND),
        embed_model="hash-v1",
        state=TopicReviewState.IGNORED,
    )
    group(project, REFUND, 40)
    found = emerging.find_emerging(str(project.id), LENS)
    assert bool(found) is proposed


def test_an_open_suggestion_is_updated_not_duplicated(project, namer):
    open_item = TopicReviewItem.objects.create(
        project=project,
        lens=LENS,
        proposed_name="Where is my refund",
        sessions=5,
        centroid=direction(REFUND),
        embed_model="hash-v1",
        state=TopicReviewState.OPEN,
    )
    group(project, REFUND, 40)

    found = emerging.find_emerging(str(project.id), LENS)

    assert [item.id for item in found] == [open_item.id]
    assert TopicReviewItem.objects.filter(project=project).count() == 1
    open_item.refresh_from_db()
    assert open_item.sessions == 40
    assert open_item.proposed_name == "Where is my refund"
    assert namer == []


def test_a_suggestion_named_by_its_words_is_named_once_the_model_can(
    project, namer, monkeypatch
):
    """The night it was found the model could not be used. Later nights only
    counted it, so "refund · status" stayed on the map until someone decided."""
    from ee.agenthub.topics import naming

    group(project, REFUND, 40)
    (item,) = emerging.find_emerging(str(project.id), LENS, model_allowed=False)
    assert item.proposed_name == "refund · status"

    # Still no answer: the words stay.
    with monkeypatch.context() as down:
        down.setattr(
            naming, "name_group", lambda *_, **__: ("status · refund", "", "keywords")
        )
        emerging.find_emerging(str(project.id), LENS)
    item.refresh_from_db()
    assert item.proposed_name == "refund · status"

    emerging.find_emerging(str(project.id), LENS)
    item.refresh_from_db()
    assert item.proposed_name == "Refund status questions"
    assert item.description == "Asks where a refund is."

    # Named, it is not asked about again.
    asked = len(namer)
    emerging.find_emerging(str(project.id), LENS)
    assert len(namer) == asked == 1
    assert TopicReviewItem.objects.filter(project=project).count() == 1


def test_emerging_suggestions_fall_back_when_the_credit_check_is_unavailable(
    project, namer, monkeypatch
):
    from ee.agenthub.topics import billing

    group(project, REFUND, 40)
    cap_checks = []

    def unavailable(*args, **kwargs):
        cap_checks.append((args, kwargs))
        raise billing.CreditCheckUnavailable("billing is unavailable")

    def unexpected_charge(*args, **kwargs):
        pytest.fail("charge_units must not be called when credit check is unavailable")

    monkeypatch.setattr(billing, "cap_reached", unavailable)
    monkeypatch.setattr(billing, "charge_units", unexpected_charge)

    (item,) = emerging.find_emerging(str(project.id), LENS)
    assert cap_checks
    assert item.proposed_name == "refund · status"
    assert namer == []


def _remove(project, facts):
    """As deleting their sessions does, after the run loaded them."""
    ids = [fact.unit_id for fact in facts]
    assert store.tombstone_units(str(project.id), ids) == len(ids)
    erasure.scrub_quotes(project.id, ids)


def test_a_unit_removed_while_its_group_is_named_is_not_quoted(project, monkeypatch):
    from ee.agenthub.topics import naming

    facts = group(project, REFUND, 40)
    run = []

    def name_group(inside, outside, *, context, spend):
        # The two a run of the same units quotes.
        run.extend(emerging._quotes(_nearest(facts)))
        quoted = {quote["session_id"] for quote in run}
        _remove(project, [fact for fact in facts if fact.unit_id in quoted])
        return "Refund status questions", "", "model"

    monkeypatch.setattr(naming, "name_group", name_group)

    (item,) = emerging.find_emerging(str(project.id), LENS)

    item.refresh_from_db()
    gone = {quote["session_id"] for quote in run}
    assert len(gone) == len(item.quotes) == 2
    assert not gone & {quote["session_id"] for quote in item.quotes}
    marked = store.facts(project).filter(lens_readings__want__suggestion=str(item.id))
    assert marked.count() == 38


def _nearest(facts):
    """The group's units as the run orders them: nearest its centre first."""
    matrix = np.array([fact.embeddings[LENS] for fact in facts])
    centre = emerging._unit(matrix.mean(axis=0))
    order = np.argsort(-(matrix @ centre), kind="stable")
    return [facts[i] for i in order]


def test_a_group_removed_while_it_is_named_is_not_proposed(project, monkeypatch):
    from ee.agenthub.topics import naming

    facts = group(project, REFUND, 40)

    def name_group(inside, outside, *, context, spend):
        _remove(project, facts)
        return "Refund status questions", "", "model"

    monkeypatch.setattr(naming, "name_group", name_group)

    assert emerging.find_emerging(str(project.id), LENS) == []
    assert not TopicReviewItem.objects.exists()


@pytest.mark.parametrize(
    ("meanwhile", "refreshed"),
    [({"state": TopicReviewState.IGNORED}, False), ({"description": "Mine"}, True)],
    ids=["decided", "edited"],
)
def test_an_open_suggestion_changed_during_the_run_keeps_the_change(
    project, namer, monkeypatch, meanwhile, refreshed
):
    """A person decides it, or something else changes it, after the run loaded
    it: only what the run found is written, and nothing on a decided one."""
    item = TopicReviewItem.objects.create(
        project=project,
        lens=LENS,
        proposed_name="Where is my refund",
        sessions=5,
        centroid=direction(REFUND),
        embed_model="hash-v1",
        state=TopicReviewState.OPEN,
    )
    group(project, REFUND, 40)
    nearest_topic = emerging._nearest_topic

    def changed_meanwhile(*args):
        TopicReviewItem.objects.filter(pk=item.pk).update(**meanwhile)
        return nearest_topic(*args)

    monkeypatch.setattr(emerging, "_nearest_topic", changed_meanwhile)

    found = emerging.find_emerging(str(project.id), LENS)

    item.refresh_from_db()
    assert {name: getattr(item, name) for name in meanwhile} == meanwhile
    assert [row.id for row in found] == ([item.id] if refreshed else [])
    assert item.sessions == (40 if refreshed else 5)


def test_without_the_model_names_come_from_the_words(project, namer):
    group(project, REFUND, 40)
    group(project, PASSWORD, 6, text="Reset password. cannot reset my password")

    found = emerging.find_emerging(str(project.id), LENS, model_allowed=False)

    assert [item.proposed_name for item in found] == ["refund · status"]
    assert namer == []


def test_the_naming_language_is_the_chosen_one(project, namer):
    TopicConfig.objects.filter(project=project).update(naming_language="Spanish")
    group(project, REFUND, 40)
    emerging.find_emerging(str(project.id), LENS)
    assert "Write every name and description in Spanish." in namer[0]["context"]
    assert namer[0]["context"].startswith("Report question: ")


def test_without_a_chosen_language_the_members_language_names_it(project, namer):
    group(project, REFUND, 30, language="German")
    group(project, REFUND, 10, language="English")
    emerging.find_emerging(str(project.id), LENS)
    assert "Write every name and description in German." in namer[0]["context"]


def test_a_mixed_group_is_not_proposed(project, monkeypatch):
    from ee.agenthub.topics import naming

    monkeypatch.setattr(
        naming,
        "name_group",
        lambda inside, outside, *, context, spend: ("Mixed", "", "model"),
    )
    group(project, REFUND, 40)
    assert emerging.find_emerging(str(project.id), LENS) == []


def test_the_map_only_lens_is_never_reviewed(project, namer):
    group(project, REFUND, 40)
    assert emerging.find_emerging(str(project.id), "did") == []


def test_keyword_names_prefer_the_group_words_over_the_rest():
    inside = ["Refund status. where is my refund status"] * 5
    outside = ["Reset password. cannot reset my password"] * 5
    assert emerging.keyword_name(inside, outside) == "refund · status"


def test_the_growth_test_is_one_sided():
    assert emerging.binomial_p(10, 10) == 1.0
    assert emerging.binomial_p(5, 9) == 1.0
    assert emerging.binomial_p(40, 2) < 1e-6
