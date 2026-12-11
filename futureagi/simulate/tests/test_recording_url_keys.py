"""Strict mode leaves out entries whose keys hold URLs."""

import json

import pytest

from simulate.utils.recording_visibility import (
    withhold_every_url,
    withhold_span_payload,
    without_recordings,
    without_urls,
)


def test_without_urls_keeps_only_entries_whose_keys_hold_no_url():
    entries = {
        "https://x.test/a": {"format": "wav"},
        "note": "see https://x.test/b below",
        "see https://x.test/c below": 1,
        7: "https://x.test/d",
        r"https:\/\/x.test\/a": 2,
        "https%3A%2F%2Fx.test%2Fa": 3,
        "status": "ended",
    }
    served = without_urls({"turns": [entries]})

    serialized = json.dumps(served).lower()
    assert "://" not in serialized
    assert "%3a%2f%2f" not in serialized
    expected = {"turns": [{"note": "see  below", 7: "", "status": "ended"}]}
    assert served == expected
    assert list(served["turns"][0]) == ["note", 7, "status"]
    assert without_urls(expected) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"https://x.test/a":"audio","status":"ended"}', {"status": "ended"}),
        (
            '{"https\\u003a//x.test/a":"audio","status":"ended"}',
            {"status": "ended"},
        ),
        (
            '[{"https\\u003a//x.test/a":0,"note":"[ 1,  2 ]"}]',
            [{"note": "[ 1,  2 ]"}],
        ),
    ],
)
def test_without_urls_drops_a_url_key_in_json_text(text, expected):
    served = without_urls(text)

    assert isinstance(served, str)
    assert json.loads(served) == expected


def test_withhold_every_url_drops_url_keys_in_place():
    data = {"status": "ended", "https://x.test/a": "audio", 5: "https://x.test/b"}

    served = withhold_every_url(data)

    assert served is data
    assert list(data.items()) == [("status", "ended"), (5, "")]


def test_without_urls_writes_back_json_text_with_an_escaped_duplicate_key():
    # The first value is a URL spelt with a JSON escape; the duplicate key's
    # last value wins when read, so nothing reads as changed.
    text = '{"a":"https\\u003a//x.test/a","a":"ok"}'

    served = without_urls(text)

    assert "x.test" not in served
    assert json.loads(served) == {"a": "ok"}


def test_without_urls_serves_json_text_past_the_depth_limit_empty():
    # JSON text whose escape reads as a URL only once decoded, held as text
    # in text past the depth the scrubber reads.
    text = '{"k":"https\\u003a//x.test/a"}'
    for _ in range(17):
        text = json.dumps({"k": text})

    served = without_urls(text)

    assert "x.test" not in served
    assert "u003a" not in served


def test_a_recording_held_as_a_key_is_withheld_in_recording_only_mode():
    payload = {
        "recording_files": {"https://x.test/a.wav": "stereo"},
        "status": "ended",
    }

    assert without_recordings({"turn": payload}) == {"turn": {"status": "ended"}}
    served = withhold_span_payload(dict(payload))
    assert served["recording_files"] is None
    assert served["status"] == "ended"


@pytest.mark.parametrize(
    "text",
    [
        # A number longer than the reader takes.
        '{"https\\u003a//x.test/a":1,"n":' + "9" * 5000 + "}",
        # Nesting deeper than the reader takes.
        '{"a":' * 50000 + '"https\\u003a//x.test/a"' + "}" * 50000,
    ],
    ids=["long-number", "deep-nesting"],
)
def test_without_urls_serves_unreadable_json_text_with_an_escape_empty(text):
    served = without_urls(text)

    assert "x.test" not in served
    assert served == ""


@pytest.mark.parametrize(
    "text",
    ["{not json at all", "a path like C:\\temp\\file, no URL", "plain words"],
    ids=["unreadable-no-escape", "escape-not-json", "plain"],
)
def test_without_urls_keeps_text_holding_no_url(text):
    assert without_urls(text) == text
