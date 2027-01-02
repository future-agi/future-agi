"""What an LLM judge is told, and what it is never asked."""

import json
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from model_hub.utils.eval_input_validation import NOT_GIVEN
from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, SsrfResponse

TENTHS = "A number between 0.0 and 1.0 in increments of 0.1."
REPLIES = {"Pass/Fail": "Pass", "score": 0.5, "numeric": 0.5, "choices": "Good"}


def request(
    rule_prompt="Judge {{output}}",
    output_type="Pass/Fail",
    reply=None,
    config=None,
    **inputs,
):
    """The text of the request for ``inputs``."""
    judge = CustomPromptEvaluator(
        rule_prompt=rule_prompt,
        output_type=output_type,
        model="gpt-4o-mini",
        **(config or {}),
    )
    answer = json.dumps(
        {"result": reply or REPLIES[output_type], "explanation": "Because."}
    )
    with patch.object(judge, "call_llm", return_value=answer) as call:
        judge._evaluate(**inputs, required_keys=list(inputs))
    return json.dumps(call.call_args.kwargs["prompt"], ensure_ascii=False).replace(
        '\\"', '"'
    )


@pytest.mark.parametrize(
    ("output_type", "config", "reply", "told"),
    [
        ("Pass/Fail", {}, None, "Result must be either 'Pass' or 'Fail'."),
        ("score", {}, None, TENTHS),
        ("numeric", {}, None, TENTHS),
        (
            "score",
            {"fractional_score": True},
            None,
            "A numeric fraction between 0 and 1.",
        ),
        (
            "choices",
            {"choices": ["Good", "Bad"]},
            None,
            'Exactly one label from ["Good", "Bad"].',
        ),
        (
            "choices",
            {"choices": ["Good", "Bad"], "multi_choice": True},
            ["Good"],
            'A nonempty array of distinct labels from ["Good", "Bad"].',
        ),
    ],
)
def test_the_judge_is_told_what_its_result_may_be(output_type, config, reply, told):
    """It read "Result must be either ." with nothing in it."""
    text = request(output_type=output_type, config=config, reply=reply, output="4")

    assert f"- result: {told}\\n" in text


def test_a_forgotten_input_is_refused_and_an_empty_one_is_judged():
    assert "Input Data" in request(output="")

    with pytest.raises(ValueError, match="Missing required input.* for eval: output"):
        request(output=NOT_GIVEN)


def test_a_turing_judge_reads_no_signature():
    """Its request goes past the last step that every other judge has."""
    from ee.turing.client import TuringClient

    reply = json.dumps({"result": "Pass", "explanation": "Because."})
    with patch.object(CustomPromptEvaluator, "_init_client", return_value=None):
        judge = CustomPromptEvaluator(
            rule_prompt="Judge {{output}}",
            output_type="Pass/Fail",
            model="turing_large",
        )
    link = "https://h.test/page?w=3&X-Amz-Signature=5ec2e7"
    with (
        answers("text/html"),
        patch.object(TuringClient, "chat_completion", return_value=reply) as call,
    ):
        judge._evaluate(output={"note": f"See {link}."}, required_keys=["output"])

    sent = json.dumps(call.call_args.kwargs["messages"])
    assert "https://h.test/page?w=3&X-Amz-Signature=hidden-by-platform-" in sent
    assert "5ec2e7" not in sent


NO_REFERENCE = [
    "{{ reference|default('NO REF') }}",
    "{% if reference is defined %}{{ reference }}{% else %}NO REF{% endif %}",
    "{% if reference is none %}NO REF{% else %}{{ reference }}{% endif %}",
]


@pytest.mark.parametrize("config", [{}, {"template_format": "jinja"}])
@pytest.mark.parametrize("criteria", NO_REFERENCE)
def test_the_judge_reads_what_the_criteria_say_without_an_input(criteria, config):
    """The check let the input be absent, as the criteria say "NO REF" then. The judge
    got an empty text in its place, never read that, and gave its verdict."""
    values = {"output": "4", "reference": NOT_GIVEN}

    text = request(f"Judge {{{{output}}}}. {criteria}", config=config, **values)

    assert "Judge 4. NO REF" in text


@pytest.mark.parametrize("criteria", NO_REFERENCE)
def test_an_input_that_was_sent_empty_is_not_called_absent(criteria):
    text = request(f"Judge {{{{output}}}}. {criteria}", output="4", reference="")

    assert "NO REF" not in text


def test_a_field_that_nobody_sent_is_not_written_into_the_object():
    """The judge read {'id': 7, 'name': Undefined}, and the inputs of the caller could
    not be stored any more."""
    user = {"id": 7}
    criteria = (
        "Is the reply right for {{ user }}? {% if user.name %}Call them {{ user.name }}."
        "{% else %}They gave no name.{% endif %}"
    )

    text = request(criteria, user=user, **{"user.name": NOT_GIVEN})

    assert "They gave no name." in text and "<user>{'id': 7}</user>" in text
    assert "Undefined" not in text and "NotSent" not in text
    assert user == {"id": 7}


def test_a_field_that_stands_in_the_object_was_sent():
    user = {"name": "Ann"}

    text = request(
        "For {% if user.name %}{{ user.name }}{% else %}nobody{% endif %}: {{ user }}",
        user=user,
        **{"user.name": NOT_GIVEN},
    )

    assert "For Ann: {'name': 'Ann'}" in text and user == {"name": "Ann"}


@pytest.mark.parametrize("sign", ["：", "？"])
def test_a_wide_sign_behind_an_address_ends_no_run(sign):
    """A Chinese text with a colon behind a web address ended in an error, when a
    picture beside it was not attached."""
    with answers("text/html"):
        text = request(
            output={
                "text": f"官网 https://example.test{sign}看",
                "pic": "https://example.test/b.png",
            }
        )

    assert ONLY_THE_ADDRESS in text


def test_an_llm_judge_is_told_of_a_picture_in_its_row():
    judge = CustomPromptEvaluator(
        rule_prompt="Is the car red?", output_type="Pass/Fail", model="gpt-4o-mini"
    )
    reply = json.dumps({"result": "Pass", "explanation": "Because."})
    row = {"photo": "https://example.test/b.png", "caption": "a red car"}
    with patch.object(judge, "call_llm", return_value=reply) as call:
        judge._evaluate(row_context=row, required_keys=[])

    assert 'a link in "row" you are given only the address' in json.dumps(
        call.call_args.kwargs["prompt"]
    ).replace('\\"', '"')


def test_a_judge_on_an_own_model_reads_no_signature():
    """Its way to the model cleaned nothing."""
    with answers("text/html"):
        text = request(output={"note": "See https://h.test/a?w=3&sig=5ec2e7 there"})

    assert "https://h.test/a?w=3&sig=hidden-by-platform-" in text
    assert "5ec2e7" not in text


def test_the_other_messages_are_filled_in_like_the_criteria():
    config = {
        "system_prompt": "Be strict. {{ reference|default('NO REF') }}",
        "messages": [
            {"role": "assistant", "content": "{{ person|default('NO USER') }}"},
            # This works with a text alone.
            {"role": "user", "content": "{% set j = person|tojson %}Go on."},
        ],
    }
    values = {"output": "4", "reference": NOT_GIVEN, "person": NOT_GIVEN}

    text = request("Judge {{output}}.", config=config, **values)

    assert "Be strict. NO REF" in text and "NO USER" in text
    assert '"Go on."' in text


def test_a_name_with_a_hyphen_is_filled_in():
    text = request("Is {{agent-answer}} polite?", **{"agent-answer": "{{ 7 * 7 }}"})

    assert "Is {{ 7 * 7 }} polite?" in text


OWN = "https://fi-data.s3.amazonaws.com/documents/6f0c1a52/77aa1a52"
ONLY_THE_ADDRESS = 'for a link in "output" you are given only the address'


def answers(kind, body=b"A synthetic body.", status=200):
    """Every link leads to this."""
    return patch(
        "agentic_eval.core.utils.functions.safe_fetch",
        return_value=SsrfResponse(status, {"Content-Type": kind}, body, ""),
    )


@pytest.mark.parametrize(
    "kind", ["text/html; charset=utf-8", "text/plain", "application/json", "video/mp4"]
)
def test_a_link_to_a_page_is_judged_as_text(kind):
    """Also one that should show a picture and answers with a page to sign in."""
    with answers(kind):
        text = request("Is {{output}} official?", output="https://example.test/hours")

    assert "Is https://example.test/hours official?" in text
    assert text.index(ONLY_THE_ADDRESS) < text.index("Please return a JSON object")


@pytest.mark.parametrize(
    ("link", "kind"),
    [
        (OWN, "text/plain"),
        (OWN, "text/csv"),
        (OWN, "text/html"),
        (OWN, "application/xml"),
        ("https://example.test/Contract.TXT?v=2", "text/plain"),
        ("https://example.test/orders.csv", "text/csv"),
        ("https://example.test/orders.json#a", "application/json"),
        (OWN, "application/msword"),
    ],
)
def test_no_verdict_on_the_address_of_an_uploaded_document(monkeypatch, link, kind):
    """The cell of a document column is a link without an ending. "Is the contract in
    {{document}} signed?" was answered from the link alone."""
    monkeypatch.setenv("S3_FOR_DATA", "fi-data")

    with answers(kind), pytest.raises(MediaNotAccessibleError, match="for 'output'"):
        request("Is the contract in {{output}} signed by both?", output=link)


@pytest.mark.parametrize(
    ("value", "kind", "told"),
    [
        (["https://a.example.test/", "https://b.example.test/"], "text/html", False),
        (["https://a.example.test/", "A caption"], "text/html", False),
        (["https://a.example.test/clip", "A caption"], "video/mp4", True),
        (["https://a.example.test/front", "A caption"], "image/png", True),
        (["https://a.example.test/x", "https://b.example.test/y"], "text/csv", False),
        (["One", "Two"], "video/mp4", False),
    ],
)
def test_a_list_of_pages_is_sent_as_it_always_was(value, kind, told):
    with answers(kind):
        text = request("Are the sources in {{output}} good?", output=value)

    assert (ONLY_THE_ADDRESS in text) is told


def test_an_ordinary_answer_gets_no_word_about_links():
    with answers("text/html") as fetch:
        text = request(output="See https://example.test/sizes.pdf for the sizes.")

    assert "only the address" not in text
    fetch.assert_not_called()


@pytest.mark.parametrize(
    "text",
    [
        "The jacket: https://example.test/jacket.png",
        "https://example.test/ is our site.",
        "https://example.test/a says so, see https://example.test/b.jpg?w=1",
    ],
)
def test_a_text_that_ends_in_a_picture_link_is_no_picture(text):
    """All of it was sent as the address of an image, which no provider takes."""
    with answers("text/html", status=404):
        sent = request("Is {{output}} polite?", output=text)

    assert f"Is {text} polite?" in sent
    assert "image_url" not in sent
    # It begins with a link that nobody could open, which used to end the run.
    assert (ONLY_THE_ADDRESS in sent) is text.startswith("https://")


DEAD_FILES = [
    "https://example.test/calls/call 12.mp3",
    "https://example.test/Invoice March.pdf?sig=a%20b&x=1",
    "https://example.test/Invoice #12.pdf",
    "https://example.test/What now?.docx",
    "https://example.test/Screenshot 2026-12-01 at 10.00.png",
    "https://example.test/(final) contract [2].docx",
    "https://example.test/notes of March.txt",
    "https://example.test/call 12.wma",
    "https://example.test/a\nhttps://example.test/b",
    "https://example.test/gone",
]


@pytest.mark.parametrize("link", DEAD_FILES)
@pytest.mark.parametrize("status", [403, 404, 500])
def test_no_verdict_on_the_address_of_a_file_that_cannot_be_opened(link, status):
    """A private recording with a blank in its name was "Passed" from its address."""
    with (
        answers("text/html", status=status),
        pytest.raises(MediaNotAccessibleError, match="for 'output'"),
    ):
        request("Is the agent in {{output}} polite?", output=link)


def test_words_behind_a_link_can_be_the_name_of_a_file():
    with answers("text/html", status=404):
        text = request(output="https://example.test/documents/my contract")

    assert ONLY_THE_ADDRESS in text


def test_a_page_whose_address_ends_like_a_file_is_a_page():
    """A README.md, as a site shows it, is a source like any other."""
    with answers("text/html; charset=utf-8"):
        text = request(output="https://example.test/blob/main/README.md")
    assert ONLY_THE_ADDRESS in text

    with answers("text/markdown"), pytest.raises(MediaNotAccessibleError):
        request(output="https://example.test/raw/main/README.md")


def test_a_picture_that_was_sent_for_another_input_is_not_called_unseen():
    picture = "https://example.test/front"
    with (
        answers("image/png"),
        patch(
            "agentic_eval.core.utils.llm_payloads.download_image_from_url",
            return_value=b"png",
        ),
    ):
        both = request("{{x}} {{y}}", x=picture, y=[picture, "A caption"])
        other = request("{{x}} {{y}}", x=picture, y=[f"{picture}2", "A caption"])

    assert both.count("data:image") == 1 and "only the address" not in both
    assert 'for a link in "y" you are given only the address' in other


def test_the_type_of_a_link_can_be_copied():
    import copy
    import pickle

    from agentic_eval.core.utils.functions import UnreadLink

    one = UnreadLink("text", is_file=True)
    for other in (copy.deepcopy(one), pickle.loads(pickle.dumps(one))):
        assert (other, other.is_file, json.dumps(other)) == ("text", True, '"text"')


@pytest.mark.parametrize(
    ("value", "told"),
    [
        ({"image": "https://example.test/a.png", "n": 1}, True),
        ('{"image": "https://example.test/a.png?sig=1"}', True),
        ({"clip": ["https://example.test/a.mp4"]}, True),
        ({"page": "https://example.test/a"}, False),
        ({"text": "See https://example.test/a.pdf there"}, False),
        ("Write to https://example.test/a.pdf there", False),
    ],
)
def test_an_llm_judge_is_told_of_a_file_in_an_object(value, told):
    with answers("text/html"):
        text = request(output=value)

    assert (ONLY_THE_ADDRESS in text) is told


def test_an_llm_judge_is_not_said_to_have_an_address_that_is_hidden(monkeypatch):
    monkeypatch.setattr("tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-data")
    with answers("text/html"):
        text = request(output={"photo": "https://fi-data.s3.amazonaws.com/images/6f"})

    assert f"{ONLY_THE_ADDRESS}, or [withheld-reference] where the platform" in text
    assert "The link itself can be judged" not in text


@pytest.mark.parametrize("as_json", [False, True])
def test_pictures_of_a_list_that_were_sent_are_not_called_unseen(as_json):
    """Of a list that came as JSON text, none counted as sent."""
    front, back = "https://example.test/front", "https://example.test/back"
    sent = json.dumps([front, back]) if as_json else [front, back]
    with (
        answers("image/png"),
        patch(
            "agentic_eval.core.utils.llm_payloads.download_image_from_url",
            return_value=b"png",
        ),
    ):
        same = request("{{x}} {{y}}", x=sent, y=[front, "A caption"])
        more = request("{{x}} {{y}}", x=sent, y=[front, f"{front}2", "A caption"])
        capitals = request("{{x}} {{y}}", x=sent, y=[front.replace("f", "F"), "A"])

    assert 'a link in "y" you are given only the address' in capitals
    assert same.count("data:image") == 2 and "only the address" not in same
    assert 'a link in "y" you are given only the address' in more
    assert "(other files of these inputs are attached)" in more


NO_ANSWER = {
    "timeout": TimeoutError("URL fetch deadline exceeded."),
    "refused": ValueError("Cannot access URL: Failed to establish a new connection"),
    "no such name": HostNotResolved("Cannot resolve URL host 'gone.example.test'"),
}


@pytest.mark.parametrize("why", NO_ANSWER)
@pytest.mark.parametrize("wrap", [str, lambda link: [link, "A caption"]])
def test_an_llm_judge_hears_that_a_host_did_not_answer(why, wrap):
    """A name that could not be resolved ended the run, and a server that was down was
    not mentioned."""
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", side_effect=NO_ANSWER[why]
    ):
        text = request(output=wrap("https://gone.example.test/calls/12"))
        other = request(output="Listen: https://gone.example.test/calls/12")

    assert ONLY_THE_ADDRESS in text
    assert "only the address" not in other


GONE = "https://gone.example.test/"


@pytest.mark.parametrize(
    "value",
    [
        f"{GONE}77.mp3",
        f"{GONE}77.pdf",
        f"{GONE}contract.docx",
        f"{GONE}call 12.mp3",
        f'"{GONE}77.mp3"',
        [f"{GONE}77.mp3", f"{GONE}78.mp3"],
    ],
)
def test_an_llm_judge_gives_no_verdict_on_a_file_whose_host_nobody_finds(value):
    """A recording behind a name that could not be resolved got a Pass."""
    with (
        patch(
            "agentic_eval.core.utils.functions.safe_fetch",
            side_effect=NO_ANSWER["no such name"],
        ),
        pytest.raises(MediaNotAccessibleError),
    ):
        request(output=value)


@pytest.mark.parametrize("why", ["timeout", "refused"])
@pytest.mark.parametrize("value", [f"{GONE}77.mp3", f'"{GONE}77.mp3"', [f"{GONE}a.md"]])
def test_an_llm_judge_hears_that_a_file_did_not_come(why, value):
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", side_effect=NO_ANSWER[why]
    ):
        assert ONLY_THE_ADDRESS in request(output=value)


def test_a_link_that_the_policy_blocks_still_ends_the_run_of_an_llm_judge():
    with (
        patch(
            "agentic_eval.core.utils.functions.safe_fetch",
            side_effect=SsrfBlocked("private"),
        ),
        pytest.raises(MediaNotAccessibleError),
    ):
        request(output="https://intranet.example.test/page")
