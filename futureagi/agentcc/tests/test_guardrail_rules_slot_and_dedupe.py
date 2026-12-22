"""Tests for guardrail rule slot resolution beside policy checks and duplicate collapsing."""

from agentcc.services.config_push import _transform_guardrails
from agentcc.views.gateway import (
    _dedupe_guardrail_rows,
    _guardrail_rule_slot,
    canonical_check_name,
)


def test_futureagi_rule_beside_policy_checks_list_stays_in_rules_in_place():
    policy_checks = [
        {
            "name": "pii-detection",
            "enabled": True,
            "action": "block",
            "threshold": 0.8,
            "config": {"provider": "presidio"},
        }
    ]
    existing_rule = {
        "name": "toxicity",
        "enabled": True,
        "action": "warn",
        "threshold": 0.7,
        "config": {"provider": "futureagi", "eval_id": "eval-123"},
    }
    guardrails = {
        "checks": list(policy_checks),
        "rules": [dict(existing_rule)],
    }

    changes = {
        "name": "toxicity",
        "enabled": True,
        "action": "block",
        "threshold": 0.5,
        "config": {"provider": "futureagi", "eval_id": "eval-123"},
    }
    field, rows, index = _guardrail_rule_slot(guardrails, "toxicity", changes)

    assert field == "rules"
    assert rows is guardrails["rules"]
    assert index == 0
    rows[index] = changes
    assert guardrails["checks"] == policy_checks
    assert len(guardrails["rules"]) == 1
    assert guardrails["rules"][0]["action"] == "block"
    assert guardrails["rules"][0]["threshold"] == 0.5


def test_duplicate_rules_of_one_catalog_name_edit_and_push_same_entry():
    guardrails = {
        "rules": [
            {
                "name": "pii-detector",
                "enabled": True,
                "action": "block",
                "threshold": 0.2,
                "config": {"provider": "regex"},
            },
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "warn",
                "threshold": 0.8,
                "config": {"provider": "regex"},
            },
        ]
    }

    edited = {
        "name": "pii-detection",
        "enabled": True,
        "action": "log",
        "threshold": 0.9,
        "config": {"provider": "regex"},
    }
    field, rows, index = _guardrail_rule_slot(guardrails, "pii-detection", edited)
    assert field == "rules"
    assert index == 1
    rows[index] = edited
    guardrails[field] = _dedupe_guardrail_rows(
        rows, canonical_check_name("pii-detection"), index
    )

    assert len(guardrails["rules"]) == 1
    assert guardrails["rules"][0] == edited

    pushed = _transform_guardrails(guardrails)
    assert pushed["checks"]["pii-detection"]["action"] == "log"
    assert pushed["checks"]["pii-detection"]["confidence_threshold"] == 0.9
