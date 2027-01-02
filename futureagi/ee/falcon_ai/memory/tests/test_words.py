"""The word rule alone: which words count as the same, and what a long message asks."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from ee.falcon_ai.memory import words
from ee.falcon_ai.memory.fixtures import LONGER
from ee.falcon_ai.memory.words import ranked_by_words

OTHERS = [
    ("tone", "Answer in short sentences."),
    ("release", "We ship on Tuesday before noon, the build takes an hour."),
    ("invoice", "Invoices leave on the second working day of the month."),
]


def best(question, *memories):
    """The first of ``memories`` and ``OTHERS`` for a question, or None."""
    texts = [(key, f"{key}: {value}") for key, value in (*OTHERS, *memories)]
    return next(iter(ranked_by_words(question, texts)), None)


# ── Words that are the same ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "asked, saved",
    [
        ("policy", "policies"),
        ("policies", "policy"),
        ("exports", "export"),
        ("classes", "class"),
        ("returning", "returned"),
        ("grading", "grades"),
        ("grade", "graded"),
        ("ship", "shipped"),
        ("labels", "labelled"),
        ("calls", "calling"),
        ("approve", "approval"),
        ("month", "monthly"),
        ("translate", "translations"),
        ("annotators", "annotation"),
        # The start of a longer word.
        ("deploy", "deployment"),
        ("Rückgabe", "Rückgaben"),
        # Written in another way.
        ("STRASSE", "Straße"),
        ("Caf\u00e9", "cafe\u0301"),
        ("ΟΔΟΣ", "οδος"),
    ],
)
def test_a_word_finds_its_other_forms(asked, saved):
    assert best(f"What about {asked}?", ("wanted", f"Something on {saved} here.")) == (
        "wanted"
    )


@pytest.mark.parametrize(
    "asked, saved",
    [
        # Short ones do not count as the start of a word, long ones not as its end.
        ("cap", "capital"),
        ("port", "export"),
        ("sing", "s"),
        ("need", "ne"),
        ("analysis", "analyst"),
        ("KES-20417", "KET-20533"),
        # They differ in a vowel sign only: rule, and a name.
        ("नीति", "नीता"),
    ],
)
def test_a_word_does_not_find_another_word(asked, saved):
    assert best(asked, ("wrong", f"xx {saved} xx")) is None


def test_filler_words_find_nothing():
    """Else a question is answered by whatever memory has "how" and "the" in it."""
    fillers = "How do I get it to be like that, and what should we do about this?"
    assert best(fillers, ("filler", fillers)) is None
    question = "How do we do the export?"
    assert (
        best(
            question,
            ("filler", "How we do the thing is how we do it."),
            ("wanted", "An export is a file."),
        )
        == "wanted"
    )


def test_names_in_capitals_are_no_fillers():
    wanted = ("wanted", "The US shop is closed on Sunday.")
    assert best("When is the US closed?", wanted, ("us", "Tell us on Monday.")) == (
        "wanted"
    )
    assert best("US", wanted) == "wanted" and best("us", wanted) is None


def test_a_common_word_adds_but_does_not_match_alone():
    texts = [(f"team_{number}", "a report for the team") for number in range(30)]
    texts += [("wanted", "a refund for the team"), ("other", "a refund for some one")]
    ranked = ranked_by_words("refund of the team", texts, common=0.25)
    assert ranked == ["wanted", "other"]
    assert len(ranked_by_words("refund of the team", texts)) == len(texts)
    # A few may always share a word: a quarter of seven is less than two.
    few = [(number, "a refund") for number in range(5)] + [(9, "x"), (10, "y")]
    assert len(ranked_by_words("refund", few, common=0.25)) == 5


def test_a_sentence_of_common_words_gives_no_score():
    """What the first sentence asks decides, not how well a text fits the second."""
    report = "weekly report latency tokens errors cost region owner status"
    texts = [(f"report_{number}", report) for number in range(11)]
    texts += [("low", f"refund {report}"), ("high", "the refund form")]
    other = (
        "something else that is said at some length and has none of these words in it"
    )
    texts += [(f"other_{number}", other) for number in range(27)]
    message = f"Where is the refund form? {report}."
    assert ranked_by_words(message, texts, common=0.25) == ["high", "low"]
    # Without the rule the second sentence wins.
    assert ranked_by_words(message, texts)[0] != "high"


def test_rare_words_and_short_texts_come_first():
    texts = [
        ("long", "export " + "word " * 200 + "retention"),
        ("common", "export export export"),
        ("short", "export retention"),
        *[(f"other_{number}", "export of something") for number in range(9)],
    ]
    ranked = ranked_by_words("export retention", texts)
    assert ranked[:2] == ["short", "long"]
    assert len(ranked) == len(texts)


def test_equal_ones_stay_in_the_order_given():
    texts = [(number, "the same export") for number in range(30)]
    assert ranked_by_words("export", texts) == list(range(30))


# ── Languages ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "question, wanted, double",
    [
        ("谁批准退款？", "退款需要经理批准。", "退款在七天内到账。"),
        ("録音は何日保存？", "録音は九十日間保存します。", "録音は毎朝確認します。"),
        ("ใครอนุมัติการคืนเงิน", "ผู้จัดการอนุมัติการคืนเงิน", "การคืนเงินใช้เวลาเจ็ดวัน"),
        (
            "환불을 누가 승인하나요?",
            "환불은 팀장이 승인합니다.",
            "환불은 칠 일이 걸립니다.",
        ),
        ("מי אחראית על חיפוש?", "יעל אחראית על החיפוש.", "החיפוש איטי בלילה."),
        ("من مسؤولة عن بحث الموقع؟", "ليلى مسؤولة عن البحث.", "البحث بطيء ليلا."),
        ("रिफंड कौन मंज़ूर करता है?", "रिफंड प्रबंधक मंज़ूर करता है।", "रिफंड में सात दिन लगते हैं।"),
        (
            "Кто одобряет возврат?",
            "Возврат одобряет руководитель.",
            "Возврат идёт неделю.",
        ),
        (
            "Ποιος εγκρίνει επιστροφές;",
            "Τις επιστροφές εγκρίνει η Ελένη.",
            "Οι επιστροφές αργούν.",
        ),
        (
            "Wer genehmigt Erstattungen?",
            "Jörg genehmigt Erstattungen.",
            "Erstattungen dauern.",
        ),
        (
            "¿Quién aprueba el reembolso?",
            "Íñigo aprueba el reembolso.",
            "El reembolso tarda.",
        ),
    ],
    ids="zh ja th ko he ar hi ru el de es".split(),
)
@pytest.mark.parametrize("shape", ["alone", "60 words, at the end", "below a log"])
def test_a_question_in_any_language_finds_its_memory(question, wanted, double, shape):
    asked = LONGER.get(shape, str)(question)
    assert best(asked, ("double", double), ("wanted", wanted)) == "wanted"


def test_a_single_sign_is_a_word_too():
    assert best("車？", ("wanted", "新しい車を買う。")) == "wanted"


# ── Long messages ─────────────────────────────────────────────────────────────

WANTED = ("wanted", "Refunds above 200 euros need a yes from Birgit.")
QUESTION = "Who has to say yes to refunds above 200 euros?"


# A memory that repeats the lines of a log does answer the log, so not with those.
@pytest.mark.parametrize("shape", [shape for shape in LONGER if "words" in shape])
def test_the_question_counts_and_not_what_stands_around_it(shape):
    # Each of these has far more words of the message than the wanted one.
    around = LONGER[shape]("").split()
    noise = [
        (f"noise_{number}", " ".join(around[number::7][:120])) for number in range(7)
    ]
    assert best(LONGER[shape](QUESTION), *noise, WANTED) == "wanted"


def test_two_questions_in_one_message_are_both_answered():
    other = ("other", "Exports are deleted after 14 days.")
    message = f"{QUESTION} And when are exports deleted?"
    texts = [(key, value) for key, value in (*OTHERS, WANTED, other)]
    assert set(ranked_by_words(message, texts)[:2]) == {"wanted", "other"}


def test_the_same_lines_with_other_ids_count_as_one():
    """Hundreds of them, in a log. The plainest one says what they are about."""
    message = "refund\nrefund 8f3a1 7c2b9 4d5e6 1a2b3\nexport zebra"
    texts = [("export", "export and more"), ("refund", "refund and more")]
    assert ranked_by_words(message, texts) == ["refund", "export"]


def test_a_long_sentence_without_a_full_stop_is_taken_in_pieces():
    asked = words._Question(" ".join(f"word{number}" for number in range(40)))
    sizes = [len(sentence) for sentence in asked.sentences]
    assert sizes == [16, 16, 16, 16]
    together = asked.sentences[0] & asked.sentences[1]
    assert len(together) == 8  # so that eight words in a row are never parted


# ── What it costs ─────────────────────────────────────────────────────────────


def test_it_needs_nothing_but_python():
    """No download, and no import that takes longer than a turn waits."""
    code = (
        "import sys, runpy; runpy.run_path(sys.argv[1]);"
        "print(*{name.partition('.')[0] for name in sys.modules}"
        " - set(sys.stdlib_module_names) - {'__main__'})"
    )
    path = str(Path(words.__file__))
    # -S: without the start files of the installed packages.
    run = subprocess.run(
        [sys.executable, "-I", "-S", "-c", code, path],
        capture_output=True,
        text=True,
        check=True,
    )
    assert run.stdout.split() == []


@pytest.mark.parametrize("message", ["alone", "story", "log", "chinese"])
def test_a_thousand_long_memories_are_ranked_in_time(message):
    texts = [
        (number, f"k_{number}: " + f"lorem ipsum {number} 生产部署 dolor sit " * 110)
        for number in range(1_000)
    ]
    query = {
        "alone": "Which lorem has the ipsum 7?",
        "story": LONGER["1,000 words, at the end"]("lorem ipsum 7?") * 3,
        "log": LONGER["below a log"]("lorem ipsum 7?") * 2,
        "chinese": "生产部署必须从发布分支开始并且需要两个人批准" * 800,
    }[message][:20_000]
    begin = time.process_time()
    assert ranked_by_words(query, texts)
    # A turn has 3.4 s for all of it. On an idle machine this is half a second.
    assert time.process_time() - begin < 3.0


def test_an_encoded_file_costs_no_more_than_a_text():
    """A single word of thousands of letters, another one in each memory."""
    texts = [(number, f"{number:06d}ab" * 480) for number in range(1_000)]
    begin = time.process_time()
    assert ranked_by_words(f"What is {texts[7][1]}?", texts)[0] == 7
    assert time.process_time() - begin < 1.0


def test_it_ends_at_its_deadline():
    """Else its thread would go on after the turn has given up."""
    begin = time.monotonic()

    def texts():
        while time.monotonic() < begin + 5.0:
            yield 1, "refund"
            time.sleep(0.001)

    with pytest.raises(TimeoutError):
        ranked_by_words("refund", texts(), begin + 0.2)
    assert time.monotonic() - begin < 2.0
