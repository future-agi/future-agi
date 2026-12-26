"""Unit and integration tests for field-by-field merging of colliding guardrail checks."""

from unittest.mock import patch

import pytest

from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.services.config_push import _transform_guardrails
from agentcc.services.guardrail_sync import sync_guardrail_policies


def _merge_configs(canonical_name, configs):
    from agentcc.guardrail_collision_merge import merge_guardrail_configs

    return merge_guardrail_configs(canonical_name, configs)


def _merge_entries(canonical_name, entries, default_action, default_threshold):
    from agentcc.guardrail_collision_merge import merge_colliding_entries

    return merge_colliding_entries(
        canonical_name, entries, default_action, default_threshold
    )


@pytest.mark.unit
def test_alias_table_pii_collision_unites_entities_and_takes_stricter_settings():
    guardrails = {
        "checks": {
            "pii-detection": {
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.9,
                "config": {
                    "entities": ["email"],
                    "max_entities": 3,
                    "remediation": "block",
                },
            },
            "pii-detector": {
                "enabled": True,
                "action": "warn",
                "confidence_threshold": 0.5,
                "config": {
                    "entities": ["ssn", "phone"],
                    "max_entities": 1,
                    "remediation": "redact",
                },
            },
        }
    }
    entry = _transform_guardrails(guardrails)["checks"]["pii-detection"]
    assert entry["enabled"] is True
    assert entry["action"] == "block"
    assert entry["confidence_threshold"] == 0.5
    assert entry["config"]["entities"] == ["email", "ssn", "phone"]
    assert entry["config"]["max_entities"] == 1
    assert entry["config"]["remediation"] == "redact"


@pytest.mark.unit
def test_alias_table_secret_collision_unites_types_and_takes_lower_max_secrets():
    guardrails = {
        "rules": [
            {
                "name": "secret-detection",
                "enabled": True,
                "action": "block",
                "threshold": 0.85,
                "config": {"types": ["aws_access_key"], "max_secrets": 4},
            },
            {
                "name": "secrets-detector",
                "enabled": True,
                "action": "log",
                "threshold": 0.6,
                "config": {
                    "types": ["github_token", "aws_access_key"],
                    "max_secrets": 2,
                },
            },
        ]
    }
    entry = _transform_guardrails(guardrails)["checks"]["secret-detection"]
    assert entry["enabled"] is True
    assert entry["action"] == "block"
    assert entry["confidence_threshold"] == 0.6
    assert entry["config"]["types"] == ["aws_access_key", "github_token"]
    assert entry["config"]["max_secrets"] == 2


@pytest.mark.unit
def test_alias_table_prompt_injection_collision_unites_categories_and_picks_highest_sensitivity():
    guardrails = {
        "checks": {
            "prompt-injection": {
                "enabled": True,
                "action": "block",
                "config": {"categories": ["jailbreak"], "sensitivity": "low"},
            },
            "injection-detector": {
                "enabled": True,
                "action": "warn",
                "config": {"categories": ["role_play"], "sensitivity": "high"},
            },
        }
    }
    entry = _transform_guardrails(guardrails)["checks"]["prompt-injection"]
    assert entry["action"] == "block"
    assert entry["config"]["categories"] == ["jailbreak", "role_play"]
    assert entry["config"]["sensitivity"] == "high"


@pytest.mark.unit
@pytest.mark.parametrize(
    "check_name,field,narrow_val,empty_cfg",
    [
        ("pii-detection", "entities", ["email"], {}),
        ("pii-detection", "entities", ["email"], {"entities": []}),
        ("secret-detection", "types", ["aws_access_key"], {"types": []}),
        ("prompt-injection", "categories", ["jailbreak"], {}),
        (
            "presidio-custom",
            "entities",
            ["PERSON"],
            {"provider": "presidio", "endpoint": "https://p.example", "entities": []},
        ),
        (
            "lakera-custom",
            "categories",
            ["prompt_attack"],
            {"provider": "lakera", "endpoint": "https://l.example"},
        ),
    ],
)
def test_empty_or_absent_all_means_all_wins_on_detect_lists(
    check_name, field, narrow_val, empty_cfg
):
    narrow_cfg = {**empty_cfg, field: narrow_val}
    merged, unmerged = _merge_configs(check_name, [narrow_cfg, empty_cfg])
    assert unmerged == []
    assert merged is not None
    assert field not in merged


@pytest.mark.unit
@pytest.mark.parametrize(
    "first_cfg,second_cfg",
    [
        ({"categories": ["toxicity"]}, {"categories": ["hate_speech"]}),
        ({"categories": ["toxicity"]}, {"categories": []}),
        ({"categories": ["toxicity"]}, {}),
        ({"categories": ["toxicity"]}, {"categories": ["toxicity", "hate_speech"]}),
    ],
)
def test_content_moderation_differing_categories_are_not_merged(first_cfg, second_cfg):
    # The gateway averages over enabled categories, so a union or "empty means
    # all" lowers the score for text matching the narrower entry's category.
    merged, unmerged = _merge_configs("content-moderation", [first_cfg, second_cfg])
    assert merged is None
    assert unmerged == ["categories"]


@pytest.mark.unit
def test_content_moderation_same_categories_still_merge():
    merged, unmerged = _merge_configs(
        "content-moderation",
        [
            {"categories": ["toxicity", "hate_speech"], "category_threshold": 5},
            {"categories": ["hate_speech", "toxicity"]},
        ],
    )
    assert unmerged == []
    assert merged == {
        "categories": ["toxicity", "hate_speech"],
        "category_threshold": 3,
    }

    merged, unmerged = _merge_configs("content-moderation", [{"categories": []}, {}])
    assert unmerged == []
    assert merged == {}


@pytest.mark.unit
def test_push_keeps_blocking_content_moderation_entry_whole():
    # A stored rules list naming content-moderation twice must keep the block
    # entry's narrow categories so its text still scores above the cutoff.
    block_entry = {
        "enabled": True,
        "action": "block",
        "confidence_threshold": 0.5,
        "config": {"categories": ["toxicity"]},
    }
    for other_cfg in ({"categories": ["hate_speech"]}, {"categories": []}):
        other = {
            "enabled": True,
            "action": "warn",
            "confidence_threshold": 0.5,
            "config": other_cfg,
        }
        for entries in ([block_entry, other], [other, block_entry]):
            merged, unmerged = _merge_entries(
                "content-moderation", entries, "block", 0.8
            )
            assert unmerged == ["categories"]
            assert merged["action"] == "block"
            assert merged["confidence_threshold"] == 0.5
            assert merged["config"] == {"categories": ["toxicity"]}


@pytest.mark.unit
def test_push_rules_list_content_moderation_keeps_block_categories():
    for warn_cfg in ({"categories": ["hate_speech"]}, {"categories": []}):
        rules = [
            {
                "name": "content-moderation",
                "enabled": True,
                "action": "block",
                "threshold": 0.5,
                "config": {"categories": ["toxicity"]},
            },
            {
                "name": "content-moderation",
                "enabled": True,
                "action": "warn",
                "threshold": 0.5,
                "config": warn_cfg,
            },
        ]
        for ordered in (rules, list(reversed(rules))):
            entry = _transform_guardrails({"rules": ordered})["checks"][
                "content-moderation"
            ]
            assert entry["action"] == "block"
            assert entry["confidence_threshold"] == 0.5
            assert entry["config"]["categories"] == ["toxicity"]


@pytest.mark.unit
def test_allow_list_intersection_rules():
    # Non-empty beats empty/absent (empty means no restriction).
    merged, unmerged = _merge_configs(
        "language-detection",
        [{"allowed_scripts": []}, {"allowed_scripts": ["Latin", "Cyrillic"]}],
    )
    assert unmerged == []
    assert merged == {"allowed_scripts": ["Latin", "Cyrillic"]}

    # Two non-empty lists keep only their overlap (case-insensitive for scripts).
    merged, unmerged = _merge_configs(
        "language-detection",
        [
            {"allowed_scripts": ["Latin", "Cyrillic"]},
            {"allowed_scripts": ["cyrillic", "Arabic"]},
        ],
    )
    assert unmerged == []
    assert merged == {"allowed_scripts": ["Cyrillic"]}

    # Disjoint non-empty allow lists on gateway checks where [] means "no
    # restriction" (allowed_scripts, allowed_servers, allowed_topics) fall back
    # to the strongest entry's config and report the field as unmerged.
    merged, unmerged = _merge_configs(
        "language-detection",
        [{"allowed_scripts": ["Latin"]}, {"allowed_scripts": ["Arabic"]}],
    )
    assert merged is None
    assert unmerged == ["allowed_scripts"]

    merged, unmerged = _merge_configs(
        "mcpsec",
        [
            {"provider": "mcp_security", "allowed_servers": ["srv-a"]},
            {"provider": "mcp_security", "allowed_servers": ["srv-b"]},
        ],
    )
    assert merged is None
    assert unmerged == ["allowed_servers"]

    # End-to-end collision keeps the strongest entry's non-empty allow list.
    merged_entry, entry_unmerged = _merge_entries(
        "mcpsec",
        [
            {
                "enabled": True,
                "action": "block",
                "config": {"provider": "mcp_security", "allowed_servers": ["srv-a"]},
            },
            {
                "enabled": True,
                "action": "warn",
                "config": {"provider": "mcp_security", "allowed_servers": ["srv-b"]},
            },
        ],
        default_action="block",
        default_threshold=0.5,
    )
    assert entry_unmerged == ["allowed_servers"]
    assert merged_entry["config"]["allowed_servers"] == ["srv-a"]

    # Topic allow lists intersect when overlapping, and fall back when disjoint.
    t_support = {"name": "support", "keywords": ["help"]}
    t_billing = {"name": "billing", "keywords": ["invoice"]}
    merged, unmerged = _merge_configs(
        "topic-restriction",
        [
            {"allowed_topics": [t_support, t_billing]},
            {"allowed_topics": [t_billing]},
        ],
    )
    assert unmerged == []
    assert merged == {"allowed_topics": [t_billing]}

    merged_empty, unmerged_empty = _merge_configs(
        "topic-restriction",
        [{"allowed_topics": [t_support]}, {"allowed_topics": [t_billing]}],
    )
    assert merged_empty is None
    assert unmerged_empty == ["allowed_topics"]

    merged_str_empty, unmerged_str_empty = _merge_configs(
        "topic-restriction",
        [{"allowed_topics": ["support"]}, {"allowed_topics": ["billing"]}],
    )
    assert merged_str_empty is None
    assert unmerged_str_empty == ["allowed_topics"]

    # Toolperm allowlist mode genuinely fails closed on [] in the gateway, so
    # an empty intersection is kept.
    merged_tp, unmerged_tp = _merge_configs(
        "custom-tools",
        [
            {
                "provider": "tool_permission",
                "mode": "allowlist",
                "tools": ["read_docs"],
            },
            {
                "provider": "tool_permission",
                "mode": "allowlist",
                "tools": ["write_docs"],
            },
        ],
    )
    assert unmerged_tp == []
    assert merged_tp == {
        "provider": "tool_permission",
        "mode": "allowlist",
        "tools": [],
    }


@pytest.mark.unit
def test_cutoffs_ordered_settings_and_keyword_dedupe():
    # Input validation: lower non-zero max lengths, higher min_message_length, united patterns.
    merged, unmerged = _merge_configs(
        "input-validation",
        [
            {
                "deny_patterns": ["foo"],
                "require_patterns": ["^hello"],
                "max_message_length": 0,
                "max_total_length": 5000,
                "min_message_length": 5,
            },
            {
                "deny_patterns": ["bar", "foo"],
                "require_patterns": ["world$"],
                "max_message_length": 1000,
                "max_total_length": 2000,
                "min_message_length": 20,
            },
        ],
    )
    assert unmerged == []
    assert merged == {
        "deny_patterns": ["foo", "bar"],
        "require_patterns": ["^hello", "world$"],
        "max_message_length": 1000,
        "max_total_length": 2000,
        "min_message_length": 20,
    }

    # Keyword blocklist: case-insensitive dedupe, whole_word false wins, lower max_matches.
    merged, unmerged = _merge_configs(
        "keyword-blocklist",
        [
            {"words": ["Secret", "Alpha"], "whole_word": True, "max_matches": 5},
            {"words": ["secret", "Beta"], "whole_word": False},
        ],
    )
    assert unmerged == []
    assert merged == {
        "words": ["Secret", "Alpha", "Beta"],
        "whole_word": False,
        "max_matches": 1,  # omitted max_matches defaults to 1 < 5
    }

    # Content moderation: lower category_threshold after default (3).
    merged, unmerged = _merge_configs(
        "content-moderation",
        [{"category_threshold": 5}, {}],
    )
    assert unmerged == []
    assert merged == {"category_threshold": 3}

    # MCPSec: validate_inputs/outputs true wins, positive max_calls_per_request lower wins.
    merged, unmerged = _merge_configs(
        "mcpsec",
        [
            {
                "provider": "mcpsec",
                "blocked_tools": ["shell"],
                "custom_patterns": ["rm -rf"],
                "validate_inputs": False,
                "validate_outputs": False,
                "max_calls_per_request": 20,
            },
            {
                "provider": "mcpsec",
                "blocked_tools": ["exec"],
                "custom_patterns": ["sudo"],
                "validate_inputs": True,
                "validate_outputs": True,
                "max_calls_per_request": 4,
            },
        ],
    )
    assert unmerged == []
    assert merged == {
        "provider": "mcpsec",
        "blocked_tools": ["shell", "exec"],
        "custom_patterns": ["rm -rf", "sudo"],
        "validate_inputs": True,
        "validate_outputs": True,
        "max_calls_per_request": 4,
    }

    # Toolperm: apply_to becomes "both" when differing; same mode unites denylist tools.
    merged, unmerged = _merge_configs(
        "toolperm",
        [
            {
                "provider": "toolperm",
                "mode": "denylist",
                "apply_to": "request",
                "tools": ["a"],
            },
            {
                "provider": "toolperm",
                "mode": "denylist",
                "apply_to": "response",
                "tools": ["b"],
            },
        ],
    )
    assert unmerged == []
    assert merged == {
        "provider": "toolperm",
        "mode": "denylist",
        "apply_to": "both",
        "tools": ["a", "b"],
    }

    # Toolperm: canonical provider strings ("tool_permissions", "tool_permission")
    # merge apply_to and tools; mcp_security merges blocked_tools/max_calls.
    merged, unmerged = _merge_configs(
        "custom-tool-check",
        [
            {
                "provider": "tool_permissions",
                "mode": "denylist",
                "apply_to": "request",
                "tools": ["a"],
            },
            {
                "provider": "tool_permissions",
                "mode": "denylist",
                "apply_to": "response",
                "tools": ["b"],
            },
        ],
    )
    assert unmerged == []
    assert merged == {
        "provider": "tool_permissions",
        "mode": "denylist",
        "apply_to": "both",
        "tools": ["a", "b"],
    }

    merged_mcp, unmerged_mcp = _merge_configs(
        "custom-mcp-check",
        [
            {
                "provider": "mcp_security",
                "blocked_tools": ["shell"],
                "max_calls_per_request": 6,
            },
            {
                "provider": "mcp_security",
                "blocked_tools": ["eval"],
                "max_calls_per_request": 3,
            },
        ],
    )
    assert unmerged_mcp == []
    assert merged_mcp == {
        "provider": "mcp_security",
        "blocked_tools": ["shell", "eval"],
        "max_calls_per_request": 3,
    }

    # External Enkrypt: omitted/empty checks expand to gateway defaults
    # ("toxicity", "injection_attack") before unioning.
    merged_enk, unmerged_enk = _merge_configs(
        "custom-enkrypt",
        [
            {"provider": "enkrypt", "api_key": "k"},
            {"provider": "enkrypt", "api_key": "k", "checks": ["pii"]},
        ],
    )
    assert unmerged_enk == []
    assert merged_enk == {
        "provider": "enkrypt",
        "api_key": "k",
        "checks": ["toxicity", "injection_attack", "pii"],
    }

    # External Zscaler: omitted/empty dlp_profiles runs tenant default profiles
    # (empty wins over subset).
    merged_zs, unmerged_zs = _merge_configs(
        "custom-zscaler",
        [
            {"provider": "zscaler", "api_key": "k", "dlp_profiles": ["p1"]},
            {"provider": "zscaler", "api_key": "k", "dlp_profiles": []},
        ],
    )
    assert unmerged_zs == []
    assert merged_zs == {
        "provider": "zscaler",
        "api_key": "k",
    }
    assert "dlp_profiles" not in merged_zs

    # FutureAGI: eval_ids united and eval_id set to first when identity matches.
    merged, unmerged = _merge_configs(
        "futureagi-eval",
        [
            {"eval_ids": ["10", "20"]},
            {"provider": "futureagi", "eval_id": "30"},
        ],
    )
    assert unmerged == []
    assert merged is not None
    assert merged["eval_ids"] == ["10", "20", "30"]
    assert merged["eval_id"] == "10"


@pytest.mark.unit
def test_undefined_or_identity_field_diff_falls_back_to_strongest_and_reports_fields():
    # PII remediation mask vs hash has no defined stricter value.
    guardrails_pii = {
        "checks": {
            "pii-detection": {
                "enabled": True,
                "action": "block",
                "config": {"entities": ["email"], "remediation": "mask"},
            },
            "pii-detector": {
                "enabled": True,
                "action": "warn",
                "config": {"entities": ["ssn"], "remediation": "hash"},
            },
        }
    }
    entry = _transform_guardrails(guardrails_pii)["checks"]["pii-detection"]
    assert entry["action"] == "block"
    assert entry["config"] == {"entities": ["email"], "remediation": "mask"}

    # Content-moderation weights differ -> keep strongest config unchanged.
    merged, unmerged = _merge_configs(
        "content-moderation",
        [
            {"categories": ["violence"], "weights": {"violence": 2.0}},
            {"categories": ["violence"], "weights": {"violence": 1.0}},
        ],
    )
    assert merged is None
    assert unmerged == ["weights"]

    # Webhook identity/credentials differ -> never mix one entry's credentials with another URL.
    merged_wh, unmerged_wh = _merge_configs(
        "webhook",
        [
            {
                "provider": "webhook",
                "url": "https://a.example/hook",
                "headers": {"X-Key": "a"},
            },
            {
                "provider": "webhook",
                "url": "https://b.example/hook",
                "headers": {"X-Key": "b"},
            },
        ],
    )
    assert merged_wh is None
    assert unmerged_wh == ["headers", "url"]


@pytest.mark.unit
def test_map_shape_missing_cutoff_prefers_explicit_cutoff():
    # In checks-map shape, an omitted confidence_threshold on a static engine
    # rule keeps the engine's own cutoff rather than 0, so an explicit cutoff
    # beats a missing one both for tie-breaking and in the merged entry.
    guardrails = {
        "checks": {
            "pii-detection": {
                "enabled": True,
                "action": "block",
                "config": {"entities": ["email"], "remediation": "mask"},
            },
            "pii-detector": {
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.4,
                "config": {"entities": ["ssn"], "remediation": "hash"},
            },
        }
    }
    entry = _transform_guardrails(guardrails)["checks"]["pii-detection"]
    assert entry["confidence_threshold"] == 0.4
    assert entry["config"] == {"entities": ["ssn"], "remediation": "hash"}


@pytest.mark.integration
@pytest.mark.api
def test_active_config_conflicts_report_differing_undefined_fields(auth_client, user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={
            "checks": {
                "pii-detection": {
                    "enabled": True,
                    "action": "block",
                    "config": {"entities": ["email"], "remediation": "mask"},
                },
                "pii-detector": {
                    "enabled": True,
                    "action": "warn",
                    "config": {"entities": ["ssn"], "remediation": "hash"},
                },
            }
        },
    )
    result = auth_client.get("/agentcc/org-configs/active/").json()["result"]
    assert len(result["guardrail_conflicts"]) == 1
    conflict = result["guardrail_conflicts"][0]
    assert conflict["section"] == "checks"
    assert set(conflict["keys"]) == {"pii-detection", "pii-detector"}
    assert conflict["fields"] == ["remediation"]


@pytest.mark.integration
def test_sync_global_policy_with_stored_duplicate_checks_merges_field_by_field(user):
    # A pre-existing global policy storing the same check twice (or alias +
    # catalog name) merges field by field during sync instead of letting the
    # later weaker entry overwrite the earlier stricter entry.
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={},
    )
    AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="legacy-dup-global",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        is_active=True,
        checks=[
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "block",
                "threshold": 0.9,
                "config": {"entities": ["email"], "max_entities": 3},
            },
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "warn",
                "threshold": 0.4,
                "config": {"entities": ["ssn"], "max_entities": 1},
            },
        ],
    )
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        sync_guardrail_policies(user.organization, user=user, push=False)

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    checks = active.guardrails["checks"]
    assert len(checks) == 1
    entry = checks[0]
    assert entry["name"] == "pii-detection"
    assert entry["enabled"] is True
    assert entry["action"] == "block"
    assert entry["threshold"] == 0.4
    assert entry["config"]["entities"] == ["email", "ssn"]
    assert entry["config"]["max_entities"] == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    "first,second,found",
    [
        ({"international_formats": True}, {}, True),
        ({"international_formats": True, "entities": ["phone"]}, {}, True),
        ({"international_formats": True, "entities": ["iban"]}, {}, True),
        # It looks for neither, so it says nothing about how to find them.
        ({"international_formats": True, "entities": ["email"]}, {}, False),
        ({"international_formats": False}, {}, False),
        ({}, {}, False),
    ],
)
def test_two_pii_rules_find_the_formats_that_one_of_them_finds(first, second, found):
    for configs in ([first, second], [second, first]):
        merged, unmerged = _merge_configs("pii-detection", configs)
        assert unmerged == []
        assert ("international_formats" in (merged or {})) is found


@pytest.mark.unit
@pytest.mark.parametrize(
    "entities", [5, "phone", {"phone": 1}, [["phone"]], ["phone", 5]]
)
def test_types_that_are_no_list_of_texts_do_not_stop_the_merge(entities):
    first = {"international_formats": True, "entities": entities}
    for configs in ([first, {}], [{}, first]):
        merged, _ = _merge_configs("pii-detection", configs)
        assert "international_formats" not in (merged or {})
