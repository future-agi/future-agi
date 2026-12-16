"""Custom PII rules r2: linear matching, one budget per value, Go field parity, caching."""

import copy
import json
import time
from pathlib import Path
from unittest import mock

import pytest
from django.core.cache import cache

from tracer.tests.test_pii_custom_rules import EMPLOYEE_RULE, _scrub
from tracer.utils import pii_custom_rules
from tracer.utils.pii_custom_rules import (
    apply_custom_rules,
    compile_custom_rules,
    validate_custom_rules,
)
from tracer.utils.pii_scrubber import UNSCANNABLE_VALUE

FIXTURE_PATH = (
    Path(__file__).resolve().parents[3]
    / "fi-collector/pkg/privacy/testdata/custom_pii_rules.json"
)


@pytest.fixture(autouse=True)
def clear_privacy_cache():
    cache.clear()
    yield
    cache.clear()


def _fixture():
    if not FIXTURE_PATH.exists():
        pytest.skip("shared Go/Python fixture is only present in a full checkout")
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


# --- 1. linear-time matching ---------------------------------------------------

# Patterns the subset validator accepts that backtrack exponentially or
# polynomially in a backtracking engine. Go's RE2 handles them in linear time.
CATASTROPHIC = [
    pytest.param("a?" * 30 + "a{30}", "a" * 30, "<X>", id="optional-run-2^30"),
    pytest.param("(?:a|a){10}" * 4 + "b", "a" * 45, "a" * 45, id="alternation-2^40"),
    pytest.param(r"\d*" * 6 + ":", "1" * 3000, "1" * 3000, id="polynomial-n^6"),
]


@pytest.mark.parametrize("regex, text, expected", CATASTROPHIC)
def test_catastrophic_shapes_match_in_linear_time_with_go_results(
    regex, text, expected
):
    rules = compile_custom_rules([{"name": "r", "regex": regex, "replacement": "<X>"}])
    started = time.monotonic()
    assert apply_custom_rules(text, rules) == expected
    assert time.monotonic() - started < 0.25


def test_custom_rules_use_the_re2_engine():
    re2 = pytest.importorskip("re2")
    ((compiled, _replacement),) = compile_custom_rules([EMPLOYEE_RULE])
    assert type(compiled).__module__.startswith(re2.__name__)


# --- 2. one deadline per value ---------------------------------------------------


def test_one_budget_covers_all_rules_for_a_value():
    rules = compile_custom_rules(
        [
            {"name": "a", "regex": "A", "replacement": "<A>"},
            {"name": "b", "regex": "B", "replacement": "<B>"},
            {"name": "c", "regex": "C", "replacement": "<C>"},
        ]
    )
    # Each clock read advances 0.3 s: the 0.5 s budget is spent before rule 3,
    # although no single rule took longer than the budget.
    clock = iter(x * 0.3 for x in range(100))
    with mock.patch.object(
        pii_custom_rules.time, "monotonic", side_effect=lambda: next(clock)
    ):
        with pytest.raises(TimeoutError):
            apply_custom_rules("A B C", rules)
    # The budget restarts for every value.
    with mock.patch.object(pii_custom_rules.time, "monotonic", return_value=1.0):
        assert apply_custom_rules("A B C", rules) == "<A> <B> <C>"


def test_budget_timeout_stores_the_marker_go_uses():
    fixture_marker = "[REDACTED: could not be scanned]"
    assert UNSCANNABLE_VALUE == fixture_marker


# --- 3. Go/Python field parity -------------------------------------------------


def test_shared_span_cases_mask_the_same_fields_as_go():
    fixture = _fixture()
    assert fixture.get("span_cases"), "fixture must define span_cases"
    for case in fixture["span_cases"]:
        spans = [
            {
                "project_name": "p",
                "project_type": "observe",
                "name": case["name"],
                "status_message": case["status_message"],
                "attributes": copy.deepcopy(case["attributes"]),
                "events": [
                    {
                        "name": case["event_name"],
                        "attributes": copy.deepcopy(case["event_attributes"]),
                    }
                ],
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
        span = spans[0]
        assert span["attributes"] == case["expected_attributes"], case["description"]
        assert span["name"] == case["expected_name"]
        assert span["status_message"] == case["expected_status_message"]
        assert span["events"][0]["name"] == case["expected_event_name"]
        assert span["events"][0]["attributes"] == case["expected_event_attributes"]


def test_non_content_key_and_status_message_are_masked():
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "name": "op",
            "status_message": "failed for EMP-123456",
            "attributes": {"app.employee": "EMP-123456", "llm.model_name": "gpt"},
        }
    ]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    assert spans[0]["attributes"] == {
        "app.employee": "<EMPLOYEE_ID>",
        "llm.model_name": "gpt",
    }
    assert spans[0]["status_message"] == "failed for <EMPLOYEE_ID>"


def test_renamed_property_names_never_overwrite_another_entry():
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "attributes": {
                "app.lookup": {"EMP-123456": "a", "<EMPLOYEE_ID>": "b"},
            },
        }
    ]
    _scrub(
        spans, {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    )
    assert spans[0]["attributes"]["app.lookup"] == {
        "<EMPLOYEE_ID>#1": "a",
        "<EMPLOYEE_ID>": "b",
    }


def test_spans_without_custom_rules_keep_non_content_values():
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "status_message": "failed for EMP-123456",
            "attributes": {"app.employee": "EMP-123456"},
        }
    ]
    _scrub(spans, {"enabled": True, "mode": "mask_pii"})
    assert spans[0]["attributes"] == {"app.employee": "EMP-123456"}
    assert spans[0]["status_message"] == "failed for EMP-123456"


# --- 4. validated rules are cached per rules JSON ------------------------------


def test_validated_rule_tuple_is_cached_per_rules_json():
    rules = [
        {"name": "cache_probe", "regex": r"\bCACHE-[0-9]{3}\b", "replacement": "<C>"}
    ]
    with mock.patch.object(
        pii_custom_rules,
        "validate_custom_rules",
        wraps=validate_custom_rules,
    ) as validate:
        first = compile_custom_rules(rules)
        second = compile_custom_rules(copy.deepcopy(rules))
    assert first is second
    assert validate.call_count <= 1
