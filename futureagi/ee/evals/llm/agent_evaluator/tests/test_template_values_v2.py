"""A template of a v2 run computes with the same values as in a legacy run."""

import json
import random
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

import jinja2
import pytest

from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.evals.llm.agent_evaluator.inputs_v2 import AbsentInput, AbsentVariable
from ee.evals.llm.agent_evaluator.tests.v2_judge import LEGACY, V2

LINK = "https://files.example.com/photo.png"
PHOTO = "data:image/png;base64," + "iVBORw0KGgo" + "A" * 400


def render(engine, rule_prompt, inputs, *, template_format="jinja", optional=(), **run):
    """The filled-in criteria, and the values the template was given."""
    judge = AgentEvaluator(
        rule_prompt=rule_prompt, model="turing_large", template_format=template_format
    )
    judge._engine = engine
    given = {}
    real = AgentEvaluator._jinja_render

    def spy(template, context, **kwargs):
        given.update(context)
        return real(template, context, **kwargs)

    required = run.pop("required", list(inputs))
    with patch.object(AgentEvaluator, "_jinja_render", staticmethod(spy)):
        text = judge._render_prompt(required, {**inputs, **run}, list(optional))
    return text.split("\n\n--- Input Data ---")[0], given


def both(rule_prompt, inputs, **run):
    return (
        render(LEGACY, rule_prompt, inputs, **run)[0],
        render(V2, rule_prompt, inputs, **run)[0],
    )


# ── Values keep their type ──


@pytest.mark.parametrize("template_format", ["jinja", "mustache"])
@pytest.mark.parametrize(
    "rule_prompt, inputs, text",
    [
        ("{% if escalated %}yes{% else %}no{% endif %}", {"escalated": False}, "no"),
        ("{% if errors %}yes{% else %}no{% endif %}", {"errors": 0}, "no"),
        ("{% if turns > 5 %}long{% else %}short{% endif %}", {"turns": 7}, "long"),
        ("{% if stars == 5 %}five{% else %}other{% endif %}", {"stars": 5}, "five"),
        ("{{ '%.2f'|format(similarity) }}", {"similarity": 0.51234}, "0.51"),
        ("{{ a + b }}", {"a": 1, "b": 2}, "3"),
        ("{{ price * 2 }}", {"price": Decimal("1.25")}, "2.50"),
        ("{{ day.year }}", {"day": date(2026, 12, 31)}, "2026"),
        ("{{ escalated }} {{ errors }}", {"escalated": False, "errors": 0}, "False 0"),
    ],
)
def test_a_number_or_a_yes_no_stays_one(rule_prompt, inputs, text, template_format):
    assert both(rule_prompt, inputs, template_format=template_format) == (text, text)


@pytest.mark.parametrize(
    "rule_prompt, inputs, text",
    [
        (
            "{% for turn in turns %}{{ turn.n }};{% endfor %}",
            [{"n": 1}, {"n": 2}],
            "1;2;",
        ),
        ("{{ turns[0].n }} of {{ turns|length }}", [{"n": 1}, {"n": 2}], "1 of 2"),
        ("{{ turns.a.b + 1 }}", {"a": {"b": 3}}, "4"),
        ("{{ turns.a.b + 1 }}", '{"a": {"b": 3}}', "4"),
        ("{% if turns.ok %}yes{% else %}no{% endif %}", {"ok": False}, "no"),
    ],
)
def test_a_list_or_an_object_reaches_a_jinja_template_as_one(rule_prompt, inputs, text):
    assert both(rule_prompt, {"turns": inputs}) == (text, text)


def a_value(rng, depth=0):
    """Anything a dataset cell, a span field or an API call can hold."""
    makers = [
        lambda: rng.choice([True, False]),
        lambda: rng.choice([0, 1, -3, 7, 10**12]),
        lambda: rng.choice([0.0, 0.5, -1.25, 1e-9, float("inf")]),
        lambda: rng.choice(["", "  ", "\n", None, [], {}]),
        lambda: rng.choice(["0", "false", "None", "[]", "{}", "null", '"quoted"']),
        lambda: rng.choice(["größer", "a {{ b }} {% if %}", "x\r\ny", r"\1 \n", "<b>"]),
        lambda: rng.choice(
            ['[1, 2, {"a": null}]', '{"a": {"b": [0]}}', "[broken", "{x}"]
        ),
        lambda: rng.choice(
            [LINK, PHOTO, json.dumps([PHOTO, PHOTO]), f"see {PHOTO} here"]
        ),
    ]
    if depth < 3:
        makers += [
            lambda: [a_value(rng, depth + 1) for _ in range(rng.randint(1, 3))],
            lambda: {k: a_value(rng, depth + 1) for k in rng.sample("abcd", 2)},
        ]
    if depth == 0:
        makers += [
            lambda: rng.choice([Decimal("0"), Decimal("2.5"), (1, "a"), {3}]),
            lambda: rng.choice([date(2026, 1, 2), datetime(2026, 1, 2, tzinfo=UTC)]),
            lambda: uuid.UUID(int=rng.getrandbits(128)),
        ]
    return rng.choice(makers)()


def same_value(old, new):
    """Type and content; a list or an object as text may spell letters differently."""
    if type(old) is str and type(new) is str and old != new:
        return json.loads(old) == json.loads(new)
    return type(old) is type(new) and repr(old) == repr(new)


@pytest.mark.parametrize("template_format", ["jinja", "mustache"])
def test_200_generated_inputs_are_handed_over_as_in_a_legacy_run(template_format):
    rng = random.Random(1231)
    compared = absent = 0
    for _ in range(200):
        value, optional = a_value(rng), rng.random() < 0.3
        run = {"template_format": template_format, "optional": ["x"] * optional}
        _, old = render(LEGACY, "{{ x }}", {"x": value}, **run)
        _, new = render(V2, "{{ x }}", {"x": value}, **run)

        if isinstance(value, (str, list, dict, type(None))) and not (
            value.strip() if isinstance(value, str) else value
        ):
            absent += 1
            # The word for it differs. What a template computes with does not: an
            # optional or blank text is that text, anything else is undefined.
            if "x" in old:
                assert type(new["x"]) is AbsentInput and new["x"] == old["x"]
                assert bool(new["x"]) is bool(old["x"])
            else:
                assert not new["x"]
                assert type(new["x"]) is (
                    AbsentInput if isinstance(value, str) else AbsentVariable
                )
            continue
        assert same_value(old["x"], new["x"]), value
        compared += 1
    assert compared > 140 and absent > 10


# ── Inputs without content ──

ROW = {"row_context": {"id": 7}}  # lets a legacy run start without its inputs


@pytest.mark.parametrize("empty", [None, [], {}])
@pytest.mark.parametrize(
    "rule_prompt, text",
    [
        ("{{ x|default('none given') }}", "none given"),
        ("{% if x is defined %}with{% else %}without{% endif %}", "without"),
        ("{% if x %}with{% else %}without{% endif %}", "without"),
        ("{% for one in x %}{{ one }}{% else %}nothing{% endfor %}", "nothing"),
        ("{{ x|length }}", "0"),
    ],
)
def test_an_absent_input_is_undefined_as_in_a_legacy_run(rule_prompt, text, empty):
    assert both(rule_prompt, {"x": empty}, **ROW) == (text, text)


@pytest.mark.parametrize(
    "rule_prompt, text",
    [
        ("{{ x }}", "(empty)"),
        ("{{ x.name }} {{ x[0].name }}", "(empty) (empty)"),
        ("{{ x.strip() }}", "(empty)"),
        ("{% for k, v in x.items() %}{{ k }}{% else %}nothing{% endfor %}", "nothing"),
        ("{% if x > 5 %}long{% else %}not long{% endif %}", "not long"),
        ("{% if 5 <= x %}long{% else %}not long{% endif %}", "not long"),
        ("{% if x.startswith('a') %}a{% else %}not a{% endif %}", "not a"),
    ],
)
def test_an_absent_input_never_breaks_a_template(rule_prompt, text):
    assert render(V2, rule_prompt, {"x": None})[0] == text


def test_a_blank_text_is_shown_as_empty_and_measured_as_it_is():
    rule = "[{{ x }}] {{ x|length }} {% if x %}given{% endif %}"

    assert both(rule, {"x": "   "}) == ("[   ] 3 given", "[(empty)] 3 given")


JOINED = [
    "{% set full = first ~ last %}",
    "{% set full = '%s%s'|format(first, last) %}",
    "{% set full %}{{ first }}{{ last }}{% endset %}",
    "{% set full %}{% if output %}{{ first }}{% endif %}{{ last }}{% endset %}",
    "{% macro both() %}{{ first }}{{ last }}{% endmacro %}{% set full = both() %}",
    "{% macro wrap() %}{{ caller() }}{% endmacro %}{% set full %}{% call wrap() %}"
    "{{ first }}{{ last }}{% endcall %}{% endset %}",
    "{% set full %}{% filter upper %}{{ first }}{{ last }}{% endfilter %}{% endset %}",
    "{% set full = [first, last]|join('') %}",
]


@pytest.mark.parametrize(
    "given",
    [{}, {"first": "", "last": ""}, {"first": None, "last": []}],
    ids=["not given", "empty", "none"],
)
@pytest.mark.parametrize("how", JOINED)
def test_empty_optional_inputs_that_a_template_joins_are_nothing(how, given):
    rule = how + "{% if full %}Use {{ full }}.{% else %}No name.{% endif %}"
    run = {
        "required": ["output", "first", "last"],
        "optional": ["first", "last"],
        "template_format": "jinja",
    }

    assert both(rule, {"output": "Hi", **given}, **run) == ("No name.", "No name.")
    assert both(rule, {"output": "Hi", "first": "Ada", "last": ""}, **run) == (
        ("Use ADA.", "Use ADA.") if "upper" in rule else ("Use Ada.", "Use Ada.")
    )


@pytest.mark.parametrize("root", ["row", "span"])
def test_an_empty_field_is_a_word_only_where_it_is_printed(root):
    rule = (
        f"{{{{{root}.a}}}}{{% set x %}}{{{{{root}.a}}}}{{% endset %}}"
        "{% if x %}|given{% else %}|nothing{% endif %}"
        f"{{% raw %}}|{{{{{root}.a}}}}{{% endraw %}}"
    )
    context = {f"{root}_context": {"a": "", "b": 1}}

    old, new = both(rule, {}, **context)

    assert old == f"|nothing|{{{{{root}.a}}}}"
    assert new == f"(empty)|nothing|{{{{{root}.a}}}}"


def test_a_template_jinja_cannot_read_still_names_what_is_not_there():
    rule = "{% broken {{x}} {{ y }} {{row.a}} {{Full Name}}"
    run = {"required": ["x", "y", "Full Name"], "row_context": {"a": ""}}

    text = render(V2, rule, {"x": "", "Full Name": None}, **run)[0]

    assert text == "{% broken (empty) (not provided) (empty) (empty)"


def test_a_none_in_a_loop_is_shown_as_empty():
    rule = "{% for one in items %}[{{ one.n }}]{% endfor %}"

    assert render(V2, rule, {"items": [{"n": None}, {"n": 0}]})[0] == "[(empty)][0]"


def test_an_unknown_name_is_still_no_input():
    assert both("{{ unknown }}", {"x": 1}) == ("{{unknown}}", "{{unknown}}")


def test_a_value_that_is_no_json_is_printed_as_in_a_legacy_run():
    odd = "{% set o = {(1, 2): 'x'} %}{{ o }}"

    assert both(odd, {"x": 1}) == ("{(1, 2): 'x'}", "{(1, 2): 'x'}")


# ── Which short values the message shows ──


def hidden(rule_prompt, inputs):
    judge = AgentEvaluator(
        rule_prompt=rule_prompt, model="turing_large", template_format="jinja"
    )
    judge._engine = V2
    judge._render_prompt(list(inputs), dict(inputs), [])
    return judge._prompt_parts.hidden


def test_a_short_value_that_only_looks_shown_is_named():
    rule = "{% if errors %}Errors.{% endif %} {{ output }} {{ note if errors }}"

    # "0" and "e" stand in the text of another input.
    assert hidden(rule, {"errors": 0, "note": "e", "output": "10 replies"}) == {
        "errors": "0",
        "note": "e",
    }


def test_a_short_value_that_is_printed_is_not_repeated():
    assert hidden("{{ a }} {{ b }} {{ c }}", {"a": 0, "b": False, "c": [1]}) == {}


# ── Names the template binds itself ──

ROOTS = ["row", "span", "trace", "session", "call"]
OWN_NAMES = [
    "{%% for %(root)s in items %%}{{ %(root)s.name }}={{%(root)s.text}};{%% endfor %%}",
    "{%% set %(root)s = items[0] %%}{{ %(root)s.name }}={{%(root)s.text}};",
    "{%% macro show(%(root)s) %%}{{ %(root)s.name }}={{%(root)s.text}};{%% endmacro %%}"
    "{{ show(items[0]) }}",
    "{%% with %(root)s = items[0] %%}{{ %(root)s.name }}={{%(root)s.text}};{%% endwith %%}",
]


@pytest.mark.parametrize("own", OWN_NAMES, ids=["loop", "set", "macro", "with"])
@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize(
    "context", [{"id": "7", "name": "X"}, None], ids=["data", "none"]
)
def test_a_name_the_template_binds_is_its_own(root, own, context):
    run = {f"{root}_context": context} if context else {}

    text, _ = render(
        V2, own % {"root": root}, {"items": [{"name": "A", "text": "b"}]}, **run
    )

    assert text == "A=b;"


@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize("own", OWN_NAMES[1:], ids=["set", "macro", "with"])
def test_the_run_s_data_does_not_reach_a_name_the_template_binds(root, own):
    """Also when the same name is the run's elsewhere, and the field is empty."""
    run = {f"{root}_context": {"id": 7, "name": "MAIN"}}
    rule = f"{{{{{root}.id}}}} " + own % {"root": root}

    text, _ = render(V2, rule, {"items": [{"name": "", "text": "b"}]}, **run)

    assert text == "7 =b;"


@pytest.mark.parametrize("root", ROOTS)
def test_the_same_name_outside_of_the_loop_is_the_run_s(root):
    rule = f"{{{{{root}.id}}}}: {{% for {root} in items %}}{{{{{root}.name}}}};{{% endfor %}}"
    items = {"items": [{"name": "A"}]}

    with_data = render(V2, rule, items, **{f"{root}_context": {"id": 7}})[0]
    without = render(V2, rule, items)[0]

    assert with_data == "7: A;"
    assert without == f"({root} data not provided): A;"


@pytest.mark.parametrize("root", ROOTS)
def test_a_field_that_a_context_does_not_have_still_says_so(root):
    text, _ = render(
        V2,
        f"{{{{{root}.answr}}}} {{{{{root}.note}}}}",
        {},
        **{f"{root}_context": {"note": ""}},
    )

    assert text == "(not provided) (empty)"


def test_only_a_name_taken_from_the_run_asks_for_its_context():
    def roots(rule_prompt, engine=V2):
        judge = AgentEvaluator(rule_prompt=rule_prompt, model="turing_large")
        judge._engine = engine
        return judge._auto_context_roots(rule_prompt)

    loop = "{% for trace in traces %}{{trace.id}}{% endfor %} {{Agent Reply}}"
    assert roots(loop) == set()
    assert roots(loop, LEGACY) == {"trace"}
    assert roots("{{trace.id}} " + loop) == {"trace"}
    # Jinja cannot read it, so the names are found as in a legacy run.
    assert roots("{% broken {{trace.id}}") == {"trace"}


def test_the_undefined_of_an_input_is_one_of_jinja():
    x = AbsentVariable("(empty)", "x")

    assert isinstance(x, jinja2.Undefined) and not x
    # Only the printer shows the word; joined with a text it is nothing.
    assert (x.shown, str(x)) == ("(empty)", "")
