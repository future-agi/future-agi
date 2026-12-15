from collections.abc import Iterator

import pytest

from model_hub.utils import prompt_sandbox
from model_hub.views import run_prompt

# Each over-limit template below emits at most two characters, so only the
# bound on the value it builds can reject it.
VALUES = {"word": "abcde", "items": [1, 2, 3, 4, 5], "row": (1, 2, 3, 4, 5)}


@pytest.fixture(autouse=True)
def small_render_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_prompt, "_MAX_JINJA_RENDER_CHARS", 8)


def assert_over_limit(template: str) -> None:
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.render_template(template, VALUES)


@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{% set s = word + word %}", id="str-set"),
        pytest.param("{{ ('abcde' + 'abcd') | length }}", id="str-literal"),
        pytest.param("{{ (items + items) | length }}", id="list"),
        pytest.param(
            "{{ ([1, 2, 3, 4, 5] + [6, 7, 8, 9]) | length }}", id="list-literal"
        ),
        pytest.param("{{ (row + row) | length }}", id="tuple"),
        pytest.param(
            "{{ ((1, 2, 3, 4, 5) + (6, 7, 8, 9)) | length }}", id="tuple-literal"
        ),
    ],
)
def test_concatenated_value_must_fit(template: str) -> None:
    assert_over_limit(template)


@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{{ (items * 2) | length }}", id="list"),
        pytest.param("{{ (2 * items) | length }}", id="count-first-list"),
        pytest.param("{{ ([0] * 9) | length }}", id="list-literal"),
        pytest.param("{{ ((range(5) | list) * 2) | length }}", id="range-list"),
        pytest.param("{{ (row * 2) | length }}", id="tuple"),
        pytest.param("{{ (2 * row) | length }}", id="count-first-tuple"),
        pytest.param("{{ ((0,) * 9) | length }}", id="tuple-literal"),
    ],
)
def test_repeated_sequence_must_fit(template: str) -> None:
    assert_over_limit(template)


@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{{ ('%9s' % word) | length }}", id="width"),
        pytest.param("{{ ('%9s' % 'abcde') | length }}", id="width-literal"),
        pytest.param("{{ ('%*s' % (9, word)) | length }}", id="star-width"),
        pytest.param("{{ ('%*s' % (-9, word)) | length }}", id="negative-star-width"),
        pytest.param("{{ ('%.9d' % 1) | length }}", id="precision"),
        pytest.param("{{ ('%(w)9s' % {'w': word}) | length }}", id="mapping-key"),
        pytest.param("{{ ('%9s' | format(word)) | length }}", id="filter"),
        pytest.param("{{ ('%9s' | format('abcde')) | length }}", id="filter-literal"),
        pytest.param("{{ ('%9d'.encode() % 1) | length }}", id="bytes-width"),
    ],
)
def test_printf_width_must_fit(template: str) -> None:
    assert_over_limit(template)


@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{{ ('{:>9}'.format(word)) | length }}", id="width"),
        pytest.param("{{ ('{:>9}'.format('abcde')) | length }}", id="width-literal"),
        pytest.param("{{ ('{:>{w}}'.format(word, w=9)) | length }}", id="nested-width"),
        pytest.param("{{ ('{:.9f}'.format(1)) | length }}", id="precision"),
        pytest.param(
            "{{ ('{w:>9}'.format_map({'w': word})) | length }}", id="format-map"
        ),
        pytest.param("{{ (('{:>9}' | safe).format(word)) | length }}", id="markup"),
    ],
)
def test_format_spec_width_must_fit(template: str) -> None:
    assert_over_limit(template)


class Unrendered:
    """Fails the test if anything builds its text form."""

    def __str__(self) -> str:
        pytest.fail("An over-limit value must be rejected before it is built.")

    __repr__ = __str__


class UnrenderedList(Unrendered, list[object]):
    pass


class UnrenderedTuple(Unrendered, tuple[object, ...]):
    pass


class UnrenderedDict(Unrendered, dict[str, object]):
    pass


# Each holds nine or more characters of text in few elements.
BIG_CONTAINERS = {
    "list": lambda: UnrenderedList(["abcde", "abcde"]),
    "tuple": lambda: UnrenderedTuple(("abcde", "abcde")),
    "dict": lambda: UnrenderedDict({"key": "abcdefghi"}),
    "nested": lambda: UnrenderedList([["abcde"], ("abcde",)]),
}


@pytest.mark.parametrize("kind", BIG_CONTAINERS)
@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{{ big }}", id="printed"),
        pytest.param("{{ big ~ '' }}", id="concatenated"),
        pytest.param("{{ (big ~ 'x') | length }}", id="concatenated-length"),
    ],
)
def test_container_text_must_fit_before_it_is_built(kind: str, template: str) -> None:
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.render_template(template, {"big": BIG_CONTAINERS[kind]()})


@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{{ ([word] * 2) | length }}", id="list-of-text"),
        pytest.param("{{ ([[word]] * 2) | length }}", id="nested"),
        pytest.param("{{ ([word] + [word]) | length }}", id="added"),
    ],
)
def test_container_items_count_by_their_text(template: str) -> None:
    assert_over_limit(template)


@pytest.mark.parametrize(
    "template",
    [
        pytest.param(
            "{% set x %}{% for i in range(3) %}{{ word }}{% endfor %}{% endset %}",
            id="set-body",
        ),
        pytest.param(
            "{% filter upper %}{% for i in range(3) %}{{ word }}{% endfor %}"
            "{% endfilter %}",
            id="filter-body",
        ),
        pytest.param(
            "{% macro wrap() %}{{ caller() }}{% endmacro %}"
            "{% call wrap() %}{{ word }}{{ word }}{% endcall %}",
            id="caller-body",
        ),
        pytest.param(
            "{% macro wrap() %}{{ caller() }}{{ caller() }}{% endmacro %}"
            "{% call wrap() %}{{ word }}{% endcall %}",
            id="macro-body",
        ),
    ],
)
def test_captured_body_must_fit(template: str) -> None:
    assert_over_limit(template)


def test_namespace_loop_concatenation_must_fit() -> None:
    template = (
        "{% set ns = namespace(x='') %}"
        "{% for i in range(100) %}{% set ns.x = ns.x ~ word %}{% endfor %}"
    )
    assert_over_limit(template)


# Each filter builds its result with one of these, so the limit has to reject
# the call before it is reached.
_FILTER_BUILDERS = [
    "do_replace",
    "do_center",
    "do_indent",
    "do_wordwrap",
    "do_join",
    "do_truncate",
]


@pytest.mark.parametrize(
    "template",
    [
        pytest.param(
            "{{ (word | replace('a', 'xxxxxxxxxx')) | length }}", id="replace"
        ),
        pytest.param("{{ (word | replace('', 'xx')) | length }}", id="replace-empty"),
        pytest.param("{{ (([word] * 2) | join) | length }}", id="join-items"),
        pytest.param("{{ (items | join('--')) | length }}", id="join-separators"),
        pytest.param("{{ (word | center(9)) | length }}", id="center"),
        pytest.param("{{ (word | indent(9)) | length }}", id="indent"),
        pytest.param("{{ (word | indent('xxxxxxxxxx')) | length }}", id="indent-text"),
        pytest.param("{{ (word | wordwrap(9)) | length }}", id="wordwrap-width"),
        pytest.param(
            "{{ (word | wordwrap(2, wrapstring='xxxxxxxx')) | length }}",
            id="wordwrap-wrapstring",
        ),
        pytest.param("{{ (word | truncate(9)) | length }}", id="truncate-length"),
        pytest.param("{{ (word | truncate(3, end='xxxxxxxxx')) | length }}", id="end"),
    ],
)
def test_filter_result_must_fit(template: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def build(*_args: object, **_kwargs: object) -> str:
        pytest.fail("An over-limit result must be rejected before it is built.")

    for name in _FILTER_BUILDERS:
        monkeypatch.setattr(prompt_sandbox, name, build)
    assert_over_limit(template)


@pytest.mark.parametrize(
    "template,expected",
    [
        ("{{ word ~ 'xyz' }}", "abcdexyz"),
        ("{{ word | replace('a', 'b') }}", "bbcde"),
        ("{{ [1, 2, 3] | join('-') }}", "1-2-3"),
        ("{{ 'ab' | center(8) }}", "   ab   "),
        ("{{ word | indent(2) }}", "abcde"),
        ("{{ 'ab cd' | wordwrap(3) }}", "ab\ncd"),
        ("{{ word | truncate(5) }}", "abcde"),
        ("{% set x %}{{ word }}{% endset %}{{ x }}", "abcde"),
        ("{% filter upper %}{{ word }}{% endfilter %}", "ABCDE"),
        (
            "{% macro wrap() %}[{{ caller() }}]{% endmacro %}"
            "{% call wrap() %}{{ word }}{% endcall %}",
            "[abcde]",
        ),
        ("{{ [1, 2] }}", "[1, 2]"),
        ("{{ (1, 2) }}", "(1, 2)"),
        ("{{ {'a': 1} }}", "{'a': 1}"),
        ("{{ [] ~ 'ab' }}", "[]ab"),
        ("{{ word + 'xyz' }}", "abcdexyz"),
        ("{{ (items + [6, 7, 8]) | length }}", "8"),
        ("{{ (row + (6, 7, 8)) | length }}", "8"),
        ("{{ ([0, 1] * 4) | length }}", "8"),
        ("{{ (4 * (0, 1)) | length }}", "8"),
        ("{{ '%8s' % word }}", "   abcde"),
        ("{{ '%*s' % (8, word) }}", "   abcde"),
        ("{{ '%.2f' % 1 }}", "1.00"),
        ("{{ '%(w)s!' % {'w': word} }}", "abcde!"),
        ("{{ '100%%' % () }}", "100%"),
        ("{{ ('%8d'.encode() % 1) | length }}", "8"),
        ("{{ '%8s' | format(word) }}", "   abcde"),
        ("{{ '{:>8}'.format(word) }}", "   abcde"),
        ("{{ '{:>{w}}'.format(word, w=8) }}", "   abcde"),
        ("{{ '{w:>8}'.format_map({'w': word}) }}", "   abcde"),
        ("{{ ('{:>8}' | safe).format(word) }}", "   abcde"),
        ("{{ 7 % 3 }}", "1"),
        ("{{ 2 + 3 }}", "5"),
        ("{{ 2 * 3 }}", "6"),
    ],
)
def test_values_within_limit_render_unchanged(template: str, expected: str) -> None:
    assert run_prompt.render_template(template, VALUES) == expected


def test_string_repetition_accepts_exact_character_limit() -> None:
    assert run_prompt.render_template("{{ word * 4 }}", {"word": "éa"}) == "éa" * 4


@pytest.mark.parametrize(
    "template",
    [
        "{{ (word * 3) | length }}",
        "{{ (3 * word) | length }}",
        "{{ ('abc' * 3) | length }}",
    ],
)
def test_repeated_value_itself_must_fit(template: str) -> None:
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.render_template(template, {"word": "abc"})


def test_loop_output_stops_at_character_limit() -> None:
    def parts() -> Iterator[str]:
        yield from ("abcd", "efgh", "i")
        pytest.fail("Rendering should stop at the first over-limit chunk.")

    template = "{% for part in parts %}{{ part }}{% endfor %}"
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.render_template(template, {"parts": parts()})

    result = run_prompt.render_template(template, {"parts": ["abcd", "efgh"]})
    assert result == "abcdefgh"


def test_message_render_propagates_character_limit() -> None:
    context = {"word": "abcdefgh"}
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.process_text_with_media("{{ word }}!", {}, context, 0, None)


# Each JSON cell parses to one short item but prints its longer stored text.
# The templates assign the joined value instead of printing it, so only the
# join or "~" size check can refuse them.
STORED_JSON_TEXT = {
    "padded": '{"a": 1}' + " " * 20,
    "long-float": '{"a": 1.' + "0" * 20 + "}",
    "repaired": "{a: 1} with a sentence after it",
}


@pytest.mark.parametrize("raw", STORED_JSON_TEXT.values(), ids=STORED_JSON_TEXT)
@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{% set x = [cell] | join %}ok", id="join"),
        pytest.param("{% set x = cell ~ '' %}ok", id="concatenated"),
        pytest.param("{% set x = rows | join(attribute='c') %}ok", id="join-attribute"),
    ],
)
def test_json_cell_counts_its_stored_text(raw: str, template: str) -> None:
    cell = run_prompt.JsonStr({"a": 1}, raw)
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.render_template(template, {"cell": cell, "rows": [{"c": cell}]})


def test_short_json_cell_renders_its_stored_text() -> None:
    cell = run_prompt.JsonStr({"a": 1}, '{"a":1}')
    assert run_prompt.render_template("{{ cell ~ '' }}", {"cell": cell}) == '{"a":1}'
