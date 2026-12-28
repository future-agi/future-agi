"""Topics' first discovery on a sample of sessions, on a 500-session fixture.

The sample, the session text (or the spans it is built from), the retention
policy, every model reply and the embeddings are stubbed: nothing reads
ClickHouse or leaves the process."""

import ast
import copy
import inspect
import json
import re
import zlib
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest

from ee.agenthub.insights import clustering, units
from ee.agenthub.insights.facets import OUTCOMES
from ee.agenthub.insights.llm import InsightModelError, InsightModelSetupError
from ee.agenthub.insights.tests import seeded_support as seed
from ee.agenthub.insights.units import UnitText
from ee.agenthub.topics import design, discover, summarise
from tracer.services import instant_eval_rows as rows

pytestmark = pytest.mark.unit

PROJECT = "p1"
ORG = "o1"
POPULATION = 52_000
START = datetime(2026, 11, 1, tzinfo=UTC)
END = datetime(2026, 12, 1, tzinfo=UTC)
CUTOFF = datetime(2026, 11, 15, tzinfo=UTC)
SESSION_IDS = [f"s{i:03d}" for i in range(600)]
# What the sampler's own pinning adds to the filters it was given.
PINNED = {"column_id": "pinned", "filter_config": {"filter_type": "text"}}
SCOPE = [
    {
        "column_id": "model",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "gpt-x",
        },
    }
]
WINDOW = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [START.isoformat(), END.isoformat()],
    },
}

WANTS = [
    "track an order",
    "change a delivery address",
    "reset a password",
    "cancel a subscription",
]
SHORTS = ["refused to change the address", "sent the wrong tracking link"]
FEELS = [
    "pleased by a quick answer",
    "annoyed by repeated questions",
    "confused by the refund rules",
]
THEMES = [*WANTS, *SHORTS, *FEELS]
PLANS = ["Free", "Pro", "Team"]
OUTCOME_CYCLE = ["resolved", "partially_resolved", "abandoned", "escalated"]
REFUSAL = "Sorry, I cannot do that right now."
# Values redaction replaces (the card passes the Luhn check).
CARD = "4111 1111 1111 1111"
EMAIL = "jane.doe@example.com"

LENSES = [
    "want",
    "short",
    {"id": "feel"},
    {
        "id": "c_plan",
        "name": "Plan",
        "question": "Which plan is the user on?",
        "mode": "list",
        "labels": ["Free", "Pro"],
    },
]


def _failed(i: int) -> bool:
    return i % 5 == 0


def _content(i: int) -> str:
    agent = REFUSAL if _failed(i) else "All done for you."
    return (
        f"[Turn 1] User: Please help me {WANTS[i % 4]} (case {i}).\n"
        f"Assistant: {agent}\n\n"
        f"[Turn 2] User: I am {FEELS[i % 3]}.\nAssistant: Noted."
    )


def _reply(i: int) -> dict:
    failed = _failed(i)
    short = SHORTS[(i // 5) % 2]
    return {
        "summary": f"Summary of case {i}.",
        "lenses": {
            "want": {
                "answer": f"The user wanted the agent to {WANTS[i % 4]} (case {i}).",
                "label": WANTS[i % 4].capitalize(),
            },
            "short": {
                "answer": f"Agent {short} when asked (case {i})" if failed else "none",
                "label": short.capitalize() if failed else "None",
            },
            "feel": {
                "answer": f"The user was {FEELS[i % 3]} (case {i}).",
                "label": FEELS[i % 3].capitalize(),
            },
            "q1": {"answer": "The user mentions a plan.", "label": PLANS[i % 3]},
        },
        "outcome": "unresolved" if failed else OUTCOME_CYCLE[i % 4],
        "sentiment": 2 if failed else 4,
        "failure_present": failed,
        "failure_basis": "shown" if failed else "none",
        "failure_mode": "refused the request" if failed else "none",
        "language": "English",
        "evidence": [{"quote": REFUSAL, "supports": "failure"}] if failed else [],
        "signals": {},
        "no_tool": False,
        "silent_failure": False,
        "feeling": ("satisfied", "frustrated", "confused")[i % 3],
        "feeling_quote": f"I am {FEELS[i % 3]}.",
    }


def _theme(text: str) -> str:
    return max(THEMES, key=lambda t: (text.count(t), -THEMES.index(t)))


def _clustering_reply(system, prompt, **kwargs):
    """The thinking model: a cluster is named after its main theme, and
    subtopics are organised into two halves by name."""
    if "Subcategories:" in prompt:
        listed = sorted(
            re.findall(r'^- id "([^"]+)": (.+?) \(\d+ items\)', prompt, re.M),
            key=lambda entry: entry[1],
        )
        half = (len(listed) + 1) // 2
        return {
            "categories": [
                {
                    "name": "First half",
                    "description": "The first themes.",
                    "children": [sub_id for sub_id, _ in listed[:half]],
                },
                {
                    "name": "Second half",
                    "description": "The other themes.",
                    "children": [sub_id for sub_id, _ in listed[half:]],
                },
            ]
        }
    inside = prompt.split("Statements IN the cluster:\n", 1)[1].split("\n\nNearby")[0]
    theme = _theme(inside)
    return {"name": theme.capitalize(), "description": f"Sessions about: {theme}."}


def _embedding(text: str) -> list[float]:
    vector = np.zeros(len(THEMES) + 4)
    for index, theme in enumerate(THEMES):
        if theme in text:
            vector[index] = 1.0
            break
    rng = np.random.default_rng(zlib.crc32(text.encode()))
    return (vector + rng.normal(0, 0.02, len(vector))).tolist()


class World:
    """The stubbed sample, session text, retention, models and embeddings,
    recording what each was asked. ``serving`` None leaves the real serving
    check; with a ``reader`` the session text is built by the real loader
    from that reader's spans."""

    def __init__(
        self, monkeypatch, *, population=POPULATION, serving=True, reader=None
    ):
        from agentic_eval.core.embeddings import serving_client
        from tracer.queries import eval_clustering

        self.population = population
        self.counted = []
        self.picked = []
        self.loaded = []
        self.load_options = []
        self.prompts = []
        self.sent = []
        self.embedded = []
        self.fail_reading = None
        self.reply = _reply
        # No retention limit, and no session's arrival known.
        self.cutoff = None
        self.cutoff_asked = []
        self.arrival = lambda i: None
        monkeypatch.setattr(rows, "count_population", self.count_population)
        monkeypatch.setattr(rows, "pick_rows", self.pick_rows)
        monkeypatch.setattr(discover, "_organization_id", self.organization_id)
        monkeypatch.setattr(
            "tfc.ee_gates.trace_retention_cutoff", self.retention_cutoff
        )
        if reader is None:
            monkeypatch.setattr(units, "load_sessions", self.load_sessions)
        else:
            monkeypatch.setattr(
                "tracer.services.clickhouse.v2.get_reader", lambda: reader
            )
            monkeypatch.setattr(units, "_user_labels", lambda ids: {})
        monkeypatch.setattr(summarise, "chat_json", self.summarise_reply)
        monkeypatch.setattr(clustering, "chat_json", _clustering_reply)
        # Topics are not designed here but grouped by their vectors, as when
        # the model can't take the whole sample (``test_design`` covers it).
        monkeypatch.setattr(design, "chat_json", self.no_model)
        monkeypatch.setattr(clustering, "vectorise", self.never)
        monkeypatch.setattr(eval_clustering, "embed_texts", self.embed_texts)
        if serving is not None:
            monkeypatch.setattr(serving_client, "serving_available", lambda: serving)

    @staticmethod
    def never(*args, **kwargs):
        raise AssertionError("TF-IDF vectorising was used")

    @staticmethod
    def no_model(*args, **kwargs):
        raise InsightModelError("The model could not be used", unavailable=True)

    def count_population(self, project_id, unit, filters, **kwargs):
        self.counted.append((project_id, unit, copy.deepcopy(filters)))
        return rows.Population(
            self.population, False, START, END, [*copy.deepcopy(filters), PINNED]
        )

    def pick_rows(self, project_id, unit, filters, *, n, after, **kwargs):
        self.picked.append((project_id, unit, copy.deepcopy(filters), n, after))
        return [(sid, index) for index, sid in enumerate(SESSION_IDS[:n])]

    @staticmethod
    def organization_id(project_id):
        return ORG if project_id == PROJECT else None

    def retention_cutoff(self, organization_id, **kwargs):
        self.cutoff_asked.append(organization_id)
        return self.cutoff

    def load_sessions(self, project_id, session_ids, **kwargs):
        self.loaded.append(list(session_ids))
        self.load_options.append(kwargs)
        # Handed back out of order: the sample's order is what counts.
        return {
            sid: UnitText(
                unit_id=sid,
                session_id=sid,
                content=_content(int(sid[1:])),
                source_created_at=self.arrival(int(sid[1:])),
            )
            for sid in reversed(list(session_ids))
        }

    def summarise_reply(self, system, user, **kwargs):
        i = int(re.search(r"\(case (\d+)\)", user).group(1))
        self.prompts.append(i)
        self.sent.append(user)
        if self.fail_reading is not None and (error := self.fail_reading(i)):
            raise error
        return self.reply(i)

    def embed_texts(self, texts):
        self.embedded.append(list(texts))
        return [_embedding(text) for text in texts]


@pytest.fixture(autouse=True)
def stub_model_setup(monkeypatch):
    # This suite exercises the strict model reader with stubbed model
    # responses. The live reader and its local fallback have their own suite.
    monkeypatch.setattr(discover, "_reader", lambda: None)


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def _run(**kwargs):
    kwargs = {
        "lenses": LENSES,
        "scope_filters": SCOPE,
        "window": (START, END),
        **kwargs,
    }
    return discover.discover(PROJECT, **kwargs)


def _lens(result, lens_id):
    return [topic for topic in result["topics"] if topic["lens"] == lens_id]


def _ids(topics) -> list[str]:
    return sorted(sid for topic in topics for sid in topic["session_ids"])


def _all_ids(n=500) -> list[str]:
    return SESSION_IDS[:n]


def _loaded(world) -> list[str]:
    assert all(len(batch) <= discover.LOAD_BATCH for batch in world.loaded)
    return [sid for batch in world.loaded for sid in batch]


def _straddling(lead: str, value: str, at: int) -> str:
    """``lead``, filler, then ``value`` over index ``at`` and a few words: a
    cut at ``at`` falls inside ``value``. Single spaces only, so the text
    reads the same once its whitespace is normalised."""
    start = at - len(value) // 2
    # Filler is plain prose. A single hyphenated 2,000-character word
    # reads as a cut value itself and obscures the boundary under test.
    prefix = (lead + " " + "aaa bbb " * at)[: start - 1]
    text = f"{prefix[:-1]}a {value} and more words."
    assert text.index(value) == start < at < start + len(value)
    return text


class TestTopicsPerLens:
    def test_the_same_sample_gives_the_same_topics(self, world):
        first = _run()
        second = _run()

        assert first == second
        assert first["population"] == POPULATION
        assert first["sampled"] == 500
        assert first["summarised"] == 500
        lenses = [topic["lens"] for topic in first["topics"]]
        assert set(lenses) == {"want", "short", "feel", "c_plan"}
        assert lenses == sorted(lenses, key=["want", "short", "feel", "c_plan"].index)

    def test_the_result_says_how_its_sample_was_read(self, world, monkeypatch):
        from ee.agenthub.topics import basic

        def read(text, lenses, **_):
            return basic.basic_reading(text, lenses), "basic"

        assert _run(sample_size=16)["reading_mode"] == "model"
        # The models refuse this install, found out by the read itself: each
        # unit is left to Basic reading, with no error.
        monkeypatch.setattr(discover, "_reader", lambda: read)
        assert _run(sample_size=16)["reading_mode"] == "basic"

    def test_what_users_want_is_organised_under_top_level_topics(self, world):
        want = _lens(_run(), "want")

        assert [topic["name"] for topic in want] == ["First half", "Second half"]
        assert _ids(want) == _all_ids()
        subtopics = [sub for topic in want for sub in topic["subtopics"]]
        assert sorted(sub["name"] for sub in subtopics) == sorted(
            theme.capitalize() for theme in WANTS
        )
        for sub in subtopics:
            theme = sub["name"].lower()
            assert sub["sessions"] == 125
            assert all(WANTS[int(sid[1:]) % 4] == theme for sid in sub["session_ids"])
        for topic in want:
            assert topic["sessions"] == sum(s["sessions"] for s in topic["subtopics"])
            assert _ids([topic]) == _ids(topic["subtopics"])

    def test_the_shortfall_lens_holds_only_sessions_with_a_shown_failure(self, world):
        short = _lens(_run(), "short")

        assert _ids(short) == [sid for sid in _all_ids() if _failed(int(sid[1:]))]
        assert sorted(topic["name"] for topic in short) == sorted(
            theme.capitalize() for theme in SHORTS
        )
        assert all(topic["outcomes"]["unresolved"] == 50 for topic in short)
        # Three subtopics or fewer are topics of their own.
        assert all(topic["subtopics"] == [] for topic in short)

    def test_a_shortfall_its_session_does_not_show_is_no_shortfall_topic(self, world):
        def reply(i):
            if i != 1:
                return _reply(i)
            # A refusal reading, quoting text this session does not hold.
            own = {k: _reply(1)[k] for k in ("lenses", "feeling", "feeling_quote")}
            out = {**_reply(5), **own}
            out["lenses"]["short"] = {
                "answer": f"Agent {SHORTS[0]} when asked (case 1)",
                "label": SHORTS[0].capitalize(),
            }
            return out

        world.reply = reply

        result = _run()

        short = _lens(result, "short")
        assert _ids(short) == [sid for sid in _all_ids() if _failed(int(sid[1:]))]
        assert sum(topic["sessions"] for topic in short) == 100
        assert all(topic["outcomes"]["unresolved"] == 50 for topic in short)
        for lens_id in ("want", "feel", "c_plan"):
            assert "s001" in _ids(_lens(result, lens_id))

    def test_three_themes_are_three_topics_largest_first(self, world):
        feel = _lens(_run(), "feel")

        assert [(topic["name"], topic["sessions"]) for topic in feel] == [
            ("Annoyed by repeated questions", 167),
            ("Pleased by a quick answer", 167),
            ("Confused by the refund rules", 166),
        ]
        assert _ids(feel) == _all_ids()

    def test_a_list_lens_is_grouped_by_its_labels_without_embedding(self, world):
        result = _run()

        plan = _lens(result, "c_plan")
        assert [(topic["name"], topic["sessions"]) for topic in plan] == [
            ("Free", 167),
            ("Pro", 167),
            (summarise.OTHER, 166),
        ]
        # One embedding call per free-answer lens; none for the list lens.
        assert len(world.embedded) == 3
        assert not any("mentions a plan" in t for call in world.embedded for t in call)

    def test_outcomes_count_every_session_of_a_topic(self, world):
        result = _run()

        for topic in result["topics"]:
            for entry in [topic, *topic["subtopics"]]:
                assert list(entry["outcomes"]) == list(OUTCOMES)
                assert sum(entry["outcomes"].values()) == entry["sessions"]
                assert entry["sessions"] == len(entry["session_ids"])
        want = _lens(result, "want")
        totals = {
            outcome: sum(topic["outcomes"][outcome] for topic in want)
            for outcome in OUTCOMES
        }
        assert totals["unresolved"] == 100
        assert totals["unclear"] == 0

    def test_no_quote_summary_or_vector_is_kept(self, world):
        result = _run()

        allowed = {
            "lens",
            "name",
            "description",
            "sessions",
            "outcomes",
            "session_ids",
            "subtopics",
        }
        for topic in result["topics"]:
            assert set(topic) == allowed
            for sub in topic["subtopics"]:
                assert set(sub) == allowed - {"lens", "subtopics"}
        text = repr(result)
        assert REFUSAL not in text
        assert "Summary of case" not in text
        assert "(case " not in text
        assert "evidence" not in text

    def test_naming_reads_the_lens_question_and_language(self, world, monkeypatch):
        contexts = []

        def name(inside, outside, *, context, spend):
            contexts.append(context)
            return _theme("\n".join(inside)).capitalize(), ""

        monkeypatch.setattr(clustering, "name_cluster", name)

        _run(agent_description="A parcel helper", naming_language="German")

        language = "Write every name and description in German."
        assert contexts
        assert all(c.startswith("Agent: A parcel helper\n") for c in contexts)
        assert all(f"\n{language}\n" in c for c in contexts)
        assert any(
            "Report question: What are users trying to do?" in c for c in contexts
        )

    def test_each_session_is_read_once_with_the_config_settings(
        self, world, monkeypatch
    ):
        from tracer.utils import pii_scrubber

        # The scanner runs; the fixed-shape patterns do the redacting.
        monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: True)
        monkeypatch.setattr(
            pii_scrubber, "scrub_pii_in_string", lambda text, **kw: text
        )
        monkeypatch.setattr(pii_scrubber, "find_pii", lambda texts: None)
        calls = []
        read = summarise.summarise

        def spy(content, lenses, **kwargs):
            calls.append((content, kwargs))
            return read(content, lenses, **kwargs)

        monkeypatch.setattr(summarise, "summarise", spy)
        spend = discover.Spend()

        _run(agent_description="A parcel helper", redact_pii=True, spend=spend)

        assert len(calls) == 500
        assert {kwargs["key"] for _, kwargs in calls} == set(_all_ids())
        assert all(kwargs["redact_pii"] is True for _, kwargs in calls)
        assert all(kwargs["spend"] is spend for _, kwargs in calls)
        assert all(
            kwargs["agent_description"] == "A parcel helper" for _, kwargs in calls
        )
        # Text to be redacted is cut clear of the values redaction replaces.
        assert world.load_options == [{"clear_cuts": True}] * 3


def _finds_nothing(texts):
    return [[] for _ in texts]


class TestRedactedText:
    @pytest.mark.parametrize(
        "presidio",
        [None, _finds_nothing],
        ids=["scanner_no_findings", "scanner_empty_results"],
    )
    def test_no_part_of_a_value_split_by_a_cut_reaches_the_model(
        self, monkeypatch, presidio
    ):
        from tracer.utils import pii_scrubber

        # Presidio's scrub changes nothing: the fixed-shape patterns redact.
        monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: True)
        monkeypatch.setattr(
            pii_scrubber, "scrub_pii_in_string", lambda text, **kw: text
        )
        monkeypatch.setattr(pii_scrubber, "find_pii", lambda texts: None)
        if presidio is not None:
            # Presidio looks and finds nothing; only the patterns find the
            # values, and the cuts are still clear of them.
            monkeypatch.setattr(pii_scrubber, "find_pii", presidio)
        lead = "Please help me track an order (case 0)."
        # A message longer than the whole budget is cut in its middle, here
        # after 2,000 characters and before its last 1,000.
        monkeypatch.setattr(units, "_message_limit", lambda *_: 3000)
        rest = (f"{CARD} " + "ccc ddd " * 200)[:1008] + "."
        ask = " ".join(
            [_straddling(lead, CARD, 2000), *["aaa bbb"] * 3000, rest],
        )
        assert len(ask) > units.SESSION_CHARS
        field_end = units.TIGHT_STEP_CHARS - len('{"note": "')
        details = _straddling("Order details:", EMAIL, field_end)
        order = {"note": details + " ccc ddd" * 20}
        image = "data:image/png;base64," + "A" * 900
        head = json.dumps({"img": image, "note": ""})[:-2]
        read_end = units.STEP_READ_CHARS - len(head)
        card = {"img": image, "note": _straddling("Card on file:", CARD, read_end)}
        tools = [("lookup_order", {}, order, True), ("read_card", {}, card, True)]
        turn = (ask, tools, "All done for you.", None)
        reader = seed.FakeReader({"s000": [turn]})
        world = World(monkeypatch, reader=reader)
        read = next(step for step in reader.steps if step["name"] == "read_card")
        # A cut falls inside each value: the turn's two, a tool field's, and
        # the end of what was read of a longer field.
        assert len(read["output"]) < read["output_chars"]
        for at, cut, value in [
            (ask.index(CARD), 2000, CARD),
            (ask.rindex(CARD), len(ask) - 1000, CARD),
            (json.dumps(order).index(EMAIL), units.TIGHT_STEP_CHARS, EMAIL),
            (json.dumps(card).index(CARD), len(read["output"]), CARD),
        ]:
            assert at < cut < at + len(value)

        _run(lenses=[LENSES[3]], sample_size=1, redact_pii=True)

        (prompt,) = world.sent
        # Built from the spans, with both tool calls.
        assert units.UNREAD_NOTE not in prompt
        assert f"[Turn 1] User: {lead}" in prompt
        assert 'Tool lookup_order {} -> {"note": "Order details:' in prompt
        assert f'Tool read_card {{}} -> {{"img": "{units.IMAGE_NOTE}' in prompt
        assert len(units.CUT_NOTE.findall(prompt.split("</content>")[0])) == 3
        assert "4111" not in prompt and "1111" not in prompt
        assert "jane.doe" not in prompt


def _raises(texts):
    raise RuntimeError("serving dropped")


def _too_few(texts):
    return [[1.0, 0.0]] * (len(texts) - 1)


def _no_vectors(texts):
    return [None] * len(texts)


def _not_finite(texts):
    return [[float("nan"), 1.0]] * len(texts)


class TestModelServing:
    def test_serving_down_uses_local_hash_without_model_download(
        self, monkeypatch, model_serving_down
    ):
        from agentic_eval.core.embeddings import embedding_manager

        # The real check, against serving that does not answer.
        world = World(monkeypatch, serving=None)
        alerts = []
        touched = []
        monkeypatch.setattr(
            embedding_manager, "mixpanel_slack_notfy", lambda *a, **k: alerts.append(a)
        )
        monkeypatch.setattr(
            type(embedding_manager.model_manager),
            "text_model",
            property(lambda self: touched.append(True)),
        )

        result = _run(sample_size=16)
        assert result["embed_model"] == "hash-v1"
        assert result["summarised"] == 16
        assert world.embedded == []
        assert alerts == []
        assert touched == []

    def test_serving_loss_does_not_mix_the_pinned_vector_space(
        self, world, monkeypatch
    ):
        from agentic_eval.core.embeddings import serving_client

        answers = iter([True])
        monkeypatch.setattr(
            serving_client, "serving_available", lambda: next(answers, False)
        )

        with pytest.raises(discover.EmbeddingsUnavailable):
            _run(pinned="serving:minilm")

        # The initial grouping succeeded. The next grouping cannot
        # silently use a different model if serving goes away.
        assert len(world.embedded) == 1
        assert sorted(world.prompts) == list(range(500))

    @pytest.mark.parametrize("embed", [_raises, _too_few, _no_vectors, _not_finite])
    def test_a_failed_pinned_embedding_is_never_replaced(
        self, world, monkeypatch, embed
    ):
        from tracer.queries import eval_clustering

        monkeypatch.setattr(eval_clustering, "embed_texts", embed)

        with pytest.raises(discover.EmbeddingsUnavailable):
            _run(pinned="serving:minilm")

    def test_vectorise_is_never_referenced(self):
        tree = ast.parse(inspect.getsource(discover))
        names = {
            node.id if isinstance(node, ast.Name) else node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Name | ast.Attribute)
        }
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import | ast.ImportFrom)
            for alias in node.names
        }
        modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }

        assert "vectorise" not in names | imported
        assert "TfidfVectorizer" not in names | imported
        assert not any(module.startswith("sklearn") for module in modules)

    def test_a_list_lens_alone_runs_without_serving(
        self, monkeypatch, model_serving_down
    ):
        world = World(monkeypatch, serving=None)

        result = _run(lenses=[LENSES[3]])

        assert [topic["name"] for topic in result["topics"]] == [
            "Free",
            "Pro",
            summarise.OTHER,
        ]
        assert world.embedded == []


class TestSample:
    def test_scope_filters_reach_the_sample_and_its_ids_reach_load_sessions(
        self, world
    ):
        _run()

        assert world.counted == [(PROJECT, "sessions", [*SCOPE, WINDOW])]
        # The sample is drawn with the filters the count resolved.
        assert world.picked == [
            (PROJECT, "sessions", [*SCOPE, WINDOW, PINNED], 500, None)
        ]
        assert _loaded(world) == _all_ids()
        assert sorted(world.prompts) == list(range(500))

    @pytest.mark.parametrize(
        "date",
        [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": ["2026-10-01T00:00:00", "2026-10-08T00:00:00"],
                },
            },
            {
                "columnId": "start_time",
                "filterConfig": {
                    "filterType": "timestamp",
                    "filterOp": "between",
                    "filterValue": ["2026-10-01T00:00:00", "2026-10-08T00:00:00"],
                },
            },
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_op": "greater_than_or_equal",
                    "filter_value": "2026-10-01T00:00:00",
                },
            },
        ],
    )
    def test_a_scope_with_its_own_date_range_keeps_it(self, world, date):
        dated = [*SCOPE, date]

        _run(scope_filters=dated, window=None)

        assert world.counted[0][2] == dated

    def test_a_date_exclusion_alone_still_reads_the_window(self):
        excluded = {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "not_between",
                "filter_value": ["2026-11-10T00:00:00", "2026-11-12T00:00:00"],
            },
        }

        filters = discover.scope_with_window([*SCOPE, excluded], (START, END))

        assert filters == [*SCOPE, excluded, WINDOW]

    def test_a_scope_without_dates_reads_the_last_thirty_days(self):
        filters = discover.scope_with_window(SCOPE)

        assert filters[:-1] == SCOPE
        config = filters[-1]["filter_config"]
        start, end = (datetime.fromisoformat(v) for v in config["filter_value"])
        assert (end - start).days == discover.WINDOW_DAYS
        assert config["filter_op"] == "between"

    @pytest.mark.parametrize(("asked", "drawn"), [(900, 500), (50, 50), (0, 500)])
    def test_the_sample_is_at_most_five_hundred(self, world, asked, drawn):
        result = _run(sample_size=asked)

        assert world.picked[0][3] == drawn
        assert _loaded(world) == _all_ids(drawn)
        assert result["sampled"] == drawn

    def test_an_empty_scope_reads_nothing(self, monkeypatch):
        world = World(monkeypatch, population=0)

        result = _run()

        assert result == {
            "population": 0,
            "sampled": 0,
            "summarised": 0,
            "topics": [],
            "unit": "sessions",
            "embed_model": "",
        }
        assert world.picked == world.loaded == world.prompts == []

    @pytest.mark.parametrize("lenses", [[], None, ["nope", {"id": "c1"}]])
    def test_no_lens_to_read_reads_nothing(self, world, lenses):
        with pytest.raises(ValueError):
            _run(lenses=lenses)

        assert world.counted == world.loaded == world.prompts == []


class TestModelErrors:
    def test_a_session_the_model_cannot_read_is_left_out(self, world):
        world.fail_reading = lambda i: InsightModelError("no") if i % 7 == 0 else None

        result = _run()

        unread = {f"s{i:03d}" for i in range(500) if i % 7 == 0}
        want = _ids(_lens(result, "want"))
        assert result["summarised"] == 500 - len(unread)
        assert not unread & set(want)
        assert len(want) == 500 - len(unread)

    @pytest.mark.parametrize("basic_only", [True, False])
    def test_a_session_that_cannot_be_redacted_is_left_out(
        self, world, monkeypatch, basic_only
    ):
        """One such session made the first sort, and the preview, fail for the
        whole project. With none that can be redacted, nothing is read."""
        from tracer.utils import pii_scrubber

        unscannable = ["(case 3)"]

        def scan(text, **kwargs):
            if any(part in text for part in unscannable):
                return pii_scrubber.UNSCANNABLE_VALUE
            return text

        monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: True)
        monkeypatch.setattr(pii_scrubber, "scrub_pii_in_string", scan)
        monkeypatch.setattr(pii_scrubber, "find_pii", lambda texts, **_: None)
        settings = {"sample_size": 60, "redact_pii": True, "basic_only": basic_only}

        result = _run(**settings)

        want = _ids(_lens(result, "want"))
        assert result["summarised"] == 59
        assert set(want) == set(_all_ids(60)) - {"s003"}

        unscannable.append("(case ")
        with pytest.raises(InsightModelError, match="could not read these sessions"):
            _run(**settings)

    def test_without_a_model_nothing_is_kept_as_it_was_written(
        self, world, monkeypatch
    ):
        """No model set up reads in basic mode, by itself: redacted first, and
        never a whole message as the summary, as when Basic was chosen."""
        from ee.agenthub.topics import read
        from tracer.utils import pii_scrubber

        def no_setup():
            raise InsightModelSetupError("fix it", "model_setup")

        monkeypatch.setattr(discover, "_reader", lambda: read.read_unit)
        monkeypatch.setattr(read.llm, "check_setup", no_setup)
        monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: True)
        monkeypatch.setattr(
            pii_scrubber,
            "scrub_pii_in_string",
            lambda text, **kwargs: text.replace("password", "<HIDDEN>"),
        )
        monkeypatch.setattr(pii_scrubber, "find_pii", lambda texts, **_: None)

        result = _run(sample_size=60, redact_pii=True, keep=True)

        readings = result["readings"]
        assert len(readings) == 60
        for reading in readings.values():
            assert reading["reading_mode"] == "basic"
            assert "password" not in str(reading) and "Please" not in str(reading)

    def test_nothing_read_is_an_error(self, world):
        world.fail_reading = lambda i: InsightModelError("no")

        with pytest.raises(InsightModelError, match="could not read these sessions"):
            _run()

        assert world.embedded == []

    def test_a_setup_error_stops_the_run(self, world, monkeypatch):
        # One worker, so no other call is in flight beside the refused one.
        monkeypatch.setattr(discover, "SUMMARISE_WORKERS", 1)
        world.fail_reading = lambda i: InsightModelSetupError("fix it", "model_setup")

        with pytest.raises(InsightModelSetupError):
            _run()

        assert world.prompts == [0]
        assert world.embedded == []


class TestRetention:
    def test_a_session_past_the_retention_or_of_unknown_arrival_is_not_read(
        self, world
    ):
        world.cutoff = CUTOFF
        # s000-s099 arrived before the cutoff, s100-s149 at no known time.
        world.arrival = lambda i: START if i < 100 else None if i < 150 else END

        result = _run()

        # The cutoff is the project's organization's.
        assert world.cutoff_asked == [ORG]
        assert sorted(world.prompts) == list(range(150, 500))
        assert result["sampled"] == 500
        assert result["summarised"] == 350
        kept = set(_all_ids()[150:])
        for topic in result["topics"]:
            assert set(topic["session_ids"]) <= kept

    def test_without_a_retention_limit_an_unknown_arrival_is_read(self, world):
        result = _run()

        assert world.cutoff_asked == [ORG]
        assert result["summarised"] == 500

    def test_an_unreadable_retention_policy_reads_nothing(self, world, monkeypatch):
        from tfc.ee_gates import RetentionPolicyUnavailable

        def unreadable(organization_id, **kwargs):
            raise RetentionPolicyUnavailable("Data retention could not be checked.")

        monkeypatch.setattr("tfc.ee_gates.trace_retention_cutoff", unreadable)

        with pytest.raises(RetentionPolicyUnavailable):
            _run()

        assert world.counted == world.loaded == world.prompts == []

    def test_a_project_that_cant_be_found_reads_nothing(self, world):
        with pytest.raises(ValueError, match="no such project"):
            discover.discover("p2", lenses=LENSES, window=(START, END))

        assert world.cutoff_asked == []
        assert world.counted == world.loaded == world.prompts == []
