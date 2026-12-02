"""Guardrail and alerting settings may name only public https outbound addresses."""

import socket
import threading
from unittest.mock import patch

import pytest
from django.test import override_settings

from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services import outbound_settings
from agentcc.services.outbound_settings import (
    alerting_settings_error,
    guardrail_settings_error,
    url_error,
)
from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV
from agentcc.tests.test_guardrail_key_policies_round5 import _key

HOOK = "guardrails.checks.custom-hook.config"
AZURE = "guardrails.checks.azure-content-safety.config"
FUTUREAGI = "guardrails.checks.futureagi-eval.config"
CHANNEL = "alerting.channels[0]"
OUTBOUND_ENDPOINT = "https://outbound.example.com/v2/guard"
CUSTOM_ENDPOINT = "https://contoso-guard.example.com/"
PLATFORM = "https://platform.example.com"
# A public answer for the patched resolver; Python counts the documentation
# ranges as private.
PUBLIC = "104.18.6.192"
# What the patched resolver answers. Any other name does not resolve.
ANSWERS = {
    "api.lakera.ai": [PUBLIC],
    "hooks.slack.com": [PUBLIC],
    "example.com": [PUBLIC],
    "contoso-guard.example.com": [PUBLIC],
    "platform.example.com": [PUBLIC],
    "bedrock-runtime.eu-west-1.amazonaws.com": [PUBLIC],
    "ai-guard.aws.us.pangea.cloud": [PUBLIC],
    "api.zscaler.net": [PUBLIC],
    "outbound.example.com": ["10.0.0.5"],
    "metadata-guard.example.com": ["169.254.169.254"],
    "ai-guard.pangea.example.com": ["10.0.0.5"],
    "api.zscaler.example.com": ["10.0.0.5"],
}
NOT_PUBLIC = "must resolve only to public addresses"
NOT_LOCAL = "must not resolve to a loopback, link-local or metadata address"


@pytest.fixture(autouse=True)
def _private_urls_not_allowed(monkeypatch):
    monkeypatch.delenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, raising=False)


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    """Answer the settings checks' lookups from a copy of ``ANSWERS``.

    Only the lookups in outbound_settings are replaced. A test may change the
    returned mapping to change an answer.
    """
    answers = {host: list(addresses) for host, addresses in ANSWERS.items()}

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if "" in host.split("."):
            # The real resolver's name encoding refuses an empty label.
            raise UnicodeError("label empty or too long")
        if host not in answers:
            raise socket.gaierror(socket.EAI_NONAME, "no such host")
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, port),
            )
            for address in answers[host]
        ]

    monkeypatch.setattr(outbound_settings, "getaddrinfo", fake_getaddrinfo)
    return answers


def _check(config):
    return {"enabled": True, "action": "block", "confidence_threshold": 0.8, **config}


def _named(name, config):
    return {"checks": {name: _check({"config": config})}}


def _hook(config):
    return _named("custom-hook", config)


def _azure(config):
    return _named("azure-content-safety", config)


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
        _hook({"url": "https://outbound.example.com/hook"}),
        "outbound.example.com",
        f"{HOOK}.url",
    ),
    (
        "guardrails",
        _hook({"endpoint": "https://metadata-guard.example.com/v1"}),
        "metadata-guard.example.com",
        f"{HOOK}.endpoint",
    ),
    (
        "guardrails",
        _named("futureagi-eval", {"base_url": CUSTOM_ENDPOINT}),
        "contoso-guard.example.com",
        f"{FUTUREAGI}.base_url",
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
        _channel(url="https://outbound.example.com/hook"),
        "outbound.example.com",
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
    ("value", "reason"),
    [
        ("https://198.51.100.7/", "must use a host name, not an address"),
        ("https://[2001:db8::1]/", "must use a host name, not an address"),
        ("https://3221225985/", "must use a host name, not an address"),
        ("https://127.1/", "must use a host name, not an address"),
        ("https://0x7f.1/", "must use a host name, not an address"),
        ("https://api.lakera.ai:444/", "must not set a port other than 443"),
        ("https://a@api.lakera.ai/", "must not contain user information"),
        ("http://api.lakera.ai/", "must be an https URL"),
        ("https://api.lakera.ai\\@example.com/", "must be an https URL"),
        (42, "must be an https URL"),
    ],
)
def test_guardrail_url_refused(value, reason):
    # No allowlist: each URL is refused for its own reason, before any lookup.
    assert url_error(value, resolve=False) == reason


@pytest.mark.unit
def test_guardrail_url_outside_the_allowlist_is_refused():
    assert url_error("https://example.com/", frozenset({"api.lakera.ai"})) == (
        "must use an allowed host"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "value", ["https://api.lakera.ai/v2/guard", "https://api.lakera.ai:443/"]
)
def test_guardrail_url_allowed(value):
    assert url_error(value, frozenset({"api.lakera.ai"})) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "key", ["url", "base_url", "endpoint", "webhook_url", "api_base", "Endpoint"]
)
@pytest.mark.parametrize(
    "value", [CUSTOM_ENDPOINT, "https://contoso-guard.example.com:443/v1/guard"]
)
def test_customer_endpoint_on_a_public_host_is_accepted(key, value):
    presidio = _hook({"provider": "presidio", key: value})
    assert guardrail_settings_error(_azure({key: value})) is None
    assert guardrail_settings_error(_named("llama-guard", {key: value})) is None
    assert guardrail_settings_error(presidio) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "addresses",
    [
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["127.0.0.1"],
        ["::1"],
        ["::ffff:10.0.0.5"],
        ["100.100.100.200"],
        [PUBLIC, "10.0.0.5"],
    ],
)
def test_endpoint_resolving_to_a_non_public_address_is_refused(dns, addresses):
    dns["contoso-guard.example.com"] = addresses
    for key in ("endpoint", "url", "base_url"):
        assert guardrail_settings_error(_azure({key: CUSTOM_ENDPOINT})) == (
            f"{AZURE}.{key} {NOT_PUBLIC}"
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    "value", ["https://guard.synthetic.invalid/", "https://guard..example.com/"]
)
def test_customer_endpoint_that_does_not_resolve_is_refused(value):
    assert guardrail_settings_error(_azure({"endpoint": value})) == (
        f"{AZURE}.endpoint could not be resolved"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "value,reason",
    [
        ("https://127.1/", "must use a host name, not an address"),
        ("https://0x7f.1/", "must use a host name, not an address"),
        ("https://[::1]/", "must use a host name, not an address"),
        ("https://metadata.google.internal/", "must use a public host name"),
        ("https://metadata/", "must use a public host name"),
        ("https://guard.synthetic.svc/", "must use a public host name"),
        ("https://guard.synthetic.local/", "must use a public host name"),
        ("https://guard.synthetic.internal/", "must use a public host name"),
        ("https://guard.localhost/", "must use a public host name"),
        ("https://localhost/", "must use a public host name"),
        ("https://guardhost/", "must use a public host name"),
        (
            "https://contoso-guard.example.com:8443/",
            "must not set a port other than 443",
        ),
        ("http://contoso-guard.example.com/", "must be an https URL"),
        (
            "https://user@contoso-guard.example.com/",
            "must not contain user information",
        ),
        ("${SYNTHETIC_ENDPOINT}", "must not be written as '${NAME}'"),
    ],
)
def test_customer_endpoint_host_rules(value, reason):
    assert guardrail_settings_error(_azure({"endpoint": value})) == (
        f"{AZURE}.endpoint {reason}"
    )


@pytest.mark.unit
@pytest.mark.parametrize("host", ["platform.example.com", "api.futureagi.com"])
def test_futureagi_base_url_may_name_the_platform_hosts(host):
    url = {"base_url": f"https://{host}/"}
    with override_settings(BASE_URL=PLATFORM):
        assert guardrail_settings_error(_named("futureagi-eval", url)) is None
        provider = _hook({"provider": "futureagi", **url})
        assert guardrail_settings_error(provider) is None
        entry = {"enabled": True, "config": url}
        assert guardrail_settings_error(entry, path="config") is None


OTHER_HOST = {"base_url": CUSTOM_ENDPOINT}
FUTUREAGI_OTHER_HOST = {"provider": "futureagi", **OTHER_HOST}


@pytest.mark.unit
@pytest.mark.parametrize(
    "value,path",
    [
        (_named("futureagi-eval", OTHER_HOST), FUTUREAGI),
        (_named("futureagi-eval", FUTUREAGI_OTHER_HOST), FUTUREAGI),
        (_hook(FUTUREAGI_OTHER_HOST), HOOK),
        (
            {
                "checks": {
                    "futureagi-eval": {"name": "custom-hook", "config": OTHER_HOST}
                }
            },
            FUTUREAGI,
        ),
        (
            {"rules": [{"name": "futureagi-eval", "config": OTHER_HOST}]},
            "guardrails.rules[0].config",
        ),
        (
            {
                "key_policies": [
                    {
                        "name": "custom-policy",
                        "checks": [{"name": "futureagi-eval", "config": OTHER_HOST}],
                    }
                ]
            },
            "guardrails.key_policies[0].checks[0].config",
        ),
    ],
)
def test_futureagi_base_url_on_another_public_host_is_refused(value, path):
    with override_settings(BASE_URL=PLATFORM):
        assert guardrail_settings_error(value) == (
            f"{path}.base_url must use an allowed host"
        )


@pytest.mark.unit
def test_check_name_decides_a_base_url_with_no_provider():
    entry = {"enabled": True, "config": OTHER_HOST}
    named = {**entry, "name": "crowdstrike-aidr"}
    refused = "config.config.base_url must use an allowed host"
    with override_settings(BASE_URL=PLATFORM):
        # A check whose stored name is not known here counts as Future AGI;
        # a name inside the submitted entry does not change that.
        assert guardrail_settings_error(entry, "config") == refused
        assert guardrail_settings_error(named, "config") == refused
        as_futureagi = guardrail_settings_error(entry, "config", "futureagi-eval")
        assert as_futureagi == refused
        as_crowdstrike = guardrail_settings_error(entry, "config", "crowdstrike-aidr")
        assert as_crowdstrike is None
        crowdstrike = _named("crowdstrike-aidr", OTHER_HOST)
        assert guardrail_settings_error(crowdstrike) is None
        other = _named("futureagi-eval", {"provider": "crowdstrike", **OTHER_HOST})
        assert guardrail_settings_error(other) is None


@pytest.mark.unit
def test_vendor_defaults_and_settings_without_addresses_pass():
    assert guardrail_settings_error(_hook({"region": "eu-west-1"})) is None
    assert guardrail_settings_error(_hook({"domain": "aws.us.pangea.cloud"})) is None
    assert guardrail_settings_error(_hook({"cloud": "zscaler.net"})) is None
    assert guardrail_settings_error(_hook({"url": "", "headers": {}})) is None
    regional = "https://bedrock-runtime.eu-west-1.amazonaws.com"
    assert guardrail_settings_error(_hook({"endpoint": regional})) is None
    assert alerting_settings_error(_channel(url="https://example.com/hook")) is None
    slack = _channel(type="slack", url="https://hooks.slack.com/services/a")
    assert alerting_settings_error(slack) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "config,reason",
    [
        ({"domain": "pangea.example.com"}, NOT_PUBLIC),
        ({"cloud": "zscaler.example.com"}, NOT_PUBLIC),
        ({"domain": "unknown.example.com"}, "could not be resolved"),
        ({"domain": "pangea.example.com/x"}, "must be a host name"),
        ({"cloud": "user@zscaler.net"}, "must be a host name"),
        ({"cloud": "zscaler.net:8443"}, "must be a host name"),
        ({"domain": 42}, "must be a host name"),
        ({"cloud": "127.0.0.1"}, "must use a host name, not an address"),
        ({"domain": "synthetic.internal"}, "must use a public host name"),
    ],
)
def test_domain_and_cloud_must_build_a_public_host(config, reason):
    (key,) = config
    assert guardrail_settings_error(_hook(config)) == f"{HOOK}.{key} {reason}"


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
def test_alert_hosts_must_resolve_to_public_addresses(dns):
    assert alerting_settings_error(_channel(url="https://example.com/a")) is None
    private = _channel(url="https://outbound.example.com/a")
    assert alerting_settings_error(private) == f"{CHANNEL}.url {NOT_PUBLIC}"
    unknown = _channel(url="https://hook.synthetic.invalid/a")
    assert alerting_settings_error(unknown) == f"{CHANNEL}.url could not be resolved"
    dns["hooks.slack.com"] = ["169.254.169.254"]
    slack = _channel(type="slack", url="https://hooks.slack.com/services/a")
    assert alerting_settings_error(slack) == f"{CHANNEL}.url {NOT_PUBLIC}"


@pytest.mark.unit
def test_alert_channels_use_port_443_and_no_headers(dns):
    assert alerting_settings_error(_channel(url="https://example.com:8443/a")) == (
        f"{CHANNEL}.url must not set a port other than 443"
    )
    with_headers = _channel(url="https://example.com/a", headers={"X-Synthetic": "a"})
    assert alerting_settings_error(with_headers) == f"{CHANNEL}.headers must not be set"
    no_headers = _channel(url="https://example.com/a", headers={})
    assert alerting_settings_error(no_headers) is None


@pytest.mark.unit
def test_a_lookup_that_does_not_answer_in_time_is_refused(monkeypatch):
    release = threading.Event()

    def slow_getaddrinfo(*args, **kwargs):
        release.wait(5)
        raise socket.gaierror(socket.EAI_AGAIN, "synthetic slow resolver")

    monkeypatch.setattr(outbound_settings, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.05)
    try:
        assert alerting_settings_error(_channel(url="https://example.com/a")) == (
            f"{CHANNEL}.url could not be resolved"
        )
    finally:
        release.set()


@pytest.mark.unit
def test_private_url_opt_in_allows_private_addresses_for_guardrails(monkeypatch, dns):
    monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, "true")
    dns["contoso-guard.example.com"] = ["10.0.0.5"]
    dns["guard.example.internal"] = ["10.0.0.6"]
    dns["guardhost"] = ["fd00::6"]
    for url in (
        CUSTOM_ENDPOINT,
        "https://guard.example.internal/",
        "https://guardhost/",
    ):
        assert guardrail_settings_error(_azure({"endpoint": url})) is None
    for addresses in (["169.254.169.254"], ["127.0.0.1"], ["10.0.0.5", "fe80::1"]):
        dns["contoso-guard.example.com"] = addresses
        assert guardrail_settings_error(_azure({"endpoint": CUSTOM_ENDPOINT})) == (
            f"{AZURE}.endpoint {NOT_LOCAL}"
        )
    for url, reason in (
        ("https://metadata.google.internal/", "must use a public host name"),
        ("https://guard.localhost/", "must use a public host name"),
        ("https://10.0.0.5/", "must use a host name, not an address"),
    ):
        assert guardrail_settings_error(_azure({"endpoint": url})) == (
            f"{AZURE}.endpoint {reason}"
        )
    dns["contoso-guard.example.com"] = [PUBLIC]
    with override_settings(BASE_URL=PLATFORM):
        assert guardrail_settings_error(_named("futureagi-eval", OTHER_HOST)) == (
            f"{FUTUREAGI}.base_url must use an allowed host"
        )


@pytest.mark.unit
def test_private_url_opt_in_allows_network_names_for_alerts(monkeypatch, dns):
    monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, "true")
    for host in ("hook.example.internal", "hook.example.local", "hookhost"):
        dns[host] = ["10.0.0.7"]
        assert alerting_settings_error(_channel(url=f"https://{host}/a")) is None
    dns["hookhost"] = ["169.254.169.254"]
    assert alerting_settings_error(_channel(url="https://hookhost/a")) == (
        f"{CHANNEL}.url {NOT_LOCAL}"
    )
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
@pytest.mark.parametrize(
    "name,config,leaf,path",
    [
        (
            "custom-hook",
            {"url": "https://198.51.100.7/"},
            "198.51.100.7",
            "config.config.url",
        ),
        (
            "futureagi-eval",
            OTHER_HOST,
            "contoso-guard.example.com",
            "config.config.base_url",
        ),
    ],
)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_refused_on_update_guardrail(push, auth_client, user, name, config, leaf, path):
    response = auth_client.post(
        "/agentcc/gateways/default/update-guardrail/",
        {"name": name, "config": {"enabled": True, "config": config}},
        format="json",
    )
    _assert_refused(response, path, leaf)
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
            ),
            "azure-content-safety": _check({"config": {"endpoint": CUSTOM_ENDPOINT}}),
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
    checks = config.guardrails["checks"]
    assert checks["lakera-guard"]["config"]["endpoint"] == (
        "https://api.lakera.ai/v2/guard"
    )
    assert checks["azure-content-safety"]["config"]["endpoint"] == CUSTOM_ENDPOINT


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
