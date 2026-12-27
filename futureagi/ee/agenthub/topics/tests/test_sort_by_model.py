"""Sorting answers by the fast model (``choose``, ``assign.ask``) and never
treating one text two ways (``read.mark_of``, ``services.topics.same``).

The model is a stub that picks a topic by a word of the statement; facts,
topics and assignments are real rows. ``World`` is the drain's."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from ee.agenthub.insights.llm import InsightModelError, InsightModelSetupError
from ee.agenthub.topics import assign, choose, drain, summarise
from ee.agenthub.topics.tests.test_topics_2_drain import (
    Billing,
    World,
    config,  # noqa: F401 - a fixture
    model_reading,
    project,  # noqa: F401 - a fixture
)
from tracer.models.topics import Topic, TopicAssignment, TopicConfig
from tracer.services.topics import same, store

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

    @pytest.mark.parametrize(
        ("answer", "found"),
        [
            ("T1", "refunds"),
            (' "t1" ', "refunds"),
            ("T1: Refunds", "refunds"),
            ("T1 (Refunds)", "refunds"),
            ("None.", None),
            ("T1?", None),
            ("T1 ? Refunds", None),
            ("T1: Refunds?", None),
        ],
    )
    def test_an_answer_is_read_however_it_is_put(self, monkeypatch, answer, found):
        monkeypatch.setattr(choose, "chat_json", lambda *a, **k: {"1": answer})
        assert choose.choose([ask_of(["Get a refund"])]) == [{"Get a refund": found}]

    @pytest.mark.parametrize("answer", ["T9", "T12", "T9?", "Refunds", "", ["T1"], 1])
    def test_an_answer_that_names_no_topic_is_no_answer(self, monkeypatch, answer):
        """Not "none": the caller then sorts it by its vector, and nothing
        remembers that no topic fits it."""
        monkeypatch.setattr(choose, "chat_json", lambda *a, **k: {"1": answer})
        assert choose.choose([ask_of(["Get a refund"])]) == [{}]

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


@pytest.mark.django_db
class TestOneTextOneTopic:
    def test_the_same_conversation_is_read_once_and_sorted_once(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        """Each reading of "hi" is worded another way, and the model sorts
        each wording elsewhere: only one reading keeps them together."""
        picker = Picker({"reading 1 ": "Orders", "reading": "Refunds"})
        monkeypatch.setattr(choose, "chat_json", picker)
        world.billing = Billing()
        world.says = dict.fromkeys(("s1", "s2", "s3", "s5"), "User: hi")
        first = _drain(project, "s1", "s2", "s4")
        later = _drain(project, "s3", "s5")
        assert world.read_calls == ["s1", "s4"]
        assert first["read"] == 3 and later["read"] == 2
        found = spots(project)
        same_text = {found[unit_id] for unit_id in ("s1", "s2", "s3", "s5")}
        assert same_text == {(topics["orders"].pk, None)}
        assert found["s4"] == (topics["refunds"].pk, None)
        # What was not read again is not charged again.
        assert [units for units, _ in world.billing.charged] == [2]
        facts = {f.unit_id: f for f in store.facts(project)}
        assert facts["s5"].lens_readings == facts["s1"].lens_readings
        assert facts["s5"].quotes == facts["s1"].quotes
        assert facts["s5"].user_id == "user-s5"

    def test_a_conversation_that_went_on_no_longer_stands_for_its_start(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        """s1 said "hi" and more later: its reading is of more now. The next
        ones that said only "hi" still share one."""
        TopicConfig.objects.filter(pk=config.pk).update(max_rereads=2)
        picker = Picker({"reading": "Refunds"})
        monkeypatch.setattr(choose, "chat_json", picker)
        hi = "User: hi"
        world.says = {"s1": hi, "s2": hi, "s3": hi}
        _drain(project, "s1")
        world.says["s1"] = f"{hi}, where is my refund?"
        later = (world.now - timedelta(minutes=30)).isoformat()
        world.numbers["s1"] = {**world.numbers_of("s1"), "last_seen_at": later}
        drain.drain_units(str(project.id), ["s1"], reason="live")
        _drain(project, "s2")
        _drain(project, "s3")
        assert world.read_calls == ["s1", "s1", "s2"]
        facts = {f.unit_id: f for f in store.facts(project)}
        assert facts["s3"].lens_readings == facts["s2"].lens_readings
        assert facts["s1"].lens_readings != facts["s2"].lens_readings

    def test_a_text_is_remembered_across_weeks_and_again_once_forgotten(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        """The ids a week has for a text run out when every unit that took
        one said more later; the next week has new ones."""
        monkeypatch.setattr(same, "SLOTS", 1)
        week = [same._week()]
        monkeypatch.setattr(same, "_week", lambda: week[0])
        monkeypatch.setattr(choose, "chat_json", Picker({"reading": "Refunds"}))
        world.says = {f"s{n}": "User: hi" for n in range(1, 9)}
        _drain(project, "s1")
        world.says["s1"] = "User: hi, where is my refund?"
        later = (world.now - timedelta(minutes=30)).isoformat()
        world.numbers["s1"] = {**world.numbers_of("s1"), "last_seen_at": later}
        drain.drain_units(str(project.id), ["s1"], reason="live")
        _drain(project, "s2")
        _drain(project, "s3")
        assert world.read_calls == ["s1", "s1", "s2", "s3"]
        week[0] += 1
        _drain(project, "s4")
        _drain(project, "s5")
        assert world.read_calls[4:] == ["s4"]
        # Met every four weeks it is never read again; left alone for five it
        # is.
        for unit_id in ("s6", "s7"):
            week[0] += 4
            _drain(project, unit_id)
        assert world.read_calls[4:] == ["s4"]
        week[0] += 5
        _drain(project, "s8")
        assert world.read_calls[4:] == ["s4", "s8"]

    def test_a_unit_that_takes_no_part_does_not_stand_for_its_answer(
        self,
        project,  # noqa: F811
    ):
        """It is in no topic because it shows no shortfall, not because no
        topic covers the answer."""
        reading = {"short": {"label": "", "answer": "Agent gave a wrong date"}}
        said = choose.statement(reading["short"])
        slow = Topic.objects.create(project=project, lens="short", name="Wrong dates")
        for unit_id, failed, topic in (("s1", False, None), ("s2", True, slow)):
            fact = store.upsert_fact(
                project,
                "sessions",
                unit_id,
                lens_readings=reading,
                failure_present=failed,
            )
            store.assign(
                project,
                "short",
                fact,
                str(topic.pk) if topic else None,
                assigned_by="centroid",
                taxonomy_version=1,
                ids=same.answer_ids(project, "short", said),
            )
        assert same.sorted_before(project, {"short": {said}}) == {
            "short": {said: (str(slow.pk), None)}
        }

    @pytest.mark.parametrize("by_the_model", [True, False])
    def test_the_first_sample_counts_as_read_before(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
        by_the_model,
    ):
        """What turning Topics on read and stored (``enable._write_facts``)
        is found by the sessions read after it: its reading always, its topic
        when the model chose it."""
        from tfc.temporal.topics import enable

        monkeypatch.setattr(choose, "chat_json", Picker({"reading": "Refunds"}))
        world.says = {"s1": "User: hi", "s2": "User: hi"}
        _drain(project, "s1")
        fact = store.facts(project).get()
        lenses = ["want", "c1"]
        reading = drain.read.copied(fact, [{"id": lens} for lens in lenses])
        reading |= {"mark": fact.lens_readings[same.MARK], "reading_mode": "model"}
        store.erase_units(str(project.pk), ["s1"])
        place = {"want": {"s1": (str(topics["orders"].pk), None, None)}}
        enable._write_facts(
            project,
            "sessions",
            {"s1": reading},
            {},
            lenses,
            place,
            None,
            "hash-v1",
            merge_only=False,
            source_data=({}, {}, {}),
            chosen={"want": {"s1"} if by_the_model else set()},
        )
        _drain(project, "s2")
        assert world.read_calls == ["s1"]
        expected = topics["orders" if by_the_model else "refunds"]
        assert spots(project)["s2"] == (expected.pk, None)

    def test_looking_up_what_was_said_reads_rows_by_their_keys(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
        django_assert_max_num_queries,
    ):
        """No pass over the project's readings, however many there are."""
        monkeypatch.setattr(choose, "chat_json", Picker({"reading": "Orders"}))
        world.says = {"s1": "User: hi"}
        _drain(project, "s1")
        fact = store.facts(project).get()
        mark = fact.lens_readings[same.MARK]
        assert fact.pk == same.reading_ids(project, "sessions", mark)[0]
        said = choose.statement(fact.lens_readings["want"])
        with django_assert_max_num_queries(3) as asked:
            assert same.read_before(project, "sessions", [mark]) == {mark: fact}
            assert same.sorted_before(project, {"want": {said}}) == {
                "want": {said: (str(topics["orders"].pk), None)}
            }
        assert all('"id" IN (' in query["sql"] for query in asked.captured_queries)

    def test_a_project_that_reads_another_way_reads_again(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
    ):
        world.says = {"s1": "User: hi", "s2": "User: hi"}
        _drain(project, "s1")
        TopicConfig.objects.filter(pk=config.pk).update(reading_model="thorough")
        _drain(project, "s2")
        assert world.read_calls == ["s1", "s2"]

    def test_equal_answers_of_two_conversations_get_one_topic(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
    ):
        monkeypatch.setattr(
            drain.read,
            "read_unit",
            lambda unit_text, lenses, **k: (model_reading(lenses), "model"),
        )
        picker = Picker({"refund": "Orders"})
        monkeypatch.setattr(choose, "chat_json", picker)
        _drain(project, "s1")
        asked = len(picker.batches)
        # Asked again, the model would now say something else.
        picker.picks = {"refund": "Refunds"}
        _drain(project, "s2")
        assert len(picker.batches) == asked
        assert spots(project)["s2"] == (topics["orders"].pk, None)

    @pytest.mark.parametrize("refuses", ["refund", ""])
    def test_where_only_the_vector_put_an_answer_is_not_remembered(
        self,
        project,  # noqa: F811
        config,  # noqa: F811
        world,
        topics,
        monkeypatch,
        refuses,
    ):
        """The model was down, or left the answer out: the next session that
        gives it is asked about, and what the model says then is kept."""
        monkeypatch.setattr(
            drain.read,
            "read_unit",
            lambda unit_text, lenses, **k: (model_reading(lenses), "model"),
        )
        monkeypatch.setattr(choose, "chat_json", Picker({}, refuses=refuses))
        _drain(project, "s1")
        assert spots(project)["s1"] == (topics["refunds"].pk, None)
        picker = Picker({"refund": "Orders"})
        monkeypatch.setattr(choose, "chat_json", picker)
        _drain(project, "s2")
        picker.picks = {"refund": "Refunds"}
        _drain(project, "s3")
        found = spots(project)
        assert found["s2"] == found["s3"] == (topics["orders"].pk, None)

    def test_a_persons_placement_is_of_that_unit_alone(
        self,
        project,  # noqa: F811
        topics,
    ):
        for unit_id, by, topic in (
            ("s1", "human", topics["orders"]),
            ("s2", "centroid", topics["refunds"]),
        ):
            fact = store.upsert_fact(
                project,
                "sessions",
                unit_id,
                lens_readings={"want": {"label": "Hi", "answer": "Say hi"}},
            )
            store.assign(
                project,
                "want",
                fact,
                str(topic.pk),
                assigned_by=by,
                taxonomy_version=1,
                ids=same.answer_ids(project, "want", "Hi. Say hi"),
            )
        wanted = {"want": {"Hi. Say hi", "Never said"}}
        assert same.sorted_before(project, wanted) == {
            "want": {"Hi. Say hi": (str(topics["refunds"].pk), None)}
        }
        # Merged since: the answer follows the topic; hidden: it is asked again.
        topics["refunds"].status = "merged"
        topics["refunds"].merged_into = topics["orders"]
        topics["refunds"].save()
        assert same.sorted_before(project, wanted) == {
            "want": {"Hi. Say hi": (str(topics["orders"].pk), None)}
        }
        Topic.objects.filter(pk=topics["orders"].pk).update(status="hidden")
        assert same.sorted_before(project, wanted) == {}


def test_the_prompt_lists_the_topics_and_the_statements():
    """What the stub above reads the prompt by."""
    prompt = choose._prompt(ask_of(["Get a refund"]), ["Get a refund"])
    assert TOPIC.findall(prompt) == [("T1", "Refunds"), ("T2", "Orders")]
    assert LINE.findall(prompt.split("Statements:\n")[1]) == [("1", "Get a refund")]
