"""Per-project custom PII masking rules: validation, Go parity, ingestion, cache, API."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.cache import cache

from tracer.serializers.project import ProjectNameUpdateSerializer, ProjectSerializer
from tracer.utils import pii_scrubber
from tracer.utils.pii_custom_rules import (
    MAX_CUSTOM_RULES,
    MAX_PATTERN_LENGTH,
    CustomRuleError,
    apply_custom_rules,
    compile_custom_rules,
    validate_custom_rules,
)
from tracer.utils.pii_scrubber import (
    UNSCANNABLE_VALUE,
    PIIScrubError,
    scrub_pii_in_span_batch,
)
from tracer.utils.pii_settings import _cache_key, get_pii_settings_for_projects

# Shared with the Go collector (fi-collector/pkg/privacy/custom_rules_test.go).
FIXTURE_PATH = (
    Path(__file__).resolve().parents[3]
    / "fi-collector/pkg/privacy/testdata/custom_pii_rules.json"
)
EMPLOYEE_RULE = {
    "name": "employee_id",
    "regex": r"\bEMP-[0-9]{6}\b",
    "replacement": "<EMPLOYEE_ID>",
}


def _fixture():
    if not FIXTURE_PATH.exists():
        pytest.skip("shared Go/Python fixture is only present in a full checkout")
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def clear_privacy_cache():
    cache.clear()
    yield
    cache.clear()


# --- validation --------------------------------------------------------------


def test_shared_fixture_valid_patterns_are_accepted():
    fixture = _fixture()
    validate_custom_rules(fixture["rules"])
    for index, regex in enumerate(fixture["valid_patterns"]):
        validate_custom_rules(
            [{"name": f"r{index}", "regex": regex, "replacement": "<X>"}]
        )


@pytest.mark.parametrize(
    "case",
    _fixture()["invalid_patterns"] if FIXTURE_PATH.exists() else [],
    ids=lambda case: case["reason"],
)
def test_shared_fixture_invalid_patterns_are_rejected(case):
    with pytest.raises(CustomRuleError):
        validate_custom_rules(
            [{"name": "r", "regex": case["regex"], "replacement": "<X>"}]
        )


@pytest.mark.parametrize(
    "regex",
    ["(unclosed", "[a-", "*abc", "a{3,2}", r"(?P<n>a)(?P<n>b)"],
)
def test_bad_regex_is_rejected(regex):
    with pytest.raises(CustomRuleError):
        validate_custom_rules([{"name": "r", "regex": regex, "replacement": "<X>"}])


def test_pattern_length_limit():
    ok = "a" * MAX_PATTERN_LENGTH
    validate_custom_rules([{"name": "r", "regex": ok, "replacement": "<X>"}])
    with pytest.raises(CustomRuleError, match="512"):
        validate_custom_rules([{"name": "r", "regex": ok + "a", "replacement": "<X>"}])


def test_rule_count_limit_and_unique_names():
    rules = [
        {"name": f"rule {i}", "regex": f"x{i}", "replacement": "<X>"}
        for i in range(MAX_CUSTOM_RULES)
    ]
    assert len(validate_custom_rules(rules)) == MAX_CUSTOM_RULES
    with pytest.raises(CustomRuleError):
        validate_custom_rules(
            rules + [{"name": "extra", "regex": "y", "replacement": "<X>"}]
        )
    with pytest.raises(CustomRuleError):
        validate_custom_rules([EMPLOYEE_RULE, {**EMPLOYEE_RULE, "name": "EMPLOYEE_ID"}])


@pytest.mark.parametrize(
    "rule",
    [
        {"regex": "x", "replacement": "<X>"},
        {"name": "", "regex": "x", "replacement": "<X>"},
        {"name": "r", "regex": "", "replacement": "<X>"},
        {"name": "r", "regex": "x", "replacement": ""},
        {"name": "r", "regex": "x", "replacement": "bad\ntoken"},
        {"name": "r", "regex": "x", "replacement": "<X>" * 30},
        {"name": "r", "regex": 5, "replacement": "<X>"},
        {"name": "r", "regex": "x", "replacement": "<X>", "extra": 1},
        "not-a-rule",
    ],
)
def test_malformed_rules_are_rejected(rule):
    with pytest.raises(CustomRuleError):
        validate_custom_rules([rule])


@pytest.mark.parametrize(
    "regex",
    [r"(\w+\s?)*$", r"(?:a*)*", r"(?:a|b){2,50}", r"(?:\d+){2}", r"(?:x+y+)+"],
)
def test_catastrophic_patterns_are_rejected(regex):
    with pytest.raises(CustomRuleError):
        validate_custom_rules([{"name": "r", "regex": regex, "replacement": "<X>"}])


def test_validation_errors_do_not_echo_the_pattern():
    with pytest.raises(CustomRuleError) as excinfo:
        validate_custom_rules(
            [{"name": "r", "regex": "(?=secret-value)", "replacement": "<X>"}]
        )
    assert "secret-value" not in str(excinfo.value)


# --- Go parity ---------------------------------------------------------------


def test_shared_fixture_matches_go_results():
    fixture = _fixture()
    rules = compile_custom_rules(fixture["rules"])
    for case in fixture["cases"]:
        assert apply_custom_rules(case["input"], rules) == case["expected"], case[
            "input"
        ]


# --- Django ingestion path ---------------------------------------------------


def _fake_builtin_engines(text):
    """Stand-in for Presidio: replaces one known email with the built-in token."""
    analyzer = mock.Mock()
    analyzer.analyze.side_effect = lambda text, **kwargs: (
        [object()] if "jo@corp.example" in text else []
    )
    anonymizer = mock.Mock()
    anonymizer.anonymize.side_effect = lambda text, **kwargs: SimpleNamespace(
        text=text.replace("jo@corp.example", "<EMAIL_ADDRESS>")
    )
    return analyzer, anonymizer


def _scrub(spans, setting):
    analyzer, anonymizer = _fake_builtin_engines(None)
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(pii_scrubber, "_analyzer", analyzer),
        mock.patch.object(pii_scrubber, "_anonymizer", anonymizer),
        mock.patch.object(pii_scrubber, "_get_operator_config", return_value={}),
    ):
        scrub_pii_in_span_batch(spans, {("p", "observe"): setting})


def test_ingestion_applies_custom_rules_after_builtin_entities():
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "attributes": {
                "input.value": "mail jo@corp.example about EMP-123456",
                "llm.output_messages": json.dumps(
                    [{"message.content": "EMP-654321 done"}]
                ),
                "llm.model_name": "EMP-111111",
            },
        }
    ]
    _scrub(
        spans,
        {
            "enabled": True,
            "mode": "mask_pii",
            "custom_rules": [
                # After the built-in email detector, the raw address is already gone.
                {
                    "name": "corp_mail",
                    "regex": r"[a-z]+@corp\.example",
                    "replacement": "<CORP_MAIL>",
                },
                EMPLOYEE_RULE,
            ],
        },
    )
    attrs = spans[0]["attributes"]
    assert attrs["input.value"] == "mail <EMAIL_ADDRESS> about <EMPLOYEE_ID>"
    assert json.loads(attrs["llm.output_messages"]) == [
        {"message.content": "<EMPLOYEE_ID> done"}
    ]
    # Structural keys keep the built-in scope: they are never scanned.
    assert attrs["llm.model_name"] == "EMP-111111"


@pytest.mark.parametrize(
    "setting, expected",
    [
        (
            {"enabled": False, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]},
            "EMP-123456",
        ),
        (
            {"enabled": True, "mode": "hide_io", "custom_rules": [EMPLOYEE_RULE]},
            "[hidden]",
        ),
        ({"enabled": True, "mode": "mask_pii"}, "EMP-123456"),
    ],
)
def test_custom_rules_only_apply_in_mask_mode(setting, expected):
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "attributes": {"input.value": "EMP-123456"},
        }
    ]
    _scrub(spans, setting)
    assert spans[0]["attributes"]["input.value"] == expected


def test_unusable_stored_rules_reject_the_batch():
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "attributes": {"input.value": "EMP-123456"},
        }
    ]
    with pytest.raises(PIIScrubError):
        _scrub(
            spans,
            {
                "enabled": True,
                "mode": "mask_pii",
                "custom_rules": [
                    {"name": "bad", "regex": "(?=x)", "replacement": "<X>"}
                ],
            },
        )
    assert spans[0]["attributes"]["input.value"] == "EMP-123456"


def test_rule_timeout_masks_the_value_without_logging_it():
    spans = [
        {
            "project_name": "p",
            "project_type": "observe",
            "attributes": {"input.value": "EMP-123456"},
        }
    ]

    def slow_on_value(text, rules):
        # Property names are scanned too; only the value runs out of budget.
        if text == "EMP-123456":
            raise TimeoutError("regex timed out")
        return apply_custom_rules(text, rules)

    with (
        mock.patch.object(
            pii_scrubber,
            "apply_custom_rules",
            side_effect=slow_on_value,
        ),
        mock.patch.object(pii_scrubber.logger, "warning") as warning,
    ):
        _scrub(
            spans,
            {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]},
        )
    assert spans[0]["attributes"]["input.value"] == UNSCANNABLE_VALUE
    assert "EMP-123456" not in repr(warning.call_args_list)


# --- PII settings cache ------------------------------------------------------


def test_custom_rules_are_cached_with_the_policy_and_refresh_on_invalidation():
    from tracer.utils.pii_settings import invalidate_pii_cache

    project = SimpleNamespace(
        id="id-a",
        metadata={
            "pii_redaction_enabled": True,
            "pii_custom_rules": [EMPLOYEE_RULE],
        },
    )
    with mock.patch("tracer.utils.otel.get_or_create_project", return_value=project):
        result = get_pii_settings_for_projects({"proj"}, "org1", include_modes=True)
    expected = {"enabled": True, "mode": "mask_pii", "custom_rules": [EMPLOYEE_RULE]}
    assert result == {"proj": expected}
    assert cache.get(_cache_key("org1", "id-a", include_modes=True)) == expected
    # The boolean (legacy) representation is unchanged.
    assert cache.get(_cache_key("org1", "id-a")) is None

    invalidate_pii_cache("org1", "id-a")
    assert cache.get(_cache_key("org1", "id-a", include_modes=True)) is None
    project.metadata = {"pii_redaction_enabled": True, "pii_custom_rules": []}
    with mock.patch("tracer.utils.otel.get_or_create_project", return_value=project):
        result = get_pii_settings_for_projects({"proj"}, "org1", include_modes=True)
    assert result == {"proj": {"enabled": True, "mode": "mask_pii"}}
    assert cache.get(_cache_key("org1", "id-a", include_modes=True)) == {
        "enabled": True,
        "mode": "mask_pii",
    }


# --- API / serializers -------------------------------------------------------


def test_update_serializer_validates_custom_rules():
    data = {
        "project_id": "00000000-0000-0000-0000-000000000001",
        "name": "Test project",
        "pii_custom_rules": [EMPLOYEE_RULE],
    }
    serializer = ProjectNameUpdateSerializer(data=data)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["pii_custom_rules"] == [EMPLOYEE_RULE]
    bad = ProjectNameUpdateSerializer(
        data={**data, "pii_custom_rules": [{**EMPLOYEE_RULE, "regex": "(?<=x)y"}]}
    )
    assert not bad.is_valid()
    assert "pii_custom_rules" in bad.errors


@pytest.mark.parametrize(
    "data",
    [
        {"pii_custom_rules": [{"name": "r", "regex": "(a+)+", "replacement": "<X>"}]},
        {
            "metadata": {
                "pii_custom_rules": [
                    {"name": "r", "regex": "a{,3}", "replacement": "<X>"}
                ]
            }
        },
        {"metadata": {"pii_custom_rules": "not-a-list"}},
    ],
)
def test_project_serializer_validates_custom_rules_in_both_update_shapes(data):
    assert not ProjectSerializer(data=data, partial=True).is_valid()


@pytest.mark.django_db
def test_update_api_saves_custom_rules_and_invalidates_cache(auth_client, project):
    project.metadata = {"keep": "test-value", "pii_redaction_enabled": True}
    project.save(update_fields=["metadata"])
    org_id = str(project.organization_id)
    get_pii_settings_for_projects({project.name}, org_id, include_modes=True)
    assert (
        cache.get(_cache_key(org_id, str(project.id), include_modes=True)) is not None
    )

    response = auth_client.post(
        "/tracer/project/update_project_name/",
        {
            "project_id": str(project.id),
            "name": project.name,
            "pii_custom_rules": [EMPLOYEE_RULE],
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    project.refresh_from_db()
    assert project.metadata == {
        "keep": "test-value",
        "pii_redaction_enabled": True,
        "pii_custom_rules": [EMPLOYEE_RULE],
    }
    assert cache.get(_cache_key(org_id, str(project.id), include_modes=True)) is None
    assert get_pii_settings_for_projects(
        {project.name}, org_id, include_modes=True
    ) == {
        project.name: {
            "enabled": True,
            "mode": "mask_pii",
            "custom_rules": [EMPLOYEE_RULE],
        }
    }
    detail = auth_client.get(f"/tracer/project/{project.id}/")
    assert detail.status_code == 200, detail.data
    assert detail.data["result"]["pii_custom_rules"] == [EMPLOYEE_RULE]

    rejected = auth_client.post(
        "/tracer/project/update_project_name/",
        {
            "project_id": str(project.id),
            "name": project.name,
            "pii_custom_rules": [{"name": "r", "regex": "(?=x)", "replacement": "<X>"}],
        },
        format="json",
    )
    assert rejected.status_code == 400
    project.refresh_from_db()
    assert project.metadata["pii_custom_rules"] == [EMPLOYEE_RULE]


@pytest.mark.django_db
def test_project_patch_saves_and_clears_custom_rules(auth_client, project):
    response = auth_client.patch(
        f"/tracer/project/{project.id}/",
        {"pii_custom_rules": [EMPLOYEE_RULE]},
        format="json",
    )
    assert response.status_code == 200, response.data
    project.refresh_from_db()
    assert project.metadata["pii_custom_rules"] == [EMPLOYEE_RULE]
    response = auth_client.patch(
        f"/tracer/project/{project.id}/", {"pii_custom_rules": []}, format="json"
    )
    assert response.status_code == 200, response.data
    project.refresh_from_db()
    assert project.metadata["pii_custom_rules"] == []
