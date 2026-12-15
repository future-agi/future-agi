"""Self-hosted managed routing bills only the organization its credential is
bound to: the activation response's organization claim. Without a valid claim
in a live cached token, self-hosted managed routing is off; it never bills
the request's own organization.

Hosted installs ignore any claim. No real credentials, HTTP requests or wallet
writes: the bound organization comes from a patched cached-token read.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from structlog.testing import capture_logs

from ee.licensing import activation_client
from ee.usage.services import gateway_llm_client as gateway

PROFILE = "AGENTCC_DEPLOYMENT_PROFILE"
LICENSED = "fa-org-licensed"
OFF = "managed_routing_off"


def _mr():
    return pytest.importorskip("model_hub.services.model_route")


@pytest.fixture(autouse=True)
def _require_model_route():
    _mr()


@pytest.fixture
def routing(monkeypatch):
    values = {
        "FI_MANAGED_ROUTING_ENABLED": True,
        "AGENTCC_INTERNAL_SERVICE_URL": "https://managed.invalid",
        "AGENTCC_INTERNAL_SERVICE_TOKEN": "fixture-service-token",
    }
    monkeypatch.setattr(
        gateway, "_get_setting", lambda name, default="": values.get(name, default)
    )
    monkeypatch.setattr(gateway, "require_gateway_access", Mock())
    module = importlib.import_module("ee.usage.services.managed_routing")
    # Each off note is once per process; each test starts before them.
    monkeypatch.setattr(module, "_noted_reasons", set())
    return module


def cached(monkeypatch, token):
    accessor = Mock(return_value=token)
    monkeypatch.setattr(activation_client, "cached_service_token", accessor)
    return accessor


def claim(monkeypatch, value):
    """A live cached token whose organization claim is ``value``."""
    return cached(monkeypatch, SimpleNamespace(organization_id=value))


def self_hosted(monkeypatch, profile="self-hosted"):
    if profile is None:
        monkeypatch.delenv(PROFILE, raising=False)
    else:
        monkeypatch.setenv(PROFILE, profile)


def admitted(port):
    mr = _mr()
    gateway_route = port.authorize(
        organization_id="org-one",
        workspace_id="ws-one",
        model_name="model-a",
        operation="run_prompt",
        request_id="request-one",
    )
    return gateway_route, mr.ModelRoute(
        mode=mr.MODE_MANAGED,
        provider="openai",
        gateway_route=gateway_route,
        payer=mr.PAYER_FUTURE_AGI_CREDITS,
        model_name="model-a",
        operation="run_prompt",
        organization_id="org-one",
        workspace_id="ws-one",
        request_id="request-one",
        port=port,
    )


def eligibility_post(monkeypatch, org_id):
    post = Mock(
        return_value=httpx.Response(
            200, json={"org_id": org_id, "eligible": ["model-a"], "refused": {}}
        )
    )
    monkeypatch.setattr(httpx, "post", post)
    return post


def eligible(port, org="org-one"):
    return port.eligible_models(
        organization_id=org, workspace_id="ws-one", model_names=("model-a",)
    )


@pytest.mark.parametrize("profile", [None, "self-hosted"])
def test_self_hosted_with_a_claim_sends_the_licensed_org_on_the_completion(
    routing, monkeypatch, profile
):
    mr = _mr()
    self_hosted(monkeypatch, profile)
    claim(monkeypatch, LICENSED)
    port = routing.CloudGatewayRouting()
    assert routing._off_reason() is None
    gateway_route, route = admitted(port)
    headers = mr.managed_request_headers(route)
    assert headers["X-Org-Id"] == LICENSED
    # The workspace and request identity stay the request's own.
    assert headers["X-Workspace-Id"] == "ws-one"
    assert headers["x-agentcc-request-id"] == "request-one"
    assert headers["x-agentcc-billing-mode"] == "managed"
    assert headers["Idempotency-Key"] == "dsx:request-one"
    # The admitted route keeps the request's identity for the local binding.
    assert gateway_route.organization_id == "org-one"
    assert gateway_route.billed_organization_id == LICENSED
    assert route.organization_id == "org-one"


def test_self_hosted_with_a_claim_reads_eligibility_for_the_licensed_org(
    routing, monkeypatch
):
    self_hosted(monkeypatch)
    claim(monkeypatch, LICENSED)
    post = eligibility_post(monkeypatch, LICENSED)
    port = routing.CloudGatewayRouting()
    assert eligible(port) == frozenset({"model-a"})
    args, kwargs = post.call_args
    assert args == (f"https://managed.invalid/-/orgs/{LICENSED}/managed/eligibility",)
    assert kwargs["headers"]["X-Org-Id"] == LICENSED
    assert kwargs["headers"]["X-Workspace-Id"] == "ws-one"
    assert kwargs["json"] == {"workspace_id": "ws-one", "models": ["model-a"]}
    # Another local org billed to the same license shares the licensed read.
    assert eligible(port, org="org-two") == frozenset({"model-a"})
    assert post.call_count == 1


def test_self_hosted_with_a_claim_refuses_an_answer_for_the_request_org(
    routing, monkeypatch
):
    mr = _mr()
    self_hosted(monkeypatch)
    claim(monkeypatch, LICENSED)
    eligibility_post(monkeypatch, "org-one")
    with pytest.raises(mr.ManagedRouteDenied):
        eligible(routing.CloudGatewayRouting())


def test_self_hosted_with_a_claim_uses_the_licensed_org_for_the_catalog_fallback(
    routing, monkeypatch
):
    self_hosted(monkeypatch)
    claim(monkeypatch, LICENSED)
    monkeypatch.setattr(httpx, "post", Mock(return_value=httpx.Response(404)))
    get = Mock(
        return_value=httpx.Response(
            200, json={"data": [{"id": "model-a", "managed": True}]}
        )
    )
    monkeypatch.setattr(httpx, "get", get)
    assert eligible(routing.CloudGatewayRouting()) == frozenset({"model-a"})
    assert get.call_args.args == (
        f"https://managed.invalid/-/orgs/{LICENSED}/catalog/access",
    )
    assert get.call_args.kwargs["headers"]["X-Org-Id"] == LICENSED


def refusals(monkeypatch):
    """Every gateway send this port can make, each failing the test."""
    sends = {
        "post": Mock(side_effect=AssertionError("no gateway call")),
        "get": Mock(side_effect=AssertionError("no gateway call")),
    }
    for name, mock in sends.items():
        monkeypatch.setattr(httpx, name, mock)
    import openai

    for name in ("OpenAI", "AsyncOpenAI"):
        sends[name] = Mock(side_effect=AssertionError("no gateway client"))
        monkeypatch.setattr(openai, name, sends[name])
    return sends


def assert_off(routing, monkeypatch, reason):
    mr = _mr()
    sends = refusals(monkeypatch)
    port = routing.CloudGatewayRouting()
    assert routing._off_reason() == reason
    for attempt in (
        lambda: admitted(port),
        lambda: eligible(port),
        lambda: port.client(is_async=False),
        lambda: port.client(is_async=True),
    ):
        with pytest.raises(mr.ManagedRouteDenied) as refused:
            attempt()
        assert refused.value.code == "MANAGED_ROUTE_UNAVAILABLE"
    for mock in sends.values():
        mock.assert_not_called()


INVALID_CLAIMS = [
    None,
    "",
    " fa-org",
    "-fa-org",
    "fa org",
    "fa/org",
    "a" * 129,
    42,
    ["fa-org"],
]


@pytest.mark.parametrize("profile", [None, "self-hosted"])
@pytest.mark.parametrize("value", INVALID_CLAIMS)
def test_self_hosted_without_a_valid_claim_is_off_and_sends_nothing(
    routing, monkeypatch, profile, value
):
    self_hosted(monkeypatch, profile)
    claim(monkeypatch, value)
    with capture_logs() as captured:
        assert_off(routing, monkeypatch, "credential_org_unbound")
    notes = [entry["reason"] for entry in captured if entry["event"] == OFF]
    assert notes == ["credential_org_unbound"]
    for secret in ("fixture-service-token", "fixture-license"):
        assert secret not in repr(captured)


@pytest.mark.parametrize("profile", [None, "self-hosted"])
def test_self_hosted_with_a_cold_token_is_off_and_sends_nothing(
    routing, monkeypatch, profile
):
    self_hosted(monkeypatch, profile)
    read = cached(monkeypatch, None)
    with capture_logs() as captured:
        assert_off(routing, monkeypatch, "license_token_not_cached")
    # Only the cached read: never an activation on the hot path.
    read.assert_called_with()
    notes = [entry["reason"] for entry in captured if entry["event"] == OFF]
    assert notes == ["license_token_not_cached"]


def test_self_hosted_with_an_expired_token_is_off(routing, monkeypatch, settings):
    self_hosted(monkeypatch)
    settings.EE_LICENSE_KEY = "fixture-license"
    monkeypatch.setattr(
        activation_client,
        "_cached_token",
        activation_client.ServiceToken(
            access_token="tok_claim",
            gateway_url="https://gw.test",
            expires_at=0.0,
            allowed_services=[],
            allowed_models=[],
            scope="enterprise",
            organization_id=LICENSED,
        ),
    )
    monkeypatch.setattr(
        activation_client,
        "_activate",
        Mock(side_effect=AssertionError("no activation on the hot path")),
    )
    assert_off(routing, monkeypatch, "license_token_not_cached")


def test_self_hosted_the_hot_path_never_activates(routing, monkeypatch):
    self_hosted(monkeypatch)
    monkeypatch.setattr(activation_client, "_cached_token", None)
    for name in ("get_service_token", "_activate"):
        monkeypatch.setattr(
            activation_client,
            name,
            Mock(side_effect=AssertionError("no activation on the hot path")),
        )
    assert_off(routing, monkeypatch, "license_token_not_cached")


def test_self_hosted_when_the_read_fails_is_off_with_a_debug_line(routing, monkeypatch):
    self_hosted(monkeypatch)
    cached_read = Mock(side_effect=RuntimeError("private detail"))
    monkeypatch.setattr(activation_client, "cached_service_token", cached_read)
    with capture_logs() as captured:
        assert_off(routing, monkeypatch, "license_token_not_cached")
    failed = [
        entry
        for entry in captured
        if entry["event"] == "managed_routing_license_read_failed"
    ]
    assert failed
    assert {entry["log_level"] for entry in failed} == {"debug"}
    assert {entry["error_type"] for entry in failed} == {"RuntimeError"}
    assert "private detail" not in repr(captured)


def test_self_hosted_notes_each_off_reason_once(routing, monkeypatch):
    self_hosted(monkeypatch)
    with capture_logs() as captured:
        cached(monkeypatch, None)
        routing._off_reason()
        routing._off_reason()
        claim(monkeypatch, None)
        routing._off_reason()
        routing._off_reason()
        cached(monkeypatch, None)
        routing._off_reason()
    notes = [entry["reason"] for entry in captured if entry["event"] == OFF]
    assert notes == ["license_token_not_cached", "credential_org_unbound"]


def test_self_hosted_admission_refuses_without_a_bound_org_even_past_the_check(
    routing, monkeypatch
):
    """A token that goes cold between the off check and admission refuses;
    it never falls back to the request organization."""
    mr = _mr()
    self_hosted(monkeypatch)
    sends = refusals(monkeypatch)

    class Port(routing.CloudGatewayRouting):
        def before_send(self):
            pass

    for token in (None, SimpleNamespace(organization_id=None)):
        cached(monkeypatch, token)
        port = Port()
        for attempt in (
            lambda port=port: admitted(port),
            lambda port=port: eligible(port),
        ):
            with pytest.raises(mr.ManagedRouteDenied) as refused:
                attempt()
            assert refused.value.code == "MANAGED_ROUTE_UNAVAILABLE"
    for mock in sends.values():
        mock.assert_not_called()


def test_self_hosted_turns_on_once_a_bound_token_is_cached(routing, monkeypatch):
    mr = _mr()
    self_hosted(monkeypatch)
    cached(monkeypatch, None)
    port = routing.CloudGatewayRouting()
    assert routing._off_reason() == "license_token_not_cached"
    with pytest.raises(mr.ManagedRouteDenied):
        admitted(port)
    claim(monkeypatch, LICENSED)
    assert routing._off_reason() is None
    gateway_route, route = admitted(port)
    assert mr.managed_request_headers(route)["X-Org-Id"] == LICENSED


def test_self_hosted_registration_does_not_wait_for_the_token(routing, monkeypatch):
    """Startup installs the port on configuration alone: a cold token at
    startup turns each request off, never the whole process."""
    mr = _mr()
    self_hosted(monkeypatch)
    read = cached(monkeypatch, None)
    monkeypatch.setattr(routing, "_LEDGER_FACTORY", "unittest.mock:Mock")
    installed = []
    monkeypatch.setattr(
        "model_hub.services.credit_ledger_port.configure_credit_ledger", Mock()
    )
    monkeypatch.setattr(
        "model_hub.services.model_route.set_managed_routing_port", installed.append
    )
    assert routing.register_managed_routing() == "ready"
    (port,) = installed
    read.assert_not_called()
    claim(monkeypatch, LICENSED)
    _, route = admitted(port)
    assert mr.managed_request_headers(route)["X-Org-Id"] == LICENSED


def test_hosted_ignores_any_claim(routing, monkeypatch):
    mr = _mr()
    self_hosted(monkeypatch, "hosted")
    accessor = Mock(side_effect=AssertionError("hosted must not read the license"))
    monkeypatch.setattr(activation_client, "cached_service_token", accessor)
    post = eligibility_post(monkeypatch, "org-one")
    port = routing.CloudGatewayRouting()
    with capture_logs() as captured:
        assert routing._off_reason() is None
        gateway_route, route = admitted(port)
        headers = mr.managed_request_headers(route)
        assert eligible(port) == frozenset({"model-a"})
    assert headers["X-Org-Id"] == "org-one"
    assert gateway_route.billed_organization_id is None
    assert routing.CloudGatewayRouting().billed_organization_id(gateway_route) is None
    args, kwargs = post.call_args
    assert args == ("https://managed.invalid/-/orgs/org-one/managed/eligibility",)
    assert kwargs["headers"]["X-Org-Id"] == "org-one"
    accessor.assert_not_called()
    assert not [entry for entry in captured if entry["event"] == OFF]


def test_hosted_request_headers_are_unchanged(routing, monkeypatch):
    mr = _mr()
    self_hosted(monkeypatch, "hosted")
    claim(monkeypatch, LICENSED)
    gateway_route, route = admitted(routing.CloudGatewayRouting())
    assert routing.CloudGatewayRouting().request_headers(gateway_route) == {
        "x-agentcc-billing-mode": "managed",
        "Idempotency-Key": "dsx:request-one",
    }
    assert mr.managed_request_headers(route) == {
        "x-agentcc-billing-mode": "managed",
        "Idempotency-Key": "dsx:request-one",
        "X-Org-Id": "org-one",
        "X-Workspace-Id": "ws-one",
        "x-agentcc-request-id": "request-one",
    }


def _route_for(port):
    mr = _mr()
    return mr.ModelRoute(
        mode=mr.MODE_MANAGED,
        provider="openai",
        gateway_route=object(),
        organization_id="org-one",
        workspace_id="ws-one",
        request_id="request-one",
        port=port,
    )


@pytest.mark.parametrize(
    "value",
    ["", " fa-org", "fa-org ", "_fa-org", "fa org", "fa\norg", "a" * 129, 42, True],
)
def test_the_adapter_revalidates_the_ports_billed_org(value):
    mr = _mr()

    class Port(mr.UnavailableGatewayManagedRouting):
        def billed_organization_id(self, gateway_route):
            return value

    with capture_logs() as captured:
        headers = mr.managed_request_headers(_route_for(Port()))
    assert headers["X-Org-Id"] == "org-one"
    (warning,) = [
        entry
        for entry in captured
        if entry["event"] == "managed_billed_org_invalid_using_request_org"
    ]
    assert warning["log_level"] == "warning"
    if isinstance(value, str) and value.strip():
        assert value.strip() not in repr(captured)


def test_the_adapter_sends_a_valid_billed_org_and_none_keeps_the_request_org():
    mr = _mr()

    class Port(mr.UnavailableGatewayManagedRouting):
        billed = None

        def billed_organization_id(self, gateway_route):
            return self.billed

    port = Port()
    with capture_logs() as captured:
        assert mr.managed_request_headers(_route_for(port))["X-Org-Id"] == "org-one"
    assert not captured
    port.billed = LICENSED
    assert mr.managed_request_headers(_route_for(port))["X-Org-Id"] == LICENSED


def test_a_port_without_a_billed_org_keeps_the_request_org(monkeypatch):
    mr = _mr()

    class Port(mr.UnavailableGatewayManagedRouting):
        def request_headers(self, gateway_route):
            return {"X-Org-Id": "spoofed"}

    route = mr.ModelRoute(
        mode=mr.MODE_MANAGED,
        provider="openai",
        gateway_route=object(),
        organization_id="org-one",
        workspace_id="ws-one",
        request_id="request-one",
        port=Port(),
    )
    assert mr.managed_request_headers(route)["X-Org-Id"] == "org-one"
