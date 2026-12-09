"""Strict mode leaves out entries whose keys hold URLs."""

import json

import pytest

from simulate.utils.recording_visibility import withhold_every_url, without_urls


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
