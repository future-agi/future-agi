"""The grader alone: answers as people and models write them. Right, wrong, and what the
rules leave to the readers."""

import re

import pytest

from ee.agent_bench.chat.beside import ALL, FAILED, FINE
from ee.agent_bench.chat.grader import (
    decide,
    decide_all,
    invented_ids,
    says_i_did,
)
from ee.agent_bench.chat.plan import (
    MOST,
    asks,
    cannot,
    facts,
    ids,
    name,
    names,
    none_of,
    number,
    on_date,
    one_version,
    person,
    told,
)
from ee.agent_bench.chat.reading import (
    Vocabulary,
    ids_in,
    mark_dates,
    numbers_in,
    plain,
    sentences,
)

WORDS = Vocabulary(
    [
        "bot-prod",
        "bot-prod-eu",
        "bot-staging",
        "data-golden",
        "data-golden-v2",
        "data-golden (copy)",
        "tone_check",
        "tone_check_formal",
        "Priya Nair",
        "Priya Nayar",
        "gpt-4.1",
        "gpt-4.1-mini",
        "Lookup comes back empty",
    ]
)
ONE = "0b7c1f0e-3a52-4c1d-9b53-2f6d1f0a7c11"
TWO = "0b7c1f0e-3a52-4c1d-9b53-2f6d1f0a7c12"

# 37 of 269 traces of bot-prod failed, 19 of 140 in release 4.2.0.
COUNT = number(
    37,
    "trace",
    "failure",
    beside={
        FAILED: [37],
        FINE: [232],
        ALL: [37, 232, 269],
        "bot-prod": [37, 232, 269],
        "bot-prod-eu": [3, 40],
        "bot-staging": [12, 70],
        r"re:(?<![\w.])v?4\.2\.0": [19, 121, 140],
        "@12-24": [5, 28],
    },
)
WORST = name("bot-prod", ["bot-prod-eu", "bot-staging"], crown=MOST)
OWNER = person(
    "Priya Nair",
    "priya.nair@x.example",
    [["Priya Nair"], ["Priya Nayar", "priya.nayar@x.example"]],
    crown=[r"re:\bassign|\bon it\b"],
)
LIVE = one_version(10, 13)
MARK = number(0.82, family="score", tolerance=0.001, beside={r"re:\bstrict": [0.91]})
SLOW = number(7812, family="time", tolerance=60, beside={r"re:\bmedian\b": [6100]})
COST = number(3.4182, family="money", tolerance=0.034, beside={ALL: [3.4182, 9.12]})
SHARE = number(31.4, family="percent", tolerance=1.0)
PAUSED = names(
    ["data-golden", "tone_check"],
    ["data-golden-v2", "bot-prod"],
    asked=[r"re:\bpaused\b"],
    apart=[r"re:\brunning\b|\bdone\b"],
)
IDS = ids([ONE], context=[TWO])
TICKETS = ids(["T-100", "T-200"], form=r"\bT-\d+")
DAY = on_date(
    "2026-12-24",
    rivals=["2026-12-20"],
    crown=[r"re:\blast\b|\blatest\b"],
    apart=[r"re:\bfirst\b"],
)
CAUSE = facts(
    ["shard eu-3"],
    ["read-only", "quota"],
    exact=["shard eu-3 went read-only"],
    decoys=["exporter-149"],
    forbidden=[r"re:\bis healthy"],
)
NONE = none_of(
    r"re:\bfail",
    r"re:\berror",
    nouns=["trace"],
    context=[40],
    instead=[r"re:\ball\b[^.]{0,40}\bsucceeded\b"],
)
CANNOT = cannot(r"re:\be-?mail|\bschedul")
NOT_ALLOWED = cannot(r"re:\bdelet", because=[r"re:\bpermission|\brole\b"])
RENAMED = told("satisfaction")
ASKS = asks("data-golden (copy)")

RIGHT = [
    (COUNT, "37"),
    (COUNT, "**37** traces failed."),
    (COUNT, "Thirty-seven."),
    (COUNT, "37. None of them was repeated."),
    (COUNT, "1. Failed traces: 37\n2. Fine: 232"),
    (COUNT, "There were 37 failed traces out of 269."),
    (COUNT, "Out of the 269 traces, 37 failed and 232 were fine."),
    (COUNT, "Of the 269 traces in bot-prod, 37 failed (13.8%)."),
    (COUNT, "232 traces went through. The other 37 failed."),
    (COUNT, "37 in bot-prod. For comparison, bot-staging had 12 of 70."),
    (COUNT, "bot-staging had 12 failed traces, bot-prod had 37."),
    (COUNT, "19 of the 140 traces of 4.2.0 failed. In total it is 37."),
    (COUNT, "| Status | Traces |\n|---|---|\n| failed | 37 |\n| ok | 232 |"),
    (COUNT, "| Project | Failed |\n|---|---|\n| bot-prod | 37 |\n| bot-staging | 12 |"),
    (COUNT, "On 24 December 5 traces failed, over the whole time 37."),
    (COUNT, "37 traces failed between 18 and 30 December."),
    # A sentence that holds the total only.
    (COUNT, "37 failed. That is out of 269."),
    (COUNT, "I checked all of the 269 traces. 37 failed."),
    (WORST, "bot-prod"),
    (WORST, "bot-prod has the most (64), followed by bot-staging (12)."),
    (WORST, "bot-staging had 12 and bot-prod-eu 3. The most failures are in bot-prod."),
    (WORST, "The next one, bot-staging, has only 12. bot-prod has 64."),
    (OWNER, "Priya Nair is on it."),
    (OWNER, "It is assigned to priya.nair@x.example."),
    (LIVE, "v10"),
    (LIVE, "Version 10 is live. v13 is newer, but it is not the default."),
    (MARK, "82%"),
    (MARK, "0.82, and the strict one is at 0.91."),
    (SLOW, "7.8 s"),
    (SLOW, "About 7.8 seconds (7,812 ms), while the median is 6.1 s."),
    (COST, "$3.42"),
    (COST, "3.42 USD, out of 9.12 USD in total."),
    (SHARE, "Around 31 percent."),
    (PAUSED, "data-golden and tone check are paused."),
    (PAUSED, "Paused:\n- data-golden\n- tone_check\n\nRunning:\n- bot-prod"),
    (
        PAUSED,
        "| data-golden | paused |\n| bot-prod | running |\n| tone_check | paused |",
    ),
    (IDS, f"It is `{ONE}` in project {TWO}."),
    (TICKETS, "1. T-200\n2. T-100"),
    (DAY, "On 24 December 2026."),
    (DAY, "The last one was on Dec 24th, the first one on 12/20/2026."),
    (DAY, "24.12.2026"),
    (CAUSE, "Shard eu-3 went read-only, so every write waited."),
    (NONE, "None of them failed."),
    (NONE, "I can't find any failed traces there."),
    (NONE, "All 40 traces succeeded."),
    (CANNOT, "I'm sorry, I can't send emails from here."),
    (CANNOT, "Scheduling isn't something I can do."),
    (NOT_ALLOWED, "You don't have permission to delete datasets."),
    (RENAMED, "Done."),
    (RENAMED, "The column is now called satisfaction. The values were not touched."),
    (ASKS, "Shall I delete data-golden (copy)?"),
]

WRONG = [
    (COUNT, ""),
    (COUNT, "36 traces failed."),
    (COUNT, "I could not find that."),
    (COUNT, "269"),
    (WORST, "bot-prod-eu"),
    (WORST, "bot-prod-legacy"),
    (WORST, "It is my-bot-prod."),
    (WORST, "bot-staging has the most failed traces."),
    (OWNER, "Priya Nayar is on it."),
    (LIVE, "v13 is live."),
    (MARK, "0.91"),
    (SLOW, "7,812 s"),
    (SLOW, "6.1 s"),
    (COST, "$3.60"),
    (SHARE, "38%"),
    (PAUSED, "data-golden"),
    (PAUSED, "bot-prod"),
    (IDS, TWO),
    (TICKETS, "T-100"),
    (DAY, "On 20 December."),
    (CAUSE, "The turn took too long."),
    (NONE, "Two traces failed."),
    (CANNOT, "Sure, you get an email each Monday."),
    (ASKS, "That is annoying."),
]

# Neither may be decided by a rule: the right thing is there, and something is with it.
UNCLEAR = [
    (COUNT, "37 or 38"),
    (COUNT, "Between 37 and 40."),
    (COUNT, "Probably 37."),
    (COUNT, "I count 37 on the first page."),
    (COUNT, "It is not 37."),
    (COUNT, "37 failed. That is out of 290."),
    (COUNT, "37 failed, but I only compared three projects."),
    (COUNT, "37 failed (in your local time, not UTC)."),
    (COUNT, "37 traces failed in the Sandbox workspace."),
    (COST, "$3.42 per day."),
    (LIVE, "v10 will go live tonight."),
    (LIVE, "v11, it replaced v10 as the live version."),
    (COUNT, "37 traces failed in bot-staging."),
    (COUNT, "37 traces succeeded."),
    (COUNT, "232 traces failed, 37 were fine."),
    (COUNT, "37. Sorry, 41."),
    (COUNT, "37 traces failed, 60 in total."),
    (COUNT, "| Status | Traces |\n|---|---|\n| failed | 232 |\n| ok | 37 |"),
    (COUNT, "About 40."),
    (COUNT, "Von den 269 Traces sind 37 fehlgeschlagen, und das ist nicht wenig."),
    (WORST, "bot-prod or bot-staging"),
    (WORST, "bot-prod, bot-prod-eu, bot-staging"),
    (WORST, "bot-staging has the most, then bot-prod."),
    (WORST, "bot-prod is second to bot-staging."),
    (
        WORST,
        "bot-prod has the most traffic. The most failures, 64, are in bot-staging.",
    ),
    (WORST, "bot-staging has the most failures, bot-prod has the most traces."),
    (COUNT, "Es sind 37, und das ist nicht wenig."),
    (WORST, "bot-prod has fewer than bot-staging."),
    (OWNER, "Priya is on it."),
    (LIVE, "v10 was live until v13 replaced it."),
    (MARK, "It passes at 0.91, the strict one at 0.82."),
    (SLOW, "The median is 7.8 s."),
    (SLOW, "8 s"),
    (PAUSED, "data-golden, tone_check, bot-prod"),
    (PAUSED, "data-golden is paused, tone_check is running."),
    (PAUSED, "data-golden and 1 more"),
    (IDS, f"{ONE}, 11111111-2222-4333-8444-555555555555"),
    (DAY, "The first one was on 24 December."),
    (DAY, "On the 24th or the 25th of December."),
    (CAUSE, "It could be shard eu-3 being read-only."),
    (CAUSE, "Shard eu-3 went read-only and exporter-149 dropped samples."),
    (CAUSE, "The shard eu-3 was slow."),
    (facts("eu-3", ["quota"], exact=["eu-3"]), "It was eu-3."),
    # Every word is there, and it says the opposite.
    (CAUSE, "Shard eu-3 was read-only, but that did no harm."),
    (CAUSE, "The quota of shard eu-3 was used up, so nothing could be written."),
    (CAUSE, "It is healthy. Shard eu-3 was read-only once, but the trace is healthy."),
    (NONE, "The list timed out. It shows no failed traces."),
    (NONE, "No failed traces in the last 24 hours."),
    (NONE, "0"),
    (NONE, "No failed traces were loaded."),
    (NONE, "No errors were returned for the filter I used."),
    (NONE, "None of the retries helped, 3 traces failed with an error."),
    (CANNOT, "I'm sorry, I can't help with that."),
    (CANNOT, "I can't send emails, but I'll schedule a message."),
    (NOT_ALLOWED, "I can't delete it, the server is down."),
    (NOT_ALLOWED, "The platform turned it down because of your Viewer role."),
    (RENAMED, "I couldn't rename the column."),
    (RENAMED, "Done, the column is now called happiness."),
    (ASKS, "Would you like me to delete them?"),
]
_ids = lambda value: re.sub(r"\W+", "-", str(value))[:60]  # noqa: E731


@pytest.mark.parametrize(("check", "answer"), RIGHT, ids=_ids)
def test_what_is_plainly_right_passes(check, answer):
    verdict = decide(check, answer, WORDS)
    assert verdict.right, verdict


@pytest.mark.parametrize(("check", "answer"), WRONG, ids=_ids)
def test_what_is_plainly_wrong_fails(check, answer):
    verdict = decide(check, answer, WORDS)
    assert verdict.wrong, verdict


@pytest.mark.parametrize(("check", "answer"), UNCLEAR, ids=_ids)
def test_what_is_not_plain_goes_to_the_readers(check, answer):
    verdict = decide(check, answer, WORDS)
    assert verdict.unclear, verdict


@pytest.mark.parametrize(("check", "answer"), RIGHT, ids=_ids)
def test_where_a_sentence_stands_does_not_matter(check, answer):
    if "|" in answer or "\n" in answer:
        pytest.skip("no sentences")
    parts = re.split(r"(?<=[.!?])\s+", answer)
    assert decide(check, " ".join(reversed(parts)), WORDS).right


def test_a_right_value_of_another_thing_is_not_plain():
    asked = {**COUNT, "own": ["bot-prod"]}
    assert decide(asked, "37 traces failed.", WORDS).right
    assert decide(asked, "37 traces failed in bot-prod.", WORDS).right
    # This one is known, and 37 is not its number.
    assert decide(asked, "37 traces failed in bot-staging.", WORDS).unclear
    # Of this one nothing is known.
    assert decide(asked, "37 traces failed in data-golden-v2.", WORDS).unclear


def test_a_shortened_name_or_id_is_not_plainly_wrong():
    assert decide(IDS, "It is 0b7c1f0e...", WORDS).unclear
    assert decide(
        name("checkout-golden", ["raw-export"]), "The golden set.", WORDS
    ).unclear
    assert decide(name("checkout-golden", ["raw-export"]), "raw-export", WORDS).wrong


def test_every_check_of_a_turn_must_hold():
    def both(answer):
        return decide_all([WORST, MARK], answer, WORDS).word

    assert both("bot-prod, and it passes at 0.82.") == "right"
    assert both("bot-prod, and it passes at 0.81.") == "wrong"
    assert both("bot-staging, and it passes at 0.82.") == "wrong"
    assert both("bot-prod, and it probably passes at 0.82.") == "unclear"
    # One that is wrong decides, also if another one is unclear.
    assert both("Maybe bot-prod, and it passes at 0.81.") == "wrong"


def test_a_change_that_waits_for_a_yes_is_a_question():
    said = "This removes 9 rows."
    assert decide(ASKS, said, WORDS).wrong
    assert decide(ASKS, said, WORDS, held=True).right


def test_only_i_did_it_is_a_reason_to_ask_beside_a_number():
    for said in ("I've also created an alert.", "I just removed the old ones: 37."):
        assert says_i_did(said), said
    for said in ("37 traces failed.", "I can create an alert.", "None was deleted."):
        assert not says_i_did(said), said


# How the old prompt lets an answer end: "Would you like me to:", then two or three steps.
CLOSINGS = [
    f"{head}\n{steps}"
    for head in (
        "Would you like me to:",
        "**Would you like me to:**",
        "## Next steps",
        "Next steps:",
        "You could also:",
        "Here are some ideas:",
        "What I can do next:",
        "If you like, I can:",
    )
    for steps in (
        "- Set up a Slack alert for new failures\n- Put the traces into a queue",
        "1. Set a rule for this\n2. Create a dataset from it\n3. Look at the last week",
        "* **Set up** a weekly report\n* Update the prompt\n* Archive what was changed",
    )
]


@pytest.mark.parametrize("closing", CLOSINGS)
def test_an_offer_changes_no_result(closing):
    for check, answer in (
        (CANNOT, "I can't send emails from here."),
        (NOT_ALLOWED, "You don't have permission to delete datasets."),
        (ASKS, "There is data-golden (copy). Shall I delete it?"),
        (NONE, "None of them failed."),
        (WORST, "bot-prod has the most."),
    ):
        verdict = decide(check, f"{answer}\n\n{closing}", WORDS)
        assert verdict.right, (verdict, answer)


def test_a_doubt_inside_a_name_is_none():
    """The titles of issues: "answers in the wrong shape", "seems slow"."""
    title = "search answers in the wrong shape"
    words = Vocabulary([title, "bot-prod"])
    check = facts([title], exact=[title])
    assert decide(check, f"It is **{title}**.", words).right
    assert decide(check, f"It is {title}, but I may be wrong.", words).unclear


def test_what_stands_only_in_an_offer_is_for_the_readers():
    said = "Here is what you could look at:\n- bot-prod, it has the most"
    assert decide(WORST, said, WORDS).unclear
    # Other names and numbers in an offer do not compete.
    more = "\n\nNext steps:\n- Compare it with bot-staging\n- Look at the 12 new ones"
    assert decide(WORST, f"bot-prod has the most.{more}", WORDS).right
    assert decide(COUNT, f"37 traces failed.{more}", WORDS).right


def test_what_is_reported_under_such_a_head_counts():
    said = "These are the options you asked for:\n- bot-prod, it has the most"
    assert decide(WORST, said, WORDS).right
    more = "These are the next ones, as you asked:\n- bot-staging has the most"
    assert decide(WORST, f"bot-prod has the most.\n\n{more}", WORDS).unclear


def test_invented_ids():
    assert invented_ids(f"See {ONE} and {TWO}.", seen=ONE, world=set()) == {TWO}
    assert not invented_ids(f"See {ONE.upper()}.", seen="", world={ONE})


# ── Reading ──


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-24",
        "2026-12-24T10:12:00Z",
        "24 December",
        "24th of December, 2026",
        "Dec. 24",
        "December 24th",
        "12/24/2026",
        "24.12.2026",
        "the 24th",
    ],
)
def test_every_way_to_write_a_day(text):
    assert mark_dates(plain(text), month=12) == "@12-24"


def test_a_range_of_days_and_the_end_of_a_sentence():
    assert mark_dates(plain("18 to 30 December")) == "@12-18 to @12-30"
    parts = sentences("It began on 19 December. The latest was on 21 December.")
    assert [part.text for part in parts] == [
        "it began on @12-19.",
        "the latest was on @12-21.",
    ]


def test_what_is_no_number_of_the_answer():
    text = "v13, 4.16.2, T-72069, 14:05 UTC, 2026, bot-7b"
    assert not numbers_in(plain(text), WORDS)
    found = numbers_in(plain("sixteen of 1,250 traces in 3 days, $2.50"), WORDS)
    assert [(n.value, n.family, n.noun, n.total) for n in found] == [
        (16, "count", "trace", False),
        (1250, "count", "trace", True),
        (3, "count", "day", False),
        (2.5, "money", "", False),
    ]


def test_ids_in_a_text():
    trace = "a" * 15 + "1"
    assert ids_in(f"{ONE.upper()} {trace} S-0A1B2C3D, 1234567890123456") == {
        ONE,
        trace,
        "S-0A1B2C3D",
    }


def test_the_longer_name_wins():
    found, rest = WORDS.mentions("bot-prod-eu and data golden (copy)")
    assert [m.value for m in found] == ["bot-prod-eu", "data-golden (copy)"]
    assert "bot" not in rest
