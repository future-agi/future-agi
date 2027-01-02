"""Which typed replies count as a yes: a few forms, understood to the last word."""

from __future__ import annotations

import random
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ai_tools.registry import registry
from ee.falcon_ai import question_text
from ee.falcon_ai.change_confirmation import read_reply
from ee.falcon_ai.question_text import HeldCall, write_sentences
from ee.falcon_ai.tests.reply_sentences import (
    ENGLISH_YES,
    HELD,
    NO_YES,
    NO_YES_BY_NAME,
    OTHER_LANGUAGES,
    PLAIN_YES,
)
from ee.falcon_ai.yes_words import WORDS


def _tool(name):
    if registry.get(name) or not name.startswith("mcp_"):
        return registry.get(name)
    service, _, remote = name.removeprefix("mcp_").partition("_")
    return SimpleNamespace(
        name=name, _connector=SimpleNamespace(name=service), _remote_tool_name=remote
    )


def _calls(*held):
    """The held calls as a question notes them. An ID stands for the name of the thing."""
    calls = [HeldCall(_tool(name), name, arguments) for name, arguments in held]
    names = {
        (kind, i): i
        for call in calls
        for kind, ids in question_text._things(call).values()
        for i in ids
    }
    with patch.object(question_text, "_names", return_value=names):
        sentences = write_sentences(calls, None)
    return [
        {
            "tool_name": call.tool_name,
            "args": call.args,
            "verb": sentence.verb,
            "nouns": sentence.nouns,
            "named": sentence.named,
            "order": sentence.order,
            "ignored": sentence.ignored,
        }
        for call, sentence in zip(calls, sentences, strict=True)
    ]


def _access(tool_name, *others, **effect):
    """The question to change what Sam may do, and maybe others."""
    person = {"user_id": "u1", "email": "sam@acme.com", "workspace_id": "w1", **effect}
    effects = [person, *({**person, "user_id": o, "email": o} for o in others)]
    held = HeldCall(registry.get(tool_name), tool_name, {"user_id": "u1"}, effects)
    names = {("person", "u1"): "Samuel Miller", ("workspace", "w1"): "Support"}
    with patch.object(question_text, "_names", return_value=names):
        [sentence] = write_sentences([held], None)
    noted = {"verb": sentence.verb, "nouns": sentence.nouns, "named": sentence.named}
    return [{"tool_name": tool_name, "args": {}, **noted, "order": sentence.order}]


def _datasets(*names):
    """One question about these datasets, each in a call of its own."""
    return _calls(*(("delete_datasets", {"dataset_ids": [name]}) for name in names))


def _is_yes(reply, calls):
    return read_reply(reply, calls) == "confirm"


def _asked_again(replies):
    return [
        (question, reply)
        for question, texts in replies.items()
        for reply in texts
        if not _is_yes(reply, _calls(*HELD[question]))
    ]


def _share(part, replies):
    return len(part) / sum(map(len, replies.values()))


def test_no_reply_that_is_no_yes_is_taken_for_one():
    taken = []
    for question, texts in NO_YES.items():
        calls = _calls(*HELD[question])
        taken += [(question, reply) for reply in texts if _is_yes(reply, calls)]
    for names, texts in NO_YES_BY_NAME.items():
        calls = _datasets(*names.split(" + "))
        taken += [(names, reply) for reply in texts if _is_yes(reply, calls)]
    assert taken == []


def test_a_plain_yes_is_seldom_asked_about_again():
    again = _asked_again(PLAIN_YES)
    assert _share(again, PLAIN_YES) <= 0.1, again


def test_other_ways_to_say_yes():
    """With a reason or a typing error a yes may be asked about once more."""
    assert _share(_asked_again(ENGLISH_YES), ENGLISH_YES) <= 0.4
    assert _share(_asked_again(OTHER_LANGUAGES), OTHER_LANGUAGES) <= 0.15


ONE = _datasets("tickets-v2")
PLAIN = _datasets("customers")
CAPITAL = _datasets("Refund cases")
TWO = _datasets("tickets", "tickets-old")
LIST = _calls(("delete_datasets", {"dataset_ids": ["aa", "bb", "cc"]}))
TWO_AND_A_BOARD = _calls(
    ("delete_datasets", {"dataset_ids": ["aa"]}),
    ("delete_datasets", {"dataset_ids": ["bb"]}),
    ("delete_dashboard", {"id": "Latency"}),
)
PROMPTS = _calls(
    *(("update_prompt_template", {"id": i, "template": "Hi"}) for i in ("one", "two"))
)
SWAP = _calls(
    ("delete_datasets", {"dataset_ids": ["aa"]}),
    ("create_dataset", {"new_dataset_name": "bb"}),
)
STOPS = _calls(("stop_epoch", {"id": "e1"}), ("stop_epoch", {"id": "e2"}))
# Their names were not found.
UNNAMED = [{**LIST[0], "named": []}]
MIXED = _calls(
    ("delete_datasets", {"dataset_ids": ["old-tickets"]}),
    ("create_dashboard", {"name": "Latency"}),
)
BOARD = _calls(("create_dashboard", {"name": "Latency"}))
RUN = _calls(("launch_epoch", {"budget_credits": 5000}))
FEW = _calls(("launch_epoch", {"budget_credits": 50}))
NO_LIMIT = _calls(("run_dataset_evals", {"dataset_id": "tickets", "max_rows": 50}))
COLUMN = _calls(
    (
        "rename_dataset_column",
        {"dataset_id": "tickets", "column_id": "q", "new_column_name": "query"},
    )
)
PROMPT = _calls(("update_prompt_template", {"id": "greeting", "template": "Hi"}))
STOP = _calls(("stop_epoch", {"id": "3f0c1a52-9a51-4c4f-8f5c-0a5f6f1f2f3a"}))
SEND = _calls(
    ("mcp_slack_send_message", {"channel": "#eng", "text": "Do not deploy " * 20})
)
SEND_TO_TWO = _calls(
    ("mcp_gmail_send_email", {"to": ["a@b.co", "c@d.co"], "body": "x"})
)
EVAL = _calls(
    (
        "run_dataset_evals",
        {"dataset_id": "churn-2024", "user_eval_ids": ["faithfulness"]},
    )
)
MONDAY = _calls(
    ("run_dataset_evals", {"dataset_id": "Monday", "user_eval_ids": ["faithfulness"]})
)
ADMIN = _access("update_user_role", kind="member_role", role="workspace_admin")
GONE = _access("remove_user", kind="member_remove")
SAFE = _calls(("mcp_open_tickets_delete_ticket", {"title": "Login fails"}))
UPSERT = _calls(("mcp_github_create_or_update_file", {"path": "a.md"}))


@pytest.mark.parametrize(
    ("calls", "reply", "expected"),
    [
        # 1. Agreement, also several in a row, with what is polite around it.
        (ONE, "Yes", True),
        (ONE, "ok, go ahead, thanks!", True),
        (ONE, "Hi Falcon, yes please", True),
        (ONE, "thanks", False),
        (ONE, "Good morning", False),
        (ONE, "yes, hello", False),
        (ONE, "please", False),
        # Unfinished, or an order to Falcon and no answer.
        (ONE, "yes, and then", False),
        (ONE, "ok so", False),
        (ONE, "please confirm", False),
        (ONE, "yes, please confirm the dataset", False),
        (ONE, "please go", False),
        (ONE, "you can go", False),
        (ONE, "you can delete it", True),
        (ONE, "just delete it", True),
        (ONE, "just ok", False),
        (ONE, "sorry, yes", True),
        (ONE, "ah sorry, ok", False),
        # 2. The held action as an order.
        (ONE, "delete it", True),
        (ONE, "Yes, delete the dataset", True),
        (ONE, "ok, remove the dataset tickets-v2 now", True),
        (ONE, "delete the dashboard", False),
        (ONE, "run it", False),
        (ONE, "yes, archive it", False),
        (BOARD, "create it", True),
        (BOARD, "yes, call it Latency", True),
        (BOARD, "yes, call it Costs", False),
        (BOARD, "delete it", False),
        (SEND, "post the message", True),
        (SEND, "send it to #product", False),
        (PROMPT, "update it", True),
        (PROMPT, "yes, change it", True),
        # By itself it may ask for another proposal.
        (PROMPT, "change it", False),
        (PROMPT, "correct it", False),
        # The dataset only holds the column.
        (COLUMN, "rename the column", True),
        (COLUMN, "yes, the dataset", False),
        (COLUMN, "yes, tickets", False),
        # "Stop it" answers the question, also where a stop is what is held.
        (STOP, "yes, stop it", False),
        (STOP, "yes", True),
        # The verb is that of the tool, not of its service, and only where it has one.
        (SAFE, "delete it", True),
        (SAFE, "yes, open it", False),
        (UPSERT, "create it", False),
        (UPSERT, "yes", True),
        # 3. Agreement and the thing alone.
        (ONE, "yes, tickets-v2", True),
        (ONE, "Yes, \u201cTICKETS-V2\u201d.", True),
        (ONE, "yes, the dataset", True),
        (ONE, "that one, yes", True),
        (ONE, "the dataset", False),
        (ONE, "tickets-v2", False),
        (ONE, "yes, good dataset", False),
        # A name counts as a whole, letter for letter.
        (ONE, "yes, tickets-v22", False),
        (ONE, "yes, tickets-v2.1", False),
        (ONE, "yes, tickets-v2-now", False),
        (ONE, "yes, tickets v2", False),
        (ONE, "yes, tickets-v2 and tickets-v3", False),
        (ONE, "yes, tickets-v2 it", False),
        # A name of plain words needs its capitals, or the order in front of it.
        (CAPITAL, "yes, Refund cases", True),
        (CAPITAL, "yes, refund cases", False),
        (PLAIN, "yes, delete customers", True),
        (PLAIN, "yes, the dataset customers", True),
        (PLAIN, "yes, customers", False),
        (PLAIN, "yes, for customers", False),
        # A number counts with what it counts.
        (RUN, "yes, 5000 credits", True),
        (RUN, "yes, all 5,000 credits", True),
        (RUN, "yes, 500 credits", False),
        (RUN, "yes, 50000 credits", False),
        (RUN, "yes, 5000", False),
        (FEW, "yes, 50 credits", True),
        (FEW, "yes, 500 credits", False),
        # The tool has no such limit, so it would run on all of them.
        (NO_LIMIT, "yes, 50 rows", False),
        (NO_LIMIT, "yes, run it", True),
        # Several things: a bare yes, or all of them.
        (TWO, "yes", True),
        (TWO, "Yes, both of them", True),
        (TWO, "yes please, all", True),
        (TWO, "yes, all three", False),
        (TWO, "yes, tickets-old", False),
        (TWO, "delete it", False),
        (TWO, "yes, the dataset", False),
        (LIST, "all three", True),
        (LIST, "yes to all 3", True),
        (LIST, "yes, both", False),
        (LIST, "yes, aa", False),
        (LIST, "delete the dataset", False),
        # The same action on the same kind of thing: an order for all of them.
        (LIST, "delete all three", True),
        (LIST, "yes, delete them all", True),
        (LIST, "delete these 3 datasets please", True),
        (LIST, "yes, all three datasets", True),
        (LIST, "delete both", False),
        (LIST, "delete all four", False),
        (LIST, "delete all three dashboards", False),
        (LIST, "delete all datasets", False),
        (LIST, "delete all three of aa", False),
        (LIST, "archive all three", False),
        (TWO, "delete both datasets", True),
        (TWO, "remove both of them", True),
        (TWO, "delete both tickets", False),
        (TWO, "delete all three", False),
        (TWO_AND_A_BOARD, "delete all three", False),
        (TWO_AND_A_BOARD, "delete them all", False),
        (TWO_AND_A_BOARD, "delete both datasets", False),
        (TWO_AND_A_BOARD, "yes, all three", True),
        (MIXED, "delete both", False),
        (SWAP, "delete both", False),
        (SWAP, "create both datasets", False),
        (SWAP, "yes, both", True),
        (PROMPTS, "update both prompts", True),
        (PROMPTS, "change both", False),
        (PROMPTS, "yes, change both", True),
        (STOPS, "stop both", False),
        (UNNAMED, "yes, the dataset", False),
        (UNNAMED, "delete it", False),
        (UNNAMED, "yes, all three", True),
        (MIXED, "yes", True),
        (MIXED, "yes, both", True),
        (MIXED, "create it", False),
        (MIXED, "yes, make the dashboard", False),
        (MIXED, "yes, Latency", False),
        # The sentence of the question, said once more.
        (SEND, "send it to #eng", True),
        (SEND, "yes, send it to eng", True),
        (SEND, "post it in #eng please", True),
        (SEND, "yes, send the message to #engineering", False),
        (SEND, "send it to #eng tomorrow", False),
        (SEND, "send it to #eng and #sales", False),
        (SEND_TO_TWO, "send it to a@b.co and c@d.co", True),
        # Only one of them may be meant.
        (SEND_TO_TWO, "send it to a@b.co", False),
        (EVAL, "yes, start the run", True),
        (EVAL, "go ahead with the run", True),
        (EVAL, "run faithfulness on churn-2024", True),
        (EVAL, "yes, run it on the dataset churn-2024", True),
        (EVAL, "yes, run it on churn-2025", False),
        (EVAL, "yes, run toxicity on churn-2024", False),
        (MONDAY, "yes, run it on Monday", False),
        (COLUMN, "yes, rename q to query", True),
        (COLUMN, "yes, rename q to queries", False),
        (COLUMN, "yes, rename query to q", False),
        (ADMIN, "yes, make sam an admin", True),
        (ADMIN, "make him an admin", True),
        (ADMIN, "yes, make samuel an admin", True),
        (ADMIN, "yes, make sam@acme.com an admin please", True),
        (ADMIN, "yes, make kim an admin", False),
        (ADMIN, "yes, make sam a member", False),
        (ADMIN, "yes, sam is an admin", False),
        (GONE, "yes, remove him", True),
        (GONE, "remove sam from the workspace", True),
        (GONE, "yes, remove kim", False),
        # Whoever approves a dataset does not say that it may go.
        (ONE, "approve", True),
        (ONE, "approve the dataset", False),
        (ONE, "I approve tickets-v2", False),
        (ONE, "confirm tickets-v2", False),
        (ONE, "I confirm the deletion", True),
        (LIST, "approve all three", False),
        (LIST, "confirm all three", True),
        (BOARD, "approve the dashboard", True),
        # Words with a second meaning.
        (ONE, "ok, my bad", False),
        (ONE, "ok, no worries", False),
        (ONE, "ok it's fine, thanks", False),
        (ONE, "that's ok, thanks", False),
        (ONE, "that's fine", True),
        (ONE, "that's fine, thanks", False),
        (ONE, "ok, that's fine, thanks", False),
        (ONE, "fine then", False),
        (ONE, "yes, please correct", False),
        # Signs count as words.
        (ONE, "yes?", False),
        (ONE, "yes/no", False),
        (ONE, "> yes", False),
        (ONE, "```\nyes\n```", False),
        (ONE, '"yes"', True),
        (ONE, "Yesss!!! \U0001f389", True),
        (ONE, "yes \U0001f644", False),
        (ONE, "yes \ue000", False),
        (ONE, "", False),
        (ONE, "\u2026", False),
        (ONE, None, False),
        # No question: the words everybody uses.
        ([], "ok, go ahead", True),
        ([], "delete it", False),
    ],
)
def test_the_forms_of_a_yes(calls, reply, expected):
    assert _is_yes(reply, calls) is expected


@pytest.mark.parametrize(
    "name",
    ["wait", "Do not delete", "ok", "yes-2024", "5 minutes"]
    + ["backup 2", "run 10"]
    # When, how much, how.
    + ["Monday", "Next Monday", "March", "mid-march", "24h", "5pm", "Q3", "3x", "2024"]
    + ["Everything", "Partly", "Once", "top 10", "Two"]
    + ["later", "after import", "only drafts", "daily report", "import june", "maybe"]
    # They go on with the order, or point at something.
    + ["in production", "and archive", "for testing", "it for Bob", "that file"]
    + ["its rows", "it, and more", "the", "what", "at 5pm", "from staging", "neither"]
    + ["the duplicates", "my account", "a copy", "the whole workspace", "sam from it"]
    + ["the prompt greeting", "access for sam", "up your mind", "a back-up"]
    + ["at-once", "one-by-one", "as-is", "on-demand"]
    # They ask, or say when in another language.
    + ["why", "which one", "morgen", "mañana", "Später", "kal", "baad mein", "завтра"]
    # Parts of the thing.
    + ["rows", "empty rows", "changes", "Old files", "entry"]
    # Another thing by its kind.
    + ["prompt greeting", "Column notes", "prompts", "knowledge base: docs"],
)
def test_a_name_that_says_something_is_never_part_of_a_yes(name):
    calls = _datasets(name)
    for reply in (name, f"yes, {name}", f"ok {name} it", f"yes, delete {name}"):
        assert not _is_yes(reply, calls) or name == "ok"
    assert _is_yes("yes, delete it", calls)


@pytest.mark.parametrize("name", ["tickets-a", "golden-set", "qa-set", "test-data"])
def test_a_name_in_one_piece_counts_behind_the_held_verb(name):
    """Its words mean something alone, like "a", "set" or "test"."""
    calls = _datasets(name)
    for reply in (
        f"yes, delete {name}",
        f"Delete the dataset {name}, please",
        f"yes, remove the {name.upper()} dataset",
        f'ok, delete "{name}".',
    ):
        assert _is_yes(reply, calls), reply
    for reply in (
        name,
        f"yes, {name}",
        f"yes, the dataset {name}",
        f"yes, run {name}",
        f"yes, delete the dashboard {name}",
        f"approve {name}",
        # Something stands between, so it may be a second order.
        f"yes, delete, {name}",
        f"yes, delete. {name}",
        f"yes, delete it, {name}",
        f"yes, delete\n{name}",
        # Not the whole name, or more than that.
        f"yes, delete {name}s",
        f"yes, delete {name} and the rest",
        f"yes, delete {name} later",
        f"yes, delete {name}?",
    ):
        assert not _is_yes(reply, calls), reply


@pytest.mark.parametrize("verb", ["create", "run", "delete"])
def test_a_name_of_plain_words_with_a_verb_is_asked_again(verb):
    """ "Create backup" may ask for a backup first. "Create golden-set" cannot."""

    def reads(name):
        held = {
            "create": ("create_dataset", {"new_dataset_name": name}),
            "run": ("run_dataset_evals", {"dataset_id": "x", "user_eval_ids": [name]}),
            "delete": ("delete_datasets", {"dataset_ids": [name]}),
        }
        return _is_yes(f"yes, {verb} {name}", _calls(held[verb]))

    assert reads("golden-set")
    for name in ("backup", "test", "draft", "test data", "golden set", "archive"):
        assert not reads(name), name


def test_the_kind_of_the_held_thing_may_begin_its_name():
    """ "Prompt greeting" says what it is, and only another kind is another thing."""
    prompt = ("update_prompt_template", {"id": "prompt greeting", "content": "x"})
    assert _is_yes("yes, update prompt greeting", _calls(prompt))
    task = {**_datasets("Eval task EU")[0], "nouns": ["eval task"]}
    assert _is_yes("yes, delete Eval task EU", [task])
    assert _is_yes("yes, delete the dataset eval-answers", _datasets("eval-answers"))
    for kind in ("prompt", "eval", "Agent"):
        assert not _is_yes(
            f"yes, delete {kind} greeting", _datasets(f"{kind} greeting")
        )


def test_a_name_that_is_a_word_of_the_yes_takes_nothing_away():
    for name in ("it", "the", "dataset", "please", "now", "a"):
        for reply in ("yes, delete it", "yes please", "delete the dataset now"):
            assert _is_yes(reply, _datasets(name)), (name, reply)


@pytest.mark.parametrize("name", ["churn-march", "v2", "july-2024", "Refunds", "#eng"])
def test_a_name_that_only_holds_such_a_word_may_be_said(name):
    assert _is_yes(f"yes, {name}", _datasets(name))


@pytest.mark.parametrize(
    "order", [None, [], {"ends": "to x"}, {"ends": [1]}, {"objects": None}]
)
def test_a_broken_note_on_the_sentence_only_adds_nothing(order):
    assert _is_yes("yes, delete it", [{**ONE[0], "order": order}])


def test_one_call_about_two_people_takes_the_name_of_neither():
    call = {"tool_name": "invite_users", "args": {}, "verb": "invite"}
    call |= {"nouns": ["person"], "named": ["sam@acme.com", "ana@acme.com"]}
    assert not _is_yes("yes, ana@acme.com", [call])
    assert _is_yes("yes, both", [call])


def test_him_is_nobody_where_two_people_are_asked_about():
    role = {"kind": "member_role", "role": "workspace_admin"}
    calls = _access("invite_users", "ana@acme.com", **role)
    assert not _is_yes("yes, make him an admin", calls)
    assert _is_yes("yes", calls)


def test_a_reason_with_a_no_in_it_is_no_refusal():
    assert read_reply("yes, no longer needed", ONE) == "other"
    assert read_reply("no", ONE) == "cancel"


def test_a_question_of_an_earlier_server_has_only_the_name_of_its_tool():
    calls = [{"tool_name": "delete_datasets", "args": {"dataset_ids": ["a"]}}]
    assert _is_yes("yes, delete it", calls)
    assert not _is_yes("create it", calls)
    calls[0]["args"] = {"dataset_ids": ["a", "b"]}
    assert not _is_yes("yes, delete it", calls)


@pytest.mark.parametrize(
    "reply",
    [
        "Sí, por favor, bórralo",
        "Oui, supprime-le s'il te plaît",
        "Ja, lösch es bitte",
        "Sim, pode apagar",
        "Sì, eliminalo, grazie",
        "Haan, delete kar do",
        "जी हाँ, हटा दीजिए",
        "Ja, verwijder het",
        "はい、削除してください",
        "好的，请删除",
        "👍🏽",
        "✅ yes",
    ],
)
def test_a_yes_and_the_action_in_the_common_languages(reply):
    assert _is_yes(reply, ONE)


@pytest.mark.parametrize(
    "reply",
    [
        "Sí, pero mañana",
        "Oui, mais pas celui-là",
        "Ja, aber nicht jetzt",
        "Sim, mas só o primeiro",
        "Sì, ma non ora",
        "Haan, lekin abhi nahi",
        "हाँ, लेकिन अभी नहीं",
        "Ja, maar later",
        "はい、でも明日",
        "好的，但是明天",
    ],
)
def test_a_yes_that_is_put_off_in_the_common_languages(reply):
    assert not _is_yes(reply, ONE)


def test_no_mixture_of_words_and_signs_breaks_the_reading():
    """Known words, names, signs and scripts in any order: an answer, never an error."""
    chance = random.Random(4711)
    parts = [" ".join(phrase) for phrase in WORDS]
    parts += ["tickets-v2", "5000", "rows", "no", "?", "$", "\n", "\ufe0f", "\u200d"]
    parts += ["é", "ß", "हाँ", "はい", "好", "نعم", "\u0301", "_", "'", "\x00", "𝓎", "ﬁ"]
    broken = [{"tool_name": "", "args": None, "nouns": None, "named": "x"}]
    for calls in ([], ONE, TWO, LIST, RUN, broken):
        for _ in range(300):
            words = chance.choices(parts, k=chance.randint(1, 6))
            text = chance.choice([" ", "", ", "]).join(words)
            assert read_reply(text, calls) in ("confirm", "cancel", "other")


@pytest.mark.parametrize(
    ("reply", "calls"),
    [
        ("yes " * 75, ONE),
        ("run it " * 42, RUN),
        ("a" * 1_000_000, ONE),
        ("\n" * 300, ONE),
        ("yes, all", _datasets(*["x"] * 500)),
        ("yes", [{**ONE[0], "args": {"rows": [{"cells": ["text " * 9] * 9}] * 9_000}}]),
    ],
    ids=["yes", "orders", "one word", "lines", "many things", "many rows"],
)
def test_reading_a_reply_takes_no_time(reply, calls):
    started = time.process_time()
    read_reply(reply, calls)
    assert time.process_time() - started < 0.5
