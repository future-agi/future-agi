"""The measurement itself: it must be able to give a bad result, and a good one."""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from statistics import mean
from unittest.mock import AsyncMock, patch

import pytest

from ee.agent_runtime import omega_driver
from ee.agent_runtime import process as engine_process
from ee.agent_runtime.contracts import EngineFault
from ee.agent_runtime.tests.fake_engine import end, installed
from ee.falcon_ai.memory import recall, store, words
from ee.falcon_ai.memory import recall_check as check
from ee.falcon_ai.memory.fixtures import LONGER, MEMORIES, QUESTIONS
from ee.falcon_ai.prompt_builder import MAX_MEMORY_SECTION_CHARS

IDS = [memory["id"] for memory in MEMORIES]


def measured(rank, **options):
    return asyncio.run(check.measure(rank, **options))


def ranked(ids):
    async def rank(query, rows):
        return ids(query, [row["id"] for row in rows])

    return rank


TODAY = measured(None)


# ── The workspace ─────────────────────────────────────────────────────────────


def test_the_workspace_is_large_and_no_two_memories_are_the_same():
    assert len(MEMORIES) >= 300
    assert len({memory["value"] for memory in MEMORIES}) == len(MEMORIES)
    assert len({memory["key"] for memory in MEMORIES}) == len(MEMORIES)
    assert MEMORIES == sorted(MEMORIES, key=lambda one: one["updated_at"], reverse=True)
    sizes = [len(memory["value"]) for memory in MEMORIES]
    assert min(sizes) < 60 and 1_200 < max(sizes) <= 1_500 and mean(sizes) > 400


def test_the_prompt_holds_a_small_part_of_it():
    """Else a needed memory is there whatever the order is."""
    sizes = [len(memory["value"]) for memory in MEMORIES]
    assert sum(sizes) > 10 * MAX_MEMORY_SECTION_CHARS
    rows = random.Random(3).sample(MEMORIES, len(MEMORIES))
    shown = asyncio.run(check.choose(rows, "", MAX_MEMORY_SECTION_CHARS))
    assert 5 < len(check.in_prompt(shown)) < len(MEMORIES) / 10


def test_the_needed_ones_have_every_age():
    needed = {IDS.index(id_) for question in QUESTIONS for id_ in question.needs}
    fifth = len(IDS) // 5
    ages = Counter(at // fifth for at in needed)
    assert len(needed) >= 60
    assert len(ages) == 5 and max(ages.values()) - min(ages.values()) <= 1


def test_both_ways_to_ask_are_about_the_same_memories():
    """So the difference between the two tables is the wording and nothing else."""

    def needed(*kinds):
        return {id_ for q in QUESTIONS if q.kind in kinds for id_ in q.needs}

    assert needed("paraphrase", "changed") <= needed("same")


def test_the_two_wordings_differ_in_the_words_they_share_with_the_memory():
    texts = {memory["id"]: memory["value"] for memory in MEMORIES}

    def shared(question):
        words = {word for word in check._words(question.text) if len(word) > 3}
        memory = check._words(" ".join(texts[id_] for id_ in question.needs)).keys()
        return len(words & memory) / len(words)

    def average(*kinds):
        return mean(shared(q) for q in check.ASKED if q.kind in kinds)

    assert average("same") > 0.6
    # Not the questions in another language: they share next to nothing anyway.
    assert average("paraphrase", "changed") < 0.2


def test_the_questions_are_many_and_of_many_kinds():
    kinds = Counter(question.kind for question in QUESTIONS)
    assert min(kinds["same"], len(check.ASKED) - kinds["same"]) >= 60
    assert kinds["paraphrase"] >= 40 and kinds["language"] >= 10
    assert kinds["changed"] >= 8
    assert kinds["two"] >= 5 and kinds["none"] >= 4
    assert {len(q.needs) for q in QUESTIONS if q.kind == "two"} == {2}
    assert len({question.text for question in QUESTIONS}) == len(QUESTIONS)


# ── Ways that know nothing must do badly ──────────────────────────────────────


@pytest.mark.parametrize(
    "ids",
    [
        lambda query, sent: [],
        lambda query, sent: sent,
        lambda query, sent: sent[::-1],
        lambda query, sent: random.Random(query).sample(sent, len(sent)),
    ],
    ids=["names nothing", "newest first", "oldest first", "any order"],
)
def test_an_engine_that_ranks_nothing_scores_like_chance(ids):
    arm = measured(ranked(ids))
    assert arm.rate() < 0.12
    assert not check.is_clearly_better(arm, TODAY, measured(check.random_order()))
    assert 130 < mean(arm.places) < 200


def test_an_empty_ranking_is_exactly_the_result_of_today():
    assert measured(ranked(lambda query, sent: [])) == TODAY


# ── And one that knows the answer must do well ────────────────────────────────

NEEDS = {question.text: list(question.needs) for question in QUESTIONS}


def test_an_engine_that_knows_the_answer_finds_everything():
    arm = measured(ranked(lambda query, sent: NEEDS[query]))
    assert arm.rate() == 1.0
    # A question that needs two memories has them all at place 2.
    assert set(arm.places) == {1.0, 2.0}
    random_order = measured(check.random_order(), tries=2)
    assert check.is_clearly_better(arm, TODAY, random_order)


def test_a_memory_in_place_11_is_not_found():
    # Short ones, so that it is their number and not their length that ends the prompt,
    # and none of the newest, which are there anyway.
    old = [memory for memory in MEMORIES if memory["id"] not in IDS[:20]]
    short = sorted(old, key=lambda memory: len(memory["value"]))

    def ids(query, sent):
        others = [memory["id"] for memory in short if memory["id"] not in NEEDS[query]]
        return others[:10] + NEEDS[query]

    single = [
        question
        for question in check.ASKED
        if len(question.needs) == 1 and question.needs[0] not in IDS[:20]
    ]
    arm = measured(ranked(ids), questions=single)
    assert min(arm.places) == 11.0 and arm.rate() == 0.0


def test_only_all_of_the_needed_ones_count():
    double = [question for question in check.ASKED if question.kind == "two"]
    arm = measured(ranked(lambda query, sent: NEEDS[query][:1]), questions=double)
    assert arm.rate() < 0.35


@pytest.mark.parametrize("rule", [check.textbook, check.by_words])
def test_a_word_rule_knows_a_rare_word(rule):
    rows = [
        {"id": "a", "key": "day", "value": "the export of the day"},
        {"id": "b", "key": "the_retention", "value": "of the export"},
        {"id": "c", "key": "end", "value": "the end"},
    ]
    assert asyncio.run(rule("the retention of", rows))[0] == "b"
    assert asyncio.run(rule("unicorn", rows)) == []


# Without the mark a connection that an earlier test left open would fail it.
@pytest.mark.django_db(transaction=True)
def test_words_is_the_rule_that_is_shipped():
    """The table must not measure a copy."""
    asked = []

    def rule(query, texts, until=None, *, common=1.0):
        asked.append(query)
        return []

    with patch("ee.falcon_ai.memory.recall.ranked_by_words", rule):
        asyncio.run(check.by_words("from the check", MEMORIES))
        with (
            patch(
                "ee.falcon_ai.memory.recall.shown_today",
                AsyncMock(return_value=MEMORIES[:20]),
            ),
            patch("ee.falcon_ai.memory.recall.newest_memories", lambda *args: MEMORIES),
        ):
            asyncio.run(recall(None, "from a turn", 8_000, use_omega=False))
        # store.py has its own name for the same function.
    assert asked == ["from the check", "from a turn"]
    assert store.ranked_by_words is words.ranked_by_words


def test_what_counts_as_clear():
    def arm(hits):
        return check.Arm([1.0] * hits + [0.0] * (60 - hits), [1.0] * 60)

    assert check.chance(arm(10), arm(0)) == pytest.approx(2 / 2**10)
    assert check.chance(arm(10), arm(10)) == 1.0
    assert check.luck(arm(0), 0.05) == pytest.approx(1.0)
    assert check.luck(arm(60), 0.5) == pytest.approx(0.5**60)
    assert check.is_clearly_better(arm(12), arm(2), arm(3))
    assert not check.is_clearly_better(arm(5), arm(2), arm(3))
    assert not check.is_clearly_better(arm(2), arm(12), arm(3))


def test_an_engine_that_finds_only_repeated_words_gets_two_verdicts():
    """In one total the easy questions would hide the others."""
    same = {question.text for question in check.ASKED if question.kind == "same"}
    arm = measured(ranked(lambda query, sent: NEEDS[query] if query in same else []))
    arms = (arm, TODAY, measured(check.random_order(), tries=2))
    easy, others = (
        [arm.only(wanted) for arm in arms] for wanted in check.GROUPS.values()
    )
    assert len(easy[0].found) == len(same)
    assert len(easy[0].found) + len(others[0].found) == len(check.ASKED)
    assert check.verdict("x", *easy).startswith('"x" is clearly better')
    assert check.verdict("x", *others).startswith('"x" is NOT clearly better')


def test_what_is_shipped_finds_nearly_every_memory_by_its_own_words():
    """And the textbook does, or "no worse than the textbook" would say nothing."""
    textbook, words = measured(check.textbook), measured(check.by_words)
    for arm in (textbook, words):
        assert arm.only(check.GROUPS["In the memory's own words"]).rate() > 0.9
    assert "NOT better than" in check.comparison("a", words, "b", textbook)
    assert "clearly better than" in check.comparison("a", words, "b", TODAY)
    assert "WORSE than" in check.comparison("a", TODAY, "b", words)


def test_a_longer_message_hides_no_memory():
    """The sum over a whole message, as in the textbook, loses most of them."""
    shapes = ["1,000 words, in the middle", "below a log"]
    table = asyncio.run(check.longer_messages(shapes)).splitlines()[-2:]
    for line, most in zip(table, (30, 50), strict=True):
        textbook, words = map(int, line.split()[-2:])
        assert textbook < most and words >= 62, line


def test_the_question_stands_where_the_name_says():
    for name, put in LONGER.items():
        before, _, after = put("THE QUESTION?").partition("THE QUESTION?")
        left, right = len(before.split()), len(after.split())
        assert {
            "start": left == 0 and right > 900,
            "middle": abs(left - right) < 40,
            "end": right == 0,
            "stop": before.rstrip()[-1:].isalpha() and left > 400 < right,
            "log": right == 0 and before.count("\n") == 70,
            "JSON": left == 0 and after.count("\n") > 200,
        }[name.split()[-1]], name


# ── No engine, no numbers ─────────────────────────────────────────────────────


def test_a_fault_is_not_measured_as_recency():
    async def broken(query, rows):
        raise EngineFault("engine_timeout")

    with pytest.raises(EngineFault):
        measured(broken)


@pytest.fixture
def quick(monkeypatch):
    """The parts of the table that have tests of their own, made short."""

    async def longer_messages():
        return "longer messages"

    monkeypatch.setattr(check, "RANDOM_ORDERS", 1)
    monkeypatch.setattr(check, "longer_messages", longer_messages)


def test_without_an_engine_it_says_what_is_missing(
    settings, monkeypatch, capsys, quick
):
    settings.OMEGA_ENGINE_NODE = settings.OMEGA_ENGINE_BUNDLE = ""
    absent = engine_process.OmegaProcess("memory")
    monkeypatch.setitem(engine_process._processes, "memory", absent)
    assert asyncio.run(check.main()) == 1
    out, err = capsys.readouterr()
    # The rest of the table is there, and one line says why it is not complete.
    assert out.count("\nwords ") == 2 and "\nengine " not in out
    assert err.count("\n") == 1 and "not in the table" in err
    assert "OMEGA_ENGINE_NODE" in err and "OMEGA_ENGINE_BUNDLE" in err
    end(absent)


@pytest.fixture
def named_files(settings, tmp_path):
    """Two files that exist, so that only the engine itself can be at fault."""
    for name in ("OMEGA_ENGINE_NODE", "OMEGA_ENGINE_BUNDLE"):
        (tmp_path / name).write_text("")
        setattr(settings, name, str(tmp_path / name))


def test_an_engine_that_does_not_start_is_named(named_files):
    with installed("memory", "--exit-at-start", ready=False):
        with pytest.raises(check.NoEngine, match="engine_not_ready|engine_paused"):
            asyncio.run(check.wait_for_engine(seconds=2.0))


def test_one_slow_ranking_does_not_end_the_measurement(named_files, monkeypatch):
    faults = [EngineFault("engine_timeout"), EngineFault("engine_lost")]
    real = omega_driver.rank_memories

    async def rank(query, records, limit):
        if query == "question" and faults:
            raise faults.pop()
        return await real(query, records, limit)

    monkeypatch.setattr(omega_driver, "rank_memories", rank)
    rows = [{**MEMORIES[0], "id": id_} for id_ in ("a", "b")]
    with installed("memory"):
        assert asyncio.run(check.engine("question", rows)) == ["b", "a"]
        faults[:] = [EngineFault("engine_timeout")] * 5
        with pytest.raises(check.NoEngine, match="engine_timeout"):
            asyncio.run(check.engine("question", rows))


def test_a_bad_engine_and_a_bad_rule_are_called_bad(
    named_files, capsys, monkeypatch, quick
):
    """A real child on a real socket that ranks the oldest first, whatever is asked."""
    with installed("memory"):
        assert asyncio.run(check.main()) == 0
        out = capsys.readouterr().out
        assert '"engine" is WORSE than "words"' in out
        assert '"words" is clearly better than the newest 20' in out
        monkeypatch.setattr(check, "by_words", ranked(lambda query, sent: sent[::-1]))
        assert asyncio.run(check.main()) == 1
        bad = capsys.readouterr().out
    assert bad.count('"words" is NOT clearly better') == 2
    assert '"words" is WORSE than "textbook words"' in bad
    for name, wanted in check.GROUPS.items():
        assert f"{name}: {len(list(filter(wanted, check.ASKED)))} questions" in out
