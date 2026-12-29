"""What a Topics number measures (tracer/services/topics/measures.py).

value() over seeded facts for every built-in id, eval pass rates and their
fallback to the mean score, attribute rates and means, id parsing, and the
E08 catalog's groups. Facts are written through topics-2's store.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from model_hub.models.choices import AnnotationTypeChoices
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.topics import TopicConfig, TopicSessionFact
from tracer.services import score_analytics
from tracer.services.topics import measures, store
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

pytestmark = pytest.mark.django_db

NOW = timezone.now().replace(microsecond=0)


def fact(project, **fields):
    started = fields.pop("started_at", NOW - timedelta(hours=1))
    row = {
        "user_id": "",
        "started_at": started,
        "last_seen_at": started,
        "summary": "A session",
        "lens_readings": {},
        "outcome": "resolved",
        "sentiment": None,
        "feeling": "",
        "failure_present": False,
        "failure_mode": "",
        "signals": {},
        "no_tool": False,
        "silent_failure": False,
        "language": "",
        "quotes": [],
        "broke_turn": None,
        "metrics": {},
        "attrs": {},
        "evals": {},
        "embeddings": {},
        "embed_model": "hash-v1",
        "reading_mode": "model",
        "read_at": started,
    }
    row.update(fields)
    return store.upsert_fact(project, "sessions", str(uuid.uuid4()), **row)


def all_facts(project):
    return TopicSessionFact.objects.filter(project=project, deleted=False)


@pytest.fixture
def seeded(observe_project):
    """Ten facts with known outcomes, feelings, signals and metrics."""
    outcomes = [
        "resolved",
        "resolved",
        "resolved",
        "resolved",
        "partially_resolved",
        "escalated",
        "escalated",
        "unresolved",
        "abandoned",
        "unclear",
    ]
    feelings = [
        "satisfied",
        "satisfied",
        "frustrated",
        "confused",
        "",
        "",
        "",
        "",
        "",
        "neutral",
    ]
    for i, outcome in enumerate(outcomes):
        fact(
            observe_project,
            outcome=outcome,
            feeling=feelings[i],
            sentiment=(i % 5) + 1 if i < 8 else None,
            failure_present=i == 9,
            signals={
                "reasked": int(i < 3),
                "corrected": int(i == 0),
                "left_mid": 0,
                "asked_human": 1 if i == 5 else 0,
            },
            metrics=(
                {
                    "cost_usd": 0.01 * (i + 1),
                    "latency_ms": 100 * (i + 1),
                    "error_count": int(i in (1, 2)),
                }
                if i < 9
                else {}
            ),
        )
    return observe_project


EXPECTED = {
    "resolution_rate": 4 / 10,
    "ended_badly": 4 / 10,
    "escalation_rate": 2 / 10,
    "unresolved_rate": 2 / 10,
    # error_count > 0 on two; the tenth has no count but a failure.
    "error_share": 3 / 10,
    "cost_per_session": sum(0.01 * (i + 1) for i in range(9)) / 9,
    "latency_p50": 500.0,
    "latency_p95": 860.0,
    "sentiment_avg": (1 + 2 + 3 + 4 + 5 + 1 + 2 + 3) / 8,
    "signal_reasked": 3 / 10,
    "signal_corrected": 1 / 10,
    "signal_left_mid": 0.0,
    "signal_asked_human": 1 / 10,
    # Over the five facts with a feeling.
    "frustrated_share": 1 / 5,
    "satisfied_share": 2 / 5,
    "confused_share": 1 / 5,
}


@pytest.mark.parametrize("measure_id", sorted(EXPECTED))
def test_value_of_every_builtin(seeded, measure_id):
    assert measures.value(measure_id, all_facts(seeded)) == pytest.approx(
        EXPECTED[measure_id]
    )


@pytest.mark.parametrize("measure_id", sorted(EXPECTED))
def test_reduce_python_agrees_with_value(seeded, measure_id):
    rows = list(
        all_facts(seeded).values(
            "outcome",
            "feeling",
            "sentiment",
            "failure_present",
            "signals",
            "metrics",
            "attrs",
            "evals",
        )
    )
    assert measures.reduce_python(measure_id, rows) == pytest.approx(
        EXPECTED[measure_id]
    )


def test_value_is_none_with_nothing_to_read(observe_project):
    assert measures.value("resolution_rate", all_facts(observe_project)) is None
    fact(observe_project)
    assert measures.value("cost_per_session", all_facts(observe_project)) is None
    assert measures.value("frustrated_share", all_facts(observe_project)) is None


def test_the_old_sentiment_id_reads_sentiment_avg(seeded):
    assert measures.value("sentiment", all_facts(seeded)) == pytest.approx(
        EXPECTED["sentiment_avg"]
    )


# ── Evals and attributes ────────────────────────────────────────────────────
def test_eval_pass_rate_and_its_fallback_to_the_mean_score(observe_project):
    passing = str(uuid.uuid4())
    scored = str(uuid.uuid4())
    for passed in (True, True, False, None):
        fact(observe_project, evals={passing: {"passed": passed, "score": None}})
    for score in (0.2, 0.6):
        fact(observe_project, evals={scored: {"passed": None, "score": score}})
    facts = all_facts(observe_project)
    assert measures.value(f"eval:{passing}", facts) == pytest.approx(2 / 3)
    assert measures.value(f"eval:{scored}", facts) == pytest.approx(0.4)
    assert measures.unit_of(f"eval:{passing}") == "pct"
    assert measures.higher_is_better(f"eval:{passing}") is True


def test_attribute_rate_and_mean(observe_project):
    for value in (True, True, False, "maybe"):
        fact(observe_project, attrs={"thumbs_down": value, "items": 3})
    fact(observe_project, attrs={"items": 5})
    facts = all_facts(observe_project)
    assert measures.value("attr:thumbs_down", facts) == pytest.approx(2 / 3)
    assert measures.value("attr:items", facts) == pytest.approx((3 * 4 + 5) / 5)
    assert measures.higher_is_better("attr:thumbs_down") is False
    assert measures.higher_is_better("attr:plan_tier") is True
    # thumbs_down_rate reads the project's thumbs-down attribute.
    assert measures.value("thumbs_down_rate", facts) == pytest.approx(2 / 3)


@pytest.fixture
def voted(observe_project):
    """Nine sessions, an hour apart; every third voted, the 2nd newest first.
    A vote is written after the session was read, so its row is the table's
    last: a sample in the table's own order would not hold it."""
    hours = range(1, 10)
    made = {
        h: fact(observe_project, started_at=NOW - timedelta(hours=h)) for h in hours
    }
    for h in (2, 5, 8):
        row = made[h]
        row.attrs = {"thumbs_down": h != 5, "thumbs_up": False, "beta": True}
        row.save(update_fields=["attrs"])
    return all_facts(observe_project)


def test_the_thumbs_down_attribute_is_found_in_the_newest_facts(voted, monkeypatch):
    monkeypatch.setattr(measures, "SAMPLE_SIZE", 2)
    monkeypatch.setattr(measures, "_voted_key", lambda newest: None)
    assert measures.resolve_thumbs("thumbs_down_rate", voted) == "attr:thumbs_down"
    assert measures.value("thumbs_down_rate", voted) == pytest.approx(2 / 3)


def test_a_rare_thumbs_down_vote_is_looked_for_past_the_sample(voted, monkeypatch):
    monkeypatch.setattr(measures, "SAMPLE_SIZE", 1)
    assert measures.resolve_thumbs("thumbs_down_rate", voted) == "attr:thumbs_down"
    # No further than the newest VOTES_MAX_UNITS.
    monkeypatch.setattr(measures, "VOTES_MAX_UNITS", 1)
    assert measures.resolve_thumbs("thumbs_down_rate", voted) is None


def test_only_yes_no_votes_under_a_readable_key_are_thumbs_down(observe_project):
    """Found in the database or in the sample, a key counts the same."""
    fact(observe_project, attrs={"thumbs_down": "maybe", "thumbs_up": True})
    fact(observe_project, attrs={"fi.skill.files_read.thumbs_down": True})
    facts = all_facts(observe_project)
    assert measures.resolve_thumbs("thumbs_down_rate", facts) is None
    fact(observe_project, attrs={"annotation.Thumbs": False})
    assert measures._voted_key(facts.order_by("-started_at")) == "annotation.Thumbs"
    fact(observe_project, attrs={"user.thumbs-down": True})
    fact(observe_project, attrs={"user.thumbs-down": False})
    # The one most sessions hold.
    assert measures._voted_key(facts.order_by("-started_at")) == "user.thumbs-down"


# ── Thumbs annotations (stored as words; true is up) ────────────────────────
def votes_on(project, key, values):
    for vote in values:
        fact(project, attrs={key: vote})
    return all_facts(project)


def sample_of(project):
    return list(
        all_facts(project).values(
            "metrics", "sentiment", "attrs", "evals", "reading_mode", "feeling"
        )
    )


def offered(project) -> list[str]:
    catalog = measures.build_catalog(project, "want", sample_of(project), "sessions")
    return item_ids(catalog, "builtin")


def test_annotation_thumbs_words_are_votes(observe_project):
    facts = votes_on(observe_project, "annotation.Thumbs", ["down"] * 3 + [True])
    assert measures.resolve_thumbs("thumbs_down_rate", facts) == (
        "thumbs:annotation.Thumbs"
    )
    assert measures.reading("thumbs_down_rate", facts) == (pytest.approx(0.75), 4)


MIXED = ["down", False, "DOWN", "up", True, "maybe", 3]


def test_words_and_booleans_on_one_annotation_key(observe_project):
    facts = votes_on(observe_project, "annotation.Thumbs", MIXED)
    assert measures.reading("thumbs_down_rate", facts) == (pytest.approx(3 / 5), 5)
    resolved = measures.resolve_thumbs("thumbs_down_rate", facts)
    row = facts.order_by().aggregate(**measures.aggregates(resolved))
    assert measures.rate_counts(resolved, row) == (3, 5)


def test_votes_read_the_same_in_sql_and_python(observe_project):
    facts = votes_on(observe_project, "annotation.Thumbs", MIXED)
    rows = list(facts.values("attrs"))
    sql = measures.reading("thumbs_down_rate", facts)
    python = measures.reading_python("thumbs_down_rate", rows)
    assert sql[1] == python[1] == 5
    assert sql[0] == pytest.approx(python[0])
    resolved = "thumbs:annotation.Thumbs"
    row = facts.order_by().aggregate(**measures.aggregates(resolved))
    units = [measures._unit_value(resolved, unit) for unit in rows]
    assert sum(u for u in units if u is not None) == pytest.approx(
        row["m_v"] * row["m_n"]
    )
    assert row["m_b"] == row["m_n"] == 5


def test_a_word_vote_is_found_past_the_sample(observe_project, monkeypatch):
    facts = votes_on(observe_project, "annotation.Thumbs", ["down", "up", "Down"])
    monkeypatch.setattr(measures, "SAMPLE_SIZE", 0)
    assert measures._voted_key(facts.order_by("-started_at")) == "annotation.Thumbs"
    assert measures.resolve_thumbs("thumbs_down_rate", facts) == (
        "thumbs:annotation.Thumbs"
    )
    assert "thumbs_down_rate" in offered(observe_project)


def test_the_database_pick_counts_both_forms_of_a_key(observe_project, monkeypatch):
    """Each form of a key is a row of its own: only their sum outnumbers the
    SDK key's three votes."""
    votes_on(observe_project, "annotation.Thumbs", ["down", "down", True, True])
    facts = votes_on(observe_project, "user.thumbs-down", [True, False, True])
    monkeypatch.setattr(measures, "SAMPLE_SIZE", 0)
    picked = measures._voted_key(facts.order_by("-started_at"))
    assert picked == "annotation.Thumbs"
    assert picked == measures.thumbs_key(facts.values_list("attrs", flat=True))


@pytest.mark.parametrize(
    "stored, expected",
    [
        # As the span drawer stores them: 3 down, 3 up.
        (["True", "false", "1", "0", "Down", "UP"], (0.5, 6)),
        # Catches an up/down swap of any one word set.
        (["False", "0", "down", "true"], (0.75, 4)),
        # Stored text that is not a vote word is no vote.
        (["False", "0", "down", "true", "no", "yes", "do wn"], (0.75, 4)),
        # Padded words are trimmed, as score analytics reads them.
        (["False", "0", "down", "true", " down", "UP\n"], (4 / 6, 6)),
    ],
)
def test_the_span_drawers_stored_shapes_are_votes(observe_project, stored, expected):
    facts = votes_on(observe_project, "annotation.Thumbs", stored)
    rate, n = expected
    assert measures.reading("thumbs_down_rate", facts) == (pytest.approx(rate), n)
    rows = list(facts.values("attrs"))
    assert measures.reading_python("thumbs_down_rate", rows) == (
        pytest.approx(rate),
        n,
    )


def test_a_padded_word_vote_is_found_past_the_sample(observe_project, monkeypatch):
    facts = votes_on(observe_project, "annotation.Thumbs", [" down", "Up\t"])
    monkeypatch.setattr(measures, "SAMPLE_SIZE", 0)
    assert measures._voted_key(facts.order_by("-started_at")) == "annotation.Thumbs"


@pytest.mark.parametrize(
    "stored",
    [True, False, "up", "DOWN", " down", "Up\n", "1", "0", "yes", "no", "maybe", 3],
)
def test_topics_votes_read_thumbs_as_score_analytics_does(stored):
    thumb = score_analytics.categorical_values(
        {"value": stored}, AnnotationTypeChoices.THUMBS_UP_DOWN.value
    )
    vote = measures.vote_of(stored)
    assert thumb == ([] if vote is None else ["down" if vote == 1.0 else "up"])


def test_non_vote_values_and_keys_are_not_votes(observe_project):
    votes_on(observe_project, "annotation.thumb_reason", ["great", "maybe"])
    votes_on(observe_project, "annotation.thumbs_choice", ["yes", "no"])
    votes_on(observe_project, "annotation.thumb_score", [1, 0])
    facts = votes_on(observe_project, "thumbs_down", ["down"])
    assert measures.resolve_thumbs("thumbs_down_rate", facts) is None


def test_a_thumbs_label_not_named_thumb_is_not_picked(observe_project):
    facts = votes_on(observe_project, "annotation.Helpful", ["up", "down"])
    assert measures.resolve_thumbs("thumbs_down_rate", facts) is None
    assert measures._voted_key(facts.order_by("-started_at")) is None
    assert "thumbs_down_rate" not in offered(observe_project)


def test_explicit_annotation_attr_and_sdk_keys_keep_their_reading(observe_project):
    facts = votes_on(observe_project, "annotation.Thumbs", [True, False, "down"])
    assert measures.value("attr:annotation.Thumbs", facts) == pytest.approx(0.5)
    assert measures.higher_is_better("attr:annotation.Thumbs") is True
    # The annotation. prefix decides: a key naming thumbs-down is still an
    # annotation's, where true is up.
    precedence = [{"attrs": {"annotation.thumbs_down": True}}]
    assert measures.votes_id("annotation.thumbs_down") == (
        "thumbs:annotation.thumbs_down"
    )
    assert measures.reading_python("thumbs_down_rate", precedence) == (0.0, 1)
    # An SDK key keeps true as down.
    sdk = [{"attrs": {"thumbs_down": vote}} for vote in (True, True, False)]
    assert measures.votes_id("thumbs_down") == "attr:thumbs_down"
    assert measures.reading_python("thumbs_down_rate", sdk) == (
        pytest.approx(2 / 3),
        3,
    )


def test_an_annotation_key_naming_thumbs_down_reads_true_as_up(observe_project):
    facts = votes_on(observe_project, "annotation.thumbs_down", [True])
    assert measures.resolve_thumbs("thumbs_down_rate", facts) == (
        "thumbs:annotation.thumbs_down"
    )
    assert measures.reading("thumbs_down_rate", facts) == (0.0, 1)


# ── Ids ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "junk",
    [
        "",
        "Resolution Rate",
        "eval:123",
        "eval:not-a-uuid-at-all-0000000000000000",
        "attr:",
        "attr:x' OR 1=1 --",
        "attr:plan;DROP TABLE tracer_topic",
        'attr:a"b',
        "thumbs:annotation.Thumbs",
        "nothing",
        None,
        42,
    ],
)
def test_parse_id_rejects_junk_and_sql_looking_keys(junk):
    with pytest.raises(ValueError):
        measures.parse_id(junk)


@pytest.mark.parametrize(
    "key",
    ["fi", "fi.skill", "fi.skill.files_read.dropped_count", "x.fi.skill.files_read"],
)
def test_parse_id_refuses_a_skill_file_read_key(observe_project, key):
    with pytest.raises(ValueError, match=RESERVED_KEY_MESSAGE):
        measures.parse_id(f"attr:{key}")
    # The SQL read refuses it the same way.
    with pytest.raises(ValueError, match=RESERVED_KEY_MESSAGE):
        measures.value(f"attr:{key}", all_facts(observe_project))


def test_parse_id_accepts_known_shapes():
    eid = str(uuid.uuid4())
    assert measures.parse_id("resolution_rate") == "resolution_rate"
    assert measures.parse_id("sentiment") == "sentiment_avg"
    assert measures.parse_id(f"eval:{eid.upper()}") == f"eval:{eid}"
    assert measures.parse_id("attr:gen_ai.request.plan") == "attr:gen_ai.request.plan"
    assert measures.parse_id("attr:annotation.Thumbs") == "attr:annotation.Thumbs"


def test_units_and_directions():
    assert measures.unit_of("cost_per_session") == "usd"
    assert measures.unit_of("latency_p95") == "ms"
    assert measures.unit_of("sentiment_avg") == "score"
    assert measures.higher_is_better("ended_badly") is False
    assert measures.higher_is_better("resolution_rate") is True
    with pytest.raises(ValueError):
        measures.unit_of("nothing")


# ── The catalog (E08) ───────────────────────────────────────────────────────
def group_ids(catalog):
    return [group["id"] for group in catalog["groups"]]


def item_ids(catalog, group):
    return [i["id"] for g in catalog["groups"] if g["id"] == group for i in g["items"]]


def test_signals_are_hidden_when_only_basic_reading_ran(observe_project):
    fact(observe_project, reading_mode="basic", signals={"reasked": 0})
    catalog = measures.build_catalog(
        observe_project,
        "want",
        list(
            all_facts(observe_project).values(
                "metrics", "sentiment", "attrs", "evals", "reading_mode", "feeling"
            )
        ),
        "sessions",
    )
    assert "signals" not in group_ids(catalog)
    fact(observe_project, reading_mode="model")
    catalog = measures.catalog(observe_project, "short")
    assert "signals" in group_ids(catalog)
    assert item_ids(catalog, "signals") == [
        "signal_reasked",
        "signal_corrected",
        "signal_left_mid",
        "signal_asked_human",
    ]


def test_the_groups_read_in_the_designs_order(observe_project):
    fact(observe_project, reading_mode="model")
    catalog = measures.catalog(observe_project, "want")
    labels = [group["label"] for group in catalog["groups"]]
    assert labels[0] == "Built in"
    assert labels[-1] == "Detected from behaviour"
    assert "This grouping" not in labels


def test_feelings_only_on_the_feel_lens_and_listed_first(observe_project):
    fact(observe_project)
    assert "feelings" not in group_ids(measures.catalog(observe_project, "want"))
    feel = measures.catalog(observe_project, "feel")
    assert group_ids(feel)[0] == "feelings"
    assert feel["default"] == "resolution_rate"


def test_short_defaults_to_ended_badly_listed_first(observe_project):
    fact(observe_project)
    catalog = measures.catalog(observe_project, "short")
    assert catalog["default"] == "ended_badly"
    # Falls short's own measure leads alone under This grouping; the rest
    # are Built in (the design's Measure menu).
    assert catalog["groups"][0]["label"] == "This grouping"
    assert item_ids(catalog, "grouping") == ["ended_badly"]
    builtin = item_ids(catalog, "builtin")
    assert builtin[:3] == ["resolution_rate", "escalation_rate", "unresolved_rate"]
    assert "ended_badly" not in builtin
    defaults = [i["id"] for g in catalog["groups"] for i in g["items"] if i["default"]]
    assert defaults == ["ended_badly"]
    assert (
        catalog["caption"]
        == "Options come from this project’s evals and span attributes."
    )


def test_cost_latency_sentiment_and_thumbs_only_with_data(observe_project):
    fact(observe_project)
    bare = item_ids(measures.catalog(observe_project, "want"), "builtin")
    for absent in (
        "cost_per_session",
        "latency_p50",
        "sentiment_avg",
        "thumbs_down_rate",
    ):
        assert absent not in bare
    TopicConfig.objects.create(project=observe_project)
    fact(
        observe_project,
        metrics={"cost_usd": 0.1, "latency_ms": 900},
        sentiment=4,
        attrs={"thumbs_down": True},
    )
    from django.core.cache import cache

    cache.delete(f"topics-measures:{observe_project.id}:want")
    full = measures.catalog(observe_project, "want")
    builtin = item_ids(full, "builtin")
    for present in (
        "cost_per_session",
        "latency_p50",
        "latency_p95",
        "sentiment_avg",
        "thumbs_down_rate",
    ):
        assert present in builtin
    labels = {i["id"]: i["label"] for g in full["groups"] for i in g["items"]}
    assert labels["cost_per_session"] == "Cost per session"
    # The thumbs-down attribute is the thumbs measure, not a second item.
    assert "attr:thumbs_down" not in item_ids(full, "attributes")


def test_evals_and_attributes_groups(observe_project, eval_template):
    config = CustomEvalConfig.objects.create(
        project=observe_project, eval_template=eval_template, name="Task completion"
    )
    gone = CustomEvalConfig.objects.create(
        project=observe_project, eval_template=eval_template, name="Old", deleted=True
    )
    fact(
        observe_project,
        evals={str(config.id): {"passed": True}, str(gone.id): {"passed": False}},
        attrs={
            "plan_seats": 4,
            "is_trial": True,
            "model": "gpt",
            "annotation.quality": 3,
        },
    )
    catalog = measures.catalog(observe_project, "want")
    evals = [i for g in catalog["groups"] if g["id"] == "evals" for i in g["items"]]
    assert [(i["id"], i["label"]) for i in evals] == [
        (f"eval:{config.id}", "Eval · Task completion")
    ]
    attributes = {
        i["id"]: i
        for g in catalog["groups"]
        if g["id"] == "attributes"
        for i in g["items"]
    }
    assert attributes["attr:is_trial"]["label"] == "Is trial rate"
    assert attributes["attr:is_trial"]["unit"] == "pct"
    assert attributes["attr:plan_seats"]["unit"] == "score"
    assert attributes["attr:annotation.quality"]["label"] == "Annotation · quality"
    # System dims are for Split by, not measures.
    assert "attr:model" not in attributes


def test_the_catalog_names_the_unit_of_a_trace_project(observe_project):
    TopicConfig.objects.create(project=observe_project, unit="traces")
    fact(observe_project, metrics={"cost_usd": 0.1})
    catalog = measures.catalog(observe_project, "want")
    labels = {i["id"]: i["label"] for g in catalog["groups"] for i in g["items"]}
    assert labels["cost_per_session"] in ("Cost per run", "Cost per call")
    assert labels["resolution_rate"] in ("Task completed", "Call resolved")


def test_describe_names_an_unlisted_builtin_in_the_project_words(observe_project):
    # No unit was model-read, so the catalog leaves the signals out; the
    # built-in fallback still names them in the project's words.
    TopicConfig.objects.create(project=observe_project, unit="traces")
    meta = measures.describe(observe_project, "signal_left_mid")
    assert meta["label"] in ("Left mid-run", "Left mid-call")
    assert meta["unit"] == "pct"
    assert meta["higher_is_better"] is False


# ── Words of a project that counts runs or calls ────────────────────────────
SESSIONS = SimpleNamespace(source="")
RUNS = SimpleNamespace(source="")
CALLS = SimpleNamespace(source="simulator")


def test_builtin_words_follow_the_unit():
    session = measures.unit_words(SESSIONS, "sessions")
    run = measures.unit_words(RUNS, "traces")
    call = measures.unit_words(CALLS, "traces")
    assert measures.builtin_words("resolution_rate", session) == (
        "Resolution rate",
        "Ended with what the user came for",
    )
    assert measures.builtin_words("resolution_rate", run)[0] == "Task completed"
    assert measures.builtin_words("resolution_rate", call)[0] == "Call resolved"
    assert measures.builtin_words("escalation_rate", call)[0] == "Transfer rate"
    # The outcome measures name the buckets as the outcome bars do on runs
    # (Returned, Failed); "Escalation rate" there named one bucket two ways.
    assert measures.builtin_words("escalation_rate", run)[0] == "Return rate"
    assert measures.builtin_words("unresolved_rate", run)[0] == "Failure rate"
    assert measures.builtin_words("ended_badly", run)[0] == "Ended badly"
    assert measures.builtin_words("ended_badly", run)[1].startswith(
        "Returned or failed"
    )
    assert measures.builtin_words("ended_badly", call)[1].startswith(
        "Transferred or unresolved"
    )
    assert measures.builtin_words("unresolved_rate", call)[0] == "Unresolved rate"
    assert measures.builtin_words("signal_left_mid", run)[0] == "Left mid-run"
    assert measures.builtin_words("signal_left_mid", call)[0] == "Left mid-call"
    assert measures.builtin_words("cost_per_session", call)[0] == "Cost per call"


def test_builtin_hints_speak_of_the_projects_unit():
    session = measures.unit_words(SESSIONS, "sessions")
    run = measures.unit_words(RUNS, "traces")
    call = measures.unit_words(CALLS, "traces")
    assert measures.builtin_words("signal_reasked", session)[1] == (
        "The user sent the same request again in the session"
    )
    assert measures.builtin_words("signal_reasked", run)[1] == (
        "The user sent the same request again in the run"
    )
    assert measures.builtin_words("frustrated_share", run)[1] == (
        "Share of these runs where the user ended frustrated"
    )
    # A call is the caller's: no "user", no "session".
    for measure_id in (
        "resolution_rate",
        "unresolved_rate",
        "signal_reasked",
        "signal_corrected",
        "frustrated_share",
        "satisfied_share",
        "confused_share",
    ):
        hint = measures.builtin_words(measure_id, call)[1]
        assert "user" not in hint and "session" not in hint, (measure_id, hint)
    assert measures.builtin_words("unresolved_rate", call)[1] == (
        "Ended without what the caller came for, or the caller hung up"
    )


def test_outcome_words_follow_the_unit():
    assert measures.outcome_words(SESSIONS, "sessions") == {
        "resolved": "Resolved",
        "partial": "Partly",
        "escalated": "Escalated",
        "unresolved": "Unresolved",
        "unclear": "Unclear",
    }
    run = measures.outcome_words(RUNS, "traces")
    assert run["resolved"] == "Completed"
    assert run["partial"] == "Partly"
    assert run["escalated"] == "Returned"
    assert run["unresolved"] == "Failed"
    assert measures.outcome_words(CALLS, "traces")["escalated"] == "Transferred"


def test_signal_labels_match_the_measure_menu():
    assert measures.signal_labels(SESSIONS, "sessions") == {
        "reasked": "Re-asked",
        "corrected": "Corrected the agent",
        "left_mid": "Left mid-conversation",
        "asked_human": "Asked for a human",
    }
    calls = measures.signal_labels(CALLS, "traces")
    assert calls["left_mid"] == "Left mid-call"
    assert calls["asked_human"] == "Asked for a person"
