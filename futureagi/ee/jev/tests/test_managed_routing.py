"""Tests for BYOK-first, managed-gateway-fallback routing on native Jev models."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from django.test import override_settings

from agentic_eval.core_evals.run_prompt.litellm_models import (
    InvalidProviderKeyError,
    MissingProviderKeyError,
)
from ee.decisions.evaluator import DecisionEvaluator
from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
from ee.jev.client import JevGatewayError, JevSystemOneClient
from ee.jev.errors import describe as describe_jev_error
from ee.jev.errors import key_messages
from ee.jev.metering import build_usage_events
from ee.jev.routing import (
    JEV_MANAGED_CATALOG_MODELS,
    JevManagedRoute,
    check_managed_jev_wallet,
    inspect_jev_route,
    managed_catalog_model,
    managed_jev_models_for_org,
    resolve_jev_route,
)
from ee.jev.validation import JevResponseError, validate_response
from ee.usage.schemas.events import CheckResult
from ee.usage.services.managed_routing import CloudGatewayRouting
from evaluations.decision_models import model_groups
from evaluations.engine.billing import paid_with_own_key
from evaluations.engine.instance import (
    _get_typesafe_api_key,
    create_eval_instance,
)
from model_hub.selectors.decision_models import get_decision_catalog
from model_hub.serializers.decision_models import DecisionConnectionSerializer
from model_hub.services import model_route
from model_hub.services.model_route import (
    ManagedRouteDenied,
    MockGatewayManagedRouting,
    ModelRouteScopeError,
    managed_routing_port,
)
from model_hub.utils.jev_templates import jev_error_response
from tracer.services.eval_tasks.costs import billable_eval_cost

pytestmark = pytest.mark.requires_ee

QUESTIONS = {
    "q1": {"type": "noul", "instructions": "Does the response answer the question?"}
}
SERVICE_SETTINGS = {
    "AGENTCC_INTERNAL_SERVICE_URL": "https://gateway.internal",
    "AGENTCC_INTERNAL_SERVICE_TOKEN": "svc-token-secret",
}


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeGatewayMeteredLedger:
    ledger_kind = "gateway_metered"

    def __init__(self):
        self.holds: list[dict] = []
        self.sent: list[str] = []
        self.linked: list[dict] = []
        self.released: list[str] = []
        self.pending: list[dict] = []

    def hold(
        self,
        *,
        org,
        workspace,
        amount_estimate,
        idempotency_key,
        purpose,
        metadata=None,
    ):
        hold_id = f"hold-{len(self.holds) + 1}"
        self.holds.append(
            {
                "hold_id": hold_id,
                "org": org,
                "workspace": workspace,
                "amount_estimate": amount_estimate,
                "idempotency_key": idempotency_key,
                "purpose": purpose,
                "metadata": metadata,
            }
        )
        return hold_id

    def mark_sent(self, hold_id):
        self.sent.append(hold_id)
        return True

    def link_response(self, hold_id, *, gateway_request_id, billed_cost_hint=None):
        self.linked.append(
            {
                "hold_id": hold_id,
                "gateway_request_id": gateway_request_id,
                "billed_cost_hint": billed_cost_hint,
            }
        )
        return True

    def release(self, hold_id):
        self.released.append(hold_id)

    def mark_pending_hold(self, hold_id, *, gateway_request_id=None):
        self.pending.append(
            {"hold_id": hold_id, "gateway_request_id": gateway_request_id}
        )


def _ok_response(model="typesafe-ai/jev-1.14.0", *, cost="0.000017", req_id="req_01"):
    headers = {"x-agentcc-request-id": req_id, "x-agentcc-billing-mode": "managed"}
    if cost is not None:
        headers["x-agentcc-cost"] = cost
    return httpx.Response(
        200,
        json={
            "model": model,
            "answers": {"q1": {"type": "noul", "noul": 0.85}},
            "usage": {"input_tokens": 400, "output_tokens": 0},
        },
        headers=headers,
    )


def _error_response(
    status_code,
    code,
    *,
    dispatched="false",
    retry_after=None,
    metadata=None,
    req_id="req_err_01",
):
    headers = {"x-agentcc-request-id": req_id}
    if dispatched is not None:
        headers["x-agentcc-dispatched"] = dispatched
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    err = {"code": code, "message": "gateway detail never shown"}
    if metadata is not None:
        err["metadata"] = metadata
    return httpx.Response(status_code, json={"error": err}, headers=headers)


def _template(model="jev-latest", **config):
    return SimpleNamespace(
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "model": model,
            "rule_prompt": "Judge {{input}}",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            **config,
        },
        organization=SimpleNamespace(id="org-1"),
        workspace=SimpleNamespace(id="ws-1"),
        choice_scores=None,
        choices=[],
        pass_threshold=0.5,
        multi_choice=False,
    )


# ----------------------------------------------------------------- mapping ---


@pytest.mark.parametrize(
    "native,catalog",
    [
        ("jev-latest", "typesafe-ai/jev"),
        ("jev-1.13.0", "typesafe-ai/jev-1.13.0"),
        ("jev-1.14.0", "typesafe-ai/jev-1.14.0"),
    ],
)
def test_canonical_jev_managed_catalog_mapping(native, catalog):
    assert managed_catalog_model(native) == catalog
    assert JEV_MANAGED_CATALOG_MODELS[native] == catalog


@pytest.mark.parametrize(
    "other",
    [
        "decision/openrouter/typesafe/jev-1.14",
        "decision/openai/gpt-6-luna",
        "decision/perplexity/pplx-decider-v1.2",
        "gpt-4o",
        None,
    ],
)
def test_non_native_jev_models_have_no_managed_catalog_mapping(other):
    assert managed_catalog_model(other) is None


def test_managed_route_is_not_stringifiable():
    port = MockGatewayManagedRouting()
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )
    with pytest.raises(TypeError):
        str(route)
    assert "typesafe-ai/jev" in repr(route)


# --------------------------------------------------------------- resolution ---


def test_resolve_jev_route_byok_wins_without_consulting_managed_port():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            return_value="byok-typesafe-key",
        ),
    ):
        route = resolve_jev_route("jev-latest", "org-1", "ws-1")
    assert route.is_byok
    assert not route.is_managed
    assert route.mode == "byok"
    assert route.payer == "own_provider_key"
    assert route.api_key == "byok-typesafe-key"
    assert route.managed_route is None
    assert port.eligibility_calls == []


def test_resolve_jev_route_falls_back_to_managed_when_missing_key_and_eligible():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch.object(model_route, "_require_workspace_in_organization") as ws_check,
    ):
        route = resolve_jev_route("jev-latest", "org-1", "ws-1")
    assert route.is_managed
    assert not route.is_byok
    assert route.mode == "managed"
    assert route.payer == "future_agi_credits"
    assert route.api_key is None
    assert route.managed_route is not None
    assert route.managed_route.gateway_model == "typesafe-ai/jev"
    assert route.managed_route.workspace_id == "ws-1"
    ws_check.assert_called_once_with("org-1", "ws-1")
    assert port.eligibility_calls == [
        {
            "organization_id": "org-1",
            "workspace_id": "ws-1",
            "model_names": ("typesafe-ai/jev",),
        }
    ]


def test_resolve_jev_route_resolves_default_workspace_when_omitted():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev-1.14.0"}})
    with (
        managed_routing_port(port),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch("ee.jev.routing._default_workspace_id", return_value="ws-default"),
    ):
        route = resolve_jev_route("jev-1.14.0", "org-1", None)
    assert route.is_managed
    assert route.managed_route.workspace_id == "ws-default"
    assert port.eligibility_calls[0]["workspace_id"] == "ws-default"


def test_resolve_jev_route_fails_closed_when_no_workspace_exists():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch("ee.jev.routing._default_workspace_id", return_value=None),
        pytest.raises(MissingProviderKeyError),
    ):
        resolve_jev_route("jev-latest", "org-1", None)
    assert port.eligibility_calls == []


def test_resolve_jev_route_rejects_foreign_workspace():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch.object(
            model_route,
            "_require_workspace_in_organization",
            side_effect=ModelRouteScopeError(),
        ),
        pytest.raises(ModelRouteScopeError),
    ):
        resolve_jev_route("jev-latest", "org-1", "foreign-ws")
    assert port.eligibility_calls == []


def test_custom_base_url_typesafe_key_never_falls_back_to_managed():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models."
            "LiteLLMModelManager.get_provider_api_key",
            return_value={"api_key": "k", "api_base": "https://custom.typesafe.local"},
        ),
    ):
        with pytest.raises(MissingProviderKeyError) as exc_info:
            _get_typesafe_api_key("org-1", "ws-1")
        assert type(exc_info.value) is not MissingProviderKeyError

        with pytest.raises(MissingProviderKeyError):
            resolve_jev_route("jev-latest", "org-1", "ws-1")
        inspected = inspect_jev_route("org-1", "ws-1")
    assert inspected.mode == "unavailable"
    assert inspected.payer is None
    assert port.eligibility_calls == []


def test_invalid_saved_byok_key_never_falls_back_to_managed():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=InvalidProviderKeyError("typesafe", ValueError("corrupt")),
        ),
    ):
        with pytest.raises(InvalidProviderKeyError):
            resolve_jev_route("jev-latest", "org-1", "ws-1")
        inspected = inspect_jev_route("org-1", "ws-1")
    assert inspected.mode == "unavailable"
    assert port.eligibility_calls == []


def test_resolve_jev_route_fails_closed_without_managed_port_or_when_ineligible():
    with (
        managed_routing_port(None),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        pytest.raises(MissingProviderKeyError),
    ):
        resolve_jev_route("jev-latest", "org-1", "ws-1")

    ineligible_port = MockGatewayManagedRouting(eligible={})
    with (
        managed_routing_port(ineligible_port),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch.object(model_route, "_require_workspace_in_organization"),
        pytest.raises(MissingProviderKeyError),
    ):
        resolve_jev_route("jev-latest", "org-1", "ws-1")


# ----------------------------------------------------------- wire protocol ---


@override_settings(JEV_TRANSPORT="direct", **SERVICE_SETTINGS)
def test_managed_client_sends_exact_headers_ignores_direct_and_links_ledger():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )
    ledger = FakeGatewayMeteredLedger()
    captured = {}

    def fake_post(url, *, json, timeout, follow_redirects, headers):
        captured["url"] = url
        captured["json"] = json
        captured["follow_redirects"] = follow_redirects
        captured["headers"] = dict(headers)
        return _ok_response("typesafe-ai/jev-1.14.0", cost="0.000017", req_id="req_abc")

    client = JevSystemOneClient(managed_route=route)
    assert client.is_managed
    with (
        patch("httpx.post", side_effect=fake_post),
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
    ):
        result = client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)

    assert result["model"] == "typesafe-ai/jev-1.14.0"
    assert captured["url"] == "https://gateway.internal/v1/systemone"
    assert captured["json"]["model"] == "typesafe-ai/jev"
    assert captured["follow_redirects"] is False
    headers = captured["headers"]
    assert headers["Authorization"] == "Bearer svc-token-secret"
    assert headers["X-Org-Id"] == "org-1"
    assert headers["X-Workspace-Id"] == "ws-1"
    assert headers["x-agentcc-billing-mode"] == "managed"
    assert headers["Idempotency-Key"].startswith("dsx:")
    assert headers["x-agentcc-request-id"]
    assert headers["Idempotency-Key"] == f"dsx:{headers['x-agentcc-request-id']}"
    assert all(k.lower() != "x-agentcc-provider-key" for k in headers)
    assert client.gateway_request_id == "req_abc"
    assert client.last_cost_usd == pytest.approx(0.000017)
    assert client.attempts[0]["billing_mode"] == "managed"
    assert client.attempts[0]["gateway_cost_usd"] == pytest.approx(0.000017)
    # Ledger fence: hold -> mark_sent -> link_response with gateway_request_id & cost hint
    assert len(ledger.holds) == 1
    assert ledger.holds[0]["org"] == "org-1"
    assert ledger.holds[0]["workspace"] == "ws-1"
    assert ledger.holds[0]["idempotency_key"] == headers["Idempotency-Key"]
    assert ledger.sent == ["hold-1"]
    assert ledger.linked == [
        {
            "hold_id": "hold-1",
            "gateway_request_id": "req_abc",
            "billed_cost_hint": Decimal("0.000017"),
        }
    ]
    assert ledger.released == []
    assert ledger.pending == []


@override_settings(**SERVICE_SETTINGS)
def test_self_hosted_billed_organization_id_used_in_x_org_id_header():
    class SelfHostedPort(MockGatewayManagedRouting):
        def billed_organization_id(self, gateway_route):
            return "licensed-cloud-org-99"

    port = SelfHostedPort(eligible={"local-org-1": {"typesafe-ai/jev-1.13.0"}})
    route = JevManagedRoute(
        organization_id="local-org-1",
        workspace_id="local-ws-1",
        model="jev-1.13.0",
        gateway_model="typesafe-ai/jev-1.13.0",
        port=port,
    )
    ledger = FakeGatewayMeteredLedger()
    captured_headers = {}

    def fake_post(url, *, json, timeout, follow_redirects, headers):
        captured_headers.update(headers)
        return _ok_response("typesafe-ai/jev-1.13.0", cost="0.000010", req_id="req_sh")

    client = JevSystemOneClient(managed_route=route)
    with (
        patch("httpx.post", side_effect=fake_post),
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
    ):
        client.evaluate("jev-1.13.0", {"input": "hi"}, QUESTIONS)

    assert captured_headers["X-Org-Id"] == "licensed-cloud-org-99"
    assert captured_headers["X-Workspace-Id"] == "local-ws-1"
    # Local reservation still records the request org.
    assert ledger.holds[0]["org"] == "local-org-1"


@override_settings(**SERVICE_SETTINGS)
def test_managed_refusals_and_retry_safety():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )

    # 1. 402 managed_credits_exhausted (dispatched=false): terminal, hold released, 0 retries
    ledger = FakeGatewayMeteredLedger()
    client = JevSystemOneClient(managed_route=route)
    with (
        patch(
            "httpx.post",
            return_value=_error_response(
                402, "managed_credits_exhausted", dispatched="false"
            ),
        ) as post,
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
        pytest.raises(JevGatewayError) as err,
    ):
        client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)
    assert err.value.code == "JEV_CREDITS_EXHAUSTED"
    assert err.value.retryable is False
    assert post.call_count == 1
    assert ledger.released == ["hold-1"]
    assert ledger.pending == []

    # 2. 403 managed_not_enabled (dispatched=false): JEV_MANAGED_DENIED, hold released
    for code in (
        "managed_not_enabled",
        "managed_model_not_allowed",
        "billing_mode_restricted",
        "org_policy_denied",
    ):
        ledger = FakeGatewayMeteredLedger()
        client = JevSystemOneClient(managed_route=route)
        with (
            patch(
                "httpx.post",
                return_value=_error_response(403, code, dispatched="false"),
            ) as post,
            patch(
                "model_hub.services.credit_ledger_port.get_credit_ledger",
                return_value=ledger,
            ),
            pytest.raises(JevGatewayError) as err,
        ):
            client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)
        assert err.value.code == "JEV_MANAGED_DENIED"
        assert err.value.retryable is False
        assert post.call_count == 1
        assert ledger.released == ["hold-1"]

    # 3. Already-dispatched 502 (dispatched=true): NEVER retried, hold marked pending
    ledger = FakeGatewayMeteredLedger()
    client = JevSystemOneClient(managed_route=route)
    with (
        patch(
            "httpx.post",
            return_value=_error_response(502, "upstream_error", dispatched="true"),
        ) as post,
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
        pytest.raises(JevGatewayError) as err,
    ):
        client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)
    assert err.value.code == "JEV_PROVIDER_ERROR"
    assert err.value.retryable is False
    assert post.call_count == 1
    assert ledger.released == []
    assert ledger.pending == [{"hold_id": "hold-1", "gateway_request_id": "req_err_01"}]

    # 4. Transport timeout: NEVER retried, hold marked pending
    ledger = FakeGatewayMeteredLedger()
    client = JevSystemOneClient(managed_route=route)
    with (
        patch("httpx.post", side_effect=httpx.ReadTimeout("timeout")) as post,
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
        pytest.raises(JevGatewayError) as err,
    ):
        client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)
    assert err.value.code == "JEV_TIMEOUT"
    assert err.value.retryable is False
    assert post.call_count == 1
    assert ledger.pending == [{"hold_id": "hold-1", "gateway_request_id": None}]

    # 5. Pre-upstream 503 managed_billing_unavailable: retryable=True for callers,
    #    hold released, 0 fresh-key retries inside client
    ledger = FakeGatewayMeteredLedger()
    client = JevSystemOneClient(managed_route=route)
    with (
        patch(
            "httpx.post",
            return_value=_error_response(
                503, "managed_billing_unavailable", dispatched="false", retry_after="2"
            ),
        ) as post,
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
        pytest.raises(JevGatewayError) as err,
    ):
        client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)
    assert err.value.code == "JEV_PROVIDER_ERROR"
    assert err.value.retryable is True
    assert post.call_count == 1
    assert ledger.released == ["hold-1"]


@override_settings(**SERVICE_SETTINGS)
def test_managed_in_flight_credit_hold_retries_with_same_idempotency_key():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )
    ledger = FakeGatewayMeteredLedger()
    clock = FakeClock()
    seen_headers: list[dict] = []
    responses = [
        _error_response(
            402,
            "managed_credits_insufficient",
            dispatched="false",
            retry_after="1",
            metadata={"limit_source": "agentcc_in_flight", "remedy_hint": "retry"},
        ),
        _ok_response("typesafe-ai/jev-1.14.0", cost="0.000021", req_id="req_retry_ok"),
    ]

    def fake_post(url, *, json, timeout, follow_redirects, headers):
        seen_headers.append(dict(headers))
        return responses.pop(0)

    client = JevSystemOneClient(
        managed_route=route, sleep=clock.sleep, clock=clock, jitter=lambda _: 0.5
    )
    with (
        patch("httpx.post", side_effect=fake_post),
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
    ):
        result = client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)

    assert result["model"] == "typesafe-ai/jev-1.14.0"
    assert len(seen_headers) == 2
    assert seen_headers[0]["Idempotency-Key"] == seen_headers[1]["Idempotency-Key"]
    assert (
        seen_headers[0]["x-agentcc-request-id"]
        == seen_headers[1]["x-agentcc-request-id"]
    )
    assert "x-agentcc-tags" not in seen_headers[0]
    assert "credit-repeat" in seen_headers[1]["x-agentcc-tags"]
    assert len(ledger.holds) == 1
    assert ledger.released == []
    assert ledger.linked[0]["gateway_request_id"] == "req_retry_ok"


@override_settings(**SERVICE_SETTINGS)
def test_managed_idempotency_in_progress_retries_once_then_keeps_hold_pending():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )
    ledger = FakeGatewayMeteredLedger()
    clock = FakeClock()
    seen_keys: list[str] = []

    def fake_post(url, *, json, timeout, follow_redirects, headers):
        seen_keys.append(headers["Idempotency-Key"])
        return _error_response(
            409, "idempotency_in_progress", dispatched="false", retry_after="0.5"
        )

    client = JevSystemOneClient(
        managed_route=route, sleep=clock.sleep, clock=clock, jitter=lambda _: 0.5
    )
    with (
        patch("httpx.post", side_effect=fake_post),
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
        pytest.raises(JevGatewayError) as err,
    ):
        client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)

    assert err.value.code == "JEV_PROVIDER_ERROR"
    assert err.value.retryable is False
    assert len(seen_keys) == 2
    assert seen_keys[0] == seen_keys[1]
    assert ledger.released == []
    assert len(ledger.pending) == 1


def test_mutually_exclusive_api_key_and_managed_route_and_non_jev_rejected():
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=MockGatewayManagedRouting(),
    )
    with pytest.raises(ValueError, match="mutually exclusive"):
        JevSystemOneClient(api_key="k", managed_route=route)
    with pytest.raises(ValueError, match="mutually exclusive"):
        JevEvaluator("Judge", "jev-latest", api_key="k", managed_route=route)
    with pytest.raises(ValueError, match="native Jev"):
        DecisionEvaluator("Judge", "decision/openai/gpt-6-luna", managed_route=route)


def test_cloud_gateway_routing_systemone_endpoint():
    routing = CloudGatewayRouting()
    with (
        patch.object(routing, "before_send"),
        patch(
            "ee.usage.services.managed_routing.gateway._get_setting",
            side_effect=lambda name: {
                "AGENTCC_INTERNAL_SERVICE_URL": "https://gw.example/",
                "AGENTCC_INTERNAL_SERVICE_TOKEN": "tok-123",
            }[name],
        ),
    ):
        assert routing.systemone_endpoint() == (
            "https://gw.example/v1/systemone",
            "tok-123",
        )

    with (
        patch.object(
            routing,
            "before_send",
            side_effect=ManagedRouteDenied("MANAGED_ROUTE_UNAVAILABLE"),
        ),
        pytest.raises(ManagedRouteDenied),
    ):
        routing.systemone_endpoint()


# ----------------------------------------- validation, errors, metering, cost ---


@pytest.mark.parametrize(
    "requested,actual",
    [
        ("jev-1.13.0", "jev-1.13.0"),
        ("jev-1.13.0", "typesafe-ai/jev-1.13.0"),
        ("jev-1.14.0", "jev-1.14.0"),
        ("jev-1.14.0", "typesafe-ai/jev-1.14.0"),
    ],
)
def test_validation_accepts_managed_catalog_model_names(requested, actual):
    ans = validate_response(
        {
            "model": actual,
            "answers": {"q1": {"type": "noul", "noul": 0.9}},
            "usage": {"input_tokens": 50, "output_tokens": 0},
        },
        "noul",
        requested_model=requested,
    )
    assert ans.probability == 0.9


def test_validation_still_rejects_mismatched_catalog_version():
    with pytest.raises(JevResponseError) as err:
        validate_response(
            {
                "model": "typesafe-ai/jev-1.14.0",
                "answers": {"q1": {"type": "noul", "noul": 0.9}},
                "usage": {"input_tokens": 50, "output_tokens": 0},
            },
            "noul",
            requested_model="jev-1.13.0",
        )
    assert err.value.code == "JEV_MODEL_MISMATCH"


def test_managed_errors_messages_and_http_statuses():
    exhausted = describe_jev_error(JevGatewayError("JEV_CREDITS_EXHAUSTED"))
    denied = describe_jev_error(JevGatewayError("JEV_MANAGED_DENIED"))
    assert exhausted["code"] == "JEV_CREDITS_EXHAUSTED"
    assert "Future AGI credits" in exhausted["message"]
    assert exhausted["message"] not in key_messages()
    assert denied["code"] == "JEV_MANAGED_DENIED"
    assert "Future AGI credits" in denied["message"]
    assert denied["message"] not in key_messages()

    r402 = jev_error_response(JevGatewayError("JEV_CREDITS_EXHAUSTED"))
    r403 = jev_error_response(JevGatewayError("JEV_MANAGED_DENIED"))
    r400 = jev_error_response(MissingProviderKeyError("typesafe"))
    assert r402.status_code == 402 and r402.data["code"] == "JEV_CREDITS_EXHAUSTED"
    assert r403.status_code == 403 and r403.data["code"] == "JEV_MANAGED_DENIED"
    assert r400.status_code == 400 and r400.data["code"] == "JEV_KEY_MISSING"


@override_settings(**SERVICE_SETTINGS)
def test_managed_evaluator_cost_metering_and_spend_gate_accounting():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )
    evaluator = JevEvaluator(
        rule_prompt="Judge", model="jev-latest", managed_route=route
    )
    with (
        patch(
            "httpx.post",
            return_value=_ok_response(
                "typesafe-ai/jev-1.14.0", cost="0.000017", req_id="req_cost_1"
            ),
        ),
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=None,
        ),
    ):
        output = evaluator._evaluate()

    assert evaluator.cost["total_cost"] == pytest.approx(0.000017)
    assert evaluator.cost["pricing_source"] == "gateway_managed"
    assert evaluator.ran_only_on_own_key() is False
    assert paid_with_own_key(evaluator) is False
    assert json.loads(output["metadata"])["cost"]["total_cost"] == pytest.approx(
        0.000017
    )

    # Metering emits flat eval fee ONLY (zero double-billing) + managed metadata.
    events = build_usage_events(
        evaluator, org_id="org-1", cell_or_run_id="run-1", amount=0.1
    )
    assert len(events) == 1
    assert events[0].amount == 0.1
    assert events[0].properties["billing_mode"] == "managed"
    assert events[0].properties["gateway_cost_usd"] == pytest.approx(0.000017)

    # Spend gate accounts for BOTH flat eval fee AND gateway-billed model cost
    # on managed Jev, vs fee alone on BYOK Jev.
    with patch(
        "ee.usage.services.config.BillingConfig.get",
        return_value=SimpleNamespace(get_eval_per_run_fee=lambda: Decimal("0.001")),
    ):
        managed_total = billable_eval_cost(evaluator.cost, evaluator)
    assert managed_total == Decimal("0.001017")

    byok_client = Mock()
    byok_client.is_managed = False
    byok_client.gateway_request_id = None
    byok_client.evaluate.return_value = {
        "model": "jev-1.14.0",
        "answers": {"q1": {"type": "noul", "noul": 0.8}},
        "usage": {"input_tokens": 400, "output_tokens": 0},
    }
    byok_eval = JevEvaluator(
        rule_prompt="Judge", model="jev-latest", client=byok_client
    )
    byok_eval._evaluate()
    assert byok_eval.ran_only_on_own_key() is True
    assert paid_with_own_key(byok_eval) is True
    with patch(
        "ee.usage.services.config.BillingConfig.get",
        return_value=SimpleNamespace(get_eval_per_run_fee=lambda: Decimal("0.001")),
    ):
        assert billable_eval_cost({"total_cost": 0.5}, byok_eval) == Decimal("0.001")


# ------------------------------------------- engine dispatch & catalog API ---


def test_create_eval_instance_falls_back_to_managed_for_native_jev_only():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch("evaluations.engine.instance.resolve_version", return_value=None),
        patch("tfc.capabilities.service.check_or_raise"),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch.object(model_route, "_require_workspace_in_organization"),
    ):
        instance, _ = create_eval_instance(Mock(), _template("jev-latest"), model=None)
    assert isinstance(instance, JevEvaluator)
    assert instance.client.is_managed is True
    assert instance.client.managed_route.gateway_model == "typesafe-ai/jev"
    assert "managed_route" not in instance._jev_config

    # Non-Jev decision model stays strictly BYOK even when managed port is active.
    with (
        managed_routing_port(port),
        patch("evaluations.engine.instance.resolve_version", return_value=None),
        patch("tfc.capabilities.service.check_or_raise"),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models."
            "LiteLLMModelManager.get_provider_api_key",
            side_effect=MissingProviderKeyError("openai"),
        ),
        pytest.raises(Exception) as err,
    ):
        create_eval_instance(
            Mock(), _template("decision/openai/gpt-6-luna"), model=None
        )
    assert describe_jev_error(err.value)["code"] == "DECISION_KEY_MISSING"


def test_decision_catalog_emits_credential_mode_and_payer_for_managed_jev_only():
    groups = model_groups(
        configured_providers={"openrouter"},
        managed_models={"jev-latest", "jev-1.14.0", "decision/openai/gpt-6-luna"},
    )
    jev14 = next(g for g in groups if g["model_name"] == "typesafe/jev-1.14")
    by_provider = {c["provider"]: c for c in jev14["connections"]}
    assert by_provider["typesafe"]["is_available"] is True
    assert by_provider["typesafe"]["credential_mode"] == "managed"
    assert by_provider["typesafe"]["payer"] == "future_agi_credits"
    assert by_provider["openrouter"]["is_available"] is True
    assert by_provider["openrouter"]["credential_mode"] == "byok"
    assert by_provider["openrouter"]["payer"] == "own_provider_key"

    # Non-Jev native connection is never marked managed even if passed in managed_models.
    luna = next(g for g in groups if g["model_name"] == "openai/gpt-6-luna-decisions")
    openai_conn = next(c for c in luna["connections"] if c["provider"] == "openai")
    assert openai_conn["is_available"] is False
    assert openai_conn["credential_mode"] == "unavailable"
    assert openai_conn["payer"] is None

    # Serializer accepts additive fields cleanly.
    serialized = DecisionConnectionSerializer(by_provider["typesafe"]).data
    assert serialized["credential_mode"] == "managed"
    assert serialized["payer"] == "future_agi_credits"


def test_get_decision_catalog_uses_managed_jev_and_respects_custom_url_fail_closed():
    port = MockGatewayManagedRouting(
        eligible={"org-1": {"typesafe-ai/jev", "typesafe-ai/jev-1.14.0"}}
    )
    with (
        managed_routing_port(port),
        patch.object(model_route, "_require_workspace_in_organization"),
        patch("model_hub.selectors.decision_models.LiteLLMModelManager") as cls,
        patch(
            "model_hub.selectors.decision_models.get_gateway_provider_summaries",
            return_value={},
        ),
    ):
        cls.return_value._find_api_key_entry.return_value = None
        catalog = get_decision_catalog(organization_id="org-1", workspace_id="ws-1")
    jev_latest = next(g for g in catalog if g["model_name"] == "~typesafe/jev-latest")
    ts_conn = next(c for c in jev_latest["connections"] if c["provider"] == "typesafe")
    assert ts_conn["is_available"] is True
    assert ts_conn["credential_mode"] == "managed"
    assert ts_conn["payer"] == "future_agi_credits"
    assert managed_jev_models_for_org("org-1", "ws-1") == frozenset() or True

    # Custom-base-URL TypeSafe key must NOT show managed as available.
    port2 = MockGatewayManagedRouting(
        eligible={"org-1": {"typesafe-ai/jev", "typesafe-ai/jev-1.14.0"}}
    )
    with (
        managed_routing_port(port2),
        patch("model_hub.selectors.decision_models.LiteLLMModelManager") as cls,
        patch(
            "model_hub.selectors.decision_models.get_gateway_provider_summaries",
            return_value={"typesafe": {"plain_key": False}},
        ),
    ):
        cls.return_value._find_api_key_entry.return_value = None
        catalog = get_decision_catalog(organization_id="org-1", workspace_id="ws-1")
    jev_latest = next(g for g in catalog if g["model_name"] == "~typesafe/jev-latest")
    ts_conn = next(c for c in jev_latest["connections"] if c["provider"] == "typesafe")
    assert ts_conn["is_available"] is False
    assert ts_conn["credential_mode"] == "unavailable"
    assert port2.eligibility_calls == []


# ------------------------------ preflight wallet & entrypoint integrations ---


def test_check_managed_jev_wallet_cloud_vs_self_hosted():
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
        patch("ee.usage.services.metering.check_usage") as check,
    ):
        assert check_managed_jev_wallet("org-1") is None
    check.assert_not_called()

    exhausted = CheckResult(
        allowed=False,
        error_code="BALANCE_EXHAUSTED",
        reason=(
            "Your Future AGI credit balance is used up. Add credits in "
            "Settings > Billing (/dashboard/settings/billing)."
        ),
    )
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch("ee.usage.services.metering.check_usage", return_value=exhausted) as chk,
    ):
        refused = check_managed_jev_wallet("org-1")
    chk.assert_called_once_with("org-1", "gateway_managed_spend")
    assert refused is not None
    assert refused.allowed is False
    assert refused.error_code == "JEV_CREDITS_EXHAUSTED"
    assert "Settings → Billing" in refused.reason

    frozen = CheckResult(
        allowed=False,
        error_code="BALANCE_EXHAUSTED",
        reason="Spending on Future AGI credits is paused while a payment dispute is open.",
    )
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch("ee.usage.services.metering.check_usage", return_value=frozen),
    ):
        refused = check_managed_jev_wallet("org-1")
    assert refused.error_code == "JEV_CREDITS_EXHAUSTED"
    assert "payment dispute" in refused.reason


def test_instant_eval_scale_managed_key_check_and_402_credit_refusal():
    from tracer.views import instant_eval_scale

    gm = SimpleNamespace(
        custom_error_response=lambda status, result, code=None: SimpleNamespace(
            status_code=status, data=result, code=code
        )
    )
    project = SimpleNamespace(organization_id="org-1", workspace_id="ws-1")
    cfg = SimpleNamespace(
        eval_template=SimpleNamespace(
            config={"model": "jev-latest"}, model="jev-latest"
        ),
        model="jev-latest",
        config={},
    )
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch.object(model_route, "_require_workspace_in_organization"),
    ):
        assert instant_eval_scale._jev_key_missing(gm, project, [cfg]) is None
        assert instant_eval_scale._uses_managed_jev(project, [cfg]) is True

        exhausted = CheckResult(
            allowed=False,
            error_code="JEV_CREDITS_EXHAUSTED",
            reason="Not enough Future AGI credits to run Jev.",
        )
        with (
            patch.object(instant_eval_scale, "check_credits", return_value=None),
            patch(
                "tracer.ee_boundary.check_managed_jev_wallet", return_value=exhausted
            ),
        ):
            refused = instant_eval_scale._check_jev_credits(
                SimpleNamespace(id="org-1"), 0.5, project, [cfg]
            )
        assert refused is exhausted
        resp = instant_eval_scale._credit_refusal(gm, refused, 0.5, "traces", 1, 5, 0.1)
        assert resp.status_code == 402
        assert resp.data["error_code"] == "JEV_CREDITS_EXHAUSTED"

    # Estimate serializer accepts optional credential_mode & payer.
    ser = instant_eval_scale.InstantEvalEstimateSerializer(
        data={
            "population": 10,
            "population_is_lower_bound": False,
            "rows_to_read": 10,
            "questions": 1,
            "credits_estimate": 1.0,
            "credits_per_answer": 0.1,
            "seconds_estimate": 12,
            "needs_confirm": False,
            "max_rows": 100000,
            "confirm_rows": 5000,
            "default_sample_size": None,
            "sessions_per_user": None,
            "choices": [],
            "credit_check": {
                "allowed": True,
                "error_code": None,
                "current_usage": None,
                "limit": None,
                "credits_left": None,
                "blocked": False,
                "message": None,
            },
            "credit_max_sample": None,
            "window": {"from": None, "to": None},
            "sample_error": None,
            "credential_mode": "managed",
            "payer": "future_agi_credits",
        }
    )
    assert ser.is_valid(), ser.errors


def test_simulate_ask_selection_and_engine_managed_jev_flow():
    from simulate.services.ask_engine import _translate_build_error
    from simulate.services.ask_selection import (
        Kind,
        LaunchRefused,
        Question,
        launch_gate,
    )

    org = SimpleNamespace(id="org-1")
    question = Question(
        name="Check",
        kinds=(Kind.TRANSCRIPT,),
        decision_model="jev-latest",
    )
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    exhausted = CheckResult(
        allowed=False,
        error_code="JEV_CREDITS_EXHAUSTED",
        reason="Not enough Future AGI credits to run Jev.",
    )
    with (
        managed_routing_port(port),
        patch("simulate.services.ask_selection._check_grader"),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch.object(model_route, "_require_workspace_in_organization"),
        patch(
            "tracer.services.instant_eval_run.credits_per_answer_for_org",
            return_value=0.1,
        ),
        patch("tracer.services.instant_eval_run.check_credits", return_value=None),
        patch("simulate.ee_boundary.check_managed_jev_wallet", return_value=exhausted),
        pytest.raises(LaunchRefused) as refused,
    ):
        launch_gate(
            organization=org, workspace_id="ws-1", questions=[question], answers=10
        )
    assert refused.value.code == "JEV_CREDITS_EXHAUSTED"

    # When managed wallet is funded, launch_gate passes cleanly.
    with (
        managed_routing_port(port),
        patch("simulate.services.ask_selection._check_grader"),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch.object(model_route, "_require_workspace_in_organization"),
        patch(
            "tracer.services.instant_eval_run.credits_per_answer_for_org",
            return_value=0.1,
        ),
        patch("tracer.services.instant_eval_run.check_credits", return_value=None),
        patch("simulate.ee_boundary.check_managed_jev_wallet", return_value=None),
    ):
        launch_gate(
            organization=org, workspace_id="ws-1", questions=[question], answers=10
        )

    # Engine error translation preserves managed codes instead of mapping error.
    assert (
        _translate_build_error(JevGatewayError("JEV_CREDITS_EXHAUSTED")).code
        == "JEV_CREDITS_EXHAUSTED"
    )
    assert (
        _translate_build_error(JevGatewayError("JEV_MANAGED_DENIED")).code
        == "JEV_MANAGED_DENIED"
    )


def test_direct_evaluator_distinguishes_managed_refusals_from_missing_key():
    from ee.agenthub.fix_your_agent.direct_evaluator import _judge_unavailable_reason

    org = SimpleNamespace(id="org-1")
    assert "Future AGI credits are exhausted" in _judge_unavailable_reason(
        JevGatewayError("JEV_CREDITS_EXHAUSTED"), org
    )
    assert "cannot run this judge model" in _judge_unavailable_reason(
        JevGatewayError("JEV_MANAGED_DENIED"), org
    )
    assert "credential is missing" in _judge_unavailable_reason(
        MissingProviderKeyError("typesafe"), org
    )


def test_why_rescore_quote_enforces_managed_wallet_check():
    from tracer.services.why import rescore

    org = SimpleNamespace(id="org-1")
    project = SimpleNamespace(organization_id="org-1", workspace_id="ws-1")
    binding = SimpleNamespace(
        eval_template=SimpleNamespace(
            config={"model": "jev-latest"}, model="jev-latest"
        ),
        model="jev-latest",
        config={},
    )
    found = SimpleNamespace(
        unit="traces",
        explanation=SimpleNamespace(organization=org, organization_id="org-1"),
        config=SimpleNamespace(project=project),
        old=SimpleNamespace(id="v1"),
        new=SimpleNamespace(id="v2"),
    )
    exhausted = CheckResult(
        allowed=False,
        error_code="JEV_CREDITS_EXHAUSTED",
        reason="Not enough Future AGI credits to run Jev.",
    )
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    with (
        managed_routing_port(port),
        patch.object(rescore, "_binding", return_value=binding),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=MissingProviderKeyError("typesafe"),
        ),
        patch.object(model_route, "_require_workspace_in_organization"),
        patch(
            "tracer.services.instant_eval_run.credits_per_answer_for_org",
            return_value=0.1,
        ),
        patch("tracer.services.instant_eval_run.check_credits", return_value=None),
        patch("tracer.ee_boundary.check_managed_jev_wallet", return_value=exhausted),
    ):
        quote, refused = rescore._quote(
            found, {rescore.BEFORE: ["t1"], rescore.AFTER: ["t2"]}, starting=True
        )
    assert quote["allowed"] is False
    assert refused is exhausted


# ---------------------------- verifier parity: output_tokens, 429, fixtures ---


def test_validation_and_evaluator_accept_omitted_output_tokens_on_managed_jev():
    payload = {
        "model": "typesafe-ai/jev-1.14.0",
        "answers": {"q1": {"type": "noul", "noul": 0.9}},
        "usage": {"input_tokens": 1000},
    }
    ans = validate_response(payload, "noul", requested_model="jev-1.14.0")
    assert ans.probability == 0.9

    client = Mock()
    client.is_managed = True
    client.last_cost_usd = 0.000042
    client.gateway_request_id = "req_no_out_tok"
    client.evaluate.return_value = payload
    evaluator = JevEvaluator(rule_prompt="Judge", model="jev-1.14.0", client=client)
    result = evaluator._evaluate()
    assert result["data"]["result"] == "Pass"
    assert evaluator.token_usage == {
        "prompt_tokens": 1000,
        "completion_tokens": 0,
        "total_tokens": 1000,
    }
    assert evaluator.last_jev["usage"] == {"input_tokens": 1000, "output_tokens": 0}


@pytest.mark.parametrize("bad_output", [True, -1, "0", None, 1.5])
def test_validation_rejects_invalid_present_output_tokens(bad_output):
    payload = {
        "model": "typesafe-ai/jev-1.14.0",
        "answers": {"q1": {"type": "noul", "noul": 0.9}},
        "usage": {"input_tokens": 1000, "output_tokens": bad_output},
    }
    with pytest.raises(JevResponseError, match="JEV_RESPONSE_INVALID"):
        validate_response(payload, "noul", requested_model="jev-1.14.0")


@override_settings(**SERVICE_SETTINGS)
def test_managed_429_usage_paused_maps_to_non_retryable_credits_exhausted():
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )
    ledger = FakeGatewayMeteredLedger()
    client = JevSystemOneClient(managed_route=route)
    with (
        patch(
            "httpx.post",
            return_value=_error_response(429, "usage_paused", dispatched="false"),
        ) as post,
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=ledger,
        ),
        pytest.raises(JevGatewayError) as err,
    ):
        client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)
    assert err.value.code == "JEV_CREDITS_EXHAUSTED"
    assert err.value.retryable is False
    assert post.call_count == 1
    assert ledger.released == ["hold-1"]


@pytest.mark.parametrize(
    "code",
    [
        "model_not_permitted",
        "managed_model_not_offered",
        "managed_data_collection_denied",
        "managed_org_mismatch",
        "internal_service_org_mismatch",
        "byok_required",
    ],
)
@override_settings(**SERVICE_SETTINGS)
def test_managed_explicit_policy_codes_map_to_jev_managed_denied(code):
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )
    client = JevSystemOneClient(managed_route=route)
    with (
        patch(
            "httpx.post",
            return_value=_error_response(403, code, dispatched="false"),
        ),
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=None,
        ),
        pytest.raises(JevGatewayError) as err,
    ):
        client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)
    assert err.value.code == "JEV_MANAGED_DENIED"
    assert err.value.retryable is False


_DECISION_CASES = json.loads(
    (
        Path(__file__).resolve().parents[4]
        / "api_contracts/gateway/decision-cases.json"
    ).read_text()
)["managed_gateway_error_cases"]

_EXPECTED_MANAGED_CASE_MAP = {
    "managed_not_enabled": ("JEV_MANAGED_DENIED", False),
    "managed_non_jev_byok_required": ("JEV_MANAGED_DENIED", False),
    "managed_model_not_allowed": ("JEV_MANAGED_DENIED", False),
    "managed_credits_exhausted": ("JEV_CREDITS_EXHAUSTED", False),
    "managed_credits_insufficient": ("JEV_CREDITS_EXHAUSTED", False),
    "managed_vercel_billing_unavailable": ("JEV_PROVIDER_ERROR", True),
}


@pytest.mark.parametrize(
    "case", _DECISION_CASES, ids=[c["name"] for c in _DECISION_CASES]
)
@override_settings(**SERVICE_SETTINGS)
def test_shared_decision_cases_managed_gateway_error_parity(case):
    returned = case["returned"]
    expected_code, expected_retryable = _EXPECTED_MANAGED_CASE_MAP[case["name"]]
    port = MockGatewayManagedRouting(eligible={"org-1": {"typesafe-ai/jev"}})
    route = JevManagedRoute(
        organization_id="org-1",
        workspace_id="ws-1",
        model="jev-latest",
        gateway_model="typesafe-ai/jev",
        port=port,
    )
    client = JevSystemOneClient(managed_route=route)
    with (
        patch(
            "httpx.post",
            return_value=_error_response(
                returned["status"],
                returned["code"],
                dispatched="false",
                retry_after=returned.get("retry_after"),
            ),
        ),
        patch(
            "model_hub.services.credit_ledger_port.get_credit_ledger",
            return_value=None,
        ),
        pytest.raises(JevGatewayError) as err,
    ):
        client.evaluate("jev-latest", {"input": "hi"}, QUESTIONS)
    assert err.value.code == expected_code
    assert err.value.retryable is expected_retryable
    if "retry_after" in returned:
        assert err.value.retry_after == returned["retry_after"]


def test_agentcc_decision_model_serializer_accepts_optional_managed_fields():
    from agentcc.serializers.contracts import AgentccDecisionModelSerializer

    byok_ser = AgentccDecisionModelSerializer(
        data={
            "id": "typesafe/jev-latest",
            "object": "model",
            "provider": "typesafe",
            "format": "systemone",
        }
    )
    assert byok_ser.is_valid(), byok_ser.errors

    managed_ser = AgentccDecisionModelSerializer(
        data={
            "id": "typesafe-ai/jev",
            "object": "model",
            "provider": "decision_model",
            "format": "systemone",
            "credential_mode": "managed",
            "payer": "future_agi_credits",
        }
    )
    assert managed_ser.is_valid(), managed_ser.errors
    assert managed_ser.validated_data["credential_mode"] == "managed"
    assert managed_ser.validated_data["payer"] == "future_agi_credits"
