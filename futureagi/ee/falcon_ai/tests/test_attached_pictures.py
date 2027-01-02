"""A picture that is attached to a chat message reaches the model, on every loop and
route, and a follow-up question can still be about it."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ee.agent_runtime.contracts import EngineChoice
from ee.falcon_ai import consumers as falcon_consumers
from ee.falcon_ai.models import Conversation, Message
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_consumer_file_scope import (  # noqa: F401
    PNG_BYTES,
    _attachments_in_one_bucket,
    _consumer,
    _FakeObject,
    _FakeStorage,
    _image_upload,
    _use_storage,
)
from ee.falcon_ai.tests.test_flag_off_golden import (  # noqa: F401
    _managed_route,
    text,
)
from ee.falcon_ai.tests.test_llm_client_tool_free_call import (  # noqa: F401
    CLAUDE,
    GIF,
    JPEG,
    LINK,
    OPENAI_SHAPED,
    PNG,
    WEBP,
    body_of,
    claude_image,
    client_for,
    image,
    provider,
)
from ee.falcon_ai.tests.test_v2_turn import V2, run_turn

LOOPS = [
    pytest.param(EngineChoice(name="python", reason="default"), id="python"),
    # ``V2_TEST_ENGINE=omega`` runs it on the Node engine.
    pytest.param(V2, id="v2"),
]
QUESTION = {"type": "text", "text": "Which number is this?"}


# ── The form of each route ──


@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [False, True], ids=["python", "v2"])
@pytest.mark.parametrize("route", OPENAI_SHAPED)
async def test_an_attachment_is_an_image_url_on_every_openai_shaped_route(
    provider,  # noqa: F811
    route,
    v2,
):
    """The gateway drops a block in Claude's form, and the model made the picture up."""
    messages = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": [QUESTION, claude_image("image/png", PNG)]},
        {"role": "assistant", "content": "Seven."},
        {
            "role": "user",
            "content": [
                claude_image("image/png", JPEG),
                {"type": "image", "source": {"type": "url", "url": LINK}},
                image(f"data:image/png;base64,{PNG}"),
            ],
        },
    ]
    before = json.dumps(messages)

    body = await body_of(client_for(route, provider, v2=v2), provider, messages)

    sent = json.loads(body)["messages"]
    assert sent[1]["content"] == [QUESTION, image(f"data:image/png;base64,{PNG}")]
    assert sent[3]["content"] == [
        image(f"data:image/jpeg;base64,{JPEG}"),
        image(LINK),
        image(f"data:image/png;base64,{PNG}"),
    ]
    assert [sent[0], sent[2]] == [messages[0], messages[2]]
    assert json.dumps(messages) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [False, True], ids=["python", "v2"])
@pytest.mark.parametrize("route", CLAUDE)
async def test_an_attachment_keeps_claudes_form_on_claudes_routes(
    provider,  # noqa: F811
    route,
    v2,
):
    content = [QUESTION, claude_image("image/png", PNG)]
    messages = [{"role": "user", "content": content}]

    body = await body_of(client_for(route, provider, v2=v2), provider, messages)

    assert json.loads(body)["messages"] == messages


# ── A whole turn ──


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("engine", LOOPS)
async def test_a_screenshot_of_1_mb_is_sent_and_counts_as_a_picture(
    falcon_context, conversation, engine
):
    """The letters of its base64 were counted as text on the v2 loops, and the chat
    answered "Prompt exceeds the configured context budget"."""
    data = base64.b64encode(base64.b64decode(PNG) + bytes(1_000_000)).decode()

    turn = await run_turn(
        falcon_context,
        conversation,
        "Which number is this?",
        text("7358"),
        engine=engine,
        file_images=[claude_image("image/png", data)] * 6,
    )

    assert turn.result["content"] == "7358"
    (content,) = (
        message["content"]
        for message in turn.requests[0]["messages"]
        if message["role"] == "user"
    )
    assert content[0]["type"] == "text"
    assert content[1:] == [image(f"data:image/png;base64,{data}")] * 6


def gif(*colours, size=(40, 30)):
    """A GIF with one frame for each colour."""
    from PIL import Image

    frames = [Image.new("RGB", size, colour) for colour in colours]
    data = io.BytesIO()
    frames[0].save(data, "GIF", save_all=True, append_images=frames[1:])
    return base64.b64encode(data.getvalue()).decode()


def on_a_canvas(data, width, height):
    """The same GIF with another size in its header."""
    raw = bytearray(base64.b64decode(data))
    raw[6:10] = width.to_bytes(2, "little") + height.to_bytes(2, "little")
    return base64.b64encode(raw).decode()


# ── The chat ──


@pytest.fixture
def chat(user, workspace, monkeypatch):
    """A chat whose frames go through the consumer up to the start of the run."""
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    consumer = _consumer(user, user.organization, workspace)
    consumer.workspace_id = workspace.id
    consumer.send_json = AsyncMock()
    consumer.close = AsyncMock()
    consumer._write_destination_available = AsyncMock(return_value=True)
    consumer._workspace_is_deactivated = AsyncMock(return_value=False)
    consumer._workspace_still_allowed = AsyncMock(return_value=True)
    consumer._chat_access_allowed = AsyncMock(return_value=True)
    consumer._has_live_chat_access = lambda _workspace: True
    runs = []

    async def started(*args, **kwargs):
        runs.append(
            SimpleNamespace(
                text=args[3], images=args[5], cut_files=kwargs.get("cut_files")
            )
        )

    consumer._run_agent = started
    saved = Conversation.objects.create(
        organization=user.organization, workspace=workspace, user=user, title="Chat"
    )
    objects = {}
    storage = _FakeStorage(objects)
    _use_storage(monkeypatch, storage)

    def attach(name, data):
        picture = _image_upload(user, workspace, name=name)
        stored = base64.b64decode(data)
        type(picture).objects.filter(pk=picture.pk).update(size=len(stored))
        objects[(UPLOAD_BUCKET_NAME, picture.storage_key)] = stored
        return str(picture.id)

    async def say(message, *file_ids):
        # A stored object can be read once.
        storage.objects = {key: _FakeObject(data) for key, data in objects.items()}
        await consumer._handle_chat(
            {
                "conversation_id": str(saved.id),
                "message": message,
                "file_ids": list(file_ids),
            }
        )
        await consumer._agent_task
        return runs[-1]

    def answer(content="It is 7358.", output_tokens=5):
        Message.objects.create(
            conversation=saved,
            role="assistant",
            content=content,
            output_tokens=output_tokens,
        )

    return SimpleNamespace(
        attach=attach,
        say=lambda *args: asyncio.run(say(*args)),
        answer=answer,
        saved=saved,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("data", "real"),
    [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (WEBP, "image/webp"),
    ],
)
def test_a_picture_goes_out_as_what_it_is_whatever_its_name_says(chat, data, real):
    """A JPEG called .png made the whole message fail on Claude."""
    run = chat.say("What is this?", chat.attach("screenshot.png", data))

    assert run.images == [claude_image(real, data)]


@pytest.mark.django_db(transaction=True)
def test_a_follow_up_question_still_has_the_earlier_pictures(chat):
    first, second = chat.attach("first.png", PNG), chat.attach("second.png", WEBP)
    chat.say("Which numbers are these?", first, second)
    chat.answer()

    run = chat.say("And which colour has the first one?")
    assert run.images == [
        claude_image("image/png", PNG),
        claude_image("image/webp", WEBP),
    ]
    named = [run.text.index(name) for name in ("first.png", "second.png")]
    assert named == sorted(named)
    assert run.text.count("Image from an earlier message, attached again") == 2
    chat.answer()

    # Before those of this message, as the text has them.
    run = chat.say("Is this one different?", chat.attach("third.png", JPEG))
    assert [one["source"]["media_type"] for one in run.images] == [
        "image/png",
        "image/webp",
        "image/jpeg",
    ]
    assert run.text.index("second.png") < run.text.index("[Attached image: third.png]")
    # What the chat keeps is the text and the names, never a picture.
    kept = list(Message.objects.filter(conversation=chat.saved, role="user"))
    assert PNG not in json.dumps([[m.content, m.files] for m in kept])


@pytest.mark.django_db(transaction=True)
def test_a_picture_that_no_model_has_answered_is_not_sent_again(chat):
    """A provider may have refused it, and would refuse every later message too."""
    chat.say("What is this?", chat.attach("broken.png", PNG))
    chat.answer(content="", output_tokens=0)

    run = chat.say("Hello?")

    assert run.images == []
    assert "broken.png. It is not attached to this message" in run.text
    assert "content not readable" not in run.text


@pytest.mark.django_db(transaction=True)
def test_earlier_pictures_take_only_the_room_that_is_left(chat, monkeypatch):
    monkeypatch.setattr(falcon_consumers, "MAX_IMAGES_PER_MESSAGE", 2)
    chat.say("One", chat.attach("one.png", PNG))
    chat.answer()
    chat.say("Two", chat.attach("two.png", WEBP))
    chat.answer()

    run = chat.say("Three", chat.attach("three.png", JPEG))

    # The newest one of the earlier messages.
    assert [one["source"]["media_type"] for one in run.images] == [
        "image/webp",
        "image/jpeg",
    ]
    assert "one.png. It is not attached to this message" in run.text


@pytest.mark.django_db(transaction=True)
def test_a_gif_goes_out_as_a_png_of_its_first_frame(chat):
    """Not every provider lists GIF, and a refused picture ends the whole message."""
    from PIL import Image

    run = chat.say("Which colour?", chat.attach("moving.gif", gif("red", "blue")))

    (sent,) = (one["source"] for one in run.images)
    assert sent["media_type"] == "image/png"
    with Image.open(io.BytesIO(base64.b64decode(sent["data"]))) as shown:
        assert shown.format == "PNG"
        assert shown.convert("RGB").getpixel((5, 5)) == (255, 0, 0)
    assert "[Attached image: moving.gif (a GIF: you see only its first frame)]" in (
        run.text
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(GIF, id="damaged GIF"),
        pytest.param(on_a_canvas(gif("red"), 60_000, 60_000), id="huge canvas"),
        pytest.param(base64.b64encode(b"<no picture at all>").decode(), id="text"),
    ],
)
def test_what_is_no_picture_is_said_in_words(chat, data):
    run = chat.say("Compare", chat.attach("a.png", data), chat.attach("b.png", PNG))

    assert run.images == [claude_image("image/png", PNG)]
    assert "[Attachment a.png is damaged or no picture" in run.text
    assert "You cannot see it. Say so]" in run.text

    # That was for this message. Later ones are about something else.
    chat.answer("I cannot see a.png.")
    run = chat.say("How do I make a dataset?")
    assert "a.png. It is damaged or no picture, so you cannot see it]" in run.text
    assert "Say so" not in run.text


@pytest.mark.django_db(transaction=True)
def test_one_refused_picture_does_not_end_the_chat(chat):
    """In a chat of before, the picture was answered unseen: the gateway dropped it.
    Then it went out with every later message, and each one was refused."""
    chat.say("What is this?", chat.attach("broken.png", PNG))
    chat.answer("I cannot see a picture.")

    sent = []
    for number in range(5):
        run = chat.say(f"Another question, {number}")
        sent.append(len(run.images))
        # The provider refuses the picture and answers anything else.
        if run.images:
            chat.answer(content="LLM error: HTTP 400", output_tokens=0)
        else:
            chat.answer()

    assert sent == [1, 0, 0, 0, 0]
    assert "broken.png. It is not attached to this message" in run.text
    # A new picture is not held up by the old one.
    assert len(chat.say("And this?", chat.attach("new.png", JPEG)).images) == 1


@pytest.mark.django_db(transaction=True)
def test_earlier_pictures_keep_the_request_below_the_limit_of_the_gateway(chat):
    def photo(size):
        return base64.b64encode(base64.b64decode(JPEG) + bytes(size)).decode()

    seen = []
    for number in range(4):
        run = chat.say("And this?", chat.attach(f"{number}.jpg", photo(3_000_000)))
        seen.append(len(run.images))
        chat.answer()
        assert sum(len(one["source"]["data"]) for one in run.images) < 9_000_000
    assert seen == [1, 2, 2, 2]
    assert "0.jpg. It is not attached to this message" in run.text

    # New pictures have the room they always had, and then the earlier ones have none.
    new = [chat.attach(f"new{number}.jpg", photo(5_000_000)) for number in range(2)]
    run = chat.say("And these?", *new)
    assert [len(one["source"]["data"]) > 6_000_000 for one in run.images] == [True] * 2
