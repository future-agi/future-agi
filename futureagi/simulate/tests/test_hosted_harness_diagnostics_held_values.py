"""Masking held secret values in a run's logs finds every spelling that a search of
the whole log for each value finds, without searching the whole log for each."""

import hashlib
import json
import random
import urllib.parse
from unittest import mock

import pytest

from simulate.services import hosted_harness_diagnostics as diagnostics
from tfc.logging import credential_scrub

_LETTERS = "abcAB01 %&+\\\"'/\né€😀-_=.:"


def _spelled(char, rng):
    """One of the ways a log can write ``char``."""
    code = ord(char)
    data = char.encode()
    forms = [
        char,
        char,
        urllib.parse.quote(char, safe=""),
        json.dumps(char)[1:-1],
        "".join(f"\\x{byte:02x}" for byte in data),
        f"&#{code};",
        f"&#x{code:X};",
        f"\\U{code:08x}",
    ]
    forms += {
        " ": ["+"],
        "&": ["&amp;"],
        '"': ["&quot;", '\\"'],
        "'": ["\\'"],
        "€": ["&#128;", "&euro;"],
    }.get(char, [])
    return rng.choice(forms)


def _whole_log_spans(text, held):
    spans = []
    for value in held:
        spans.extend(credential_scrub._known_spans(text, (value,)))
    return spans


def _covered(spans):
    return {position for start, end in spans for position in range(start, end)}


@pytest.mark.parametrize("seed", range(60))
def test_the_same_characters_are_masked_as_by_a_search_of_the_whole_log(seed):
    rng = random.Random(seed)  # noqa: S311 - test data
    held = tuple(
        "".join(rng.choice(_LETTERS) for _ in range(rng.randrange(8, 14)))
        for _ in range(4)
    )
    pieces = []
    for number in range(12):
        value = rng.choice(held)
        # Whole, cut, and with one character changed: the last two must stay.
        kind = rng.randrange(3) if number else 0
        if kind == 1:
            value = value[: rng.randrange(1, len(value))]
        elif kind == 2:
            value = value[:3] + "#" + value[4:]
        encode = rng.random() < 0.7
        pieces.append("".join(_spelled(c, rng) if encode else c for c in value))
        pieces.append("".join(rng.choice(_LETTERS) for _ in range(rng.randrange(9))))
        # Far from the others, a value has nothing near it that helps to find it.
        pieces.append("z" * rng.choice((0, 700)))
    text = "".join(pieces)

    expected = _covered(_whole_log_spans(text, held))

    assert expected, "no held value is in this log, so it proves nothing"
    assert _covered(diagnostics._held_spans(text, held)) == expected


@pytest.mark.parametrize(
    "text",
    [
        "a &#0000000000000000000000000000000000000000000000000115;ecret-value b",
        "a sec&#1;ret-value b",
        "a s&#101;c&#1;ret-value b",
    ],
)
def test_an_escape_that_is_very_wide_or_stands_for_nothing_hides_no_value(text):
    held = ("secret-value",)

    expected = _covered(_whole_log_spans(text, held))

    assert _covered(diagnostics._held_spans(text, held)) == expected


@pytest.mark.parametrize("last", ["\\n", "\\u000a", "\\U0000000a", "%0A", "&#10;"])
def test_a_value_that_ends_with_a_line_break_is_masked_however_it_is_written(last):
    secret = "hunter2-prod-9f3c\n"
    log = '{"argv": ["hunter2-prod-9f3c' + last + '"]} ' + "z" * 2000 + "\nnext line"

    expected = _covered(_whole_log_spans(log, (secret,)))

    assert len(expected) == len("hunter2-prod-9f3c") + len(last)
    assert _covered(diagnostics._held_spans(log, (secret,))) == expected


def test_a_value_is_masked_where_it_stands_without_its_line_break():
    redacted = diagnostics.redact_log_text(
        "using hunter2-prod-9f3c now", ("hunter2-prod-9f3c\n",)
    )

    assert redacted == "using [REDACTED] now"


def test_a_number_that_is_no_character_does_not_withhold_the_log():
    redacted = diagnostics.redact_log_text(
        r"path C:\Udeadbeef and \U00110000 with secret%2Dvalue-1", ("secret-value-1",)
    )

    assert redacted == r"path C:\Udeadbeef and \U00110000 with [REDACTED]"


def test_a_log_is_not_searched_for_values_that_it_does_not_spell_with_an_escape():
    digests = [hashlib.sha256(str(n).encode()).hexdigest() for n in range(300)]
    held = tuple(f"{digest[:20]}-{digest[20:40]}" for digest in digests)
    lines = [
        json.dumps({"body": json.dumps({"text": "a b\nc"}), "url": "?q=a%20b+c&d=1"})
        for _ in range(50)
    ]
    text = "\n".join([*lines, held[7], urllib.parse.quote(held[8] + "/", safe="")])
    text += "\n" + held[9].replace("-", "%2D")

    search = credential_scrub._known_spans
    with mock.patch.object(credential_scrub, "_known_spans", side_effect=search) as spy:
        redacted = diagnostics.redact_log_text(text, held)

    # A few others share the two characters around the one escape that can fit.
    searched = {call.args[1] for call in spy.call_args_list}
    assert (held[9],) in searched
    assert len(searched) < 15
    assert all(len(call.args[0]) < 2000 for call in spy.call_args_list)
    for value in held[7:10]:
        assert value not in urllib.parse.unquote(redacted)
