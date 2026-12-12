"""Unit tests for migrated gateway control-plane services and helpers."""

from __future__ import annotations

import pytest

from agentcc.services.budget_periods import (
    changes_existing_budget_period,
    effective_budget_periods,
)
from agentcc.services.guardrail_names import GuardrailNameAmbiguous, unique_check_index
from agentcc.services.provider_key_hint import key_fragment, make_key_hint
from agentcc.services.sandbox_pricing import (
    calculate_compute_cost_usd,
    calculate_egress_cost_usd,
    calculate_storage_cost_usd,
)
from agentcc.services.unreachable_hosts import (
    extract_static_host,
    is_demo_or_placeholder_host,
)
from agentcc.services.webhook_headers import UnsupportedHeaders, header_map


@pytest.mark.unit
def test_budget_periods_detects_period_changes():
    active = {"org_limit": 100.0, "org_period": "monthly"}
    same = {"org_limit": 200.0, "org_period": "monthly"}
    changed = {"org_limit": 100.0, "org_period": "daily"}

    assert effective_budget_periods(active) == {("org", ""): "monthly"}
    assert changes_existing_budget_period(active, same) is False
    assert changes_existing_budget_period(active, changed) is True


@pytest.mark.unit
def test_unique_check_index_detects_duplicates():
    checks = [{"name": "pii"}, {"name": "toxicity"}]
    assert unique_check_index(checks, "pii", repair="Replace array.") == 0
    assert unique_check_index(checks, "missing", repair="Replace array.") is None

    dupes = [{"name": "pii"}, {"name": "pii"}]
    with pytest.raises(GuardrailNameAmbiguous):
        unique_check_index(dupes, "pii", repair="Replace array.")


@pytest.mark.unit
def test_webhook_header_map_normalizes_dicts_and_pairs():
    assert header_map(None) == {}
    assert header_map({"X-Test": "1"}) == {"X-Test": "1"}
    assert header_map([["X-A", "1"], ["X-A", "2"]]) == {"X-A": "2"}
    with pytest.raises(UnsupportedHeaders):
        header_map("invalid-shape")


@pytest.mark.unit
def test_provider_key_hint_masks_secret_material():
    frag = key_fragment("sk-live-example-token-9876543210")
    assert "sk-live-example-token" not in frag
    assert len(frag) < 15
    hint = make_key_hint("sk-live-example-token-9876543210", None, None)
    assert isinstance(hint, dict)
    assert hint.get("fragment") == frag
    assert "added_at" in hint


@pytest.mark.unit
def test_sandbox_pricing_calculations_are_non_negative():
    assert calculate_compute_cost_usd(1.0, 2.0) > 0
    assert calculate_egress_cost_usd(1.5) >= 0
    assert calculate_storage_cost_usd(10.0) >= 0


@pytest.mark.unit
def test_unreachable_hosts_classifies_placeholder_hosts():
    assert extract_static_host("https://api.example.com/v1") == "api.example.com"
    assert (
        is_demo_or_placeholder_host("api.example.com", include_example_domain=True)
        is True
    )
    assert is_demo_or_placeholder_host("demo.acme.io") is True
    assert is_demo_or_placeholder_host("api.stripe.com") is False
