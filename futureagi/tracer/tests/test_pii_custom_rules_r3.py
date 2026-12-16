"""Custom PII rules r3: a missing RE2 binding never breaks ingestion, nested
resource attributes are masked, and JSON strings are encoded as Go encodes them."""

import copy
import importlib
import json
import sys
from unittest import mock

import pytest

from tracer.tests.test_pii_custom_rules import (
    EMPLOYEE_RULE,
    _fake_builtin_engines,
    _scrub,
)
from tracer.tests.test_pii_custom_rules_r2 import _fixture

MODULES = (
    "tracer.utils.pii_custom_rules",
    "tracer.utils.pii_scrubber",
    "tracer.utils.trace_ingestion",
)


@pytest.fixture
def without_re2(monkeypatch):
    for name in MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "re2", None)  # `import re2` raises ImportError
    yield
    # monkeypatch restores the real modules; drop the ones loaded without re2
    for name in MODULES:
        sys.modules.pop(name, None)


def test_ingestion_still_imports_when_re2_is_missing(without_re2):
    module = importlib.import_module("tracer.utils.trace_ingestion")
    assert module is not None


def test_custom_rules_are_refused_at_validation_when_re2_is_missing(without_re2):
    rules = importlib.import_module("tracer.utils.pii_custom_rules")
    with pytest.raises(rules.CustomRuleError):
        rules.validate_custom_rules([EMPLOYEE_RULE])
    assert rules.validate_custom_rules([]) == []


def test_custom_rules_reject_the_batch_at_scrub_when_re2_is_missing(without_re2):
    scrubber = importlib.import_module("tracer.utils.pii_scrubber")
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "name": "op",
            "attributes": {"app.employee": "EMP-123456"},
        }
    ]
    analyzer, anonymizer = _fake_builtin_engines(None)
    with (
        mock.patch.object(scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(scrubber, "_analyzer", analyzer),
        mock.patch.object(scrubber, "_anonymizer", anonymizer),
        mock.patch.object(scrubber, "_get_operator_config", return_value={}),
        pytest.raises(scrubber.PIIScrubError),
    ):
        scrubber.scrub_pii_in_span_batch(
            spans,
            {
                ("p", "observe"): {
                    "enabled": True,
                    "mode": "mask_pii",
                    "custom_rules": [EMPLOYEE_RULE],
                }
            },
        )
    assert spans[0]["attributes"] == {"app.employee": "EMP-123456"}


def test_nested_resource_attributes_are_masked_and_routing_keys_kept():
    shared = {
        "deployment.owner": "EMP-123456",
        "fi.project_id": "00000000-0000-0000-0000-000000000001",
        "project_name": "p",
    }
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "name": "op",
            "attributes": {},
            "resource": {"attributes": shared},
        },
        {
            "project_name": "p",
            "project_type": "observe",
            "name": "op",
            "attributes": {},
            "resource": {"attributes": shared},
        },
    ]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    for span in spans:
        attributes = span["resource"]["attributes"]
        assert attributes["deployment.owner"] == "<EMPLOYEE_ID>"
        assert attributes["fi.project_id"] == "00000000-0000-0000-0000-000000000001"
        assert attributes["project_name"] == "p"


def test_the_shared_attribute_dict_is_copied_not_mutated():
    shared = {"deployment.owner": "EMP-123456"}
    original = copy.deepcopy(shared)
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "name": "op",
            "attributes": {},
            "resource": {"attributes": shared},
        }
    ]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    assert shared == original


def test_shared_span_cases_mask_resource_attributes_like_go():
    fixture = _fixture()
    cases = [c for c in fixture["span_cases"] if "resource_attributes" in c]
    assert cases, "fixture needs a span case with resource_attributes"
    for case in cases:
        spans = [
            {
                "project_name": "p",
                "project_type": "observe",
                "name": case["name"],
                "attributes": copy.deepcopy(case["attributes"]),
                "resource": {"attributes": copy.deepcopy(case["resource_attributes"])},
            }
        ]
        _scrub(
            spans,
            {
                "enabled": True,
                "mode": "mask_pii",
                "custom_rules": fixture["span_rules"],
            },
        )
        assert (
            spans[0]["resource"]["attributes"] == case["expected_resource_attributes"]
        )


def test_a_json_string_attribute_is_encoded_like_go_when_nothing_matched():
    compact = '{"a":1,"b":["x", "y"],"c":"é"}'
    spaced = '{ "a": 1, "b": [ "x" ] }'
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "name": "op",
            "attributes": {"app.compact": compact, "app.spaced": spaced},
        }
    ]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    # Go re-marshals every JSON string attribute (compact, sorted keys).
    assert spans[0]["attributes"]["app.compact"] == '{"a":1,"b":["x","y"],"c":"é"}'
    assert spans[0]["attributes"]["app.spaced"] == '{"a":1,"b":["x"]}'


def test_a_changed_json_string_attribute_is_still_masked():
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "name": "op",
            "attributes": {"app.blob": json.dumps({"who": "EMP-123456"})},
        }
    ]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    assert json.loads(spans[0]["attributes"]["app.blob"]) == {"who": "<EMPLOYEE_ID>"}
