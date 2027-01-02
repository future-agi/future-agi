import asyncio
import json
import struct

import pytest

from ee.agent_runtime.wire import MAX_BODY, WireError, encode_frame, read_frame


def _read(data: bytes, role: str = "run"):
    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        return await read_frame(reader, role=role)

    return asyncio.run(run())


def _framed(body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + body


def _of_size(size: int) -> dict:
    """A frame whose encoded body has exactly this many bytes."""
    return {"t": "x" * (size - len('{"t":""}'))}


def test_a_frame_comes_back_as_it_was_sent():
    frame = {"type": "x", "text": "café 模型", "n": 3, "ok": True, "none": None}
    assert _read(encode_frame(frame)) == frame


def test_text_is_utf8_and_not_escaped():
    encoded = encode_frame({"text": "café"})
    assert b"caf\xc3\xa9" in encoded
    assert encoded[:4] == struct.pack(">I", len(encoded) - 4)


def test_the_limits_are_those_of_the_contract():
    assert MAX_BODY == {"run": 64 * 1024, "memory": 1024 * 1024}


@pytest.mark.parametrize("role", ["run", "memory"])
def test_both_directions_have_the_same_limit(role):
    largest = MAX_BODY[role]
    fits = encode_frame(_of_size(largest), role=role)
    assert len(fits) == largest + 4
    assert _read(fits, role) == _of_size(largest)

    with pytest.raises(WireError, match="frame_too_large"):
        encode_frame(_of_size(largest + 1), role=role)
    body = json.dumps(_of_size(largest + 1), separators=(",", ":")).encode()
    assert len(body) == largest + 1
    with pytest.raises(WireError, match="frame_too_large"):
        _read(_framed(body), role)


def test_the_limit_counts_bytes_and_not_characters():
    text = "é" * (MAX_BODY["run"] // 2)
    assert len(text) < MAX_BODY["run"]
    with pytest.raises(WireError, match="frame_too_large"):
        encode_frame({"t": text})


def test_a_too_large_frame_is_refused_before_its_body_is_read():
    # Only the four bytes of the length have arrived.
    with pytest.raises(WireError, match="frame_too_large"):
        _read(struct.pack(">I", MAX_BODY["run"] + 1))


@pytest.mark.parametrize("data", [b"", b"\x00\x00", _framed(b'{"a":1}')[:-1]])
def test_an_end_in_the_middle_is_closed(data):
    with pytest.raises(WireError, match="closed"):
        _read(data)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"nope",
        b'{"a":',
        b"\xff\xfe",
        b'{"a":NaN}',
        b'{"a":-Infinity}',
        b"[" * 60_000,
        b'{"call":' + b"9" * 5_000 + b"}",
    ],
    ids=["empty", "word", "cut", "utf8", "nan", "infinity", "deep", "long number"],
)
def test_a_body_that_is_no_json_is_refused(body):
    with pytest.raises(WireError, match="bad_json"):
        _read(_framed(body))


@pytest.mark.parametrize("body", [b"[1]", b"1", b'"text"', b"null"])
def test_a_body_that_is_no_object_is_refused(body):
    with pytest.raises(WireError, match="frame_not_object"):
        _read(_framed(body))


@pytest.mark.parametrize(
    "value", [float("nan"), object(), "\ud800"], ids=["nan", "object", "surrogate"]
)
def test_what_is_no_json_is_not_sent(value):
    with pytest.raises(WireError, match="bad_json"):
        encode_frame({"value": value})
