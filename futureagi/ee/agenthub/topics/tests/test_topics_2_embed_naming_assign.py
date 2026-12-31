"""Topics without a provider (CONTRACT C3) and sorting a reading into its
topics (§2.2.14): the embedding paths in order and the hash-v1 fallback,
keyword names, ``nearest`` and ``assign_fact``. Model serving, the provider
and the naming model are stubbed; nothing leaves the process."""

from __future__ import annotations

import numpy as np
import pytest
from django.utils import timezone

from ee.agenthub.insights import clustering
from ee.agenthub.insights.llm import InsightModelError
from ee.agenthub.topics import assign, embed, naming, summarise
from ee.agenthub.topics.discover import EmbeddingsUnavailable
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicConfigStatus,
    TopicStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import store

E1 = [1.0, 0.0, 0.0]
E2 = [0.0, 1.0, 0.0]
E3 = [0.0, 0.0, 1.0]


def _down(texts):
    raise RuntimeError("model serving is down")


@pytest.fixture
def offline(monkeypatch):
    """No model serving and no provider model set: only hash-v1 can embed."""
    monkeypatch.setattr(embed, "_serving", _down)
    monkeypatch.setattr(embed, "configured_provider_model", lambda: "")


# ─── Embedding ───────────────────────────────────────────────────────────────
class TestHashFallback:
    def test_hash_vectors_are_unit_length_and_1024_wide(self, offline):
        vectors, model = embed.embed_texts(["where is my refund", "track my order"])
        assert model == "hash-v1"
        assert vectors.shape == (2, embed.HASH_FEATURES)
        assert np.isfinite(vectors).all()
        assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0)

    def test_a_text_embeds_the_same_alone_or_in_a_batch(self, offline):
        alone, _ = embed.embed_texts(["where is my refund"])
        batch, _ = embed.embed_texts(["track my order", "where is my refund"])
        assert np.allclose(alone[0], batch[1])

    def test_case_does_not_change_the_vector(self, offline):
        upper, _ = embed.embed_texts(["Where Is My Refund"])
        lower, _ = embed.embed_texts(["where is my refund"])
        assert np.allclose(upper, lower)

    def test_tf_idf_is_never_used(self, offline, monkeypatch):
        import sklearn.feature_extraction.text as text

        class Banned:
            def __init__(self, *args, **kwargs):
                raise AssertionError("TF-IDF must never embed Topics answers")

        monkeypatch.setattr(text, "TfidfVectorizer", Banned)
        monkeypatch.setattr(text, "TfidfTransformer", Banned)
        vectors, model = embed.embed_texts(["where is my refund"])
        assert model == "hash-v1" and vectors.shape == (1, embed.HASH_FEATURES)

    def test_nothing_to_embed(self, offline):
        vectors, model = embed.embed_texts([])
        assert vectors.shape == (0, 0) and model == "hash-v1"


class TestEmbeddingOrder:
    def test_model_serving_comes_first(self, monkeypatch):
        monkeypatch.setattr(
            embed, "_serving", lambda texts: [[3.0, 4.0] for _ in texts]
        )
        monkeypatch.setattr(
            embed, "configured_provider_model", lambda: "text-embedding-3-small"
        )
        vectors, model = embed.embed_texts(["a", "b"])
        assert model == "serving:minilm"
        assert np.allclose(vectors, [[0.6, 0.8], [0.6, 0.8]])

    def test_then_the_configured_provider_model(self, monkeypatch):
        asked = []
        monkeypatch.setattr(embed, "_serving", _down)
        monkeypatch.setattr(
            embed, "configured_provider_model", lambda: "text-embedding-3-small"
        )
        monkeypatch.setattr(
            embed,
            "_provider",
            lambda texts, model: asked.append(model) or [[0.0, 2.0] for _ in texts],
        )
        vectors, model = embed.embed_texts(["a"])
        assert model == "provider:text-embedding-3-small"
        assert asked == ["text-embedding-3-small"]
        assert np.allclose(vectors, [[0.0, 1.0]])

    @pytest.mark.parametrize(
        "bad",
        [
            lambda texts: [[1.0, 0.0]],  # one vector for two texts
            lambda texts: [[float("nan"), 1.0] for _ in texts],
            lambda texts: [1.0, 2.0],  # not one row per text
        ],
    )
    def test_a_wrong_result_falls_through_to_the_next_path(self, monkeypatch, bad):
        monkeypatch.setattr(embed, "_serving", bad)
        monkeypatch.setattr(embed, "configured_provider_model", lambda: "")
        vectors, model = embed.embed_texts(["a b", "c d"])
        assert model == "hash-v1" and vectors.shape == (2, embed.HASH_FEATURES)

    def test_no_path_at_all_is_embeddings_unavailable(self, offline, monkeypatch):
        monkeypatch.setattr(embed, "hash_vectors", _down)
        with pytest.raises(EmbeddingsUnavailable):
            embed.embed_texts(["a"])


class TestPinnedModel:
    def test_a_pinned_hash_model_skips_serving(self, monkeypatch):
        served = []
        monkeypatch.setattr(
            embed, "_serving", lambda texts: served.append(texts) or [[1.0]]
        )
        _, model = embed.embed_texts(["a"], model="hash-v1")
        assert model == "hash-v1" and served == []

    def test_a_pinned_model_that_cannot_embed_never_falls_back(
        self, offline, monkeypatch
    ):
        hashed = []
        monkeypatch.setattr(
            embed, "hash_vectors", lambda texts: hashed.append(texts) or [[1.0]]
        )
        with pytest.raises(EmbeddingsUnavailable):
            embed.embed_texts(["a"], model="serving:minilm")
        assert hashed == []

    def test_a_pinned_provider_model_is_the_one_asked(self, monkeypatch):
        asked = []
        monkeypatch.setattr(embed, "configured_provider_model", lambda: "other-model")
        monkeypatch.setattr(
            embed,
            "_provider",
            lambda texts, model: asked.append(model) or [[1.0, 0.0] for _ in texts],
        )
        _, model = embed.embed_texts(["a"], model="provider:text-embedding-3-large")
        assert model == "provider:text-embedding-3-large"
        assert asked == ["text-embedding-3-large"]

    def test_an_unknown_pinned_model_is_unavailable(self, offline):
        with pytest.raises(EmbeddingsUnavailable):
            embed.embed_texts(["a"], model="tfidf-v0")


def test_the_sorting_bar_depends_on_the_model():
    assert embed.min_sim_for("hash-v1") == 0.30
    assert embed.min_sim_for("serving:minilm") == 0.55
    assert embed.min_sim_for("provider:text-embedding-3-small") == 0.55
    assert embed.min_sim_for("") == 0.55


# ─── Naming ──────────────────────────────────────────────────────────────────
INSIDE = ["refund status", "refund status", "refund status"]
OUTSIDE = ["order shipped", "password reset", "order shipped"]


def _model_down(*args, **kwargs):
    raise InsightModelError("The model could not be used")


class TestNaming:
    def test_keyword_terms_skip_a_pair_of_words_already_chosen(self):
        assert naming.keyword_terms(INSIDE, OUTSIDE) == ["refund", "status"]

    def test_without_the_model_the_group_is_named_by_its_words(self, monkeypatch):
        monkeypatch.setattr(clustering, "name_cluster", _model_down)
        assert naming.name_group(
            INSIDE, OUTSIDE, context="Support bot", spend=None
        ) == (
            "refund · status",
            "",
            "keywords",
        )

    def test_any_model_failure_still_names_it(self, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("bad reply")

        monkeypatch.setattr(clustering, "name_cluster", broken)
        assert (
            naming.name_group(INSIDE, OUTSIDE, context="", spend=None)[2] == "keywords"
        )

    def test_the_model_names_it_when_it_can(self, monkeypatch):
        seen = []

        def name_cluster(inside, outside, *, context, spend):
            seen.append((inside, outside, context))
            return "Refund status", "Asks where a refund is"

        monkeypatch.setattr(clustering, "name_cluster", name_cluster)
        assert naming.name_group(
            ["  refund   status ", ""], OUTSIDE, context="Support bot", spend=None
        ) == ("Refund status", "Asks where a refund is", "model")
        # It is told that a group of silence is none, and to say so in one word
        # ``is_leftover`` knows, whatever language names are written in.
        context = f"Support bot\n{naming.NO_THEME}"
        assert seen == [(["refund status"], OUTSIDE, context)]
        assert '"Mixed"' in naming.NO_THEME and "no visible reaction" in naming.NO_THEME
        # An agent that does not answer is a theme.
        assert "the agent stays silent or does not answer is one" in naming.NO_THEME

    def test_a_blank_model_name_falls_back_to_words(self, monkeypatch):
        monkeypatch.setattr(clustering, "name_cluster", lambda *a, **k: ("  ", "x"))
        assert naming.name_group(INSIDE, OUTSIDE, context="", spend=None) == (
            "refund · status",
            "",
            "keywords",
        )

    def test_an_empty_group_is_other_without_asking(self, monkeypatch):
        asked = []
        monkeypatch.setattr(clustering, "name_cluster", lambda *a, **k: asked.append(a))
        assert naming.name_group(["", "  "], OUTSIDE, context="", spend=None) == (
            "Other",
            "",
            "keywords",
        )
        assert asked == []

    def test_only_stop_words_is_other(self, monkeypatch):
        monkeypatch.setattr(clustering, "name_cluster", _model_down)
        assert naming.name_group(["the and of"], [], context="", spend=None) == (
            "Other",
            "",
            "keywords",
        )


# ─── nearest ─────────────────────────────────────────────────────────────────
CENTROIDS = [{"topic_id": "a", "vector": E1}, {"topic_id": "b", "vector": E2}]


class TestNearest:
    def test_the_nearest_centroid_over_the_bar(self):
        assert assign.nearest([E1], CENTROIDS, 0.55) == [("a", 0.0)]
        assert assign.nearest([[0.6, 0.8, 0.0]], CENTROIDS, 0.55) == [("b", 0.2)]

    def test_under_the_bar_is_other_with_its_distance(self):
        assert assign.nearest([E3], CENTROIDS, 0.30) == [(None, 1.0)]

    def test_the_hash_bar_is_lower(self):
        vector = [[0.5, 0.0, 0.866]]
        assert (
            assign.nearest(vector, CENTROIDS, embed.min_sim_for("hash-v1"))[0][0] == "a"
        )
        assert (
            assign.nearest(vector, CENTROIDS, embed.min_sim_for("serving:minilm"))[0][0]
            is None
        )

    def test_each_vector_is_matched(self):
        assert [t for t, _ in assign.nearest([E2, E1], CENTROIDS, 0.5)] == ["b", "a"]

    def test_centroids_of_another_width_or_without_a_topic_are_left_out(self):
        mixed = [
            {"topic_id": "c", "vector": [1.0, 0.0]},
            {"topic_id": None, "vector": E1},
        ]
        assert assign.nearest([E1], mixed, 0.1) == [(None, None)]
        assert assign.nearest([E1], [*mixed, *CENTROIDS], 0.1) == [("a", 0.0)]

    def test_nothing_to_compare(self):
        assert assign.nearest([E1], [], 0.1) == [(None, None)]
        assert assign.nearest([], CENTROIDS, 0.1) == []


# ─── place ───────────────────────────────────────────────────────────────────
MINILM = "serving:minilm"


def _towards(first: float, second: float, third: float = 0.0) -> list[float]:
    """A unit vector whose cosine to E1 and E2 is ``first`` and ``second``."""
    rest = max(0.0, 1.0 - first**2 - second**2 - third**2) ** 0.5
    return [first, second, third, rest]


WIDE = [
    {"topic_id": "a", "vector": [*E1, 0.0]},
    {"topic_id": "b", "vector": [*E2, 0.0]},
]


def _topic_of(vector, centroids=WIDE, model=MINILM):
    return assign.place([vector], centroids, model)[0]


class TestPlace:
    def test_the_lead_over_the_next_topic_decides_not_the_closeness(self):
        # Close to both: which of them it is about can't be told.
        assert _topic_of(_towards(0.66, 0.62)) == (None, None, 0.34)
        # Less close, and clearly nearer the one.
        assert _topic_of(_towards(0.48, 0.30)) == ("a", None, 0.52)

    def test_far_from_every_topic_is_other_whatever_the_lead(self):
        assert _topic_of(_towards(0.30, 0.0))[:2] == (None, None)
        # Hash vectors are sparser: further off is still near.
        assert _topic_of(_towards(0.30, 0.0), model="hash-v1")[0] == "a"

    def test_a_topic_is_as_near_as_its_nearest_subtopic(self):
        subs = [
            {"topic_id": "a1", "parent_id": "a", "vector": [0.0, 0.0, 1.0, 0.0]},
            {"topic_id": "a2", "parent_id": "a", "vector": [0.0, 0.0, 0.0, 1.0]},
        ]
        vector = [0.3, 0.45, 0.8, 0.26]
        assert _topic_of(vector)[0] == "b"
        assert _topic_of(vector, [*WIDE, *subs])[:2] == ("a", "a1")

    def test_no_subtopic_leads_the_others(self):
        subs = [
            {"topic_id": "a1", "parent_id": "a", "vector": [0.8, 0.0, 0.6, 0.0]},
            {"topic_id": "a2", "parent_id": "a", "vector": [0.8, 0.0, 0.0, 0.6]},
        ]
        assert _topic_of([1.0, 0.0, 0.0, 0.0], [*WIDE, *subs])[:2] == ("a", None)

    def test_the_only_topic_takes_what_is_near_it(self):
        assert _topic_of(_towards(0.60, 0.0), WIDE[:1])[0] == "a"
        assert _topic_of(_towards(0.50, 0.0), WIDE[:1])[0] is None

    def test_nothing_to_compare(self):
        assert _topic_of(_towards(0.60, 0.0), []) == (None, None, None)
        assert assign.place([], WIDE, MINILM) == []


@pytest.mark.parametrize(
    ("name", "leftover"),
    [
        ("Mixed", True),
        ("other", True),
        ("Miscellaneous One-Off Questions", True),
        ("Other Retail Questions", True),
        ("General", True),
        ("General Knowledge Questions", False),
        ("Mixed Martial Arts", False),
        ("Refund status", False),
    ],
)
def test_a_leftover_group_says_so_in_its_name(name, leftover):
    assert naming.is_leftover(name) is leftover


@pytest.mark.parametrize(
    ("lens", "answer", "failed", "takes_part"),
    [
        ("want", "Know where the refund is", False, True),
        ("short", "Agent gave a wrong date", True, True),
        # Named, but the session does not show it.
        ("short", "Agent gave a wrong date", False, False),
        ("short", "None.", False, False),
        ("c_plan", "not applicable", False, False),
        ("want", "", False, False),
    ],
)
def test_only_an_answer_to_the_question_is_sorted(lens, answer, failed, takes_part):
    assert assign.takes_part(lens, answer, failed) is takes_part


# ─── assign_fact ─────────────────────────────────────────────────────────────
WANT = summarise.resolve_lenses(["want"])
PLAN = summarise.resolve_lenses(
    [
        {
            "id": "c_plan",
            "question": "Which plan?",
            "mode": "list",
            "labels": ["Free", "Pro"],
        }
    ]
)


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


@pytest.fixture
def topics(project):
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    order = Topic.objects.create(project=project, lens="want", name="Order tracking")
    store.write_centroids(
        project,
        "want",
        2,
        [
            {"topic_id": str(refund.pk), "vector": E1, "member_count": 4},
            {"topic_id": str(order.pk), "vector": E2, "member_count": 3},
        ],
        "hash-v1",
    )
    return refund, order


def _fact(project, unit_id, vector=None, *, model="hash-v1", readings=None):
    return store.upsert_fact(
        project,
        "sessions",
        unit_id,
        started_at=timezone.now(),
        lens_readings=readings or {"want": {"answer": "Know where it is"}},
        embeddings={"want": vector} if vector is not None else {},
        embed_model=model,
    )


def _row(fact, lens="want"):
    return TopicAssignment.objects.get(fact=fact, lens=lens, deleted=False)


@pytest.mark.django_db
class TestAssignFact:
    def test_a_close_answer_goes_to_its_topic(self, project, topics):
        refund, _ = topics
        fact = _fact(project, "s1", E1)
        assert assign.assign_fact(project, fact, WANT) == {"want": str(refund.pk)}
        row = _row(fact)
        assert row.topic_id == refund.pk
        assert row.assigned_by == "centroid"
        assert row.taxonomy_version == 2
        assert row.distance == 0.0
        assert row.unit_id == "s1" and row.started_at == fact.started_at

    def test_a_far_answer_goes_to_other(self, project, topics):
        fact = _fact(project, "s1", E3)
        assert assign.assign_fact(project, fact, WANT) == {"want": None}
        row = _row(fact)
        assert row.topic_id is None and row.distance == 1.0

    def test_a_session_that_did_not_fall_short_is_in_no_shortfall_topic(
        self, project, topics
    ):
        topic = Topic.objects.create(project=project, lens="short", name="Wrong dates")
        rows = [{"topic_id": str(topic.pk), "vector": E1}]
        store.write_centroids(project, "short", 1, rows, "hash-v1")
        shown = {"short": {"answer": "Agent gave a wrong date"}}
        short = summarise.resolve_lenses(["short"])
        for unit_id, answer, failed, expected in (
            ("s1", shown, True, str(topic.pk)),
            ("s2", shown, False, None),
            ("s3", {"short": {"answer": "none"}}, False, None),
        ):
            fact = store.upsert_fact(
                project,
                "sessions",
                unit_id,
                started_at=timezone.now(),
                lens_readings=answer,
                failure_present=failed,
                embeddings={"short": E1},
                embed_model="hash-v1",
            )
            assert assign.assign_fact(project, fact, short) == {"short": expected}

    def test_a_leftover_topic_takes_nothing(self, project, topics):
        refund, _ = topics
        Topic.objects.filter(pk=refund.pk).update(name="Mixed")
        fact = _fact(project, "s1", E1)
        assert assign.assign_fact(project, fact, WANT) == {"want": None}
        # One a person made is a topic, whatever they call it.
        Topic.objects.filter(pk=refund.pk).update(origin="user")
        assert assign.assign_fact(project, fact, WANT) == {"want": str(refund.pk)}

    def test_a_reading_without_a_vector_is_other(self, project, topics):
        fact = _fact(project, "s1")
        assert assign.assign_fact(project, fact, WANT) == {"want": None}
        assert _row(fact).topic_id is None

    def test_vectors_of_another_model_are_never_compared(self, project, topics):
        fact = _fact(project, "s1", E1, model="serving:minilm")
        assert assign.assign_fact(project, fact, WANT) == {}
        assert not TopicAssignment.objects.filter(fact=fact).exists()

    def test_a_lens_without_centroids_is_skipped(self, project, topics):
        topic = Topic.objects.create(project=project, lens="short", name="Wrong dates")
        fact = _fact(project, "s1", E1)
        short = summarise.resolve_lenses(["short"])
        assert assign.assign_fact(project, fact, short) == {}
        # Without any topic it is known to be in none.
        Topic.objects.filter(pk=topic.pk).update(status=TopicStatus.HIDDEN)
        assert assign.assign_fact(project, fact, short) == {"short": None}
        assert _row(fact, "short").topic_id is None

    def test_what_is_read_for_the_map_is_sorted_only_where_it_has_topics(
        self, project, topics
    ):
        did = summarise.resolve_lenses(["did"])
        fact = store.upsert_fact(
            project,
            "sessions",
            "s1",
            started_at=timezone.now(),
            lens_readings={"did": {"answer": "Looked up the order"}},
            embeddings={"did": E1},
            embed_model="hash-v1",
        )
        # Set up with the map off, it has none, and no session gets a row.
        assert assign.assign_fact(project, fact, did) == {}
        assert not TopicAssignment.objects.filter(fact=fact).exists()
        # Set up with the map on, it has some, and each new session goes there:
        # by its vector, or where the model said.
        looked, wrote = (
            Topic.objects.create(project=project, lens="did", name=name)
            for name in ("Looked up an order", "Wrote a text")
        )
        rows = [
            {"topic_id": str(looked.pk), "vector": E1},
            {"topic_id": str(wrote.pk), "vector": E2},
        ]
        store.write_centroids(project, "did", 1, rows, "hash-v1")
        assert assign.assign_fact(project, fact, did) == {"did": str(looked.pk)}
        said = {"did": {"s1": (str(wrote.pk), None)}}
        assert assign.assign_fact(project, fact, did, chosen=said) == {
            "did": str(wrote.pk)
        }
        assert _row(fact, "did").topic_id == wrote.pk

    @pytest.mark.parametrize("answer", ["", "Quoted the wrong policy"])
    def test_a_reading_with_no_answer_is_in_no_topic_before_the_first(
        self, project, answer
    ):
        """An answer waits for a topic centroid to be compared with; none has
        nothing to wait for, and is counted as a session without a problem."""
        Topic.objects.create(project=project, lens="short", name="Wrong dates")
        readings = {"short": {"answer": answer, "label": ""}}
        fact = _fact(project, "s1", readings=readings, model="")
        placed = assign.assign_fact(project, fact, summarise.resolve_lenses(["short"]))
        assert placed == ({} if answer else {"short": None})
        rows = TopicAssignment.objects.filter(fact=fact, lens="short")
        assert rows.count() == (0 if answer else 1)

    def test_a_hidden_topic_takes_nothing(self, project, topics):
        refund, _ = topics
        Topic.objects.filter(pk=refund.pk).update(status=TopicStatus.HIDDEN)
        fact = _fact(project, "s1", E1)
        assert assign.assign_fact(project, fact, WANT) == {"want": None}

    def test_the_nearest_subtopic_is_kept_too(self, project, topics):
        refund, _ = topics
        late = Topic.objects.create(
            project=project, lens="want", name="Late", parent=refund
        )
        amount = Topic.objects.create(
            project=project, lens="want", name="Amount", parent=refund
        )
        store.write_centroids(
            project,
            "want",
            2,
            [
                {"topic_id": str(late.pk), "vector": E1},
                {"topic_id": str(amount.pk), "vector": [0.8, 0.6, 0.0]},
            ],
            "hash-v1",
        )
        fact = _fact(project, "s1", E1)
        assert assign.assign_fact(project, fact, WANT) == {"want": str(refund.pk)}
        row = _row(fact)
        assert row.topic_id == refund.pk and row.sub_topic_id == late.pk

    def test_a_list_lens_sorts_by_its_label(self, project):
        pro = Topic.objects.create(project=project, lens="c_plan", name="Pro")
        TopicTaxonomyVersion.objects.create(project=project, lens="c_plan", version=3)
        fact = _fact(
            project, "s1", readings={"c_plan": {"answer": "", "label": " pro "}}
        )
        assert assign.assign_fact(project, fact, PLAN) == {"c_plan": str(pro.pk)}
        row = _row(fact, "c_plan")
        assert row.topic_id == pro.pk
        assert row.assigned_by == "label"
        assert row.taxonomy_version == 3

    def test_a_list_lens_label_other_is_other(self, project):
        Topic.objects.create(project=project, lens="c_plan", name="Pro")
        fact = _fact(
            project, "s1", readings={"c_plan": {"answer": "", "label": "Other"}}
        )
        assert assign.assign_fact(project, fact, PLAN) == {"c_plan": None}
        row = _row(fact, "c_plan")
        assert row.topic_id is None and row.taxonomy_version == 0

    def test_a_persons_placement_is_never_changed(self, project, topics):
        refund, order = topics
        fact = _fact(project, "s1", E1)
        store.assign(
            project,
            "want",
            fact,
            str(order.pk),
            assigned_by="human",
            taxonomy_version=1,
        )
        assign.assign_fact(project, fact, WANT)
        row = _row(fact)
        assert row.topic_id == order.pk and row.assigned_by == "human"
        assert TopicAssignment.objects.filter(fact=fact).count() == 1
