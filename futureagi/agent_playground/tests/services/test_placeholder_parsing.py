"""``{{name}}`` parsing shared by the http_request and llm_prompt nodes."""

import itertools
import re
import time

import pytest

from agent_playground.services.engine.runners.http_request import interpolate_template
from agent_playground.services.engine.runners.llm_prompt import LLMPromptRunner
from agent_playground.services.http_request_config import (
    extract_http_variables,
    is_credential_reference,
)
from agent_playground.services.node_crud import _extract_variables
from agent_playground.utils.placeholders import (
    is_single_placeholder,
    iter_placeholders,
    render_placeholders,
)

# The grammar of the scanner, written as regexes. They backtrack, so they are
# only run on short texts.
_PLACEHOLDER_RE = re.compile(r"\{\{\s*(.*?)\s*\}\}")
_NAMED_PLACEHOLDER_RE = re.compile(r"\{\{\s*(.+?)\s*\}\}")
_SINGLE_PLACEHOLDER_RE = re.compile(r"^\s*\{\{\s*[^{}\s][^{}]*?\s*\}\}\s*$")

_LONG = 20_000
# None of these contains a placeholder.
_HOSTILE_TEXTS = [
    pytest.param("{{" + " " * _LONG + "x", id="open-spaces"),
    pytest.param("{{" + " " * _LONG + "x" + " " * _LONG, id="open-spaces-both-sides"),
    pytest.param("{{" + "\n" * _LONG + "x", id="open-newlines"),
    pytest.param("{{a" + " " * _LONG + "}", id="half-closed"),
    pytest.param("{{" * _LONG, id="repeated-open"),
    pytest.param("{{ " * _LONG + "x", id="repeated-open-spaced"),
    pytest.param("{{" * _LONG + "x\ny}}", id="repeated-open-closed-after-newline"),
    pytest.param("{{a\nb" * _LONG + "}}", id="repeated-open-newline-inside"),
    pytest.param("{{\n" * _LONG + "a\nb}}", id="repeated-open-newline-after"),
]


def _matches(pattern: re.Pattern[str], text: str) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), m.group(1)) for m in pattern.finditer(text)]


def _llm_variables(text: str) -> list[str]:
    blocks = [{"role": "user", "content": [{"type": "text", "text": text}]}]
    plain = [{"role": "user", "content": text}]
    variables = _extract_variables(blocks)
    assert _extract_variables(plain) == variables
    return variables


def _render_llm(text: str, inputs: dict) -> str:
    return LLMPromptRunner()._replace_placeholders(text, inputs)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "rendered", "http_variables", "llm_variables"),
    [
        ("", "", [], []),
        ("plain text", "plain text", [], []),
        ("{{a}}", "<a>", ["a"], ["a"]),
        ("{{  a  }}", "<a>", ["a"], ["a"]),
        ("{{\n a \n}}", "<a>", ["a"], ["a"]),
        ("{{\ta\r}}", "<a>", ["a"], ["a"]),
        ("{{\u2003a\u00a0}}", "<a>", ["a"], ["a"]),
        ("{{first name}}", "<first name>", ["first name"], ["first name"]),
        ("{{N-1.out[0].k}}", "<N-1.out[0].k>", ["N-1.out[0].k"], ["N-1.out[0].k"]),
        ("{{a}}{{b}}", "<a><b>", ["a", "b"], ["a", "b"]),
        ("{{b}} {{a}} {{b}}", "<b> <a> <b>", ["b", "a"], ["b", "a"]),
        # A name cannot contain a newline; a later "{{" can still match.
        ("{{a\nb}}", "{{a\nb}}", [], []),
        ("{{a\nb}} {{c}}", "{{a\nb}} <c>", ["c"], ["c"]),
        ("{{a\n{{b}}", "{{a\n<b>", ["b"], ["b"]),
        ("{{a {{\nb}}", "{{a <b>", ["b"], ["b"]),
        ("{{{\na}}", "{<a>", ["a"], ["a"]),
        # Extra braces and nested openings.
        ("{{{a}}}", "<{a>}", ["{a"], ["{a"]),
        ("{{a {{b}}", "<a {{b>", ["a {{b"], ["a {{b"]),
        ("{{a}} b}}", "<a> b}}", ["a"], ["a"]),
        # Unclosed or never opened.
        ("{{a", "{{a", [], []),
        ("{{a}", "{{a}", [], []),
        ("a}}", "a}}", [], []),
        ("{{a}} {{b", "<a> {{b", ["a"], ["a"]),
        # Blank placeholders.
        ("{{}}", "<>", [], []),
        ("{{ }}", "<>", [], [" "]),
        ("{{\n}}", "<>", [], []),
        ("{{ \t\n}}", "<>", [], ["\t"]),
        ("{{}}}", "<>}", [], ["}"]),
        ("{{}} and {{b}}", "<> and <b>", ["b"], ["}} and {{b"]),
        ("{{ }}\n{{b}}", "<>\n<b>", ["b"], [" ", "b"]),
        ("{{\n}}\n{{b}}", "<>\n<b>", ["b"], ["b"]),
    ],
)
def test_placeholder_rules(text, rendered, http_variables, llm_variables) -> None:
    assert render_placeholders(text, lambda name: f"<{name}>") == rendered
    assert extract_http_variables({"url": text}) == http_variables
    assert extract_http_variables({"body": {"items": [text]}}) == http_variables
    assert _llm_variables(text) == llm_variables


@pytest.mark.unit
def test_scanner_matches_the_regex_grammar() -> None:
    tokens = ("{{", "}}", "{", "}", " ", "\n", "a")
    for length in range(7):
        for combination in itertools.product(tokens, repeat=length):
            text = "".join(combination)
            found = list(iter_placeholders(text))
            assert found == _matches(_PLACEHOLDER_RE, text), repr(text)
            named = list(iter_placeholders(text, require_name=True))
            assert named == _matches(_NAMED_PLACEHOLDER_RE, text), repr(text)
            single = _SINGLE_PLACEHOLDER_RE.match(text) is not None
            assert is_single_placeholder(text) is single, repr(text)


@pytest.mark.unit
@pytest.mark.parametrize("render", [interpolate_template, _render_llm])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("plain text", "plain text"),
        ("x {{a}} {{ b }}{{a}} y", "x 1 21 y"),
        ("{{first name}}", "Ada"),
        ("{{Node-1.response[0].key}}", "v"),
        ("{{\n a \n}}", "1"),
        ("{{a\nb}} {{b}}", "{{a\nb}} 2"),
        ("{{a\n{{b}}", "{{a\n2"),
        ("{{a}}}", "1}"),
        ("{{a}} {{b", "1 {{b"),
        ("{{count}}", "3"),
        ("{{nested}}", "{{a}}"),
    ],
)
def test_runners_fill_placeholders(render, text, expected) -> None:
    inputs = {
        "a": "1",
        "b": "2",
        "first name": "Ada",
        "Node-1.response[0].key": [{"key": "v"}],
        "count": 3,
        "nested": "{{a}}",
    }
    assert render(text, inputs) == expected


@pytest.mark.unit
def test_runners_keep_their_own_format_for_objects() -> None:
    inputs = {"payload": {"k": "v"}}
    assert interpolate_template("{{payload}}", inputs) == '{"k": "v"}'
    assert _render_llm("{{payload}}", inputs) == "{'k': 'v'}"


@pytest.mark.unit
@pytest.mark.parametrize("render", [interpolate_template, _render_llm])
@pytest.mark.parametrize("text", ["{{}}", "{{ }}", "{{missing}}", "{{a {{a}}"])
def test_runners_reject_unknown_and_blank_placeholders(render, text) -> None:
    with pytest.raises(ValueError):
        render(text, {"a": "1"})


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, True),
        ("", True),
        ("{{a.b}}", True),
        ("  {{  first name  }}\n", True),
        ("{{a\nb}}", True),
        (" ", False),
        ("{{}}", False),
        ("{{ }}", False),
        ("{{{a}}}", False),
        ("{{a}} {{b}}", False),
        ("Bearer {{a}}", False),
        ("{{a}", False),
        (42, False),
    ],
)
def test_credential_reference_is_one_placeholder(value, expected) -> None:
    assert is_credential_reference(value) is expected


@pytest.mark.unit
@pytest.mark.parametrize("text", _HOSTILE_TEXTS)
def test_placeholder_parsing_is_linear(text) -> None:
    started = time.monotonic()
    assert extract_http_variables({"url": text, "body": {"items": [text]}}) == []
    assert _llm_variables(text) == []
    assert interpolate_template(text, {}) == text
    assert _render_llm(text, {}) == text
    assert is_credential_reference(text) is False
    assert time.monotonic() - started < 1.0


@pytest.mark.unit
def test_repeated_blank_placeholders_are_linear() -> None:
    started = time.monotonic()
    assert _llm_variables("{{ }}\n" * _LONG) == [" "]
    assert _llm_variables("{{\n}}\n" * _LONG) == []
    assert extract_http_variables({"url": "{{ }}\n" * _LONG}) == []
    assert time.monotonic() - started < 1.0
