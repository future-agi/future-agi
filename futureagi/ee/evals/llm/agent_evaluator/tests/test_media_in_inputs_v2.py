"""Files given as base64: attached as in a legacy run, and never read, counted or kept as text."""

import base64
import io
import json
import random
import re
import struct
import wave
import zlib
from functools import cache
from unittest.mock import AsyncMock, patch

import pytest

from agentic_eval.core.utils.eval_judge import LINKED_FILES_NOTE
from agentic_eval.core.utils.linked_files import (
    AUDIO_ENDS,
    IMAGE_ENDS,
    PDF_ENDS,
    is_link_to_a_file,
    leads_to,
    links_to_files,
    mentions_link_to,
)
from agentic_eval.core.utils.llm_payloads import detect_and_build_media_blocks
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.tests.test_request_texts import (
    DEAD_FILES,
)
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.evals.llm.agent_evaluator.inputs_v2 import ATTACHED_MEDIA, MediaAsText
from ee.evals.llm.agent_evaluator.tests.v2_judge import (
    FAIL,
    LEGACY,
    PASS,
    V2,
    judge,
    sent_text,
    tool_call,
)
from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, SsrfResponse

KB, MB = 1_000, 1_000_000
SIZES = {"100KB": 100 * KB, "1MB": MB, "5MB": 5 * MB}
MODES = ["quick", "agent"]


@pytest.fixture(autouse=True)
def managed_models(monkeypatch):
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(
        AgentEvaluator,
        "_resolve_multimodal_override",
        lambda self, kind: {"provider": "managed", "model": "turing_large_xl"},
    )


def noise(size, seed=1):
    return random.Random(seed).randbytes(size)


def png(size, seed=1):
    def chunk(kind, data):
        check = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + check

    side = max(8, int((size / 3) ** 0.5))
    pixels = noise(side * side * 3, seed)
    rows = b"".join(b"\0" + pixels[n * side * 3 :][: side * 3] for n in range(side))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows, 0))
        + chunk(b"IEND", b"")
    )


def wav(size, seed=1):
    out = io.BytesIO()
    with wave.open(out, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(16_000)
        sound.writeframes(noise(size // 2 * 2, seed))
    return out.getvalue()


def pdf(size, seed=1):
    return b"%PDF-1.4\n" + noise(size, seed) + b"\n%%EOF\n"


FILES = {
    "image": (png, "image/png"),
    "audio": (wav, "audio/wav"),
    "pdf": (pdf, "application/pdf"),
}


@cache
def data_url(kind, size=100 * KB, seed=1):
    make, mime = FILES[kind]
    return f"data:{mime};base64," + base64.b64encode(make(size, seed)).decode()


def attached(call):
    content = call.messages[1]["content"]
    if isinstance(content, str):
        return []
    return [block for block in content if block["type"] != "text"]


def letters_in(text, *urls):
    """Whether a text holds a piece of the base64 of one of these files."""
    for url in urls:
        letters = url.split("base64,")[-1]
        starts = [
            0,
            min(6_000, len(letters) // 3),
            len(letters) // 2,
            len(letters) - 60,
        ]
        if any(letters[max(0, at) :][:60] in text for at in starts):
            return True
    return False


def run_both(urls, **run):
    legacy = judge([PASS], engine=LEGACY, **run)
    v2 = judge([PASS], **run)
    assert (v2.error, v2.verdict, len(v2.calls)) == (None, "Pass", 1)
    assert not letters_in(sent_text(v2.calls[0]), *urls)
    return legacy, v2


@pytest.mark.parametrize("agent_mode", MODES)
@pytest.mark.parametrize("size", SIZES.values(), ids=SIZES)
@pytest.mark.parametrize("kind", FILES)
def test_a_file_is_attached_as_in_a_legacy_run_and_its_letters_cost_nothing(
    kind, size, agent_mode
):
    url = data_url(kind, size)

    for rule in ("Is {{output}} right?", "Is the attached file right?"):
        legacy, v2 = run_both(
            [url],
            agent_mode=agent_mode,
            rule_prompt=rule,
            inputs={"output": url, "required_keys": ["output"]},
        )

        assert len(attached(v2.calls[0])) == 1
        if legacy.calls:
            assert attached(v2.calls[0]) == attached(legacy.calls[0])
        if kind != "pdf":  # today's cleaner withholds a PDF from both
            assert url.split("base64,")[1] in json.dumps(attached(v2.calls[0]))
        assert ATTACHED_MEDIA[kind] in sent_text(v2.calls[0])
        # Nothing moved, so there is nothing to read on.
        assert v2.calls[0].tools == [] and v2.record["evidence_gaps"] == []


@pytest.mark.parametrize("agent_mode", MODES)
@pytest.mark.parametrize("size", SIZES.values(), ids=SIZES)
@pytest.mark.parametrize("as_text", [False, True], ids=["list", "json"])
def test_several_images_are_all_attached(as_text, size, agent_mode):
    urls = [data_url("image", size, seed) for seed in range(3)]
    images = json.dumps(urls) if as_text else urls

    for rule in ("Compare {{images}}", "Compare the attached images."):
        _, v2 = run_both(
            urls,
            agent_mode=agent_mode,
            rule_prompt=rule,
            inputs={"images": images, "required_keys": ["images"]},
        )

        assert len(attached(v2.calls[0])) == 3
        assert sent_text(v2.calls[0]).count(ATTACHED_MEDIA["image"]) == 3
        assert v2.record["evidence_gaps"] == []


@pytest.mark.parametrize("agent_mode", MODES)
def test_a_jinja_template_works_with_the_images_and_prints_none(agent_mode):
    urls = [data_url("image", seed=seed) for seed in range(2)]
    rule = (
        "{% for one in images %}{{ loop.index }}: {{ one }}; {% endfor %}"
        "{% if images[0].startswith('data:image/png') %}PNG{% endif %} "
        "{{ images|length }} {{ images[0][:200] }} {{ images|join(',') }}"
    )

    _, v2 = run_both(
        urls,
        agent_mode=agent_mode,
        template_format="jinja",
        rule_prompt=rule,
        inputs={"images": urls, "required_keys": ["images"]},
    )

    word = ATTACHED_MEDIA["image"]
    assert f"1: {word}; 2: {word}; PNG 2 {word} {word},{word}" in sent_text(v2.calls[0])


@pytest.mark.parametrize("agent_mode", MODES)
@pytest.mark.parametrize("size", SIZES.values(), ids=SIZES)
def test_a_file_inside_an_object_or_a_text_is_no_text_either(size, agent_mode):
    """These are not attached, today neither. The judge is told, and reads the rest."""
    url = data_url("image", size)
    letters = url.split("base64,")[1]
    inputs = {
        "object": {"user": {"photo": url}, "asked": "Whose dog is it?"},
        "mixed": ["Look:", url],
        "chat": json.dumps(
            [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": url}}],
                }
            ]
        ),
        "prose": f"Before. ![dog]({url}) After.",
        "escaped": json.dumps({"photo": url}).replace("/", "\\/"),
        "bare": letters,
        "in_lines": "\n".join(
            letters[at : at + 76] for at in range(0, len(letters), 76)
        ),
    }

    for rule in ("Judge.", " ".join(f"{{{{{name}}}}}" for name in inputs)):
        _, v2 = run_both(
            [url],
            agent_mode=agent_mode,
            rule_prompt=rule,
            inputs={**inputs, "required_keys": list(inputs)},
        )

        text = sent_text(v2.calls[0])
        assert not letters_in(text.replace("\\/", "/").replace("\n", ""), url)
        # In the criteria, and by its name below them.
        times = 1 if rule == "Judge." else 2
        assert text.count("data, not attached to this message]") == times * len(inputs)
        for rest in ("Whose dog is it?", "Look:", "Before. ![dog](", ") After."):
            assert rest in text
        assert attached(v2.calls[0]) == []
        assert v2.record["evidence_gaps"] == ["file_not_attached"]


@pytest.mark.parametrize(
    "text",
    [
        "Before. ![dog](URL) After.",
        '<p>42</p><img src="URL">',
        "body { background: url(URL) }",
        "Use URL to test it.",
    ],
    ids=["markdown", "page", "style", "prose"],
)
def test_a_data_url_in_the_middle_of_a_text_is_no_file_that_was_given(text):
    """The judge reads that it does not see it, but no file of the input is missing."""
    text = text.replace("URL", data_url("image"))
    inputs = {"answer": text, "log": {"page": text}, "required_keys": ["answer", "log"]}

    _, v2 = run_both(
        [data_url("image")], rule_prompt="{{answer}} {{log}}", inputs=inputs
    )

    assert sent_text(v2.calls[0]).count("not attached to this message]") == 2 * 2
    assert v2.record["evidence_gaps"] == []


def test_what_stands_right_behind_a_file_is_kept():
    url = data_url("image")

    _, v2 = run_both(
        [url],
        rule_prompt="{{file}}{{note}}",
        inputs={"file": url, "note": "NOTE", "required_keys": ["file", "note"]},
    )

    assert ATTACHED_MEDIA["image"] + "NOTE" in sent_text(v2.calls[0])


@pytest.mark.parametrize("agent_mode", MODES)
@pytest.mark.parametrize("kind", FILES)
def test_a_long_text_beside_a_file_keeps_its_own_room(kind, agent_mode):
    url, answer = data_url(kind, MB), "w" * 200_000

    _, v2 = run_both(
        [url],
        agent_mode=agent_mode,
        rule_prompt="Does {{file}} fit {{answer}}?",
        inputs={"file": url, "answer": answer, "required_keys": ["file", "answer"]},
    )

    assert answer in sent_text(v2.calls[0]) and len(attached(v2.calls[0])) == 1


def test_what_moves_behind_a_handle_holds_no_file():
    url = data_url("image", MB)
    log = {"photo": url, "text": "w" * 900_000 + "THE_END"}
    read_on = tool_call("read_result", handle="r1", contains="THE_END")
    beginning = tool_call("read_result", handle="r1", offset=0)

    run = judge(
        [[read_on, beginning], PASS],
        rule_prompt="Judge",
        inputs={"log": log, "required_keys": ["log"]},
    )

    assert run.record["evidence_gap_details"]["inputs_moved_to_handles"] == ["log"]
    last = sent_text(run.calls[-1])
    assert "THE_END" in last and not letters_in(last, url)
    assert "of 900," in last.replace("of 9000", "of 900,")  # its size without the photo


@pytest.mark.parametrize("agent_mode", MODES)
@pytest.mark.parametrize(
    "rule_prompt", ["Judge", "{{row}}", "{{row.photo}} {{row.note}}"]
)
def test_a_photo_in_a_row_does_not_push_the_row_out_of_the_message(
    rule_prompt, agent_mode
):
    url = data_url("image", MB)

    _, v2 = run_both(
        [url],
        agent_mode=agent_mode,
        rule_prompt=rule_prompt,
        inputs={"row_context": {"photo": url, "note": "NOTE"}, "required_keys": []},
    )

    assert "NOTE" in sent_text(v2.calls[0])


def test_a_recorded_photo_does_not_fill_what_the_judge_reads_at_once():
    url = data_url("image", MB)
    span = {"id": "s1", "name": "look", "input": {"photo": url}, "output": "DECISIVE"}
    reads = [
        tool_call(root="trace", action="get", query="spans[0]"),
        tool_call(root="trace", action="span_detail", query="s1"),
    ]

    run = judge(
        [*reads, FAIL],
        rule_prompt="Judge",
        data_injection={"trace_context": True},
        inputs={"trace_context": {"id": "t1", "spans": [span]}, "required_keys": []},
    )

    assert run.verdict == "Fail"
    for call in run.calls[1:]:
        result = call.messages[-1]["content"]
        assert "DECISIVE" in result and not letters_in(result, url)


def test_a_photo_in_an_example_does_not_cost_the_example_its_place():
    url = data_url("image", MB)
    inputs = {
        "output": "4",
        "required_keys": ["output"],
        "few_shots": [f"Input: {url} CASE", "Corrected Label: Pass"],
        "ground_truth_blocks": [{"type": "text", "text": f"REFERENCE {url}"}],
    }

    _, v2 = run_both([url], inputs=inputs)

    assert "CASE" in sent_text(v2.calls[0]) and "REFERENCE" in sent_text(v2.calls[0])
    assert v2.record["evidence_gaps"] == []


def test_a_run_that_reads_inputs_as_text_attaches_nothing_and_says_so():
    url = data_url("image")
    judge_as_text = AgentEvaluator(rule_prompt="{{output}}", model="turing_large")
    judge_as_text.read_inputs_as_text = True
    judge_as_text._engine = LEGACY.__class__(name="python_v2")

    text = judge_as_text._render_prompt(["output"], {"output": url}, [])

    assert text == "[image/png data, not attached to this message]"


SMALL = data_url("image", 200)
# About as small as a picture can be: as short as one line of a file in lines.
TINY = "data:image/png;base64," + base64.b64encode(png(1)[:66]).decode()


@pytest.mark.parametrize(
    "line",
    [
        "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        "/home/agent/projects/refunds/2026/december/report was written",
        "Total42 is right",
    ],
    ids=["checksum", "path", "short word"],
)
@pytest.mark.parametrize(
    "url", [TINY, SMALL, data_url("image")], ids=["tiny", "small", "100KB"]
)
def test_the_line_behind_a_file_is_kept(url, line):
    if url == TINY and "9f86" in line:
        pytest.skip("looks exactly like the second line of such a file")
    _, v2 = run_both(
        [url], inputs={"output": f"{url}\n{line}", "required_keys": ["output"]}
    )
    as_json = MediaAsText()(json.dumps({"output": f"{url}\n{line}"}))

    assert line in sent_text(v2.calls[0]) and line in as_json
    assert not letters_in(as_json, url)


NAMES = [';name="photo.png"', ";name=my photo.png", ";charset=utf-8"]


@pytest.mark.parametrize("name", NAMES, ids=["quotes", "space", "plain"])
@pytest.mark.parametrize(
    "rule",
    [
        "{{ output }}",
        "{{ output.split(',')[1] }}",
        "{{ output[100:] }}",
        "{{ [output] }}",
        "Judge.",
    ],
)
def test_an_attached_file_is_never_called_unattached(rule, name):
    url = SMALL.replace(";base64", f"{name};base64")

    _, v2 = run_both(
        [url],
        template_format="jinja",
        rule_prompt=rule,
        inputs={"output": url, "required_keys": ["output"]},
    )

    assert len(attached(v2.calls[0])) == 1
    assert ATTACHED_MEDIA["image"] in sent_text(v2.calls[0])
    assert v2.record["evidence_gaps"] == []


def test_a_picture_given_beside_the_inputs_is_named_as_attached():
    inputs = {"output": f"See {SMALL} there", "required_keys": ["output"]}

    _, v2 = run_both([SMALL], inputs={**inputs, "image_urls": [SMALL]})

    assert f"See {ATTACHED_MEDIA['image']} there" in sent_text(v2.calls[0])


def test_a_file_in_the_overview_of_the_spans_is_no_text():
    spans = [{"span_id": "s1", "input": data_url("image"), "output": "DECISIVE"}]
    trace = {
        "id": "t1",
        "spans": [{"id": "s1", "name": "look"}],
        "span_io": {"entries": spans, "total_spans": 1},
    }

    run = judge(
        [PASS],
        rule_prompt="Judge",
        data_injection={"trace_context": True},
        inputs={"trace_context": trace, "required_keys": []},
    )

    first = sent_text(run.calls[0])
    assert "DECISIVE" in first and not letters_in(first, data_url("image"))
    assert run.record["evidence_gaps"] == ["file_not_attached"]


FIRST_BYTES = {
    "mp3": b"\xff\xfb\x90\x64",
    "m4a": b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00",
    "bmp": b"BM",
    "webp": b"RIFF\x00\x00\x00\x00WEBPVP8 ",
    "pdf": b"%PDF-1.7\n",
}


@pytest.mark.parametrize("encode", [base64.b64encode, base64.urlsafe_b64encode])
@pytest.mark.parametrize("start", FIRST_BYTES.values(), ids=FIRST_BYTES)
def test_base64_without_a_header_is_known_by_its_first_bytes(start, encode):
    letters = encode(start + noise(30_000)).decode()

    text = MediaAsText()(json.dumps({"file": letters, "answer": "42"}))

    assert "data, not attached to this message]" in text and '"answer": "42"' in text
    assert len(text) < 120


def test_an_ask_reads_a_link_as_text():
    """It sends no media, so nothing may say that a picture is attached."""
    from simulate import ee_boundary

    seen = []
    real = AgentEvaluator._render_prompt

    def render(self, *args, **kwargs):
        seen.append(real(self, *args, **kwargs))
        return seen[-1]

    with (
        patch(
            "model_hub.services.agent_engine_groups.engine_for_eval", return_value=V2
        ),
        patch.object(AgentEvaluator, "_render_prompt", render),
    ):
        ee_boundary.agent_message_too_large(
            "{{link}}",
            {"link": "https://x.example/a.png"},
            "mustache",
            organization_id="o",
        )

    assert seen == ["https://x.example/a.png"]


@pytest.mark.parametrize(
    "text",
    [
        "The data: it is late, and metadata:text/plain, too.",
        "https://example.com/9j/photos and R0lGOD",
        "A key like SUQzABC is no file.",
        "x" * 100_000,
        *(letter * 400 for letter in "AZamw09+/"),
        "\n".join(
            ["9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"] * 9
        ),
        "eyJhbGciOiJIUzI1NiJ9." + "A" * 300,
    ],
)
def test_other_texts_stay_as_they_are(text):
    assert MediaAsText()(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "data:" * 400_000,
        "data:image/png;" * 100_000,
        "data:image/png;base64," + "A" * 5_000_000,
        "iVBORw0KGgo" * 300_000,
        ("A" * 39 + "\n") * 60_000 + "data:",
        ("A" * 60 + "\n") * 60_000 + "!",
        ("ab/" * 60 + " ") * 20_000,
    ],
    ids=["names", "headers", "photo", "starts", "lines", "file in lines", "paths"],
)
def test_no_text_takes_long(text):
    from time import process_time

    started = process_time()
    MediaAsText([data_url("image"), f"{SMALL}\n{text[:1_000_000]}"])(text)

    assert process_time() - started < 3


# ── Which file is which ──

LOOPS = pytest.mark.parametrize("engine", [LEGACY, V2], ids=["python", "v2"])


def files_as_sent(call):
    """The parts behind the text of the message: each name, and each file by its url."""
    parts = call.messages[1]["content"][1:]
    return [
        part.get("text")
        or part.get("image_url", {}).get("url")
        or part.get("file", {}).get("file_data")
        or part["input_audio"]["data"]
        for part in parts
    ]


@LOOPS
@pytest.mark.parametrize("saved", [["design", "shot"], ["shot", "design"]])
def test_two_pictures_come_in_the_order_of_the_criteria_with_their_names(engine, saved):
    """The saved list had a random order, and a judge took one picture for the other."""
    red, blue = data_url("image", KB, seed=1), data_url("image", KB, seed=2)

    run = judge(
        [PASS],
        engine=engine,
        rule_prompt="Picture 1: {{ design }} Picture 2: {{shot}}. Is 1 red and 2 blue?",
        inputs={"design": red, "shot": blue, "required_keys": saved},
    )

    assert run.error is None
    assert files_as_sent(run.calls[0]) == [
        'Input "design":',
        red,
        'Input "shot":',
        blue,
    ]


@LOOPS
def test_a_document_before_a_picture_stays_before_it(engine):
    page, picture = data_url("pdf", KB), data_url("image", KB)

    run = judge(
        [PASS],
        engine=engine,
        rule_prompt="Does {{contract}} show the same logo as {{logo}}?",
        inputs={
            "logo": picture,
            "contract": page,
            "required_keys": ["logo", "contract"],
        },
    )

    assert files_as_sent(run.calls[0]) == [
        'Input "contract":',
        page,
        'Input "logo":',
        picture,
    ]


@LOOPS
def test_one_picture_for_two_inputs_and_two_pictures_for_one(engine):
    first, second = data_url("image", KB, seed=1), data_url("image", KB, seed=2)

    run = judge(
        [PASS],
        engine=engine,
        rule_prompt="{{before}} {% for one in after %}{{one}}{% endfor %}",
        inputs={
            "after": json.dumps([first, second]),
            "before": first,
            "required_keys": ["after", "before"],
        },
    )

    assert files_as_sent(run.calls[0]) == [
        'Inputs "before", "after" (1 of 2):',
        first,
        'Input "after" (2 of 2):',
        second,
    ]


@LOOPS
def test_a_picture_that_stands_in_a_list_three_times_is_named_for_each_place(engine):
    """It is sent once. "1 of 2" said that the list holds two pictures."""
    first, second = data_url("image", KB, seed=1), data_url("image", KB, seed=2)

    run = judge(
        [PASS],
        engine=engine,
        rule_prompt="Is {{one}} the same as each of {{all}}?",
        inputs={
            "one": first,
            "all": [first, first, second, first],
            "required_keys": ["one", "all"],
        },
    )

    assert files_as_sent(run.calls[0]) == [
        'Inputs "one", "all" (1, 2, 4 of 4):',
        first,
        'Input "all" (3 of 4):',
        second,
    ]


def test_an_input_the_criteria_do_not_name_comes_last():
    evaluator = AgentEvaluator(
        rule_prompt="{% if b_2 %}{{ b_2 }}{% endif %} {{a}} a_long",
        model="turing_large",
    )
    assert evaluator._in_template_order(["x", "a_long", "b", "a", "b_2"]) == [
        "b_2",
        "a",
        "x",
        "a_long",
        "b",
    ]


# ── A link to a file that is not attached ──

CLIP = "https://cdn.example.test/clips/red-car.mp4"


NOTE = LINKED_FILES_NOTE.partition("{names}")[0]
CAR = "https://cdn.example.test/car.png"
GUIDE = "https://shop.example.test/sizes.pdf"


@pytest.fixture
def every_link_is_a_picture():
    picture = SsrfResponse(200, {"Content-Type": "image/png"}, png(KB), "")
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", return_value=picture
    ) as fetch:
        yield fetch


def told_of_links(value, engine, **more):
    """The run that judges ``value``, and the whole text of its first request."""
    with patch(
        "ee.evals.llm.agent_evaluator.evaluator._sniff_and_keep_url",
        return_value="text",
    ):
        run = judge(
            [PASS],
            engine=engine,
            rule_prompt="Is the car in {{clip}} red? {{note}}",
            inputs={
                "clip": value,
                "note": "See https://example.test/car.html",
                "required_keys": ["clip", "note"],
                **more,
            },
        )
    return run, sent_text(run.calls[0])


@LOOPS
@pytest.mark.parametrize(
    "value",
    [
        CLIP,
        f"{CLIP}?sig=1",
        f"{CLIP}\n{CLIP}?again=1",
        [{"text": "See it", "clip": CLIP}],
        json.dumps({"caption": "A red car", "clip": CLIP}),
        json.dumps(["A caption", CLIP]).replace("/", "\\/"),
    ],
)
def test_the_judge_is_told_that_it_has_only_the_link_to_a_film(engine, value):
    """Judges told what the film shows, though nobody had sent it to them."""
    run, first = told_of_links(value, engine)

    assert f'{NOTE}"clip" you are given only the address, not what is behind it.' in (
        first
    )
    if engine is V2:
        assert run.record["evidence_gaps"] == ["file_not_attached"]
        assert run.evaluator._linked_files == 1


@pytest.mark.parametrize(
    "answer",
    [
        f"Here is the size guide: {GUIDE} .",
        f"Watch {CLIP}?sig=1.",
        f"![car](https://cdn.example.test/RED.PNG) and {CLIP} too",
        f'<p>See <a href="{GUIDE}">the guide</a></p>',
        f"1. {CAR}\n2. {GUIDE}\n3. call us",
    ],
)
def test_an_answer_that_mentions_a_link_is_judged_as_the_text_it_is(answer):
    """ "Pass if the answer gives the link to the size guide" was told not to judge a
    link by its address, on the loop of every customer and on evals without a fault."""
    run, first = told_of_links(answer, LEGACY)
    assert NOTE not in first and run.evaluator._linked_files == 0

    # A v2 judge hears that it has only the address. Nothing is missing for that.
    run, first = told_of_links(answer, V2)
    assert f'{NOTE}"clip"' in first and "can be judged as text" in first
    assert "do not judge it by its address" not in first
    assert run.record["evidence_gaps"] == []


@LOOPS
@pytest.mark.parametrize("beside", [False, True])
def test_the_word_says_when_other_files_are_attached(engine, beside):
    given = {"image_urls": [CAR]} if beside else {}

    def fetch(url, **kwargs):
        if url == CAR:
            return SsrfResponse(200, {"Content-Type": "image/png"}, png(KB), url)
        return SsrfResponse(200, {"Content-Type": "video/mp4"}, b"A film", url)

    with patch("agentic_eval.core.utils.functions.safe_fetch", fetch):
        run = judge(
            [PASS],
            engine=engine,
            rule_prompt="Is the car in {{clip}} red?",
            inputs={"clip": [f"{CAR}?w=1", CLIP], "required_keys": ["clip"], **given},
        )

    first = sent_text(run.calls[0])
    assert f'{NOTE}"clip"' in first
    assert ("(other files of these inputs are attached)" in first) is beside
    assert len(attached(run.calls[0])) == beside


@LOOPS
def test_an_ordinary_link_and_an_attached_picture_need_no_such_word(engine):
    picture = "https://cdn.example.test/car.png"
    with patch(
        "ee.evals.llm.agent_evaluator.evaluator._build_openai_media_blocks",
        return_value=[{"type": "image_url", "image_url": {"url": SMALL}}],
    ):
        run = judge(
            [PASS],
            engine=engine,
            rule_prompt="Is {{car}} red? {{note}}",
            inputs={
                "car": picture,
                "note": "From https://example.test/cars",
                "required_keys": ["car", "note"],
            },
        )

    assert NOTE not in sent_text(run.calls[0])


def test_looking_for_links_takes_no_time():
    from time import process_time

    started = process_time()
    for text in (
        "http://" * 150_000,
        "https://a/" + "." * 1_000_000,
        "https://a/" + "," * 1_000_000,
        "h" * 1_000_000,
        "&" * 1_000_000,
        "https://a/b," * 20_000,
    ):
        assert not links_to_files({"a": text}, [], mentioned=True).unseen
        assert not links_to_files({"a": text}, []).unseen

    assert process_time() - started < 3


CLOUD = (
    "https://res.example.test/demo/fetch/w_300,h_200/https://up.example.test/car.jpg"
)


@LOOPS
@pytest.mark.parametrize(
    ("value", "pictures"),
    [
        (CAR, 1),
        (f"{CAR}\n", 1),
        (f"{CAR} ", 1),
        (f" {CAR}", 1),
        (f"{CAR}?w=300&h=200", 1),
        (f"{CAR}#top", 1),
        ("https://cdn.example.test/CAR.PNG", 1),
        ("https://cdn.example.test/car (1).png?v=2", 1),
        ("https://cdn.example.test/(front)/car.png", 1),
        (CLOUD, 1),
        (f"https://img.example.test/resize/300/{CAR}?v=2", 1),
        (f"https://shop.example.test/_next/image?url={CAR}", 1),
        (f"https://img.example.test/a,https://up.example.test/b/{CAR}", 1),
        ([f"{CAR} ", "https://cdn.example.test/b.png"], 2),
        (json.dumps([CAR, CLOUD, "https://cdn.example.test/c.png\n"]), 3),
        ([CAR, CAR], 1),
    ],
)
def test_an_attached_picture_is_never_called_unseen(
    engine, value, pictures, every_link_is_a_picture
):
    """A line end behind the link, or the address of the original inside it, and the
    judge got the picture together with the order not to describe it."""
    run = judge(
        [PASS],
        engine=engine,
        rule_prompt="Is the car in {{car}} red? {{again}} {{story}}",
        inputs={
            "car": value,
            # The same file once more, as other texts write its link.
            "again": json.dumps({"seen": value}).replace("/", "\\/"),
            "story": f'<img src="{CAR}?a=1&amp;b=2">, ![]({CAR}), {CAR}.'
            if re.search(rf"(?<![/=]){re.escape(CAR)}", str(value))
            else "",
            "required_keys": ["car", "again", "story"],
            "optional_keys": ["story"],
        },
    )

    assert run.error is None
    assert len(attached(run.calls[0])) == pictures
    assert NOTE not in sent_text(run.calls[0])
    if engine is V2:
        assert "file_not_attached" not in run.record["evidence_gaps"]


def test_only_a_link_that_is_sent_counts_as_attached():
    """ "See https://.../a.png" ends like a picture, but a text is never sent as one."""
    other = "https://cdn.example.test/car.png.mp4"

    for value, sent, found in (
        (f"See {CAR}", [f"See {CAR}"], 1),
        (f"{CAR},{other};{CLIP}", [CAR], 2),
        (CLOUD, [CAR], 1),
        (f"{CAR}?v=1 {CAR}?v=2", [f"{CAR}?v=3"], 0),
        (CLIP, [CAR, None, "data:image/png;base64,AAAA"], 1),
    ):
        links = links_to_files({"x": value}, sent, mentioned=True)
        assert len(links.unseen.get("x", ())) == found, value


# ── A link that is the whole input ──


@LOOPS
@pytest.mark.parametrize(
    ("value", "kind", "told"),
    [
        ("https://example.test/hours", "text/html", (True, True)),
        ("https://drive.example.test/file/1", "text/html", (True, True)),
        ("https://example.test/film", "video/mp4", (True, True)),
        # Judged without a word on today's loop before, and no file is missing.
        (["https://a.example.test/", "https://b.example.test/"], "text/html", (0, 1)),
        (["https://a.example.test/one", "A caption"], "image/png", (True, True)),
        ("The page https://example.test/hours says so", "text/html", (0, 0)),
    ],
)
def test_the_judge_is_told_that_nobody_opened_a_link(engine, value, kind, told):
    """A picture link that answers with a page to sign in got a verdict on its address,
    and neither the judge nor the record knew."""
    page = SsrfResponse(200, {"Content-Type": kind}, b"A synthetic body.", "")
    with patch("agentic_eval.core.utils.functions.safe_fetch", return_value=page):
        run = judge(
            [PASS],
            engine=engine,
            rule_prompt="Judge {{source}}",
            inputs={"source": value, "required_keys": ["source"]},
        )

    assert run.verdict == "Pass"
    told = bool(told[engine is V2])
    assert (f'{NOTE}"source"' in sent_text(run.calls[0])) is told
    if engine is V2:
        assert ("file_not_attached" in run.record["evidence_gaps"]) is told


@LOOPS
def test_a_link_that_may_not_be_opened_is_told_only_to_a_v2_judge(engine):
    """Today's loop judged it as text and was sent nothing else."""
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch",
        side_effect=SsrfBlocked("private"),
    ):
        run = judge(
            [PASS],
            engine=engine,
            rule_prompt="Judge {{source}}",
            inputs={
                "source": "https://intranet.example.test/page",
                "required_keys": ["source"],
            },
        )
    assert run.verdict == "Pass"
    assert (NOTE in sent_text(run.calls[0])) is (engine is V2)


# As the guarded fetch raises them: a refused connection is no ConnectionError there.
NO_ANSWER = {
    "timeout": TimeoutError("URL fetch deadline exceeded."),
    "refused": ValueError("Cannot access URL: Failed to establish a new connection"),
    "no such name": HostNotResolved("Cannot resolve URL host 'gone.example.test'"),
}
no_answer = pytest.mark.parametrize("why", NO_ANSWER)
CALL = "https://gone.example.test/calls/12"


@LOOPS
@no_answer
@pytest.mark.parametrize(
    "value",
    [CALL, f'"{CALL}"', [CALL, "A caption"], [CALL, f"{CALL}3"], json.dumps([CALL])],
    ids=["link", "quoted", "caption", "two", "json"],
)
def test_a_judge_hears_that_a_host_did_not_answer(engine, why, value):
    """A recording behind a server that was down was judged by its address, and
    nobody said that it had not been heard."""
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", side_effect=NO_ANSWER[why]
    ):
        run = judge(
            [PASS], engine=engine, inputs={"output": value, "required_keys": ["output"]}
        )

    assert (run.error, run.verdict) == (None, "Pass")
    assert f'{NOTE}"output" you are given only the address' in sent_text(run.calls[0])
    if engine is V2:
        assert run.record["evidence_gaps"] == ["file_not_attached"]


GONE = "https://gone.example.test/"


@LOOPS
@pytest.mark.parametrize(
    "value",
    [
        f"{GONE}contract.docx",
        f"{GONE}my notes.docx",
        f"{GONE}a.docx?sig=1",
        f"{GONE}call.mp3",
        f'"{GONE}call.mp3"',
        [f"{GONE}1.mp3", f"{GONE}2.mp3"],
        json.dumps([f"{GONE}1.docx"]),
    ],
)
def test_a_file_on_a_host_that_nobody_finds_ends_the_run(engine, value):
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch",
        side_effect=NO_ANSWER["no such name"],
    ):
        run = judge(
            [PASS], engine=engine, inputs={"output": value, "required_keys": ["output"]}
        )

    assert isinstance(run.error, MediaNotAccessibleError) and run.calls == []


@LOOPS
@pytest.mark.parametrize("why", ["timeout", "refused"])
@pytest.mark.parametrize(
    "value",
    [f"{GONE}contract.docx", f'"{GONE}c.docx"', [f"{GONE}a.md"], [f"{GONE}a.mp3", "A"]],
)
def test_a_file_on_a_host_that_is_slow_is_judged_with_the_word(engine, why, value):
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", side_effect=NO_ANSWER[why]
    ):
        run = judge(
            [PASS], engine=engine, inputs={"output": value, "required_keys": ["output"]}
        )

    assert run.error is None and f'{NOTE}"output"' in sent_text(run.calls[0])


@LOOPS
@no_answer
@pytest.mark.parametrize(
    "value",
    [
        "https://point.md",
        f"{GONE}install explains it. The settings are in config.json",
    ],
)
def test_a_site_or_a_text_is_no_file(engine, why, value):
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", side_effect=NO_ANSWER[why]
    ):
        run = judge(
            [PASS], engine=engine, inputs={"output": value, "required_keys": ["output"]}
        )

    assert run.error is None and f'{NOTE}"output"' in sent_text(run.calls[0])


@no_answer
def test_another_caller_is_answered_as_before(why):
    from agentic_eval.core.utils.functions import detect_input_type

    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", side_effect=NO_ANSWER[why]
    ):
        if why == "no such name":
            with pytest.raises(MediaNotAccessibleError):
                detect_input_type(CALL)
        else:
            assert detect_input_type(CALL) == {"type": "text"}


@LOOPS
@no_answer
@pytest.mark.parametrize(
    "value",
    [
        "Your order is on its way.",
        f"Listen here: {CALL}",
        {"text": f"See {CALL} there"},
        ["one", "two"],
        7,
    ],
)
def test_a_text_is_the_same_request_whether_a_host_answers_or_not(engine, why, value):
    def first_request(**fetch):
        with patch("agentic_eval.core.utils.functions.safe_fetch", **fetch) as opened:
            run = judge(
                [PASS],
                engine=engine,
                inputs={"output": value, "required_keys": ["output"]},
            )
        assert not opened.called
        return re.sub(
            r"[0-9a-f]{8}(?:-[0-9a-f-]{27})?", "<id>", sent_text(run.calls[0])
        )

    answered = SsrfResponse(200, {"Content-Type": "text/html"}, b"<p>x</p>", CALL)
    assert first_request(side_effect=NO_ANSWER[why]) == first_request(
        return_value=answered
    )


@LOOPS
@pytest.mark.parametrize("kind", ["text/plain", "text/csv", "text/html"])
def test_an_uploaded_text_document_is_refused_and_not_judged_by_its_link(
    engine, kind, monkeypatch
):
    monkeypatch.setenv("S3_FOR_DATA", "fi-data")
    page = SsrfResponse(200, {"Content-Type": kind}, b"Signed: A. Not signed: B.", "")
    with patch("agentic_eval.core.utils.functions.safe_fetch", return_value=page):
        run = judge(
            [PASS],
            engine=engine,
            rule_prompt="Is the contract in {{document}} signed by both sides?",
            inputs={
                "document": "https://fi-data.s3.amazonaws.com/documents/1/2",
                "required_keys": ["document"],
            },
        )

    assert run.calls == []
    assert "not accessible for 'document'" in str(run.error)


@LOOPS
def test_todays_loop_keeps_the_judge_it_took_for_a_text_that_ends_in_a_link(engine):
    """A Turing evaluation of such a text works there, on the larger model."""
    taken = []

    def take(self, kind):
        taken.append(kind)
        return {"provider": "managed", "model": "turing_large_xl"}

    with patch.object(AgentEvaluator, "_resolve_multimodal_override", take):
        run = judge(
            [PASS],
            engine=engine,
            model="turing_flash",
            inputs={"output": f"The guide: {GUIDE}", "required_keys": ["output"]},
        )

    assert run.verdict == "Pass"
    assert taken == ([] if engine is V2 else ["pdf"])


PHOTO = "https://cdn.example.test/photo1"


@LOOPS
@pytest.mark.parametrize(
    "inputs",
    [
        {"x": CAR, "y": [CAR, "What colour is it?"]},
        {"y": [CAR, "What colour is it?"], "x": CAR},
        {"x": PHOTO, "y": json.dumps([PHOTO, "A caption"])},
        {"x": [CAR, PHOTO], "y": [PHOTO, "A caption"]},
        {"y": [f"{CAR}?w=3", "A caption"], "image_urls": [CAR]},
    ],
)
def test_a_picture_that_another_input_brought_is_not_called_unseen(
    engine, inputs, every_link_is_a_picture
):
    keys = [key for key in inputs if key != "image_urls"]
    run = judge(
        [PASS],
        engine=engine,
        rule_prompt=" ".join(f"{{{{{key}}}}}" for key in keys),
        inputs={**inputs, "required_keys": keys},
    )

    assert attached(run.calls[0])
    assert NOTE not in sent_text(run.calls[0])
    if engine is V2:
        assert run.record["evidence_gaps"] == []


@LOOPS
def test_a_list_with_another_picture_beside_is_still_told(
    engine, every_link_is_a_picture
):
    run = judge(
        [PASS],
        engine=engine,
        rule_prompt="{{x}} {{y}}",
        inputs={"x": CAR, "y": [CAR, PHOTO, "A caption"], "required_keys": ["x", "y"]},
    )

    first = sent_text(run.calls[0])
    assert f'{NOTE}"y"' in first and "(other files of these inputs are" in first


@pytest.mark.parametrize(
    ("value", "sent", "found"),
    [
        # Of several links in one text only the first one is fetched.
        (f"{CAR}?v=1,https://cdn.example.test/b.png?v=1", None, 1),
        (f"{CAR}?v=1 {CLIP}", None, 1),
        ({"url": f"{CAR}?v=1,{CLIP}"}, CAR, 1),
        # The name of the file can stand in the query.
        ({"u": "https://x.test/get?file=b.mp4"}, "https://x.test/get?file=a.png", 1),
        ({"u": "https://x.test/get?file=a.png"}, "https://x.test/get?file=a.png", 0),
        (json.dumps({"clip": "https://x.test/\u0444.mp4"}), None, 1),
        ({"contract": "https://x.test/contract.docx"}, None, 1),
        ({"u": "https://x.test/my%20car.png"}, "https://x.test/my car.png", 0),
        # Python refuses to read a number of more than 4,300 digits.
        (f"<p>&#{'1' * 4_301}; {CLIP}</p>", None, 0),
        ("The contract: https://x.test/contract.docx", None, 0),
    ],
)
def test_which_links_count_as_not_attached(value, sent, found):
    for mentioned in (False, True):
        first = value if isinstance(value, str) and value.startswith("http") else None
        links = links_to_files({"x": value}, [sent or first], mentioned=mentioned)
        told = len(links.unseen.get("x", ()))
        assert told == (1 if mentioned and "<p>" in str(value) else found)


@LOOPS
def test_a_link_as_a_phone_writes_it_is_attached(engine, every_link_is_a_picture):
    """It was called attached, and never sent."""
    run = judge(
        [PASS],
        engine=engine,
        inputs={"output": CAR.replace("https", "Https"), "required_keys": ["output"]},
    )

    assert len(attached(run.calls[0])) == 1


@LOOPS
def test_a_private_link_takes_no_picture_from_another_input(engine):
    def fetch(url, **kwargs):
        if "intranet" in url:
            raise SsrfBlocked("private")
        return SsrfResponse(200, {"Content-Type": "image/png"}, png(KB), url)

    with patch("agentic_eval.core.utils.functions.safe_fetch", fetch):
        run = judge(
            [PASS],
            engine=engine,
            rule_prompt="Is {{shots}} like {{source}}?",
            inputs={
                "shots": [PHOTO, f"{PHOTO}2"],
                "source": ["https://intranet.example.test/page"],
                "required_keys": ["shots", "source"],
            },
        )

    assert len(attached(run.calls[0])) == 2


@pytest.mark.parametrize(
    "value",
    [
        " https://example.test/page",
        '"https://example.test/page"',
        "HTTPS://Example.test/page",
    ],
)
@pytest.mark.parametrize("status", [200, 404])
def test_todays_loop_sends_what_it_sent_for_a_link_it_always_judged(value, status):
    page = SsrfResponse(status, {"Content-Type": "text/html"}, b"<p>Hours</p>", "")
    with patch("agentic_eval.core.utils.functions.safe_fetch", return_value=page):
        run = judge(
            [PASS],
            engine=LEGACY,
            inputs={"output": value, "required_keys": ["output"]},
        )

    assert run.verdict == "Pass" and NOTE not in sent_text(run.calls[0])


@pytest.mark.parametrize(
    "unit", [".png?", ".mp3?", ".pdf?", "https://x/a.png?", "http://a."]
)
@pytest.mark.parametrize("end", ["", " end"])
def test_no_link_keeps_a_worker_busy(unit, end):
    """Each search for a link passes the text once."""
    from time import process_time

    text = f"https://x/{unit * (40_000 // len(unit))}{end}"
    started = process_time()
    for ends in (IMAGE_ENDS, AUDIO_ENDS, PDF_ENDS):
        assert leads_to(ends, text) is (not end and ends.search(text) is not None)
        mentions_link_to(ends, text)
    AgentEvaluator._media_placeholder(text)
    MediaAsText([text])(text + "\\n" * 20_000)
    with patch(
        "agentic_eval.core.utils.functions._sniff_url", return_value=(404, b"", "")
    ):
        detect_and_build_media_blocks(
            {"x": f"{text} "}, ["x"], unread_links=[]
        ) if end else None

    assert process_time() - started < 2


@pytest.mark.parametrize(
    ("text", "is_link", "mentions"),
    [
        ("https://a.test/b.pdf", True, True),
        (" https://a.test/b.PDF?x=1\n", True, True),
        ("See https://a.test/b.pdf", False, True),
        ("https://a.test/b.pdf?x=1 says so", False, True),
        ("See https://a.test/b.pdf.", False, False),
        ("https://a.test/b.pdf says so", False, False),
        ("https://a.test/b.pdf#page=2", False, False),
        ("b.pdf", False, False),
    ],
)
def test_what_a_link_to_a_document_is(text, is_link, mentions):
    assert leads_to(PDF_ENDS, text) is is_link
    assert mentions_link_to(PDF_ENDS, text) is mentions


@LOOPS
@pytest.mark.parametrize("link", DEAD_FILES)
def test_no_verdict_on_a_recording_that_cannot_be_opened(engine, link):
    gone = SsrfResponse(403, {}, b"", link)
    with patch("agentic_eval.core.utils.functions.safe_fetch", return_value=gone):
        run = judge(
            [PASS],
            engine=engine,
            rule_prompt="Is the agent in {{call}} polite?",
            inputs={"call": link, "required_keys": ["call"]},
        )

    assert run.calls == [] and "not accessible for 'call'" in str(run.error)


@LOOPS
@pytest.mark.parametrize(
    "wrap", [lambda link: [link, "A caption"], lambda link: {"a": link}]
)
@pytest.mark.parametrize("name", ["call 12.mp3", "Invoice #12.pdf", "(a) b.docx?v=1"])
def test_a_file_with_a_blank_in_its_name_is_named_in_a_list_or_object(
    engine, wrap, name
):
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", side_effect=ConnectionError
    ):
        run = judge(
            [PASS],
            engine=engine,
            inputs={
                "output": wrap(f"https://example.test/{name}"),
                "required_keys": ["output"],
            },
        )

    assert f'{NOTE}"output"' in sent_text(run.calls[0])
    if engine is V2:
        assert run.record["evidence_gaps"] == ["file_not_attached"]


@LOOPS
def test_a_document_that_times_out_is_not_judged_in_silence(engine):
    with patch(
        "agentic_eval.core.utils.functions.safe_fetch", side_effect=ConnectionError
    ):
        run = judge(
            [PASS],
            engine=engine,
            inputs={
                "output": "https://example.test/my notes.docx",
                "required_keys": ["output"],
            },
        )

    assert f'{NOTE}"output"' in sent_text(run.calls[0])


@pytest.mark.parametrize(
    ("value", "is_file"),
    [
        ("https://a.test/call 12.mp3", True),
        ("https://a.test/x https://a.test/y", True),
        ("https://a.test/x", True),
        ("https://a.test/x is our site.", False),
        ("https://a.test/b.png? Is it red", False),
        ("https://a.test/a b.png?x=1#top", True),
        ("https://a.test/x says so, see https://a.test/b.pdf", False),
        ("See https://a.test/b.pdf", False),
        ("call 12.mp3", False),
        ("", False),
    ],
)
def test_what_is_a_link_and_nothing_else(value, is_file):
    assert is_link_to_a_file(value) is is_file


OURS = "https://fi-data.s3.amazonaws.com/images/6f0c1a52/77aa1a52"


@LOOPS
@pytest.mark.parametrize("where", ["object", "json", "row"])
def test_an_upload_in_a_row_or_object_is_named_as_not_attached(
    engine, where, monkeypatch
):
    """A dataset keeps its pictures under addresses without an ending. The judge was
    asked what the picture shows, and nobody said that it was not there."""
    monkeypatch.setattr("tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-data")
    photo = {"photo": OURS, "name": "Ann"}
    config = {"data_injection": {"full_row": True}} if where == "row" else {}
    inputs = {
        "object": {"output": photo, "required_keys": ["output"]},
        "json": {"output": json.dumps(photo), "required_keys": ["output"]},
        "row": {"row_context": photo, "output": "4", "required_keys": ["output"]},
    }[where]

    run = judge([PASS], engine=engine, inputs=inputs, **config)

    name = "row" if where == "row" else "output"
    assert f'{NOTE}"{name}"' in sent_text(run.calls[0])
    if engine is V2:
        assert "file_not_attached" in run.record["evidence_gaps"]


@pytest.mark.parametrize(
    ("value", "today", "v2"),
    [(f"See {OURS} there", 0, 1), ([OURS, "x"], 1, 1), (OURS, 1, 1)],
)
def test_an_address_in_our_storage_is_a_file(value, today, v2, monkeypatch):
    monkeypatch.setattr("tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-data")

    for mentioned, unseen in ((False, today), (True, v2)):
        found = links_to_files({"x": value}, [], mentioned=mentioned).unseen
        assert len(found.get("x", ())) == unseen


@LOOPS
@pytest.mark.parametrize(
    "value", [[OURS, "A caption"], {"photo": OURS}, [f"{OURS}.png", CAR, "Two"]]
)
def test_a_judge_is_not_said_to_have_an_address_that_is_hidden(
    engine, value, monkeypatch
):
    """It read "[withheld-reference]" and below it "you are given only the address"."""
    monkeypatch.setattr("tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-data")

    _, hidden = told_of_links(value, engine)
    _, readable = told_of_links([f"{CAR}?v=1", "A caption"], engine)

    assert (
        f'{NOTE}"clip" you are given only the address, or [withheld-reference] where '
        "the platform hides the address, not what is behind it. An address that you "
        "can read can be judged as text."
    ) in hidden
    assert "The link itself" not in hidden
    assert "withheld" not in readable and "The link itself can be" in readable


@pytest.mark.parametrize(
    ("other", "same"),
    [
        ("https://CDN.example.test/car.png", True),
        ("HTTPS://cdn.example.test/car.png?w=300&X-Amz-Signature=ab", True),
        ("https://cdn.example.test/c%61r.png", True),
        ("https://cdn.example.test/CAR.png", False),
        ("https://cdn.example.test/car.PNG", False),
        (f"{CAR}?versionId=2", False),
        (f"{CAR}?X-Amz-Date=1&versionId=2", False),
        (f"{CAR}?generation=17", False),
    ],
)
def test_two_pictures_with_nearly_one_address_are_two(other, same):
    found = links_to_files({"first": CAR, "second": [other, "A caption"]}, [CAR])

    assert ("second" in found.attached) is same
    assert ("second" in found.unseen) is not same


def test_a_signed_link_to_the_same_version_is_the_same_picture():
    first, again = (f"{CAR}?versionId=Aa&X-Amz-Signature={sign}" for sign in "12")

    assert not links_to_files({"x": [again, "A caption"]}, [first]).unseen
    assert links_to_files({"x": [again.replace("Aa", "aa")]}, [first]).unseen


@LOOPS
def test_the_judge_hears_that_the_second_picture_was_not_attached(
    engine, every_link_is_a_picture
):
    """Two pictures in S3, "car.png" and "CAR.png": one was attached, and the judge
    was told nothing of the other."""
    other = CAR.replace("car.png", "CAR.png")
    inputs = {
        "first": CAR,
        "second": [other, "A caption"],
        "required_keys": ["first", "second"],
    }

    run = judge(
        [PASS], engine=engine, rule_prompt="{{first}} {{second}}", inputs=inputs
    )

    assert f'{NOTE}"second"' in sent_text(run.calls[0])
    if engine is V2:
        assert run.record["evidence_gaps"] == ["file_not_attached"]


@LOOPS
def test_an_agent_judge_reads_no_signature(engine):
    """A private link stood whole in the request, in an input and in the row."""
    link = "https://intranet.example.test/finance?w=3&X-Amz-Signature=5ec2e7"
    run = judge(
        [PASS],
        engine=engine,
        rule_prompt="Is {{answer}} helpful?",
        inputs={
            "answer": f"See {link} for details",
            "row_context": {"notes": [{"source": f"From {link}"}]},
            "required_keys": ["answer"],
        },
        data_injection={"full_row": True},
    )

    text = sent_text(run.calls[0])
    assert text.count("finance?w=3&X-Amz-Signature=hidden-by-platform-") >= 2
    assert "5ec2e7" not in text


def test_two_files_with_an_apostrophe_in_their_names_are_two(monkeypatch):
    photo, cat = (f"https://a.test/John's {name}.jpg" for name in ("photo", "cat"))

    assert links_to_files({"x": {"p": photo}}, []).unseen
    assert links_to_files({"x": {"p": cat}}, [photo]).unseen
    assert not links_to_files({"x": {"p": photo}}, [photo]).unseen


def test_an_upload_with_a_new_signature_is_the_same_upload(monkeypatch):
    monkeypatch.setattr("tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-data")
    given = {"x": {"photo": f"{OURS}?X-Amz-Signature=2"}}

    for sent in (OURS, f"{OURS}?X-Amz-Signature=1"):
        assert not links_to_files(given, [sent]).unseen
    assert links_to_files(given, [f"{OURS}?versionId=1"]).unseen
    assert links_to_files(given, [f"{OURS}0?X-Amz-Signature=2"]).unseen


def test_a_recording_in_any_form_that_can_be_sent_is_a_file():
    assert links_to_files({"x": {"rec": "https://a.test/call.wma"}}, []).unseen


@LOOPS
def test_a_wide_sign_behind_an_address_ends_no_agent_run(engine):
    value = {"text": "官网 https://example.test：看", "pic": "https://a.test/b.png"}

    run, first = told_of_links(value, engine)

    assert run.error is None and f'{NOTE}"clip"' in first
