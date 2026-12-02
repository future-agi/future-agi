"""Guardrail and alerting settings may not choose a gateway outbound address."""

from unittest.mock import patch

import pytest
from django.test import override_settings

from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services.outbound_settings import (
    alerting_settings_error,
    guardrail_settings_error,
    url_error,
)
from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV
from agentcc.tests.test_guardrail_key_policies_round5 import _key

HOOK = "guardrails.checks.custom-hook.config"
CHANNEL = "alerting.channels[0]"
OUTBOUND_ENDPOINT = "https://outbound.example.com/v2/guard"


@pytest.fixture(autouse=True)
def _private_urls_not_allowed(monkeypatch):
    monkeypatch.delenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, raising=False)


def _check(config):
    return {"enabled": True, "action": "block", "confidence_threshold": 0.8, **config}


def _named(name, config):
    return {"checks": {name: _check({"config": config})}}


def _hook(config):
    return _named("custom-hook", config)


def _channel(**channel):
    return {"channels": [{"name": "ops", "type": "webhook", **channel}]}


def _stored_lakera(enabled):
    """Settings a version saved before outbound addresses were checked."""
    lakera = _check({"enabled": enabled, "config": {"endpoint": OUTBOUND_ENDPOINT}})
    return {"checks": {"lakera-guard": lakera}}


# (field, submitted value, a part of it no error may repeat, field path)
REFUSED = [
    (
        "guardrails",
        _hook({"url": "https://198.51.100.7/hook"}),
        "198.51.100.7",
        f"{HOOK}.url",
    ),
    (
        "guardrails",
        _hook({"url": "https://api.lakera.ai/v2/guard"}),
        "api.lakera.ai",
        f"{HOOK}.url",
    ),
    (
        "guardrails",
        _hook({"base_url": "https://outbound.example.com/v1"}),
        "outbound.example.com",
        f"{HOOK}.base_url",
    ),
    (
        "guardrails",
        _hook({"Endpoint": "http://api.lakera.ai/v2"}),
        "http://api",
        f"{HOOK}.Endpoint",
    ),
    (
        "guardrails",
        _hook({"webhook_url": "https://api.lakera.ai:8443/"}),
        "8443",
        f"{HOOK}.webhook_url",
    ),
    (
        "guardrails",
        _hook({"api_base": "https://user-part@api.lakera.ai/"}),
        "user-part",
        f"{HOOK}.api_base",
    ),
    (
        "guardrails",
        _hook({"headers": {"X-Synthetic": "synthetic-header-value"}}),
        "synthetic-header-value",
        f"{HOOK}.headers",
    ),
    (
        "guardrails",
        _hook({"api_key": "${SYNTHETIC_NAME}"}),
        "SYNTHETIC_NAME",
        f"{HOOK}.api_key",
    ),
    (
        "guardrails",
        _hook({"${SYNTHETIC_KEY}": "synthetic"}),
        "SYNTHETIC_KEY",
        f"{HOOK} must not have a key",
    ),
    (
        "guardrails",
        _hook({"region": "x.example.com/"}),
        "x.example.com",
        f"{HOOK}.region",
    ),
    (
        "guardrails",
        _hook({"domain": "pangea.example.com"}),
        "pangea.example.com",
        f"{HOOK}.domain",
    ),
    (
        "guardrails",
        _hook({"cloud": "zscaler.example.com"}),
        "zscaler.example.com",
        f"{HOOK}.cloud",
    ),
    (
        "guardrails",
        {
            "rules": [
                {
                    "name": "custom-hook",
                    "config": {"base_url": "https://outbound.example.com/"},
                }
            ]
        },
        "outbound.example.com",
        "guardrails.rules[0].config.base_url",
    ),
    (
        "guardrails",
        {
            "key_policies": [
                {
                    "checks": {
                        "custom-hook": {"config": {"endpoint": OUTBOUND_ENDPOINT}}
                    }
                }
            ]
        },
        "outbound.example.com",
        "guardrails.key_policies[0].checks.custom-hook.config.endpoint",
    ),
    (
        "alerting",
        _channel(url="http://example.com/hook"),
        "example.com/hook",
        f"{CHANNEL}.url",
    ),
    (
        "alerting",
        _channel(url="https://203.0.113.9/hook"),
        "203.0.113.9",
        f"{CHANNEL}.url",
    ),
    (
        "alerting",
        _channel(url="https://hook.example.internal/a"),
        "example.internal",
        f"{CHANNEL}.url",
    ),
    (
        "alerting",
        _channel(url="https://hook.example.local/a"),
        "example.local",
        f"{CHANNEL}.url",
    ),
    (
        "alerting",
        _channel(url="https://hook.synthetic.svc/a"),
        "synthetic.svc",
        f"{CHANNEL}.url",
    ),
    (
        "alerting",
        _channel(url="https://hook.localhost/a"),
        "hook.localhost",
        f"{CHANNEL}.url",
    ),
    ("alerting", _channel(url="https://hookhost/a"), "hookhost", f"{CHANNEL}.url"),
    (
        "alerting",
        {"channels": {"ops": {"type": "webhook", "url": "https://hookhost/a"}}},
        "hookhost",
        "alerting.channels.ops.url",
    ),
    (
        "alerting",
        _channel(type="slack", url="https://slack.example.com/services/a"),
        "slack.example.com",
        f"{CHANNEL}.url",
    ),
    (
        "alerting",
        _channel(type="slack", url="https://hooks.slack.com:8443/services/a"),
        "8443",
        f"{CHANNEL}.url",
    ),
    (
        "alerting",
        _channel(url="https://example.com/hook", headers={"X-Key": "${SYNTHETIC}"}),
        "SYNTHETIC",
        f"{CHANNEL}.headers.X-Key",
    ),
]


def _versions(user):
    return list(
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=user.organization
        ).values_list("version", "is_active")
    )


def _assert_refused(response, path, leaf):
    body = response.content.decode()
    assert response.status_code == 400, response.json()
    assert path in body
    assert leaf not in body


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "https://198.51.100.7/",
        "https://[2001:db8::1]/",
        "https://3221225985/",
        "https://api.lakera.ai:444/",
        "https://a@api.lakera.ai/",
        "http://api.lakera.ai/",
        "https://api.lakera.ai\\@example.com/",
        "https://example.com/",
        42,
    ],
)
def test_guardrail_url_refused(value):
    assert url_error(value, frozenset({"api.lakera.ai"}))


@pytest.mark.unit
@pytest.mark.parametrize(
    "value", ["https://api.lakera.ai/v2/guard", "https://api.lakera.ai:443/"]
)
def test_guardrail_url_allowed(value):
    assert url_error(value, frozenset({"api.lakera.ai"})) is None


@pytest.mark.unit
@override_settings(BASE_URL="https://platform.example.com")
def test_platform_host_is_allowed_only_for_base_url():
    allowed = _hook({"base_url": "https://platform.example.com/"})
    assert guardrail_settings_error(allowed) is None
    for key in ("endpoint", "api_base", "webhook_url"):
        refused = _hook({key: "https://platform.example.com/"})
        assert guardrail_settings_error(refused) == (
            f"{HOOK}.{key} must use an allowed host"
        )


@pytest.mark.unit
def test_vendor_defaults_and_settings_without_addresses_pass():
    assert guardrail_settings_error(_hook({"region": "eu-west-1"})) is None
    assert guardrail_settings_error(_hook({"domain": "aws.us.pangea.cloud"})) is None
    assert guardrail_settings_error(_hook({"cloud": "zscaler.net"})) is None
    assert guardrail_settings_error(_hook({"url": "", "headers": {}})) is None
    assert alerting_settings_error(_channel(url="https://example.com/hook")) is None
    slack = _channel(type="slack", url="https://hooks.slack.com/services/a")
    assert alerting_settings_error(slack) is None


@pytest.mark.unit
def test_bedrock_endpoint_may_name_any_region():
    regional = "https://bedrock-runtime.eu-west-1.amazonaws.com"
    assert guardrail_settings_error(_hook({"endpoint": regional})) is None
    for host in (
        "bedrock-runtime.eu-west-1.example.amazonaws.com",
        "bedrock-runtime.eu_west.amazonaws.com",
        "other.eu-west-1.amazonaws.com",
    ):
        refused = _hook({"endpoint": f"https://{host}/"})
        assert guardrail_settings_error(refused) == (
            f"{HOOK}.endpoint must use an allowed host"
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "prefix ${SYNTHETIC} suffix",
        "${synthetic-partial",
        "synthetic-partial}",
        "$SYNTHETIC",
    ],
)
def test_text_that_is_not_a_whole_reference_is_kept(value):
    blocklist = _named("keyword-blocklist", {"words": [value]})
    patterns = _named("input-validation", {"deny_patterns": [value]})
    assert guardrail_settings_error(blocklist) is None
    assert guardrail_settings_error(patterns) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "host",
    [
        "kubernetes.default",
        "localhost.localdomain",
        "synthetic.localdomain",
        "synthetic.cluster",
        "localhost",
    ],
)
def test_alert_hosts_a_local_resolver_answers_are_refused(host):
    assert alerting_settings_error(_channel(url=f"https://{host}/a")) == (
        f"{CHANNEL}.url must use a public host name"
    )


@pytest.mark.unit
def test_private_url_opt_in_allows_network_names_for_alerts(monkeypatch):
    monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, "true")
    for host in ("hook.example.internal", "hook.example.local", "hookhost"):
        assert alerting_settings_error(_channel(url=f"https://{host}/a")) is None
    for host in (
        "localhost",
        "hook.localhost",
        "localhost.localdomain",
        "metadata.google.internal",
    ):
        assert alerting_settings_error(_channel(url=f"https://{host}/a")) == (
            f"{CHANNEL}.url must use a public host name"
        )
    assert alerting_settings_error(_channel(url="https://198.51.100.7/a")) == (
        f"{CHANNEL}.url must use a host name, not an address"
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("field,value,leaf,path", REFUSED)
def test_refused_on_create(auth_client, user, field, value, leaf, path):
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    ) as push:
        response = auth_client.post(
            "/agentcc/org-configs/", {field: value}, format="json"
        )
    _assert_refused(response, path, leaf)
    push.assert_not_called()
    assert _versions(user) == []


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("field,value,leaf,path", REFUSED)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_refused_on_update(push, auth_client, user, field, value, leaf, path):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/", {field: value}, format="json"
    )
    _assert_refused(response, path, leaf)
    push.assert_not_called()
    assert _versions(user) == [(1, True)]


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_refused_on_update_guardrail(push, auth_client, user):
    response = auth_client.post(
        "/agentcc/gateways/default/update-guardrail/",
        {
            "name": "custom-hook",
            "config": {"enabled": True, "config": {"url": "https://198.51.100.7/"}},
        },
        format="json",
    )
    _assert_refused(response, "config.config.url", "198.51.100.7")
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "route,payload",
    [
        ("update-guardrail", {"name": "lakera-guard", "config": {"enabled": True}}),
        ("toggle-guardrail", {"name": "lakera-guard", "enabled": True}),
    ],
)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_stored_check_is_not_turned_on_unchecked(
    push, auth_client, user, route, payload
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails=_stored_lakera(enabled=False),
    )
    response = auth_client.post(
        f"/agentcc/gateways/default/{route}/", payload, format="json"
    )
    _assert_refused(
        response,
        "guardrails.checks.lakera-guard.config.endpoint",
        "outbound.example.com",
    )
    push.assert_not_called()
    assert _versions(user) == [(1, True)]


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_stored_rule_is_not_toggled_on_unchecked(push, auth_client, user):
    rule = {
        "name": "custom-hook",
        "enabled": False,
        "config": {"base_url": "https://outbound.example.com/"},
    }
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={"rules": [rule]},
    )
    response = auth_client.post(
        "/agentcc/gateways/default/toggle-guardrail/",
        {"name": "custom-hook", "enabled": True},
        format="json",
    )
    _assert_refused(
        response, "guardrails.rules[0].config.base_url", "outbound.example.com"
    )
    push.assert_not_called()
    assert _versions(user) == [(1, True)]


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_stored_check_can_still_be_turned_off(push, auth_client, user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails=_stored_lakera(enabled=True),
    )
    response = auth_client.post(
        "/agentcc/gateways/default/toggle-guardrail/",
        {"name": "lakera-guard", "enabled": False},
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert [v for v, active in _versions(user) if active] == [2]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "config,leaf,path",
    [
        ({"url": "https://198.51.100.7/hook"}, "198.51.100.7", "checks[0].config.url"),
        (
            {"api_key": "${SYNTHETIC_NAME}"},
            "SYNTHETIC_NAME",
            "checks[0].config.api_key",
        ),
        (
            {"headers": {"Host": "synthetic-host-value"}},
            "synthetic-host-value",
            "checks[0].config.headers",
        ),
    ],
)
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_policy_checks_refused_on_create_and_update(
    sync, push, auth_client, user, config, leaf, path
):
    checks = [{"name": "custom-hook", "enabled": True, "config": config}]
    created = auth_client.post(
        "/agentcc/guardrail-policies/",
        {"name": "synthetic-policy", "scope": "global", "checks": checks},
        format="json",
    )
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization, name="synthetic-saved", checks=[]
    )
    patched = auth_client.patch(
        f"/agentcc/guardrail-policies/{policy.id}/", {"checks": checks}, format="json"
    )
    replaced = auth_client.put(
        f"/agentcc/guardrail-policies/{policy.id}/",
        {"name": "synthetic-saved", "scope": "global", "checks": checks},
        format="json",
    )
    for response in (created, patched, replaced):
        _assert_refused(response, path, leaf)
    policy.refresh_from_db()
    assert policy.checks == []
    push.assert_not_called()
    sync.assert_not_called()


def _stored_policy(org, **fields):
    checks = [
        {
            "name": "lakera-guard",
            "enabled": True,
            "config": {"endpoint": OUTBOUND_ENDPOINT},
        }
    ]
    return AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=org, name="saved-before-checks", checks=checks, **fields
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "stored,change",
    [
        ({"scope": "global", "is_active": False}, {"is_active": True}),
        ({"scope": "project", "is_active": True}, {"scope": "global"}),
    ],
)
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_stored_policy_checks_are_not_made_live_unchecked(
    sync, push, auth_client, user, stored, change
):
    policy = _stored_policy(user.organization, **stored)
    response = auth_client.patch(
        f"/agentcc/guardrail-policies/{policy.id}/", change, format="json"
    )
    _assert_refused(response, "checks[0].config.endpoint", "outbound.example.com")
    policy.refresh_from_db()
    assert (policy.scope, policy.is_active) == (stored["scope"], stored["is_active"])
    push.assert_not_called()
    sync.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_stored_policy_can_still_be_deactivated(sync, push, auth_client, user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    policy = _stored_policy(user.organization, scope="global", is_active=True)
    response = auth_client.patch(
        f"/agentcc/guardrail-policies/{policy.id}/",
        {"is_active": False},
        format="json",
    )
    assert response.status_code == 200, response.json()
    policy.refresh_from_db()
    assert not policy.is_active


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_apply_refuses_stored_key_policy_checks(sync, push, auth_client, user):
    key = _key(user.organization)
    policy = _stored_policy(
        user.organization, scope="key", applied_keys=[str(key.id)], is_active=True
    )
    response = auth_client.post(
        f"/agentcc/guardrail-policies/{policy.id}/apply/",
        {"key_ids": [str(key.id)]},
        format="json",
    )
    _assert_refused(response, "checks[0].config.endpoint", "outbound.example.com")
    push.assert_not_called()
    sync.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
def test_allowed_vendor_host_is_accepted(auth_client, user):
    guardrails = {
        "checks": {
            "lakera-guard": _check(
                {"config": {"endpoint": "https://api.lakera.ai/v2/guard"}}
            )
        }
    }
    alerting = _channel(type="slack", url="https://hooks.slack.com/services/a")
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        created = auth_client.post(
            "/agentcc/org-configs/",
            {"guardrails": guardrails, "alerting": alerting},
            format="json",
        )
    assert created.status_code == 200, created.json()
    with patch("agentcc.views.gateway.push_org_config", return_value=True):
        patched = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"guardrails": guardrails, "alerting": alerting},
            format="json",
        )
    assert patched.status_code == 200, patched.json()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    endpoint = config.guardrails["checks"]["lakera-guard"]["config"]["endpoint"]
    assert endpoint == "https://api.lakera.ai/v2/guard"


@pytest.mark.integration
@pytest.mark.api
def test_existing_settings_without_addresses_still_save(auth_client, user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={
            "checks": {"pii-detection": _check({"config": {"entities": ["email"]}})}
        },
        alerting=_channel(url="https://example.com/hook"),
    )
    with patch("agentcc.views.gateway.push_org_config", return_value=True):
        patched = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"guardrails": {"fail_open": True}},
            format="json",
        )
    assert patched.status_code == 200, patched.json()
    settings = auth_client.get("/agentcc/org-configs/active/").json()["result"]
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        saved = auth_client.post(
            "/agentcc/org-configs/",
            {"guardrails": settings["guardrails"], "alerting": settings["alerting"]},
            format="json",
        )
    assert saved.status_code == 200, saved.json()
    assert [v for v, active in _versions(user) if active] == [3]


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_config_checks_only_the_sections_it_changes(push, auth_client, user):
    stored_alerting = _channel(url="https://hookhost/a")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails=_stored_lakera(enabled=True),
        alerting=stored_alerting,
    )
    alerting = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {"alerting": _channel(url="https://example.com/hook")},
        format="json",
    )
    assert alerting.status_code == 200, alerting.json()
    guardrails = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {"guardrails": {"fail_open": True}},
        format="json",
    )
    _assert_refused(
        guardrails,
        "guardrails.checks.lakera-guard.config.endpoint",
        "outbound.example.com",
    )
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.version == 2
    assert config.guardrails == _stored_lakera(enabled=True)
    assert config.alerting == _channel(url="https://example.com/hook")


@pytest.mark.integration
@pytest.mark.api
def test_older_version_with_outbound_address_is_not_activated(auth_client, user):
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=False,
        guardrails=_hook({"url": "https://198.51.100.7/hook"}),
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=2, is_active=True
    )
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    ) as push:
        response = auth_client.post(f"/agentcc/org-configs/{old.id}/activate/")
    _assert_refused(response, f"{HOOK}.url", "198.51.100.7")
    push.assert_not_called()
    old.refresh_from_db()
    assert not old.is_active
