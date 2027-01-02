from decimal import Decimal

import pytest

from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.serializers.request_log import AgentccRequestLogSerializer
from agentcc.services.log_ingestion import _compute_cost, ingest_request_logs


def _stub_catalogue_price(monkeypatch, price):
    """Stub catalogue pricing so any re-pricing attempt is recorded."""
    calls = []

    def fake_calculate_total_cost(model, usage, at=None, warn_missing=True):
        calls.append((model, dict(usage)))
        return {"total_cost": price}

    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.model_pricing.get_model_info",
        lambda model: {"mode": "chat"},
    )
    monkeypatch.setattr(
        "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
        fake_calculate_total_cost,
    )
    return calls


@pytest.mark.parametrize("gateway_cost", [0, 0.0])
def test_compute_cost_keeps_org_custom_zero(monkeypatch, gateway_cost):
    calls = _stub_catalogue_price(monkeypatch, 0.42)
    entry = {
        "cost": gateway_cost,
        "metadata": {"cost": "0.000000", "cost_source": "org_custom"},
        "model": "gpt-4o-mini",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
    }

    assert _compute_cost(entry) == 0
    assert calls == []


def test_compute_cost_keeps_org_custom_positive_without_catalogue_lookup(monkeypatch):
    calls = _stub_catalogue_price(monkeypatch, 0.42)
    entry = {
        "cost": 0.0125,
        "metadata": {"cost": "0.012500", "cost_source": "org_custom"},
        "model": "gpt-4o-mini",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
    }

    assert _compute_cost(entry) == 0.0125
    assert calls == []


@pytest.mark.parametrize(
    "bad_cost", [-1, None, "0", True, float("nan"), float("inf"), "Infinity"]
)
def test_compute_cost_reprices_unusable_org_custom_cost(monkeypatch, bad_cost):
    calls = _stub_catalogue_price(monkeypatch, 0.42)
    entry = {
        "cost": bad_cost,
        "metadata": {"cost_source": "org_custom"},
        "model": "gpt-4o-mini",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
    }

    assert _compute_cost(entry) == 0.42
    assert len(calls) == 1


@pytest.mark.parametrize(
    "metadata",
    [{}, {"cost_source": "catalogue"}, {"cost_source": "unpriced"}],
)
def test_compute_cost_still_reprices_non_authoritative_zero(monkeypatch, metadata):
    calls = _stub_catalogue_price(monkeypatch, 0.42)
    entry = {
        "cost": 0,
        "metadata": metadata,
        "model": "gpt-4o-mini",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
    }

    assert _compute_cost(entry) == 0.42
    assert len(calls) == 1


@pytest.mark.django_db
def test_ingest_request_logs_preserves_org_custom_zero_cost(organization):
    AgentccAPIKey.objects.create(
        gateway_key_id="test-key-org-zero",
        name="org-zero-key",
        organization=organization,
    )

    count = ingest_request_logs(
        [
            {
                "request_id": "ingest-org-zero-chat",
                "model": "gpt-4o-mini",
                "resolved_model": "gpt-4o-mini",
                "provider": "openai",
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "total_tokens": 1500,
                "cost": 0,
                "status_code": 200,
                "auth_key_id": "test-key-org-zero",
                "metadata": {
                    "org_id": str(organization.id),
                    "cost": "0.000000",
                    "cost_source": "org_custom",
                },
            }
        ]
    )

    assert count == 1
    row = AgentccRequestLog.no_workspace_objects.get(request_id="ingest-org-zero-chat")
    assert row.cost == Decimal("0")
    assert row.metadata["cost"] == "0.000000"
    assert row.metadata["cost_source"] == "org_custom"

    serialized = AgentccRequestLogSerializer(row).data
    assert serialized["cost"] == "0.000000"
    assert serialized["metadata"]["cost_source"] == "org_custom"
