"""No message, however it is made, keeps the server busy while it is read.

A pattern holds the whole process while it searches. One whose time doubles with each comma
stopped the server for everybody with a message of 50 signs. So every pattern that reads
what people write is tried here with texts made to be slow for it, 50,000 signs long: also
those that are put together when they are used.
"""

from __future__ import annotations

import functools
import importlib
import random
import re
import re._constants as constants
import re._parser as parser
import sys
import time
from pathlib import Path

import pytest

from ee.falcon_ai import access_change_gate, before_asking, yes_words
from ee.falcon_ai.change_confirmation import orders_a_search, read_reply
from ee.falcon_ai.named_targets import Here, is_only_a_name

FOLDER = Path(access_change_gate.__file__).parent
READERS = (
    "named_targets",
    "order_forms",
    "first_names",
    "access_change_gate",
    "before_asking",
    "change_confirmation",
    "yes_words",
    # These read the arguments of a call, which hold what people wrote as well.
    "question_text",
    "question_forms",
)
SIGNS = 50_000
# One that grows with the square of the text takes much longer for it. The time is that of
# the processor, so a busy machine fails nothing.
SECONDS = 3.0
PIECES = [
    *", . ? ! : ; ' \" @ ( ) [ ] - _ * | = > a 1".split(),
    *(" ", "\n", "\t", "\u00a0", "\u2019", "\u201c", "`", "\ue000", "\u4e00", "\uff20"),
    *(" ,", ", ", " .", ". ", " - ", "- a\n", ":\n- ", "a@", "'a", "a@b", "()", "? "),
    *("and ", " and", "\ue000, ", "TARGET ", "OTHER ", "COMMA ", "TARGET s "),
    *("Bob ", "Bob, ", "Bob Jones. ", "A. ", "not ", "the ", "admin ", "need ", "x: "),
]
HERE = [
    Here("id:bob", ("Bob Jones", "bob"), "bob@acme.com"),
    Here("id:priya", ("Priya Shah", "priya"), "priya@acme.com"),
    Here("id:key", ("old-key",)),
]
HELD = {
    "tool_name": "delete_dataset",
    "args": {"dataset_id": "x", "rows": 3},
    "named": ["golden set"],
    "nouns": ["dataset"],
    "verb": "delete",
    "also": ["Bob Jones"],
    "order": {"capitals": ["Bob"], "verbs": ["make"], "objects": [], "ends": ["admin"]},
}
ORDERS = [
    "Make bob@acme.com an admin",
    "Make Bob Jones, Priya and bob@acme.com admins. Thanks!",
    "Give Bob's admin role to Priya",
    "Change Bob from viewer to admin and remove Priya from the members list",
    "Don't make Bob an admin",
    "Get rid of Bob",
    "Let Bob in",
    "I want Bob to be an admin",
    "Set Bob to high, he needs an admin",
    "Kick it out, and Bob (Sales) as well",
    "Remove the members that Bob invited",
    "Remove 'Bob' \u201cand Priya\u201d from the queue",
    "Revoke the old-key that the agent used",
    "Can Bob get access?",
    "yes, only Bob and not Priya",
    "",
]


def _judge(message, kind, role="", before="", read=True):
    effect = {
        "kind": kind,
        "scope": "org",
        "workspace_id": "",
        "role": role,
        "user_id": "id:bob",
        "email": "bob@acme.com",
        "key_id": "id:key",
    }
    if kind == "revoke_api_key":
        effect |= {"user_id": "", "email": ""}
    return access_change_gate.judge_access_change(
        message,
        [effect],
        [],
        outside_content=read,
        earlier=[before] * 3,
        here=HERE,
    )


def _read_everything(message, before=""):
    """Everything that reads a message."""
    for read in (True, False):
        _judge(message, "member_remove", before=before, read=read)
        _judge(message, "member_role", "admin", before, read)
        _judge(message, "member_role", "workspace_member", before, read)
        _judge(message, "revoke_api_key", before=before, read=read)
    access_change_gate.only_asks(message)
    before_asking.speaks_of_deleting("delete_x", message)
    before_asking.orders_deletion_of("delete_x", message, "golden set")
    orders_a_search(message)
    read_reply(message)
    read_reply(message, [HELD])


@functools.cache
def _patterns() -> dict[tuple[str, int], tuple[str, set[str]]]:
    """Every pattern of the readers, the file it stands in, and how it is used."""
    found: dict[tuple[str, int], tuple[str, set[str]]] = {}
    compiled = re._compile

    def noted(pattern, flags):
        frame = sys._getframe(1)
        used = frame.f_code.co_name
        while frame and Path(frame.f_code.co_filename).name in ("__init__.py", "re.py"):
            frame = frame.f_back
        made = compiled(pattern, flags)
        file = Path(frame.f_code.co_filename) if frame else Path()
        if file.parent == FOLDER and file.stem in READERS:
            found.setdefault((made.pattern, made.flags), (file.stem, set()))[1].add(
                used
            )
        return made

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(re, "_compile", noted)
        re.purge()
        for order in ORDERS:
            for before in ("", "Make Bob and Priya admins"):
                _read_everything(order, before)
        for name in ("golden-set", "5pm", "Bob Jones"):
            yes_words.may_be_said(name, ordered=True)
            is_only_a_name(name)
    source = "\n".join(path.read_text() for path in FOLDER.glob("*.py"))
    for file in READERS:
        for name, one in vars(importlib.import_module(f"ee.falcon_ai.{file}")).items():
            if isinstance(one, re.Pattern):
                uses = re.findall(rf"\b{name}\b(?!\s*=)(?:\.(\w+))?", source)
                found.setdefault((one.pattern, one.flags), (file, set()))[1].update(
                    uses
                )
    return found


def _a_match(tree, dice) -> str:
    """A text that this pattern finds."""
    out = ""
    for op, what in tree:
        if op is constants.LITERAL:
            out += chr(what)
        elif op in (constants.ANY, constants.NOT_LITERAL):
            out += dice.choice("ab ,")
        elif op is constants.IN:
            kind, value = dice.choice(what)
            if what[0][0] is constants.NEGATE:
                out += dice.choice("ab1x")
            elif kind is constants.LITERAL:
                out += chr(value)
            elif kind is constants.RANGE:
                out += chr(value[0])
            else:
                out += {"CATEGORY_SPACE": " ", "CATEGORY_DIGIT": "1"}.get(
                    str(value), "a"
                )
        elif op in (constants.MAX_REPEAT, constants.MIN_REPEAT):
            least, most, part = what
            for _ in range(dice.randint(least, max(least, min(int(most), least + 1)))):
                out += _a_match(part, dice)
        elif op is constants.SUBPATTERN:
            out += _a_match(what[-1], dice)
        elif op is constants.BRANCH:
            out += _a_match(dice.choice(what[1]), dice)
    return out


def _slow_texts(pattern: str | bytes, flags: int) -> list[str]:
    """One thing many times, also behind the beginning of a match."""
    dice = random.Random(str(pattern))
    tree = parser.parse(pattern, flags)
    pieces = [("", piece) for piece in PIECES]
    for _ in range(30):
        whole = _a_match(tree, dice)
        if whole:
            begun = whole[: dice.randint(1, len(whole))]
            pieces += [("", begun), ("", f"{whole} "), (begun, dice.choice(PIECES))]
    return [
        f"{head}{piece * (SIGNS // len(piece))}\u2603"
        for head, piece in dict.fromkeys(pieces)
    ]


@pytest.mark.parametrize("part", range(8))
def test_the_time_of_every_pattern_grows_in_step_with_the_text(part):
    patterns = sorted(_patterns().items(), key=str)
    assert len(patterns) > 50
    for (pattern, flags), (file, used) in patterns[part::8]:
        one = re.compile(pattern, flags)
        for text in _slow_texts(pattern, flags):
            if isinstance(pattern, bytes):
                text = text.encode()
            began = time.process_time()
            if used <= {"match", "fullmatch", "compile"} and used - {"compile"}:
                one.match(text)
                one.fullmatch(text)
            else:
                for _ in one.finditer(text):
                    pass
            took = time.process_time() - began
            assert took < SECONDS, f"{file}: {pattern[:200]!r} with {text[:40]!r}"


@pytest.mark.parametrize("signs", [60, 1_990, SIGNS])
def test_a_message_of_any_length_is_read_at_once(signs):
    for piece in PIECES:
        for head in ("", "Remove Bob and bob@acme.com"):
            text = f"{head}{piece * (signs // len(piece))} x"
            began = time.process_time()
            _read_everything(text)
            _read_everything("Make him an admin", text)
            took = time.process_time() - began
            assert took < SECONDS, (head, piece)


def test_a_name_that_half_the_company_has_is_read_at_once():
    crowd = [
        Here(f"id:{at}", ("Bob Jones", f"bob{at}"), f"bob{at}@acme.com")
        for at in range(2_000)
    ]
    effect = {"kind": "member_remove", "user_id": "id:1", "email": "bob1@acme.com"}
    for message in ("Remove Bob Jones", "Bob Jones " * 190):
        began = time.process_time()
        access_change_gate.judge_access_change(
            message, [effect], [], outside_content=True, here=crowd
        )
        assert time.process_time() - began < SECONDS


def test_an_address_counts_wherever_it_stands_in_a_long_message():
    rows = "".join(f"Person {at}, person{at}@acme.com, 12\n" for at in range(900))
    message = f"Please remove these people:\n{rows}bob@acme.com\n{rows}"
    assert len(message) > SIGNS
    assert _judge(message, "member_remove") == access_change_gate.ASK
    # Also where nothing was read, and only other addresses stand at both ends.
    assert _judge(message, "member_remove", read=False) == access_change_gate.ASK
    assert before_asking.speaks_of_deleting("delete_x", f"{rows}\nDelete the dataset.")
    assert read_reply(f"No! {rows}") == "cancel"
