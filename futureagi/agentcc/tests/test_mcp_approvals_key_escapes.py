"""Keys are written like values, so no two arguments read the same.

A key that is not a plain identifier is its JSON string literal in brackets,
with the characters that print nothing written as escapes, exactly as a
value is. A literal backslash is doubled by the JSON literal before any
escape is added, so the text backslash-u-200b and a real U+200B read
differently, in a key and in a value. Each displayed key and value is valid
JSON that reads back as exactly what was sent.

Synthetic values only.
"""

import json

import pytest

from agentcc.services.mcp_approval_summary import summarize_arguments


def lines(arguments):
    view = summarize_arguments(arguments)
    assert view["over_limit"] is False
    return [(field["name"], field["value"]) for field in view["fields"]]


@pytest.mark.parametrize(
    "first,second,first_lines,second_lines",
    [
        ({"a.b": 1}, {"a": {"b": 1}}, [('["a.b"]', "1")], [("a.b", "1")]),
        ({"a": {"0": 1}}, {"a": [1]}, [('a["0"]', "1")], [("a[0]", "1")]),
        ({"0": 1}, {"a": [1]}, [('["0"]', "1")], [("a[0]", "1")]),
        ({"": {}}, {}, [('[""]', "{}")], [("$", "{}")]),
        ({"$": {}}, {}, [('["$"]', "{}")], [("$", "{}")]),
        ({"$": 1}, {"": 1}, [('["$"]', "1")], [('[""]', "1")]),
        (
            {'a"]["b': 1},
            {"a": {"b": 1}},
            [('["a\\"][\\"b"]', "1")],
            [("a.b", "1")],
        ),
        ({"a]": [1]}, {"a": [[1]]}, [('["a]"][0]', "1")], [("a[0][0]", "1")]),
        ({"a'": 1}, {"a": 1}, [('["a\'"]', "1")], [("a", "1")]),
    ],
    ids=[
        "dotted-key-vs-nested",
        "digit-key-vs-index",
        "top-digit-key-vs-index",
        "empty-key-vs-root",
        "dollar-key-vs-root",
        "dollar-key-vs-empty-key",
        "quote-bracket-key-vs-nested",
        "bracket-key-vs-nested-list",
        "single-quote-key",
    ],
)
def test_paths_that_look_alike_render_distinctly(
    first, second, first_lines, second_lines
):
    assert lines(first) == first_lines
    assert lines(second) == second_lines
    assert first_lines != second_lines


@pytest.mark.parametrize(
    "real,text,real_lines,text_lines",
    [
        (
            {"k\u200b": "v"},
            {"k\\u200b": "v"},
            [('["k\\u200b"]', '"v"')],
            [('["k\\\\u200b"]', '"v"')],
        ),
        (
            {"k": "v\u200b"},
            {"k": "v\\u200b"},
            [("k", '"v\\u200b"')],
            [("k", '"v\\\\u200b"')],
        ),
        (
            {"k\u202e": "v\u202e"},
            {"k\\u202e": "v\\u202e"},
            [('["k\\u202e"]', '"v\\u202e"')],
            [('["k\\\\u202e"]', '"v\\\\u202e"')],
        ),
    ],
    ids=["zwsp-in-key", "zwsp-in-value", "rlo-in-key-and-value"],
)
def test_a_literal_backslash_u_reads_differently_from_the_character(
    real, text, real_lines, text_lines
):
    assert lines(real) == real_lines
    assert lines(text) == text_lines
    assert real_lines != text_lines
    for name, value in real_lines:
        assert "\u200b" not in name + value
        assert "\u202e" not in name + value


@pytest.mark.parametrize(
    "key,value",
    [
        ("a.b", "x"),
        ("0", "0"),
        ("", ""),
        ("$", "$"),
        ('a"]["b', 'a"]["b'),
        ("k\u202e", "v\u202e"),
        ("k\u200b", "v\u200b"),
        ("k\\u200b", "v\\u200b"),
        ("\\", "\\"),
        ("\\\u200b", "\\\u200b"),
    ],
    ids=[
        "dotted",
        "digit",
        "empty",
        "dollar",
        "quote-bracket",
        "rlo",
        "zwsp",
        "backslash-u-text",
        "lone-backslash",
        "backslash-then-zwsp",
    ],
)
def test_each_key_and_value_reads_back_as_sent(key, value):
    [(name, shown)] = lines({"outer": {key: value}})
    assert name.startswith("outer")
    rest = name[len("outer") :]
    if rest.startswith("."):
        read_key = rest[1:]
    else:
        assert rest.startswith("[") and rest.endswith("]")
        read_key = json.loads(rest[1:-1])
    assert read_key == key
    assert json.loads(shown) == value
    assert "\u200b" not in name + shown
    assert "\u202e" not in name + shown
