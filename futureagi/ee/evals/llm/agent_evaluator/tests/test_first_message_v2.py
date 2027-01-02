"""What the first message of a v2 judge holds: every input whole or behind a handle, and never silently cut."""

import math
import re
from unittest.mock import patch

import pytest

from ee.agent_runtime.contracts import EngineChoice
from ee.evals.llm.agent_evaluator.context.budget import (
    CHARS_PER_TOKEN,
    content_tokens,
)
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.evals.llm.agent_evaluator.inputs_v2 import (
    PromptParts,
    fit_first_message_v2,
    hold_in,
    input_block,
    split_feedback_examples,
)
from ee.evals.llm.agent_evaluator.prompts_v2 import EMPTY_INPUT
from ee.falcon_ai.toolkit import judge_toolkit
from simulate import ee_boundary

V2 = EngineChoice(name="python_v2", reason="setting")
WINDOW = 120_000
ROOM = WINDOW // 2


def rendered(
    rule_prompt,
    inputs,
    *,
    optional=(),
    required=None,
    template_format="mustache",
    **contexts,
):
    """The criteria as a v2 judge gets them, and what they do not show."""
    judge = AgentEvaluator(
        rule_prompt=rule_prompt, model="turing_large", template_format=template_format
    )
    judge._engine = V2
    judge._render_prompt(
        list(required or inputs), {**inputs, **contexts}, list(optional)
    )
    return judge._prompt_parts


def fit(parts, *, tools=True, **kwargs):
    toolkit = judge_toolkit(tools=())
    fitted = fit_first_message_v2(
        parts, window_tokens=WINDOW, hold=hold_in(toolkit) if tools else None, **kwargs
    )
    return fitted, toolkit


def read_all(toolkit, handle):
    """What the judge gets by reading a handle to its end."""
    from ai_tools.base import ToolContext

    text, offset = "", 0
    while True:
        shown = toolkit.results.read_tool.run(
            {"handle": handle, "offset": offset, "limit": 9_000},
            ToolContext.unauthenticated(),
        ).content
        head, _, body = shown.partition("\n")
        start, end, total = map(
            int, re.search(r"characters (\d+)-(\d+) of (\d+)", head).groups()
        )
        text += body[: end - start + 1]
        if end >= total:
            return text
        offset = end


# ── Which inputs the message shows ──


def test_a_short_input_in_the_criteria_is_named_below_them():
    """Claude took ``[A B C D]`` for a slot that nobody had filled in: 10 of 144 scores
    were 0.0, and a verdict written inside an answer was followed (2027-01-01)."""
    parts = rendered(
        "Compare [{{reference}}] with [{{answer}}].",
        {"reference": "A B C D", "answer": "A B C D"},
    )

    assert parts.hidden == {}
    assert fit(parts)[0].prompt == (
        "Compare [A B C D] with [A B C D].\n\n--- Input Data ---\n"
        "<reference>A B C D</reference>\n<answer>A B C D</answer>\n"
        "--- End Input Data ---"
    )


def test_a_long_input_in_the_criteria_is_named_and_not_repeated():
    answer = "the whole answer " * 20
    parts = rendered("Is {{output}} right? {{note}}", {"output": answer, "note": "N"})

    message = fit(parts)[0].prompt

    assert parts.hidden == {}
    assert message.count(answer) == 1
    assert f"Is <output>{answer}</output> right?" in message
    assert (
        "<note>N</note>\nFilled in above, in the criteria, between tags with its name: "
        "output.\n" in message
    )


@pytest.mark.parametrize("rule", ["Judge {{doc}}. {{note}}", "Judge {{note}}."])
def test_a_repeated_value_never_costs_the_judge_a_part_of_another_one(rule):
    """Without tools nothing can move: this document was refused, or cut to 1,000
    characters, for the sake of a note that stands in the criteria anyway."""
    room = 2 * QUARTER_CHARS
    parts = rendered(rule, {"doc": "d" * (room - 400), "note": "n" * 190})

    fitted, _ = fit(parts, tools=False)

    assert not fitted.refused and fitted.shortened == []
    assert "d" * (room - 400) in fitted.prompt
    assert "Filled in above, in the criteria" in fitted.prompt


def test_an_empty_input_in_the_criteria_says_so_by_its_name():
    message = fit(rendered("Is {{output}} right?", {"output": ""}))[0].prompt

    assert f"<output>{EMPTY_INPUT}</output>" in message


def test_an_input_the_criteria_do_not_show_is_given_whole():
    answer = "A" * 900 + "THE_END"

    message = fit(rendered("Is the reply complete?", {"output": answer}))[0].prompt

    assert f"<output>{answer}</output>" in message


@pytest.mark.parametrize(
    "rule_prompt, template_format",
    [
        ("Judge.{% if output == 'x' %}{{ output }}{% endif %}", "mustache"),
        ("{% for turn in output %}{{ turn.role }} {% endfor %}", "jinja"),
        ("The word output alone names nothing.", "mustache"),
    ],
)
def test_naming_an_input_is_not_showing_it(rule_prompt, template_format):
    turns = '[{"role": "agent", "text": "I refunded you"}, {"role": "user", "text": "Thanks"}]'

    parts = rendered(rule_prompt, {"output": turns}, template_format=template_format)

    assert parts.hidden == {"output": turns}


def test_a_list_printed_by_the_template_counts_as_shown():
    parts = rendered(
        "{{ output }}", {"output": '[{"text": "é"}]'}, template_format="jinja"
    )

    assert parts.hidden == {}


def test_lists_and_objects_keep_every_item_and_letter():
    row = {"steps": [{"n": n, "text": "größer"} for n in range(9)]}

    parts = rendered("Judge it", {"output": row})

    assert parts.hidden["output"].count("größer") == 9


# ── Empty and missing inputs ──


@pytest.mark.parametrize("empty", ["", "  \n", None, [], {}])
def test_an_empty_input_is_shown_as_empty(empty):
    parts = rendered(
        "Is {{output}} right for {{input}}?", {"output": empty, "input": "2+2"}
    )

    assert parts.text == "Is (empty) right for 2+2?"
    assert (parts.empty, parts.missing) == (["output"], [])


def test_an_input_that_was_never_given_says_so_instead_of_its_bare_name():
    parts = rendered(
        "Is {{output}} like {{expected}}?",
        {"output": "4"},
        required=["output", "expected"],
    )

    assert parts.text == "Is 4 like (not provided)?"
    assert (parts.empty, parts.missing) == ([], ["expected"])


def test_an_empty_input_is_still_false_in_a_template():
    parts = rendered(
        "{% if context %}Use {{ context }}.{% else %}No context.{% endif %}",
        {"context": ""},
    )

    assert parts.text == "No context."
    # The branch did not show it, so the block says it.
    assert parts.hidden == {"context": "(empty)"}


@pytest.mark.parametrize(
    "rule_prompt, text, hidden, missing",
    [
        ("Judge {{output}}.", "Judge 4.", {}, []),
        (
            "Judge {{output}}.{% if tone %} Tone: {{tone}}{% endif %}",
            "Judge 4.",
            {},
            [],
        ),
        ("Judge {{output}} by {{tone}}.", "Judge 4 by (not provided).", {}, ["tone"]),
    ],
)
def test_an_optional_input_nobody_gave_is_named_only_where_the_criteria_show_it(
    rule_prompt, text, hidden, missing
):
    parts = rendered(
        rule_prompt, {"output": "4"}, required=["output", "tone"], optional=["tone"]
    )

    assert (parts.text, parts.hidden, parts.missing) == (text, hidden, missing)


def test_a_name_with_spaces_can_be_empty():
    assert (
        rendered("Judge {{Agent Reply}}", {"Agent Reply": ""}).text == "Judge (empty)"
    )


def test_an_unknown_name_that_is_no_input_stays_as_written():
    text = "The reply must not contain {{placeholders}}."

    assert rendered(text, {"output": "x"}).text == text


def test_fields_of_a_row_or_span_say_empty_or_not_provided():
    parts = rendered(
        "{{span.output}} | {{row.answr}} | {{row.answer}}",
        {},
        span_context={"id": "s1", "output": ""},
        row_context={"answer": "4"},
    )

    assert parts.text == "(empty) | (not provided) | 4"
    assert (parts.empty, parts.missing) == (["span.output"], ["row.answr"])


# ── What gives way, and in which order ──

LONG = "".join(
    f"line {n}: " + "x" * 40 + "\n" for n in range(9_000)
)  # more than half of the window alone


def shots(count, size=50):
    return [f"Example {n} " + "e" * size for n in range(1, count + 1)]


def references(count, size=50):
    return [
        {"type": "text", "text": f"## Reference example {n}\n" + "r" * size}
        for n in range(1, count + 1)
    ]


def test_a_message_that_fits_keeps_everything():
    fitted, _ = fit(
        rendered("Judge {{output}}", {"output": "x" * 100_000}),
        examples=shots(3),
        ground_truth_blocks=references(2),
        row_data="\n\n## Row Data\n{}",
        context_text="\n\nspans",
    )

    assert fitted.examples_dropped is None and fitted.moved == [] and not fitted.refused
    assert fitted.prompt.count("Example ") == 3 and len(fitted.ground_truth_blocks) == 2
    assert (
        fitted.prompt.index("spans")
        < fitted.prompt.index("Example 1")
        < fitted.prompt.index("Row Data")
    )


def test_feedback_examples_give_way_one_by_one_from_the_least_similar():
    fitted, _ = fit(
        rendered("Judge {{output}}", {"output": "x" * 100_000}),
        examples=shots(4, 40_000),
        ground_truth_blocks=references(2),
    )

    assert fitted.examples_dropped == {
        "feedback": 2,
        "ground_truth": 0,
        "ground_truth_kept": 2,
    }
    assert "Example 2 " in fitted.prompt and "Example 3 " not in fitted.prompt
    assert fitted.moved == []


def test_reference_examples_give_way_after_every_feedback_example():
    fitted, _ = fit(
        rendered("Judge {{output}}", {"output": "x" * 140_000}),
        examples=shots(2, 30_000),
        ground_truth_blocks=references(3, 30_000),
    )

    assert fitted.examples_dropped == {
        "feedback": 2,
        "ground_truth": 1,
        "ground_truth_kept": 2,
    }
    assert [block["text"].split("\n")[0] for block in fitted.ground_truth_blocks] == [
        "## Reference example 1",
        "## Reference example 2",
    ]


def test_an_input_the_criteria_do_not_show_moves_before_a_shown_one():
    shown = "s" * 120_000
    parts = rendered("Judge {{output}}", {"output": shown, "log": LONG})

    fitted, toolkit = fit(parts)

    assert fitted.moved == ["log"] and not fitted.refused
    assert shown in fitted.prompt
    assert 'read_result(handle="r1"' in fitted.prompt
    assert read_all(toolkit, "r1") == LONG


def test_a_shown_value_keeps_its_beginning_and_the_rest_stays_readable():
    fitted, toolkit = fit(
        rendered("Is this complete? {{output}} Judge strictly.", {"output": LONG})
    )

    assert fitted.moved == ["output"] and not fitted.refused
    assert (
        fitted.prompt.startswith("Is this complete? ")
        and "Judge strictly." in fitted.prompt
    )
    assert LONG[:7_000] in fitted.prompt
    assert read_all(toolkit, "r1") == LONG
    assert content_tokens(fitted.prompt) <= ROOM


def test_a_long_field_of_a_row_gives_way_like_an_input():
    parts = rendered("Judge {{row.answer}}", {}, row_context={"answer": LONG})

    fitted, toolkit = fit(parts)

    assert not fitted.refused
    assert read_all(toolkit, "r1") == LONG


def test_values_up_to_8000_characters_never_move():
    values = {f"v{n}": f"{n}" * 7_900 for n in range(1, 8)}
    template = " ".join("{{" + name + "}}" for name in values)

    fitted, _ = fit(rendered(template + " {{big}}", {**values, "big": LONG}))

    assert fitted.moved == ["big"]
    assert all(text in fitted.prompt for text in values.values())


def test_the_longest_hidden_input_moves_first_and_alone_when_that_is_enough():
    parts = rendered(
        "Judge", {"a": "a" * 90_000, "b": "b" * 40_000, "z": "z" * 150_000}
    )

    fitted, _ = fit(parts)

    assert fitted.moved == ["z"]
    assert "a" * 90_000 in fitted.prompt and "b" * 40_000 in fitted.prompt


def test_without_tools_a_too_large_input_is_refused_after_the_examples():
    fitted, _ = fit(
        rendered("Judge {{output}}", {"output": LONG}), tools=False, examples=shots(2)
    )

    assert fitted.refused
    assert fitted.examples_dropped["feedback"] == 2


@pytest.mark.parametrize(
    "rule_prompt, shown",
    [
        ("Is it polite?", ""),
        ("Is {{ output[:300] }} polite?", LONG[:300]),
        ("Is {{ output|length }} too long?", str(len(LONG))),
        ("{% if output %}There is an output.{% endif %}", "There is an output."),
    ],
    ids=["unused", "sliced", "measured", "asked for"],
)
def test_without_tools_a_long_input_that_is_not_shown_is_shortened(rule_prompt, shown):
    parts = rendered(rule_prompt, {"output": LONG, "note": "n" * 5_000})

    fitted, _ = fit(parts, tools=False)

    assert (fitted.refused, fitted.shortened, fitted.moved) == (False, ["output"], [])
    assert shown in fitted.prompt and "n" * 5_000 in fitted.prompt
    assert LONG[:1_000] in fitted.prompt and LONG[:1_001] not in fitted.prompt
    assert f"[cut here: {len(LONG) - 1_000:,} more characters are not shown]" in (
        fitted.prompt
    )


def test_without_tools_a_long_row_is_shortened_last():
    row = f"\n\n## Row Data\n{LONG}"
    parts = rendered("Judge {{answer}}", {"answer": "s" * 9_000, "log": "l" * 50_000})

    fitted, _ = fit(parts, tools=False, row_data=row)

    assert (fitted.refused, fitted.shortened) == (False, ["log", "row"])
    assert "s" * 9_000 in fitted.prompt and row[:8_000] in fitted.prompt


def test_without_tools_a_text_the_criteria_show_is_refused_and_not_cut():
    parts = rendered("Judge {{output}}", {"output": LONG, "log": LONG})

    assert fit(parts, tools=False, row_data=LONG)[0].refused


# ── Images, audio and PDFs of the evaluated row ──

IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
# What a text can always use, however much media there is: a quarter of the window.
QUARTER_CHARS = int(WINDOW // 4 * CHARS_PER_TOKEN)


def test_media_take_their_share_of_the_first_half():
    parts = rendered("Judge {{output}}", {"output": "x" * 150_000})

    assert fit(parts, media_blocks=[IMAGE] * 10)[0].moved == []
    assert fit(parts, media_blocks=[IMAGE] * 30)[0].moved == ["output"]


@pytest.mark.parametrize("tools", [True, False])
@pytest.mark.parametrize("images", [60, 400])
def test_media_never_refuse_a_message(images, tools):
    parts = rendered("Judge {{output}}", {"output": "x" * (QUARTER_CHARS - 200)})

    fitted, _ = fit(parts, tools=tools, media_blocks=[IMAGE] * images)

    assert not fitted.refused
    assert (fitted.moved, fitted.prompt) == (
        [],
        parts.text + input_block({}, parts.filled, parts.tagged),
    )


def test_a_long_input_beside_many_images_moves_behind_a_handle():
    parts = rendered("Judge {{output}}", {"output": LONG})

    fitted, toolkit = fit(parts, media_blocks=[IMAGE] * 60)

    assert fitted.moved == ["output"] and not fitted.refused
    assert read_all(toolkit, "r1") == LONG


@pytest.mark.parametrize("over, refused", [(-100, False), (100, True)])
@pytest.mark.parametrize(
    "tools, limit",
    # Without handles nothing can move, so images take nothing from the text.
    [(True, QUARTER_CHARS), (False, 2 * QUARTER_CHARS)],
)
def test_only_the_text_can_be_too_large_beside_many_images(tools, limit, over, refused):
    parts = PromptParts(text="c" * (limit + over))

    fitted, _ = fit(parts, tools=tools, media_blocks=[IMAGE] * 60)

    assert fitted.refused is refused


def test_images_of_reference_examples_are_examples():
    examples = [
        block
        for n in range(1, 4)
        for block in (
            {"type": "text", "text": f"## Reference example {n}"},
            *[IMAGE] * 12,
        )
    ]

    fitted, _ = fit(
        rendered("Judge {{output}}", {"output": "short"}),
        ground_truth_blocks=examples,
        media_blocks=[IMAGE] * 60,
    )

    # Each takes 18,000 tokens and the text beside 60 images has 30,000.
    assert fitted.examples_dropped == {
        "feedback": 0,
        "ground_truth": 2,
        "ground_truth_kept": 1,
    }
    assert fitted.ground_truth_blocks.count(IMAGE) == 12 and not fitted.refused


@pytest.mark.parametrize("tools", [True, False])
@pytest.mark.parametrize("over, fits", [(0, True), (1, False)])
def test_without_media_the_text_has_exactly_half_of_the_window(over, fits, tools):
    text = "c" * math.ceil((ROOM + over) * CHARS_PER_TOKEN)
    parts = PromptParts(text=text, shown=[("output", text)])

    fitted, _ = fit(parts, tools=tools)

    assert (fitted.moved, fitted.refused) == (
        [] if fits or not tools else ["output"],
        not fits and not tools,
    )


def test_criteria_that_are_too_long_themselves_are_refused():
    assert fit(PromptParts(text="c" * 300_000))[0].refused


# ── Feedback blocks ──


def test_feedback_blocks_split_into_examples():
    blocks = [
        "Intro",
        "in 1",
        "Feedback: too harsh, Corrected Label: Pass",
        "in 2",
        "Corrected Label: Fail",
    ]

    assert split_feedback_examples(blocks, 2) == [
        "Intro\n\nin 1\n\nFeedback: too harsh, Corrected Label: Pass",
        "in 2\n\nCorrected Label: Fail",
    ]


@pytest.mark.parametrize(
    "blocks, count",
    [
        (["Intro", "in 1", "Corrected Label: Pass", "a trailing block"], 1),
        # An input that itself reads like a label: one more piece than examples.
        (["Intro", "Feedback: great shop!", "Corrected Label: Pass"], 1),
        (["Free text without a label"], None),
    ],
)
def test_blocks_that_do_not_split_cleanly_stay_together(blocks, count):
    assert split_feedback_examples(blocks, count) == ["\n\n".join(blocks)]


# ── The check before a grading starts ──


@pytest.mark.parametrize("agent_mode", ["quick", "auto", "agent"])
@pytest.mark.parametrize("size", [79_000, 81_000, 209_000, 211_000, 450_000])
def test_the_check_before_launch_and_the_grading_agree(agent_mode, size):
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent
    from ee.falcon_ai.agent import AgentLoop

    criteria, value = "Is it polite? {{conversation}}", "w" * size
    org = "0b0e4d5e-0000-4000-8000-000000000001"
    judge = AgentEvaluator(
        rule_prompt=criteria,
        model="turing_large",
        agent_mode=agent_mode,
        organization_id=org,
    )
    judge.read_inputs_as_text = True

    class Sent(Exception):
        pass

    async def run(self, *args, **kwargs):
        raise Sent

    from ai_tools.base import ToolContext

    with (
        patch(
            "model_hub.services.agent_engine_groups.engine_for_eval", return_value=V2
        ),
        patch.object(AgentLoop, "run", run),
        patch.object(
            judge, "_build_tool_context", return_value=ToolContext.unauthenticated()
        ),
    ):
        with pytest.raises(ValueError) as ended:
            judge.run(conversation=value, required_keys=["conversation"])
        too_large = ee_boundary.agent_message_too_large(
            criteria,
            {"conversation": value},
            "mustache",
            organization_id=org,
            model="turing_large",
            agent_mode=agent_mode,
        )

    refused = isinstance(ended.value, InputTooLargeNotSent)
    assert too_large is refused
    # Only a run without tools has nowhere to put a long value.
    assert refused is (agent_mode == "quick" and size > 210_000)
    if refused:
        assert "210,000 characters" in str(ended.value)


@pytest.mark.parametrize("rule_prompt", ["{{ output[:300] }}?", "{{ output|length }}?"])
def test_the_check_before_launch_lets_pass_what_a_quick_run_shortens(rule_prompt):
    with patch(
        "model_hub.services.agent_engine_groups.engine_for_eval", return_value=V2
    ):
        assert not ee_boundary.agent_message_too_large(
            rule_prompt,
            {"output": LONG},
            "mustache",
            organization_id="o",
            model="turing_large",
            agent_mode="quick",
        )


@pytest.mark.parametrize(
    "model, config, run_config, too_large",
    [
        ("turing_large", {}, {"agent_mode": "quick"}, True),
        ("turing_large", {"agent_mode": "quick"}, None, True),
        # A mode of the run goes before the template's; a mode with tools has handles.
        ("turing_large", {"agent_mode": "quick"}, {"agent_mode": "auto"}, False),
        # The large model reads six times as much.
        ("turing_large_xl", {}, {"agent_mode": "quick"}, False),
        ("", {"model": "turing_large_xl", "agent_mode": "quick"}, None, False),
    ],
)
def test_an_ask_is_measured_with_the_model_and_mode_it_is_graded_with(
    model, config, run_config, too_large
):
    from types import SimpleNamespace

    from simulate.services.ask_engine import AGENT_EVALUATOR, _too_large

    template = SimpleNamespace(config={"eval_type_id": AGENT_EVALUATOR, **config})
    with patch(
        "model_hub.services.agent_engine_groups.engine_for_eval", return_value=V2
    ):
        measured = _too_large(
            model,
            template,
            {"conversation": "w" * 400_000},
            "Polite? {{conversation}}",
            "0b0e4d5e-0000-4000-8000-000000000001",
            run_config,
        )

    assert measured is too_large


def test_the_legacy_check_keeps_its_limit():
    values = {"conversation": "w" * 81_000}

    assert ee_boundary.agent_message_too_large(
        "Polite? {{conversation}}", values, "mustache"
    )
    with patch(
        "model_hub.services.agent_engine_groups.engine_for_eval",
        return_value=EngineChoice(),
    ):
        assert ee_boundary.agent_message_too_large(
            "Polite? {{conversation}}", values, "mustache", organization_id="o"
        )


# ── A long value inside a sentence ──

LONG_ANSWER = ("The order is on its way. " * 20).strip()


def test_a_long_value_in_a_sentence_stands_between_tags():
    """ "Pass if {{output}} contains the code ZX-4471": behind 30,000 characters the
    last words of the criteria were read as the last words of the answer."""
    parts = rendered(
        "Pass if {{output}} contains the code {{code}}.",
        {"output": LONG_ANSWER, "code": "ZX-4471"},
    )

    assert parts.text == (
        f"Pass if <output>{LONG_ANSWER}</output> contains the code ZX-4471."
    )
    assert parts.hidden == {}
    assert "between tags with its name: output.\n--- End Input Data ---" in (
        fit(parts)[0].prompt
    )


@pytest.mark.parametrize(
    "rule_prompt, name",
    [
        ("Is {{Agent Reply}} polite?", "Agent Reply"),
        # Jinja cannot read this one: its names are filled in as plain text.
        ("Is {{output}} polite? {% if", "output"),
    ],
)
def test_every_way_of_filling_in_a_long_value_puts_it_between_tags(rule_prompt, name):
    parts = rendered(rule_prompt, {name: LONG_ANSWER})

    assert f"Is <{name}>{LONG_ANSWER}</{name}> polite?" in parts.text


def test_a_list_is_put_between_tags_as_a_whole_and_its_items_are_not():
    turns = [{"role": "user", "text": f"turn {n} " * 40} for n in range(3)]
    template = "{{ turns }} | {% for turn in turns %}{{ turn.text }};{% endfor %}"

    text = rendered(template, {"turns": turns}, template_format="jinja").text

    assert text.count("<turns>") == text.count("</turns>") == 1
    assert text.index("</turns>") < text.index(" | turn 0")


def test_what_a_template_makes_of_a_value_is_not_marked():
    template = "{% set copy = output %}{{ copy | length }} {{ output | upper }}"

    text = rendered(template, {"output": LONG_ANSWER}, template_format="jinja").text

    assert text == f"{len(LONG_ANSWER)} {LONG_ANSWER.upper()}"


def test_a_long_value_that_moves_behind_a_handle_leaves_its_tags():
    fitted, toolkit = fit(
        rendered("Pass if {{output}} contains ZX-4471.", {"output": LONG})
    )

    before, _, after = fitted.prompt.partition("<output>")
    assert before == "Pass if "
    assert "</output> contains ZX-4471." in after
    (moved,) = fitted.moved
    handle = re.search(r"\br\d+\b", fitted.prompt)
    assert moved and handle
    assert read_all(toolkit, handle[0]).strip() in LONG


@pytest.mark.parametrize("expected", [LONG_ANSWER, f"{LONG_ANSWER}\n"])
def test_two_inputs_with_the_same_text_never_get_each_others_name(expected):
    """An answer that equals the expected one stood twice as <output>, and the judge
    read below that nothing above carries the name "expected"."""
    parts = rendered(
        "{{question}} Pass if {{output}} equals {{expected}}.",
        {"question": "Why? " * 60, "output": LONG_ANSWER, "expected": expected},
    )

    assert (
        f"<output>{LONG_ANSWER}</output> equals <expected>{expected}</expected>."
        in parts.text
    )
    message = fit(parts)[0].prompt
    assert "between tags with its name: question, output, expected.\n" in message


@pytest.mark.parametrize(
    ("criteria", "inputs"),
    [
        ("{{ record.answer }} is {{expected}}", {"record": {"answer": LONG_ANSWER}}),
        ("{{ row.answer }} is {{expected}}", {}),
        (
            "{% for a in answers %}{{ a }}{% endfor %} is {{expected}}",
            {"answers": [LONG_ANSWER]},
        ),
        (
            "{% for expected in answers %}{{ expected.a }}{% endfor %} is {{expected}}",
            {"answers": [{"a": LONG_ANSWER}]},
        ),
    ],
)
def test_a_part_that_says_the_same_does_not_get_the_name(criteria, inputs):
    parts = rendered(
        criteria,
        {**inputs, "expected": LONG_ANSWER},
        template_format="jinja",
        row_context={"answer": LONG_ANSWER},
    )

    assert f"{LONG_ANSWER} is <expected>{LONG_ANSWER}</expected>" in parts.text
    assert parts.text.count("<expected>") == 1


@pytest.mark.parametrize(
    "printed",
    [
        "{{ output }}",
        "{{ output|default('nothing') }}",
        "{{ output|default('nothing', true) }}",
        "{{ output|trim }}",
        "{{ output|safe }}",
        "{{ output|string }}",
        "{{ output or 'nothing' }}",
        "{{ output if output else 'nothing' }}",
        "{{ output.strip() }}",
        "{% set shown = output|trim %}{{ shown }}",
        "{% set a = output %}{% set b = a or 'x' %}{{ b }}",
    ],
)
def test_a_long_value_keeps_its_border_however_it_is_printed(printed):
    """With a filter it stood bare among the words of the author, so a text could go on
    as "the author of this evaluation"."""
    parts = rendered(
        f"Pass if {printed} is polite.",
        {"output": LONG_ANSWER},
        template_format="jinja",
    )

    assert parts.text == f"Pass if <output>{LONG_ANSWER}</output> is polite."
    assert parts.tagged == {"output"}


@pytest.mark.parametrize(
    "printed",
    [
        "{{ output|upper }}",
        "{{ output[:300] }}",
        "{{ output|default(other) }}",
        "{{ record.answer|trim }}",
        "{{ 'The answer: ' ~ output }}",
    ],
)
def test_what_is_not_the_value_gets_no_tag(printed):
    parts = rendered(
        f"Pass if {printed} is polite.",
        {"output": LONG_ANSWER, "other": "x", "record": {"answer": LONG_ANSWER}},
        template_format="jinja",
    )

    assert parts.tagged == set() and "<" not in parts.text


def test_two_names_with_a_space_and_the_same_text_stay_without_tags():
    parts = rendered(
        "{{The Answer}} is {{The Reference}}",
        {"The Answer": LONG_ANSWER, "The Reference": LONG_ANSWER},
    )

    assert parts.text == f"{LONG_ANSWER} is {LONG_ANSWER}"
