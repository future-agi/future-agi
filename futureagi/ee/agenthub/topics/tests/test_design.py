"""First topics designed from the answers themselves (``design``), and what is
no topic: leftovers, topics that take too few, and, where answers are grouped
by their vectors, a sample sorted more loosely than later sessions.

The 500-session world of ``test_discover``: four wants of 125 sessions each,
its readings and embeddings. The designing and the sorting models are stubs."""

from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from ee.agenthub.insights import clustering
from ee.agenthub.insights.llm import InsightModelError
from ee.agenthub.insights.units import UnitText
from ee.agenthub.topics import choose, design, discover, drain, summarise
from ee.agenthub.topics.tests.test_discover import (
    SESSION_IDS,
    THEMES,
    WANTS,
    World,
    _content,
    _ids,
    _lens,
    _reply,
    _run,
)
from ee.agenthub.topics.tests.test_sort_by_model import Picker

pytestmark = pytest.mark.unit

ORDERS = {
    "name": "Orders",
    "description": "Where an order is and where it goes.",
    "subtopics": [
        {"name": "Order tracking", "description": "Where an order is."},
        {"name": "Address changes", "description": "Where it goes."},
    ],
}
ACCOUNT = {"name": "Account access", "description": "Passwords."}
PICKS = {
    "track an order": "Order tracking",
    "change a delivery address": "Address changes",
    "reset a password": "Account access",
    "cancel a subscription": "Cancellations",
}


class Designer:
    """The thinking model: one reply per call, and the prompts it was given."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    def __call__(self, system, prompt, **kwargs):
        self.prompts.append(prompt)
        return {"topics": self.replies.pop(0)}


class Sorter(Picker):
    """Only the topics it is offered can be picked."""

    def __call__(self, system, prompt, **kwargs):
        offered = {word: name for word, name in PICKS.items() if f": {name}." in prompt}
        self.picks = {**dict.fromkeys(PICKS), **offered}
        return super().__call__(system, prompt, **kwargs)


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(choose, "chat_json", Sorter({}))
    monkeypatch.setattr(discover, "_reader", lambda: None)
    return World(monkeypatch)


def designs(monkeypatch, *replies):
    designer = Designer(*replies)
    monkeypatch.setattr(design, "chat_json", designer)
    return designer


def _want(**kwargs):
    return _lens(_run(lenses=["want"], **kwargs), "want")


def test_topics_are_designed_from_the_whole_sample_and_hold_what_fits_them(
    world, monkeypatch
):
    cancel = {"name": "Cancellations", "description": "Ending a plan."}
    designer = designs(monkeypatch, [ORDERS, ACCOUNT, cancel])

    want = _want()

    assert len(designer.prompts) == 1
    assert designer.prompts[0].count("\n- ") >= 500
    assert "What are users trying to do?" in designer.prompts[0]
    by_name = {topic["name"]: topic for topic in want}
    assert set(by_name) == {"Orders", "Account access", "Cancellations"}
    assert by_name["Orders"]["sessions"] == 250
    subs = {sub["name"]: sub for sub in by_name["Orders"]["subtopics"]}
    assert subs["Order tracking"]["session_ids"] == SESSION_IDS[:500:4]
    assert subs["Order tracking"]["description"] == "Where an order is."
    assert _ids(want) == SESSION_IDS[:500]


def test_answers_no_topic_covers_get_topics_of_their_own(world, monkeypatch):
    more = {"name": "Cancellations", "description": "Ending a plan."}
    designer = designs(monkeypatch, [ORDERS, ACCOUNT], [more])

    want = _want()

    first, second = designer.prompts
    assert "exist already" not in first
    # Only what was left over is looked at, beside the topics there are.
    assert "- Orders: Where an order is and where it goes." in second
    # A topic is asked to hold as many as it must, one in 100 of the sample.
    assert "must hold at least 5 of" in first and "must hold at least 5 of" in second
    assert second.count("cancel a subscription") == 125
    assert "track an order" not in second
    assert {topic["name"] for topic in want} == {
        "Orders",
        "Account access",
        "Cancellations",
    }
    assert _ids(want) == SESSION_IDS[:500]


def test_the_first_topics_stay_when_the_model_fails_on_the_rest(world, monkeypatch):
    designer = designs(monkeypatch, [ORDERS, ACCOUNT])

    def once(system, prompt, **kwargs):
        if not designer.replies:
            raise InsightModelError("Down", unavailable=True)
        return designer(system, prompt, **kwargs)

    monkeypatch.setattr(design, "chat_json", once)

    want = _want()

    assert {topic["name"] for topic in want} == {"Orders", "Account access"}
    assert _ids(want) == [sid for i, sid in enumerate(SESSION_IDS[:500]) if i % 4 != 3]


def test_a_small_rest_is_left_in_no_topic(world, monkeypatch):
    world.reply = lambda i: _reply(3 if i < 12 else i - i % 4 + min(i % 4, 2))
    designer = designs(monkeypatch, [ORDERS, ACCOUNT])

    want = _want()

    assert len(designer.prompts) == 1
    assert _ids(want) == SESSION_IDS[12:500]


def test_leftovers_and_topics_that_take_too_few_are_no_topics(world, monkeypatch):
    # Two sessions change an address: too few of 500 for a subtopic; the
    # order topic then has one part, which says nothing the topic doesn't.
    world.reply = lambda i: _reply(1 if i < 2 else 2 if i < 5 else 0)
    designs(
        monkeypatch,
        [
            ORDERS,
            ACCOUNT,
            {"name": "Mixed", "description": "Everything else."},
            {"name": "orders", "description": "The same again."},
        ],
    )

    (orders,) = _want()

    assert orders["name"] == "Orders" and orders["subtopics"] == []
    assert orders["sessions"] == 497


def test_a_draft_says_what_it_gathers_in_any_language(monkeypatch):
    late = {"name": "Zu spät"}
    designs(
        monkeypatch,
        [
            {
                "name": "Erstattungen",
                "kind": "theme",
                "subtopics": [
                    late,
                    {"name": "Keine Antwort", "kind": design.SILENCE},
                    {"name": "Rest", "kind": "leftover"},
                ],
            },
            {"name": "Sonstiges", "kind": "Leftover"},
            {"name": "Keine Reaktion", "kind": "Unobserved", "subtopics": [late]},
        ],
    )
    refunds, silent = design.design(["Geld zurück"] * 8, context="")
    assert refunds == design.Draft("Erstattungen", "", [design.Draft("Zu spät")])
    assert silent == design.Draft("Keine Reaktion", silent=True)


def test_an_agent_that_does_not_answer_is_a_topic(world, monkeypatch):
    """Only sessions that show a shortfall are in that lens, so none of its
    answers says that nothing was observed, whatever the model calls a group.
    Of the others, the model is told that such an agent is a theme."""
    reply = _reply(0)
    reply["lenses"]["short"] = {"label": "", "answer": "Agent stopped replying."}
    world.reply = lambda i: reply
    quiet = {"name": "Agent stays silent", "kind": design.SILENCE}
    designer = designs(monkeypatch, [quiet], [quiet])
    monkeypatch.setattr(choose, "chat_json", Picker({"stopped": quiet["name"]}))

    (topic,) = _lens(_run(lenses=["short"]), "short")

    # One session in five holds the words that show it.
    assert topic["name"] == "Agent stays silent" and topic["sessions"] == 100
    assert design.SILENCE not in designer.prompts[0]
    assert design.design(["x"] * 8, context="")[0].silent
    assert "An agent that stays silent" in designer.prompts[1]
    assert f'of kind "{design.SILENCE}"' in designer.prompts[1]


@pytest.mark.parametrize(("existing", "most"), [([], 12), ([design.Draft("Old")], 4)])
def test_no_more_topics_are_taken_than_asked_for(monkeypatch, existing, most):
    parts = [{"name": f"Part {n}"} for n in range(20)]
    silent = {"name": "No reaction", "kind": design.SILENCE}
    named = [
        {"name": f"Topic {n}", "subtopics": parts if n == 0 else []} for n in range(20)
    ]
    named.insert(2, silent)
    designer = designs(monkeypatch, named, [*named[3:], silent])
    # The one of silence is no topic: it takes no place, and it is kept when
    # it comes after the last one taken, as one asked for beside them does.
    taken = design.design(["x"] * 60, context="", existing=existing)
    late = design.design(["x"] * 60, context="", existing=existing)
    assert taken[2].silent and late[-1].silent and len(late) == most + 1
    themes = [draft for draft in taken if not draft.silent]
    assert [t.name for t in themes] == [f"Topic {n}" for n in range(most)]
    assert len(themes[0].subtopics) == 6
    assert "2 to 6 of them" in designer.prompts[0]
    assert ("At most 4 new" in designer.prompts[0]) == bool(existing)


def test_silence_is_no_topic(world, monkeypatch):
    """What says nothing was sorted, so no more topics are designed for it, and
    is in none."""
    silent = {"name": "Cancellations", "kind": design.SILENCE}
    designer = designs(monkeypatch, [ORDERS, ACCOUNT, silent])

    with capture_logs() as logs:
        found = _run(lenses=["want"], keep=True)

    # The log says what was left out.
    (left,) = [log for log in logs if log["event"] == "topics_silence_left_out"]
    assert (left["topic"], left["held"]) == ("Cancellations", 125)
    assert len(designer.prompts) == 1
    want = _lens(found, "want")
    assert {topic["name"] for topic in want} == {"Orders", "Account access"}
    assert _ids(want) == [sid for i, sid in enumerate(SESSION_IDS[:500]) if i % 4 != 3]
    assert found["chosen"] == {"want": set(SESSION_IDS[:500])}


def test_a_handful_of_sessions_is_too_few_to_design_topics_from(world, monkeypatch):
    monkeypatch.setattr(design, "chat_json", None)
    world.reply = lambda i: _reply(0)
    (topic,) = _want(sample_size=design.MIN_STATEMENTS - 1)
    assert topic["sessions"] == design.MIN_STATEMENTS - 1


@pytest.mark.parametrize(("count", "least"), [(8, 2), (30, 3), (300, 3), (500, 5)])
def test_how_many_sessions_make_a_topic(count, least):
    assert design.least(count) == least


# ─── Grouped by their vectors ────────────────────────────────────────────────
def test_a_group_without_a_theme_is_no_topic(world, monkeypatch):
    named = clustering.chat_json

    def namer(system, prompt, **kwargs):
        reply = named(system, prompt, **kwargs)
        if reply.get("name") == WANTS[0].capitalize():
            return {"name": "Mixed", "description": "Not a usable category."}
        return reply

    monkeypatch.setattr(clustering, "chat_json", namer)

    want = _want()

    assert "Mixed" not in {topic["name"] for topic in want}
    assert _ids(want) == [sid for i, sid in enumerate(SESSION_IDS[:500]) if i % 4]


def test_the_sample_is_sorted_by_the_rule_later_sessions_are(world, monkeypatch):
    """A session whose vector sits between two groups is in neither, though
    k-means puts it in one of them."""
    between = [f"s{i:03d}" for i in range(0, 40, 4)]
    embedded = world.embed_texts

    def embed_texts(texts):
        vectors = embedded(texts)
        for text, vector in zip(texts, vectors, strict=True):
            if any(f"(case {int(sid[1:])})" in text for sid in between):
                vector[THEMES.index(WANTS[0])] = 1.0
                vector[THEMES.index(WANTS[1])] = 1.0
        return vectors

    monkeypatch.setattr("tracer.queries.eval_clustering.embed_texts", embed_texts)

    want = _want()

    assert _ids(want) == [sid for sid in SESSION_IDS[:500] if sid not in between]


def test_a_sample_says_which_sessions_the_model_sorted(world, monkeypatch):
    """Into a topic or none; where their vectors put them it says nothing."""
    grouped = _run(lenses=["want"], keep=True)
    assert grouped["topics"] and grouped["chosen"] == {"want": set()}

    designs(monkeypatch, [ORDERS, ACCOUNT], [])
    designed = _run(lenses=["want"], keep=True)

    in_topics = set(_ids(_lens(designed, "want")))
    assert len(in_topics) == 375
    assert designed["chosen"] == {"want": set(SESSION_IDS[:500])}


# ─── One text, one reading ───────────────────────────────────────────────────
def test_sessions_with_the_same_text_are_read_once(world, monkeypatch):
    def load(project_id, session_ids, **kwargs):
        loaded = world.load_sessions(project_id, session_ids, **kwargs)
        for sid, unit_text in loaded.items():
            unit_text.content = _content(int(sid[1:]) % 40)
        return loaded

    monkeypatch.setattr(discover.units, "load_sessions", load)

    result = _run(lenses=["want"], keep=True)

    assert sorted(world.prompts) == list(range(40))
    assert result["summarised"] == 500
    readings = result["readings"]
    assert readings["s001"]["lenses"] == readings["s041"]["lenses"]
    assert readings["s001"]["mark"] == readings["s041"]["mark"]
    assert readings["s001"]["mark"] != readings["s002"]["mark"]
    # Met later, by the drain, it has the same mark.
    config = SimpleNamespace(redact_pii=False, reading_model="fast")
    later = [UnitText(unit_id="later", content=_content(1))]
    lenses = summarise.resolve_lenses(["want"])
    assert drain._marks(later, lenses, config) == {"later": readings["s001"]["mark"]}
