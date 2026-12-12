"""F-1 routing contract. No real credentials, HTTP requests or wallet writes."""

import importlib
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ee.usage import apps as usage_apps
from ee.usage.services import gateway_llm_client as gateway


def _ledger():
    return pytest.importorskip("model_hub.services.credit_ledger_port")


def _mr():
    return pytest.importorskip("model_hub.services.model_route")


@pytest.fixture(autouse=True)
def _require_optional_modules():
    _ledger()
    _mr()


@pytest.fixture
def config(monkeypatch):
    values = {
        "FI_MANAGED_ROUTING_ENABLED": True,
        "AGENTCC_INTERNAL_SERVICE_URL": "https://managed.invalid",
        "AGENTCC_INTERNAL_SERVICE_TOKEN": "fixture-service-token",
    }
    monkeypatch.setattr(
        gateway, "_get_setting", lambda name, default="": values.get(name, default)
    )
    monkeypatch.setattr(gateway, "_deployment_mode", lambda: "cloud")
    monkeypatch.setattr(gateway, "require_gateway_access", Mock())
    # The hosted marker: a self-hosted install also needs a bound credential
    # organization (test_managed_routing_org_claim.py).
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    return values


@pytest.fixture
def routing(config):
    # Import inside the fixture: missing production module is a per-test RED.
    return importlib.import_module("ee.usage.services.managed_routing")


def response(status=200, **body):
    return httpx.Response(status, json=body)


def eligibility(port, *, org="org-one", workspace="ws-one", models=("model-a",)):
    return port.eligible_models(
        organization_id=org, workspace_id=workspace, model_names=models
    )


def test_authorization_is_frozen_and_uses_the_ledger_dispatch_key(routing, monkeypatch):
    port = routing.CloudGatewayRouting()
    monkeypatch.setattr(
        httpx, "post", Mock(side_effect=AssertionError("no admission HTTP"))
    )
    route = port.authorize(
        organization_id="org-one",
        workspace_id="ws-one",
        model_name="model-a",
        operation="run_prompt",
        request_id="request-one",
    )
    assert (
        route.organization_id,
        route.workspace_id,
        route.model_name,
        route.operation,
    ) == ("org-one", "ws-one", "model-a", "run_prompt")
    assert route.dispatch_id == "dsx:request-one"
    assert port.request_headers(route) == {
        "x-agentcc-billing-mode": "managed",
        "Idempotency-Key": "dsx:request-one",
    }
    with pytest.raises(FrozenInstanceError):
        route.organization_id = "org-two"
    assert port.release(route) is None
    assert port.release(route) is None


@pytest.mark.parametrize("is_async", [False, True])
def test_client_uses_only_service_transport_without_sdk_retries(
    routing, monkeypatch, is_async
):
    import openai

    constructor = Mock()
    monkeypatch.setattr(openai, "AsyncOpenAI" if is_async else "OpenAI", constructor)
    port = routing.CloudGatewayRouting()
    assert port.client(is_async=is_async) is constructor.return_value
    options = constructor.call_args.kwargs
    assert options["api_key"] == "fixture-service-token"
    assert options["base_url"] == "https://managed.invalid/v1"
    assert options["max_retries"] == 0
    assert options["timeout"] == 300.0
    assert options["http_client"].follow_redirects is False


def test_access_is_rechecked_on_retained_port(routing, monkeypatch):
    mr = _mr()
    port = routing.CloudGatewayRouting()
    check = Mock(side_effect=RuntimeError("private access detail"))
    monkeypatch.setattr(gateway, "require_gateway_access", check)
    with pytest.raises(mr.ManagedRouteDenied) as refused:
        port.authorize(
            organization_id="org-one",
            workspace_id="ws-one",
            model_name="model-a",
            operation="run_prompt",
            request_id="r",
        )
    assert "private access detail" not in str(refused.value)
    check.assert_called_once()


def test_kill_switch_rechecks_existing_port(routing, config):
    mr = _mr()
    port = routing.CloudGatewayRouting()
    config["FI_MANAGED_ROUTING_ENABLED"] = False
    with pytest.raises(mr.ManagedRouteDenied):
        port.before_send()


def test_eligibility_posts_service_identity_and_caches_only_for_thirty_seconds(
    routing, monkeypatch
):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(routing.time, "monotonic", clock)
    post = Mock(
        return_value=response(
            org_id="org-one",
            eligible=["model-a"],
            refused={"model-b": "managed_model_not_allowed"},
        )
    )
    monkeypatch.setattr(httpx, "post", post)
    port = routing.CloudGatewayRouting()
    assert eligibility(port, models=("model-a", "model-b")) == frozenset({"model-a"})
    args, kwargs = post.call_args
    assert args == ("https://managed.invalid/-/orgs/org-one/managed/eligibility",)
    assert kwargs["json"] == {
        "workspace_id": "ws-one",
        "models": ["model-a", "model-b"],
    }
    assert kwargs["headers"]["Authorization"] == "Bearer fixture-service-token"
    assert kwargs["headers"]["X-Org-Id"] == "org-one"
    assert kwargs["headers"]["X-Workspace-Id"] == "ws-one"
    assert kwargs["follow_redirects"] is False
    assert 0 < kwargs["timeout"] <= 30
    clock.return_value = 129.9
    assert eligibility(
        port, workspace="ws-two", models=("model-b", "model-a")
    ) == frozenset({"model-a"})
    assert post.call_count == 1
    clock.return_value = 130.0
    eligibility(port, models=("model-a", "model-b"))
    assert post.call_count == 2
    post.return_value = response(
        org_id="org-two", eligible=[], refused={"model-a": "managed_not_enabled"}
    )
    assert eligibility(port, org="org-two") == frozenset()
    assert post.call_count == 3


@pytest.mark.parametrize("status", [404, 405, 501, 502, 503, 504])
def test_unavailable_route_falls_back_to_exact_catalog_managed_boolean(
    routing, monkeypatch, status
):
    monkeypatch.setattr(httpx, "post", Mock(return_value=response(status)))
    get = Mock(
        return_value=response(
            data=[
                {"id": "model-a", "managed": True},
                {"id": "model-b", "managed": False},
                {"id": "other", "managed": True},
            ]
        )
    )
    monkeypatch.setattr(httpx, "get", get)
    assert eligibility(
        routing.CloudGatewayRouting(), models=("model-a", "model-b")
    ) == frozenset({"model-a"})
    assert get.call_args.args == (
        "https://managed.invalid/-/orgs/org-one/catalog/access",
    )


@pytest.mark.parametrize("status", [401, 403, 429])
def test_refusal_is_not_hidden_by_catalog_fallback(routing, monkeypatch, status):
    mr = _mr()
    monkeypatch.setattr(httpx, "post", Mock(return_value=response(status)))
    get = Mock(side_effect=AssertionError("must not fall back"))
    monkeypatch.setattr(httpx, "get", get)
    with pytest.raises(mr.ManagedRouteDenied):
        eligibility(routing.CloudGatewayRouting())
    get.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"org_id": "org-two", "eligible": ["model-a"], "refused": {}},
        {
            "org_id": "org-one",
            "eligible": ["model-a"],
            "refused": {"model-a": "denied"},
        },
        {"org_id": "org-one", "eligible": [], "refused": {}},
        {"org_id": "org-one", "eligible": ["other"], "refused": {}},
        {"org_id": "org-one", "eligible": "model-a", "refused": {}},
        {
            "org_id": "org-one",
            "workspace_id": "ws-other",
            "eligible": ["model-a"],
            "refused": {},
        },
    ],
)
def test_ambiguous_eligibility_refuses_without_fallback(routing, monkeypatch, payload):
    mr = _mr()
    monkeypatch.setattr(httpx, "post", Mock(return_value=response(**payload)))
    get = Mock(side_effect=AssertionError("must not fall back"))
    monkeypatch.setattr(httpx, "get", get)
    with pytest.raises(mr.ManagedRouteDenied) as refused:
        eligibility(routing.CloudGatewayRouting())
    assert refused.value.code == "MANAGED_ROUTE_UNAVAILABLE"
    assert refused.value.retryable is True
    get.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data": [{"id": "model-a", "managed": "true"}]},
        {
            "data": [
                {"id": "model-a", "managed": True},
                {"id": "model-a", "managed": False},
            ]
        },
        {"data": [{"name": "model-a", "managed": True}]},
    ],
)
def test_ambiguous_catalog_refuses(routing, monkeypatch, payload):
    mr = _mr()
    monkeypatch.setattr(httpx, "post", Mock(return_value=response(404)))
    monkeypatch.setattr(httpx, "get", Mock(return_value=response(**payload)))
    with pytest.raises(mr.ManagedRouteDenied) as refused:
        eligibility(routing.CloudGatewayRouting())
    assert refused.value.retryable is True


def test_both_routes_unavailable_refuse_and_do_not_cache(routing, monkeypatch):
    mr = _mr()
    post = Mock(side_effect=httpx.ConnectError("private transport detail"))
    get = Mock(side_effect=httpx.ConnectError("private transport detail"))
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", get)
    port = routing.CloudGatewayRouting()
    for _ in range(2):
        with pytest.raises(mr.ManagedRouteDenied) as refused:
            eligibility(port)
        assert "private transport detail" not in str(refused.value)
    assert post.call_count == get.call_count == 2


@pytest.mark.parametrize(
    "workspace,models",
    [
        (None, ("model-a",)),
        ("", ("model-a",)),
        ("ws-one", ()),
        ("ws-one", ("model-a", None)),
    ],
)
def test_missing_identity_or_invalid_model_count_never_sends(
    routing, monkeypatch, workspace, models
):
    mr = _mr()
    post = Mock(side_effect=AssertionError("invalid request sent"))
    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(mr.ManagedRouteDenied):
        eligibility(routing.CloudGatewayRouting(), workspace=workspace, models=models)
    post.assert_not_called()


def test_catalog_eligibility_batches_deduplicates_and_caches(routing, monkeypatch):
    from model_hub.models.custom_models import CustomAIModel

    mr = _mr()
    port = routing.CloudGatewayRouting()
    monkeypatch.setattr(mr, "get_managed_routing_port", lambda: port)
    monkeypatch.setattr(
        CustomAIModel.objects,
        "filter",
        Mock(return_value=SimpleNamespace(values_list=lambda *a, **kw: [])),
    )
    org, ws = "org-one", "ws-one"
    names = [f"model-{i:03d}" for i in range(275)]
    catalog = [{"model_name": name, "mode": "chat"} for name in names + names[:10]]

    def answer(url, **kwargs):
        batch = kwargs["json"]["models"]
        assert 1 <= len(batch) <= 100
        return response(
            org_id="org-one",
            eligible=[m for m in batch if m != names[-1]],
            refused={m: "managed_not_enabled" for m in batch if m == names[-1]},
        )

    post = Mock(side_effect=answer)
    monkeypatch.setattr(httpx, "post", post)
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(routing.time, "monotonic", clock)
    for _ in range(2):
        assert mr.managed_model_names(
            organization=org, workspace=ws, models=catalog
        ) == frozenset(names[:-1])
    assert [len(c.kwargs["json"]["models"]) for c in post.call_args_list] == [
        100,
        100,
        75,
    ]
    assert [m for c in post.call_args_list for m in c.kwargs["json"]["models"]] == names
    clock.return_value = 130.0
    assert eligibility(port, models=names + names[:10]) == frozenset(names[:-1])
    assert post.call_count == 6


@pytest.mark.parametrize("failure", ["refusal", "malformed", "fallback-unavailable"])
def test_failed_batch_never_returns_or_caches_partial_eligibility(
    routing, monkeypatch, failure
):
    mr = _mr()
    port = routing.CloudGatewayRouting()
    names = [f"model-{i:03d}" for i in range(101)]
    first = response(org_id="org-one", eligible=names[:100], refused={})
    failed = {
        "refusal": response(403),
        "malformed": response(org_id="other-org", eligible=names[100:], refused={}),
        "fallback-unavailable": response(404),
    }[failure]
    post = Mock(
        side_effect=[
            first,
            failed,
            first,
            response(org_id="org-one", eligible=names[100:], refused={}),
        ]
    )
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", Mock(return_value=response(503)))
    with pytest.raises(mr.ManagedRouteDenied):
        eligibility(port, models=names)
    assert eligibility(port, models=names) == frozenset(names)
    assert post.call_count == 4


def bind_model(port, monkeypatch):
    mr = _mr()
    monkeypatch.setattr(mr, "get_managed_routing_port", lambda: port)
    monkeypatch.setattr(mr, "_require_workspace_in_organization", Mock())
    return mr.bind_managed_route(
        organization_id="org-one",
        workspace_id="ws-one",
        model_name="model-a",
        provider="fixture-provider",
        operation=mr.OP_RUN_PROMPT,
    )


@pytest.mark.parametrize(
    "code,message_key",
    [
        ("managed_not_enabled", "MANAGED_CREDITS_OFF"),
        ("managed_model_not_allowed", "MANAGED_MODEL_NOT_PERMITTED"),
        ("billing_mode_restricted", "MANAGED_BILLING_RESTRICTED"),
    ],
)
def test_binding_names_eligibility_refusal_and_keeps_cached_reason(
    routing, monkeypatch, code, message_key
):
    from tfc.utils.error_codes import MANAGED_REFUSAL_CONTRACT, get_error_message

    mr = _mr()
    monkeypatch.setattr(routing.time, "monotonic", Mock(return_value=100.0))
    post = Mock(
        return_value=response(org_id="org-one", eligible=[], refused={"model-a": code})
    )
    monkeypatch.setattr(httpx, "post", post)
    get = Mock(side_effect=AssertionError("explicit refusal must not fall back"))
    monkeypatch.setattr(httpx, "get", get)
    port = routing.CloudGatewayRouting()
    for _ in range(2):
        with pytest.raises(mr.ModelRouteUnavailable) as refused:
            bind_model(port, monkeypatch)
        assert str(refused.value) == get_error_message(message_key)
        assert code not in str(refused.value)
        assert refused.value.code == "MODEL_ROUTE_UNAVAILABLE"
        assert refused.value.provider == "fixture-provider"
    assert MANAGED_REFUSAL_CONTRACT[(403, code)]["message_key"] == message_key
    post.assert_called_once()
    get.assert_not_called()
    # Eligibility-only readers must still receive a boolean, not an exception.
    assert (
        mr.is_managed_eligible(
            organization_id="org-one", workspace_id="ws-one", model_name="model-a"
        )
        is False
    )
    post.assert_called_once()


@pytest.mark.parametrize(
    "code",
    ["unknown private gateway text", "permission_denied", "managed_credits_exhausted"],
)
def test_binding_unknown_eligibility_code_keeps_generic_copy(
    routing, monkeypatch, code
):
    mr = _mr()
    monkeypatch.setattr(
        httpx,
        "post",
        Mock(
            return_value=response(
                org_id="org-one",
                eligible=[],
                refused={"model-a": code},
            )
        ),
    )
    with pytest.raises(mr.ModelRouteUnavailable) as refused:
        bind_model(routing.CloudGatewayRouting(), monkeypatch)
    assert str(refused.value) == mr.NOT_CONFIGURED_MESSAGE.format(
        provider="fixture-provider"
    )
    assert code not in str(refused.value)


def test_binding_catalog_refusal_keeps_generic_copy(routing, monkeypatch):
    mr = _mr()
    post = Mock(return_value=response(404))
    get = Mock(return_value=response(data=[{"id": "model-a", "managed": False}]))
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(routing.time, "monotonic", Mock(return_value=100.0))
    port = routing.CloudGatewayRouting()
    for _ in range(2):
        with pytest.raises(mr.ModelRouteUnavailable) as refused:
            bind_model(port, monkeypatch)
        assert str(refused.value) == mr.NOT_CONFIGURED_MESSAGE.format(
            provider="fixture-provider"
        )
    post.assert_called_once()
    get.assert_called_once()


def test_expired_eligibility_reason_does_not_leak_into_catalog_fallback(
    routing, monkeypatch
):
    from tfc.utils.error_codes import get_error_message

    mr = _mr()
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(routing.time, "monotonic", clock)
    post = Mock(
        side_effect=[
            response(
                org_id="org-one",
                eligible=[],
                refused={"model-a": "managed_not_enabled"},
            ),
            response(404),
        ]
    )
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", Mock(return_value=response(data=[])))
    port = routing.CloudGatewayRouting()
    with pytest.raises(mr.ModelRouteUnavailable) as refused:
        bind_model(port, monkeypatch)
    assert str(refused.value) == get_error_message("MANAGED_CREDITS_OFF")
    clock.return_value = 130.0
    with pytest.raises(mr.ModelRouteUnavailable) as refused:
        bind_model(port, monkeypatch)
    assert str(refused.value) == mr.NOT_CONFIGURED_MESSAGE.format(
        provider="fixture-provider"
    )
    assert post.call_count == 2


def test_batched_eligibility_caches_each_models_refusal(routing, monkeypatch):
    names = [f"model-{i:03d}" for i in range(101)]
    reasons = {names[0]: "managed_not_enabled", names[-1]: "managed_model_not_allowed"}

    def answer(url, **kwargs):
        batch = kwargs["json"]["models"]
        return response(
            org_id="org-one",
            eligible=[name for name in batch if name not in reasons],
            refused={name: reasons[name] for name in batch if name in reasons},
        )

    post = Mock(side_effect=answer)
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(routing.time, "monotonic", Mock(return_value=100.0))
    port = routing.CloudGatewayRouting()
    first = eligibility(port, models=names)
    second = eligibility(port, models=reversed(names))
    assert first == second == frozenset(set(names) - reasons.keys())
    assert first.refused == second.refused == reasons
    with pytest.raises(TypeError):
        first.refused[names[0]] = "billing_mode_restricted"
    assert post.call_count == 2


@pytest.fixture
def startup(monkeypatch, config):
    ledger = _ledger()
    mr = _mr()
    route_set = Mock()
    ledger_set = Mock()
    log = Mock()
    monkeypatch.setattr(mr, "set_managed_routing_port", route_set)
    monkeypatch.setattr(ledger, "configure_credit_ledger", ledger_set)
    monkeypatch.setattr(usage_apps, "logger", log)
    monkeypatch.setattr(usage_apps.post_migrate, "connect", Mock())
    app = usage_apps.UsageConfig("ee.usage", importlib.import_module("ee.usage"))
    return SimpleNamespace(app=app, route_set=route_set, ledger_set=ledger_set, log=log)


def ledger_import(monkeypatch, *, missing=False):
    original = importlib.import_module
    factory = Mock(return_value=object())

    def load(name, *args, **kwargs):
        if name == "ee.usage.services.gateway_metered_ledger":
            if missing:
                raise ImportError("fixture unavailable")
            return SimpleNamespace(GatewayMeteredLedger=factory)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", load)
    return factory


def test_ready_installs_both_ports_only_after_lazy_ledger_import(startup, monkeypatch):
    factory = ledger_import(monkeypatch)
    startup.app.ready()
    assert type(startup.route_set.call_args.args[0]).__name__ == "CloudGatewayRouting"
    startup.ledger_set.assert_called_once_with(factory.return_value)
    startup.log.info.assert_called_once_with("managed_routing=on reason=ready")


def test_missing_ledger_registers_neither_port(startup, monkeypatch):
    ledger_import(monkeypatch, missing=True)
    startup.app.ready()
    startup.route_set.assert_not_called()
    startup.ledger_set.assert_not_called()
    startup.log.info.assert_called_once_with(
        "managed_routing=off reason=ledger_unavailable"
    )


@pytest.mark.parametrize("enabled", [False, "false", "0", "garbage"])
def test_an_explicit_false_or_odd_switch_value_turns_routing_off(
    startup, config, enabled
):
    config["FI_MANAGED_ROUTING_ENABLED"] = enabled
    startup.app.ready()
    startup.route_set.assert_not_called()
    startup.ledger_set.assert_not_called()
    startup.log.info.assert_called_once_with("managed_routing=off reason=disabled")


@pytest.mark.parametrize("enabled", [None, ""])
def test_unset_switch_starts_on_in_cloud(startup, config, monkeypatch, enabled):
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    if enabled is None:
        config.pop("FI_MANAGED_ROUTING_ENABLED")
    else:
        config["FI_MANAGED_ROUTING_ENABLED"] = enabled
    factory = ledger_import(monkeypatch)
    startup.app.ready()
    startup.ledger_set.assert_called_once_with(factory.return_value)
    startup.log.info.assert_called_once_with("managed_routing=on reason=ready")


@pytest.mark.parametrize(
    "name", ["AGENTCC_INTERNAL_SERVICE_TOKEN", "AGENTCC_INTERNAL_SERVICE_URL"]
)
def test_missing_service_configuration_registers_neither(startup, config, name):
    config.pop(name)
    startup.app.ready()
    startup.route_set.assert_not_called()
    startup.ledger_set.assert_not_called()
    startup.log.info.assert_called_once_with(
        "managed_routing=off reason=service_unconfigured"
    )


def test_gateway_access_failure_is_value_free(startup, monkeypatch):
    monkeypatch.setattr(
        gateway,
        "require_gateway_access",
        Mock(side_effect=RuntimeError("private detail")),
    )
    startup.app.ready()
    startup.route_set.assert_not_called()
    startup.ledger_set.assert_not_called()
    startup.log.info.assert_called_once_with(
        "managed_routing=off reason=gateway_unavailable"
    )


def test_ee_install_starts_on_when_configured(startup, monkeypatch):
    # No org claim is needed: the credential names its own organization.
    monkeypatch.setattr(gateway, "_deployment_mode", lambda: "ee")
    factory = ledger_import(monkeypatch)
    startup.app.ready()
    startup.ledger_set.assert_called_once_with(factory.return_value)
    startup.log.info.assert_called_once_with("managed_routing=on reason=ready")
