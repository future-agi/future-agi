"""Linear-time detection of media links in long eval answer texts."""

import time

import pytest

from ee.evals.llm.agent_evaluator.evaluator import _eval_input_media_type


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("https://example.com/a.PNG?x=1", "image"),
        ("prefix https://example.com/a.mp3?x", "audio"),
        ("https://example.com/a.pdf", "pdf"),
        ("https://a.png https://b.mp3", "audio"),
        ("https://a.png?x https://b.mp3", "image"),
        ("https://example.com/a.png trailing", None),
        ("foohttps://example.com/a.png", "image"),
        ("https://.png", None),
        ("http://x/a.wma?y", "audio"),
        ("http://x/a.pdf?download=1", "pdf"),
    ],
)
def test_media_url_type_matches_existing_rules(value, kind):
    assert _eval_input_media_type(value) == kind


def test_long_answer_with_many_http_markers_is_scanned_linearly():
    value = "x " + "http://" * 15_000 + "x"
    start = time.perf_counter()
    assert _eval_input_media_type(value) is None
    assert time.perf_counter() - start < 0.5
