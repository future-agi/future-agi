"""Sorting answers by the fast model (``choose``, ``assign.ask``).

The model is a stub that picks a topic by a word of the statement; facts,
topics and assignments are real rows. ``World`` is the drain's."""

from __future__ import annotations

import re

import pytest

from ee.agenthub.insights.llm import InsightModelError, InsightModelSetupError
from ee.agenthub.topics import assign, choose, drain, summarise
from ee.agenthub.topics.tests.test_topics_2_drain import (
    World,
    config,  # noqa: F401 - a fixture
    model_reading,
    project,  # noqa: F401 - a fixture
)
from tracer.models.topics import Topic, TopicAssignment
from tracer.services.topics import store

LINE = re.compile(r"^(\d+)\. (.+)$", re.M)
TOPIC = re.compile(r"^(T\d+): ([^.]+)\.", re.M)


class Picker:
    """The fast model: per statement, the topic whose name is mapped to a
    word it holds; ``refuses`` makes a batch with that word come back empty."""

    def __init__(self, picks: dict[str, str | None], refuses: str = ""):
        self.picks = picks
        self.refuses = refuses
        self.batches: list[list[str]] = []
        self.prompts: list[str] = []

    def __call__(self, system, prompt, **kwargs):
        listed, stated = prompt.split("\n\nStatements:\n")
        stated = stated.split("\n\nFor each statement")[0]
        ids = {name: key for key, name in TOPIC.findall(listed)}
        statements = LINE.findall(stated)
        self.prompts.append(prompt)
        self.batches.append([text for _, text in statements])
        if self.refuses and self.refuses in stated:
            empty = ValueError("no JSON in reply")
            raise InsightModelError("No answer", unavailable=True) from empty
        reply = {}
        for number, text in statements:
            word = next((word for word in self.picks if word in text), None)
            if word:
                name = self.picks[word]
                reply[number] = ids[name] if name else "none"
        return reply


def ask_of(statements, names=("Refunds", "Orders")):
    choices = [choose.Choice(name.lower(), name) for name in names]
    return choose.Ask("What are users trying to do?", choices, list(statements))


# ─── choose ──────────────────────────────────────────────────────────────────
class TestChoose:
    def test_each_statement_gets_a_topic_none_or_no_answer(self, monkeypatch):
        picker = Picker({"refund": "Refunds", "poem": None})
        monkeypatch.setattr(choose, "chat_json", picker)
        asked = ask_of(["Get a refund", "Write a poem", "Say nothing"])
        assert choose.choose([asked]) == [
            {"Get a refund": "refunds", "Write a poem": None}
        ]

    def test_equal_statements_are_asked_once_in_one_order(self, monkeypatch):
        picker = Picker({"refund": "Refunds"})
        monkeypatch.setattr(choose, "chat_json", picker)
        choose.choose([ask_of(["b refund", "a refund", "b refund"])])
        choose.choose([ask_of(["a refund", "b refund"])])
        assert picker.batches == [["a refund", "b refund"]] * 2
        assert picker.prompts[0] == picker.prompts[1]

    def test_one_statement_the_model_refuses_does_not_lose_its_batch(self, monkeypatch):
        picker = Picker({"refund": "Refunds"}, refuses="vile")
        monkeypatch.setattr(choose, "chat_json", picker)
        good = [f"refund {n:02d}" for n in range(24)]
        (found,) = choose.choose([ask_of([*good, "refund, vile"])])
        assert found == dict.fromkeys(good, "refunds")

    def test_a_model_that_is_down_is_not_asked_again_in_halves(self, monkeypatch):
        calls = []

        def down(*args, **kwargs):
            calls.append(args)
            raise InsightModelError("Down", unavailable=True) from TimeoutError()

        monkeypatch.setattr(choose, "chat_json", down)
        assert choose.choose([ask_of([f"refund {n}" for n in range(20)])]) == [{}]
        assert len(calls) == 1

    def test_a_setup_no_call_can_get_past_is_raised(self, monkeypatch):
        def refused(*args, **kwargs):
            raise InsightModelSetupError("No licence", "license")

        monkeypatch.setattr(choose, "chat_json", refused)
        with pytest.raises(InsightModelSetupError):
            choose.choose([ask_of(["Get a refund"])])

    def test_an_id_that_is_no_topic_is_no_topic(self, monkeypatch):
        monkeypatch.setattr(choose, "chat_json", lambda *a, **k: {"1": "T9"})
        assert choose.choose([ask_of(["Get a refund"])]) == [{"Get a refund": None}]

    def test_a_topic_that_is_only_the_closest_is_no_topic(self, monkeypatch):
        prompts = []

        def reply(system, prompt, **kwargs):
            prompts.append(prompt)
            return {"1": "T1?", "2": "t2"}

        monkeypatch.setattr(choose, "chat_json", reply)
        given = ["Book a table", "Track an order"]
        assert choose.choose([ask_of(given)]) == [
            {"Book a table": None, "Track an order": "orders"}
        ]
        assert 'put "?" after the id ("T3?") when the topic is only the' in prompts[0]

    def test_without_topics_nothing_is_asked(self, monkeypatch):
        monkeypatch.setattr(choose, "chat_json", None)
        assert choose.choose([ask_of(["Get a refund"], names=())]) == [{}]


# ─── The drain ───────────────────────────────────────────────────────────────
class Talk(World):
    """Units that each want what ``wants`` says; all vectors are alike, so
    only the model can tell them apart."""

    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self.wants: dict[str, str] = {}

    def read_unit(self, unit_text, lenses, **kwargs):
        reading, mode = super().read_unit(unit_text, lenses, **kwargs)
        times = self.read_calls.count(unit_text.unit_id)
        want = self.wants.get(unit_text.unit_id, "refund")
        # A model words the same thing another way each time.
        order = len(self.read_calls)
        reading["lenses"]["want"] = {
            "label": "",
            "answer": f"{want}, reading {order} of {times}",
        }
        return reading, mode


@pytest.fixture
def world(monkeypatch):
    return Talk(monkeypatch)


@pytest.fixture
def topics(project):  # noqa: F811
    refunds = Topic.objects.create(
        project=project, lens="want", name="Refunds", description="Money back."
    )
    late = Topic.objects.create(
        project=project, lens="want", name="Late refunds", parent=refunds
    )
    orders = Topic.objects.create(project=project, lens="want", name="Orders")
    mixed = Topic.objects.create(project=project, lens="want", name="Mixed")
    rows = [
        {"topic_id": str(topic.pk), "vector": vector}
        for topic, vector in (
            (refunds, [1.0, 0.0, 0.0]),
            (late, [0.8, 0.0, 0.6]),
            (orders, [0.0, 1.0, 0.0]),
            (mixed, [0.0, 0.0, 1.0]),
        )
    ]
    store.write_centroids(project, "want", 1, rows, "hash-v1")
    return {"refunds": refunds, "late": late, "orders": orders}


def spots(project) -> dict:  # noqa: F811
    rows = TopicAssignment.objects.filter(project=project, lens="want", deleted=False)
    return {r.unit_id: (r.topic_id, r.sub_topic_id) for r in rows}


def _drain(project, *unit_ids, **kwargs):  # noqa: F811
    return drain.drain_units(
        str(project.id), list(unit_ids), reason="backfill", **kwargs
    )


@pytest.mark.django_db
class TestTheModelSorts:
    def test_answers_go_where_the_model_says_not_the_nearest_centroid(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        picker = Picker({"parcel": "Orders", "slow": "Late refunds", "poem": None})
        monkeypatch.setattr(choose, "chat_json", picker)
        world.wants = {"s1": "parcel", "s2": "slow", "s3": "poem", "s4": "refund"}
        _drain(project, "s1", "s2", "s3", "s4")
        assert spots(project) == {
            "s1": (topics["orders"].pk, None),
            "s2": (topics["refunds"].pk, topics["late"].pk),
            "s3": (None, None),
            # The model did not answer for it: its vector says Refunds.
            "s4": (topics["refunds"].pk, None),
        }
        row = TopicAssignment.objects.get(project=project, unit_id="s1", lens="want")
        assert row.distance == 1.0 and row.assigned_by == "centroid"
        assert row.taxonomy_version == 1

    def test_the_model_is_shown_every_topic_but_the_leftovers(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        hidden = Topic.objects.create(
            project=project, lens="want", name="Hidden", status="hidden"
        )
        added = Topic.objects.create(
            project=project,
            lens="want",
            name="Gift cards",
            origin="user",
            examples=["Where is my voucher?"],
        )
        choices = assign.topic_choices(project, "want")
        assert [choice.name for choice in choices] == [
            "Late refunds",
            "Refunds",
            "Orders",
            "Gift cards",
        ]
        assert choices[0].under == "Refunds" and choices[1].has_subs
        assert "Where is my voucher?" in choices[3].description
        assert str(hidden.pk) not in {choice.key for choice in choices}
        assert choices[3].key == str(added.pk)

    def test_a_topic_closed_meanwhile_is_no_choice(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        monkeypatch.setattr(choose, "chat_json", lambda *a, **k: {"1": "T3"})
        lenses = summarise.resolve_lenses(["want"])
        picked = assign.ask(project, lenses, {"s1": model_reading(lenses)}, None)
        assert picked == {"want": {"s1": (str(topics["orders"].pk), None)}}
        Topic.objects.filter(pk=topics["orders"].pk).update(status="hidden")
        fact = store.upsert_fact(
            project,
            "sessions",
            "s1",
            lens_readings={"want": {"answer": "x"}},
            embeddings={"want": [1.0, 0.0, 0.0]},
            embed_model="hash-v1",
        )
        placed = assign.assign_fact(project, fact, lenses, chosen=picked)
        assert placed == {"want": str(topics["refunds"].pk)}

    def test_basic_readings_are_never_put_to_the_model(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        monkeypatch.setattr(choose, "chat_json", None)
        world.gate_denied = True
        assert _drain(project, "s1")["basic"] == 1

    def test_the_paid_question_is_asked_before_the_transaction(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        locked = []
        lock = store.lock_for_write
        monkeypatch.setattr(
            store, "lock_for_write", lambda *a: locked.append(1) or lock(*a)
        )

        def pick(system, prompt, **kwargs):
            assert not locked
            return {}

        monkeypatch.setattr(choose, "chat_json", pick)
        _drain(project, "s1")
        assert locked


def test_the_prompt_lists_the_topics_and_the_statements():
    """What the stub above reads the prompt by."""
    prompt = choose._prompt(ask_of(["Get a refund"]), ["Get a refund"])
    assert TOPIC.findall(prompt) == [("T1", "Refunds"), ("T2", "Orders")]
    assert LINE.findall(prompt.split("Statements:\n")[1]) == [("1", "Get a refund")]
