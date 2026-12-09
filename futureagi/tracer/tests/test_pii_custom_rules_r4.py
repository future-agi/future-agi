"""Custom PII rules r4: a missing RE2 binding rejects the batch instead of
storing matched text raw, and JSON-string attributes are re-encoded as Go does."""

import importlib
from unittest import mock

import pytest

from tracer.tests.test_pii_custom_rules import (
    EMPLOYEE_RULE,
    _fake_builtin_engines,
    _scrub,
)
from tracer.tests.test_pii_custom_rules_r3 import MODULES, without_re2  # noqa: F401


def _span(attributes):
    return {
        "project_name": "p",
        "project_type": "observe",
        "name": "op",
        "attributes": attributes,
    }


def _settings(rules):
    return {
        ("p", "observe"): {"enabled": True, "mode": "mask_pii", "custom_rules": rules}
    }


def _scrub_without_re2(scrubber, spans, settings):
    analyzer, anonymizer = _fake_builtin_engines(None)
    with (
        mock.patch.object(scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(scrubber, "_analyzer", analyzer),
        mock.patch.object(scrubber, "_anonymizer", anonymizer),
        mock.patch.object(scrubber, "_get_operator_config", return_value={}),
    ):
        scrubber.scrub_pii_in_span_batch(spans, settings)


def test_a_batch_with_custom_rules_is_rejected_when_re2_is_missing(without_re2):  # noqa: F811
    scrubber = importlib.import_module("tracer.utils.pii_scrubber")
    spans = [_span({"app.employee": "EMP-123456"})]
    with pytest.raises(scrubber.PIIScrubError):
        _scrub_without_re2(scrubber, spans, _settings([EMPLOYEE_RULE]))
    # Nothing was stored raw: the matched text is not left to be saved.
    assert spans[0]["attributes"]["app.employee"] == "EMP-123456"


def test_a_batch_without_custom_rules_still_scrubs_when_re2_is_missing(without_re2):  # noqa: F811
    scrubber = importlib.import_module("tracer.utils.pii_scrubber")
    _scrub_without_re2(scrubber, [_span({"a": "b"})], _settings([]))


def test_a_batch_in_another_mode_is_not_rejected_for_missing_re2(without_re2):  # noqa: F811
    scrubber = importlib.import_module("tracer.utils.pii_scrubber")
    settings = {
        ("p", "observe"): {
            "enabled": True,
            "mode": "hide_io",
            "custom_rules": [EMPLOYEE_RULE],
        }
    }
    _scrub_without_re2(scrubber, [_span({"a": "b"})], settings)


def test_an_unchanged_json_string_is_encoded_like_go():
    spans = [_span({"app.same": '{"b": 1, "a": 2}'})]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    assert spans[0]["attributes"]["app.same"] == '{"a":2,"b":1}'


def test_a_masked_json_string_escapes_html_characters_like_go():
    spans = [_span({"app.blob": '{"who": "EMP-123456", "n": "a&b"}'})]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    assert (
        spans[0]["attributes"]["app.blob"]
        == '{"n":"a\\u0026b","who":"\\u003cEMPLOYEE_ID\\u003e"}'
    )


def test_json_encoding_keeps_non_ascii_and_writes_whole_floats_as_integers():
    spans = [_span({"app.list": '[ "é", 1.0, 2.5 ]'})]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    assert spans[0]["attributes"]["app.list"] == '["é",1,2.5]'
