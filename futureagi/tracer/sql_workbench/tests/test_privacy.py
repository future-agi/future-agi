"""Links and provider payloads are cut out of whatever Workbench shows."""

import json

import pytest

from tracer.services.trajectdb.writers.adapter import ROOT_MARK, TAGS_MARK
from tracer.sql_workbench.privacy import (
    INTERNAL_ATTRIBUTES,
    LINK_REMOVED,
    attribute_sql,
    attributes_sql,
    link_words,
    safe_label,
    safe_payload,
    safe_text,
    text_sql,
)

# Text, and what is shown of it. The live tests ask the server for the same.
TEXTS = {
    "see https://rec.example/a.wav now": f"see {LINK_REMOVED} now",
    "HTTPS:\\/\\/Rec.Example\\/a.wav": LINK_REMOVED,
    "https%3A%2F%2Frec%2Fa.wav x": f"{LINK_REMOVED} x",
    "https%253a%252f%252frec": LINK_REMOVED,
    '{"a":"https:\\\\/\\\\/r/x","b":1}': f'{{"a":"{LINK_REMOVED}","b":1}}',
    "<a href='https://a.b/é/x'>t</a>": f"<a href='{LINK_REMOVED}'>t</a>",
    "line https://a.b/c\nnext line": f"line {LINK_REMOVED}\nnext line",
    "s3://bucket/key.wav ok": f"{LINK_REMOVED} ok",
    "data:audio/wav;base64,AAAA b": f"{LINK_REMOVED} b",
    "fi-attachment:abc d": f"{LINK_REMOVED} d",
    # A link whose scheme is spelled so that no rule finds its start.
    "\\u0068ttps\\u003a\\u002f\\u002frec": "",
    '"raw_log": {"x":1}': "",
    '{"rawLog\\":"x"}': "",
    # Ordinary text.
    "time 10:30/11 a:b // c": "time 10:30/11 a:b // c",
    "key: value // comment": "key: value // comment",
    "the raw log is long": "the raw log is long",
    "C:\\dir\\x": "C:\\dir\\x",
    "": "",
}


@pytest.mark.parametrize("text", TEXTS)
def test_text(text):
    assert safe_text(text) == TEXTS[text]


def test_the_rules_have_no_backslash():
    """The two routes of the server read one in a literal differently."""
    for sql in (attributes_sql(), attributes_sql(numbers=True), text_sql("input")):
        assert "\\" not in sql
        # Its regex engine reads a POSIX class as the letters in it.
        assert "[:" not in sql


def test_a_long_text_takes_no_long_time():
    safe_text("a:" + "/" * 200_000 + " " + "a" * 200_000 + ":%25" * 50_000)


def test_a_trees_spans_keep_their_own_attributes_only():
    raw_log = json.dumps({"raw_log": {"recordingUrl": "https://rec.example/zebra.wav"}})
    tree = {
        "roots": [
            {
                "span": {
                    "name": "call",
                    "attributes": {
                        "attributes_extra": raw_log,
                        "raw_log": {"transcript": "zebra"},
                        "recording_url": "zebra",
                        "stereo_recording": "zebra",
                        "fi.attachment.x": "zebra",
                        "org_id": "zebra",
                        "note": "listen at https://rec.example/zebra.wav",
                        "locale": "en",
                        "input": "hello",
                        "retry": 2,
                    },
                },
                "children": [{"span": {"attributes": {"nested": {"rawLog": "zebra", "a": 1}}}}],
            }
        ]
    }
    shown = safe_payload(tree)
    assert "zebra" not in json.dumps(shown)
    root = shown["roots"][0]
    assert root["span"]["attributes"] == {
        "note": f"listen at {LINK_REMOVED}",
        "locale": "en",
        "input": "hello",
        "retry": 2,
    }
    assert root["children"][0]["span"]["attributes"] == {"nested": {"a": 1}}


@pytest.mark.parametrize("mark", [ROOT_MARK, TAGS_MARK])
def test_the_marks_of_the_writers_are_internal(mark):
    assert mark in INTERNAL_ATTRIBUTES
    for name in (mark, mark.upper(), mark.title()):
        assert attribute_sql(name) == "CAST(NULL AS Nullable(String))"
        assert attribute_sql(name, numbers=True) == "CAST(NULL AS Nullable(String))"
        assert safe_payload({"attributes": {name: "1", "tier": "gold"}}) == {"attributes": {"tier": "gold"}}
    for numbers in (False, True):
        assert f"'{mark}'" in attributes_sql(numbers=numbers)
    # Names of a sender's own that only look alike.
    for name in (f"{mark}s", f"my.{mark}", mark.replace(".", "_"), "tags", "is_root"):
        assert f"attributes['{name}']" in attribute_sql(name)


def test_a_clusters_label_does_not_spell_out_a_link():
    words = link_words([{"sample": "failed at https://rec.example/zebra.wav"}])
    assert safe_label("wav / https / failed / zebra", words) == "failed"
    assert safe_label("wav / https", words) == "(links only)"
    assert safe_label("a / b", frozenset()) == "a / b"
