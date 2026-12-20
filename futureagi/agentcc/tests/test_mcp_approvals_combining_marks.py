"""Combining marks are written as escapes, in keys and in values.

A combining mark (Unicode categories Mn and Me) draws on the character before
it: U+0338 turns "1" into something that reads as a struck-through one, a
stack of marks can cover the text around it, and "e" followed by U+0301 reads
the same as the precomposed U+00E9. Each mark is written as its visible
``\\uXXXX`` escape, as a format or bidi character is, so what is shown tells
apart what is sent. A precomposed letter is a letter and is shown as is. The
size of a line is the size of its displayed text, escapes included.

Synthetic values only (example.test).
"""

import json
import unicodedata

import pytest

from agentcc.services.mcp_approval_summary import (
    LEAF_LIMIT,
    TOTAL_LIMIT,
    summarize_arguments,
)

# U+0301 to U+030A: ten combining marks over one another.
STACK = "".join(chr(code) for code in range(0x0301, 0x030B))
STACK_ESCAPED = "".join(f"\\u{code:04x}" for code in range(0x0301, 0x030B))


def lines(arguments):
    view = summarize_arguments(arguments)
    assert view["over_limit"] is False
    return [(field["name"], field["value"]) for field in view["fields"]]


@pytest.mark.parametrize(
    "arguments,expected",
    [
        (
            {"to": "a\u0338@example.test"},
            [("to", '"a\\u0338@example.test"')],
        ),
        ({"amount": "1\u0338"}, [("amount", '"1\\u0338"')]),
        ({"amount": "10\u0338.00"}, [("amount", '"10\\u0338.00"')]),
        ({"note": "ok" + STACK}, [("note", '"ok' + STACK_ESCAPED + '"')]),
        ({"note": "5\u20dd"}, [("note", '"5\\u20dd"')]),
        ({"note": "x\u0489"}, [("note", '"x\\u0489"')]),
        ({"name": "e\u0301"}, [("name", '"e\\u0301"')]),
        ({"name": "\u00e9"}, [("name", '"\u00e9"')]),
    ],
    ids=[
        "long-solidus-on-recipient",
        "long-solidus-on-amount",
        "long-solidus-inside-amount",
        "stack-of-marks",
        "enclosing-circle",
        "enclosing-millions-sign",
        "base-letter-and-acute",
        "precomposed-letter-as-is",
    ],
)
def test_marks_in_a_value_are_escaped(arguments, expected):
    assert lines(arguments) == expected


def test_a_mark_outside_the_basic_plane_is_two_escapes():
    # U+1D167 MUSICAL SYMBOL COMBINING TREMOLO-1 (Mn), as a surrogate pair.
    assert lines({"note": "a\U0001d167"}) == [("note", '"a\\ud834\\udd67"')]


@pytest.mark.parametrize(
    "arguments,expected",
    [
        ({"to\u0338": "v"}, [('["to\\u0338"]', '"v"')]),
        ({"e\u0301": "v"}, [('["e\\u0301"]', '"v"')]),
        ({"k" + STACK: "v"}, [('["k' + STACK_ESCAPED + '"]', '"v"')]),
        ({"x\u20dd": {"y\u0338": 1}}, [('["x\\u20dd"]["y\\u0338"]', "1")]),
    ],
    ids=["mark-in-key", "acute-in-key", "stack-in-key", "nested-keys"],
)
def test_marks_in_a_key_are_escaped(arguments, expected):
    assert lines(arguments) == expected


def test_a_letter_and_mark_reads_differently_from_the_precomposed_letter():
    decomposed = lines({"e\u0301": "e\u0301"})
    precomposed = lines({"\u00e9": "\u00e9"})
    assert decomposed == [('["e\\u0301"]', '"e\\u0301"')]
    assert precomposed == [('["\u00e9"]', '"\u00e9"')]
    assert decomposed != precomposed


def test_no_mark_is_left_raw_and_each_line_reads_back_as_sent():
    arguments = {
        "to\u0338": "a\u0338@example.test",
        "amount": "10\u0338.00",
        "note": "ok" + STACK + "\u20dd",
    }
    view = summarize_arguments(arguments)
    assert view["over_limit"] is False
    for field in view["fields"]:
        for text in (field["name"], field["value"]):
            assert not [ch for ch in text if unicodedata.category(ch) in ("Mn", "Me")]
    by_name = {field["name"]: field["value"] for field in view["fields"]}
    assert json.loads(by_name['["to\\u0338"]']) == "a\u0338@example.test"
    assert json.loads(by_name["amount"]) == "10\u0338.00"
    assert json.loads(by_name["note"]) == "ok" + STACK + "\u20dd"


def test_a_value_of_marks_over_the_line_cap_once_escaped_is_too_large():
    # 400 marks are 800 bytes as sent but 2400 bytes once written as
    # escapes: over the 2 KiB line cap, so nothing is listed.
    marks = "\u0301" * 400
    assert len(marks.encode()) < LEAF_LIMIT
    view = summarize_arguments({"note": marks})
    assert view["over_limit"] is True
    assert view["fields"] == []


def test_marks_count_as_their_escapes_towards_the_total_cap():
    # Ten lines of 300 marks: 600 bytes each as sent, 1800 once escaped. Each
    # line is under the line cap, but together they are over the total cap.
    arguments = {f"k{index}": "\u0301" * 300 for index in range(10)}
    assert sum(len(value.encode()) for value in arguments.values()) < TOTAL_LIMIT
    view = summarize_arguments(arguments)
    assert view["over_limit"] is True
    assert view["fields"] == []


def test_the_size_of_a_line_with_marks_is_its_escaped_text():
    view = summarize_arguments({"note": "e\u0301"})
    assert view["over_limit"] is False
    assert view["size"] == len("note") + len('"e\\u0301"')
