"""Guardrail and alerting settings may name only public https outbound addresses."""

import socket
import threading
import time
from unittest.mock import Mock, patch

import pytest
from django.test import override_settings

from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services import outbound_settings
from agentcc.services.outbound_settings import (
    Lookups,
    alert_rule_windows_error,
    alerting_settings_error,
    guardrail_env_reference_error,
    guardrail_secret_reference_error,
    guardrail_settings_error,
    url_error,
)
from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV
from agentcc.tests.test_guardrail_key_policies_round5 import _key
from agentcc.views.gateway import AgentccGatewayViewSet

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
    "outbound.example.com": ["10.0.0.5"],
    "metadata-guard.example.com": ["169.254.169.254"],
    "ai-guard.pangea.example.com": ["10.0.0.5"],
    "api.zscaler.example.com": ["10.0.0.5"],
    # example.<Cyrillic "rf">, as the resolver is asked for it.
    "example.xn--p1ai": [PUBLIC],
}
NOT_PUBLIC = "must resolve only to public addresses"
NOT_LOCAL = "must not resolve to a loopback, link-local or metadata address"
PORT = "must not set a port other than 443 or 8443"
STANDARD_FORM = "must use a host name in its standard form"
# "127" in fullwidth digits (U+FF10 is fullwidth zero).
FULLWIDTH_127 = "".join(chr(0xFF10 + int(digit)) for digit in "127")
# The Cyrillic top-level domain "rf", whose IDNA-encoded form is xn--p1ai.
RF = "\N{CYRILLIC SMALL LETTER ER}\N{CYRILLIC SMALL LETTER EF}"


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


@pytest.fixture
def resolvers(monkeypatch):
    """Lookup threads and slots of this test's own.

    The slots are sized as the module's; a test may replace them. A lookup
    left blocked by a test holds only these, never the module's. Each test
    releases its blocked lookups before it ends.
    """
    threads = outbound_settings._LookupThreads()
    submit = Mock(wraps=threads.submit)
    monkeypatch.setattr(threads, "submit", submit)
    slots = outbound_settings.ResolverSlots(
        outbound_settings.SLOTS_PER_ORGANIZATION,
        outbound_settings.SLOTS_PER_ACCOUNT,
        outbound_settings.MAX_RUNNING_LOOKUPS,
    )
    monkeypatch.setattr(outbound_settings, "_RESOLVERS", threads)
    monkeypatch.setattr(outbound_settings, "_RESOLVER_SLOTS", slots)
    return submit, slots


SLOTS = outbound_settings.SLOTS_PER_ORGANIZATION
# Synthetic organization and account ids for the lookup slot tests.
ORG_A = "00000000-0000-4000-8000-00000000000a"
ORG_B = "00000000-0000-4000-8000-00000000000b"
ORG_C = "00000000-0000-4000-8000-00000000000c"
ORG_D = "00000000-0000-4000-8000-00000000000d"
ORG_E = "00000000-0000-4000-8000-00000000000e"
ACCOUNT_1 = "00000000-0000-4000-8000-000000000001"
ACCOUNT_2 = "00000000-0000-4000-8000-000000000002"
ACCOUNT_3 = "00000000-0000-4000-8000-000000000003"


@pytest.fixture
def looked_up(monkeypatch, dns):
    """The host names the settings checks look up, in order."""
    answer = outbound_settings.getaddrinfo
    hosts = []

    def counting_getaddrinfo(host, *args, **kwargs):
        hosts.append(host)
        return answer(host, *args, **kwargs)

    monkeypatch.setattr(outbound_settings, "getaddrinfo", counting_getaddrinfo)
    return hosts


def _answer(address, port):
    return [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))
    ]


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


def _rule(**rule):
    return {"rules": [{"name": "errors", "metric": "error_count", **rule}]}


def _stored_lakera(enabled):
    """Settings a version saved before outbound addresses were checked."""
    lakera = _check({"enabled": enabled, "config": {"endpoint": OUTBOUND_ENDPOINT}})
    return {"checks": {"lakera-guard": lakera}}


# The field path of the endpoint _stored_reference holds.
REFERENCE_PATH = "guardrails.checks.lakera-guard.config.endpoint"


def _stored_reference(enabled):
    """A check holding a "${NAME}" value in plain form, as older saves kept."""
    return {"enabled": enabled, "config": {"endpoint": "${SYNTHETIC_NAME}"}}


# The field path of the secret key _stored_secret_reference holds.
SECRET_REFERENCE_PATH = "guardrails.checks.lakera-guard.config.api_key"


def _stored_secret_reference(enabled):
    """A check holding a "${NAME}" secret key in plain form.

    The gateway routes store an organization's guardrails as written, so an
    earlier save through them can have kept one.
    """
    return {"enabled": enabled, "config": {"api_key": "${SYNTHETIC_NAME}"}}


# Each stored check above, with the field path of its "${NAME}" value.
STORED_REFERENCES = [
    (_stored_reference, REFERENCE_PATH),
    (_stored_secret_reference, SECRET_REFERENCE_PATH),
]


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
        _hook({"webhook_url": "https://api.lakera.ai:8080/"}),
        "8080",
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
        _hook({"headers": {"X-SYNTHETIC": "${SYNTHETIC}"}}),
        "SYNTHETIC",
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
                {"checks": {"custom-hook": {"config": {"endpoint": OUTBOUND_ENDPOINT}}}}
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
        _channel(type="slack", url="https://hooks.slack.com:8080/services/a"),
        "8080",
        f"{CHANNEL}.url",
    ),
    (
        "alerting",
        _channel(
            url="https://example.com/hook", headers={"X-SYNTHETIC": "${SYNTHETIC}"}
        ),
        "SYNTHETIC",
        f"{CHANNEL}.headers",
    ),
    ("alerting", _rule(window="59ns"), "59ns", "alerting.rules[0].window"),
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
        ("https://api.lakera.ai:444/", PORT),
        ("https://api.lakera.ai:8080/", PORT),
        ("https://a@api.lakera.ai/", "must not contain user information"),
        ("http://api.lakera.ai/", "must be an https URL"),
        ("https://api.lakera.ai\\@example.com/", "must be an https URL"),
        # Whitespace and control characters, which urlsplit would otherwise
        # drop (a tab, a newline) or keep. A space and a no-break space are
        # only whitespace, NUL and ESC only control characters, a tab both.
        ("https://api.lakera.ai/ x", "must be an https URL"),
        ("https://api.lakera.ai/\N{NO-BREAK SPACE}x", "must be an https URL"),
        ("https://api.lakera.ai/\x00x", "must be an https URL"),
        ("https://api.lakera.ai/\x1bx", "must be an https URL"),
        ("https://api.lakera.ai/\tx", "must be an https URL"),
        ("https://api.lakera.ai\n/", "must be an https URL"),
        # Fullwidth digits that IDNA encoding turns into 127.0.0.1.
        (f"https://{FULLWIDTH_127}.0.0.1/", "must use a host name, not an address"),
        # An ideographic full stop and the sharp s, which the encoding maps to
        # "." and "ss".
        ("https://example\N{IDEOGRAPHIC FULL STOP}com/", STANDARD_FORM),
        ("https://stra\N{LATIN SMALL LETTER SHARP S}e.example/", STANDARD_FORM),
        # A non-ASCII host the encoding refuses (an empty label).
        (f"https://a..{RF}/", "must use a valid host name"),
        (42, "must be an https URL"),
    ],
)
def test_guardrail_url_refused(value, reason):
    # No allowlist: each URL is refused for its own reason, before any lookup.
    assert url_error(value, resolve=False) == reason


@pytest.mark.unit
def test_host_name_under_a_unicode_top_level_domain_is_accepted(looked_up):
    # example.<Cyrillic "rf"> is checked and looked up in its IDNA-encoded
    # form, as the same host written that way is.
    unicode_form = f"https://example.{RF}/hook"
    assert url_error(unicode_form) is None
    assert url_error("https://example.xn--p1ai/hook") is None
    assert alerting_settings_error(_channel(url=unicode_form)) is None
    assert guardrail_settings_error(_azure({"endpoint": unicode_form})) is None
    assert looked_up == ["example.xn--p1ai"] * 4
    # An allowlist is matched against the encoded form too.
    allowed = frozenset({"example.xn--p1ai"})
    assert url_error(unicode_form, allowed, resolve=False) is None


@pytest.mark.unit
def test_guardrail_url_outside_the_allowlist_is_refused():
    assert url_error("https://example.com/", frozenset({"api.lakera.ai"})) == (
        "must use an allowed host"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "https://api.lakera.ai/v2/guard",
        "https://api.lakera.ai:443/",
        "https://api.lakera.ai:8443/v2/guard",
    ],
)
def test_guardrail_url_allowed(value):
    assert url_error(value, frozenset({"api.lakera.ai"})) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "key", ["url", "base_url", "endpoint", "webhook_url", "api_base", "Endpoint"]
)
@pytest.mark.parametrize(
    "value",
    [
        CUSTOM_ENDPOINT,
        "https://contoso-guard.example.com:443/v1/guard",
        "https://contoso-guard.example.com:8443/v1/guard",
    ],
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
        ("https://contoso-guard.example.com:8080/", PORT),
        ("https://contoso-guard.example.com:80/", PORT),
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


# A self-hosted install's default BASE_URL.
SELF_HOSTED = "http://localhost:8000"


@pytest.mark.unit
@pytest.mark.parametrize(
    "base_url",
    [
        SELF_HOSTED,
        f"{SELF_HOSTED}/",
        "http://LOCALHOST:8000",
        "https://api.futureagi.com",
    ],
)
def test_futureagi_base_url_may_name_a_self_hosted_platform(base_url):
    # BASE_URL itself is allowed with its own scheme, here http, and port.
    check = _named("futureagi-eval", {"base_url": base_url})
    with override_settings(BASE_URL=SELF_HOSTED):
        assert guardrail_settings_error(check) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "platform,base_url,reason",
    [
        (SELF_HOSTED, "http://localhost:8001", "must be an https URL"),
        (SELF_HOSTED, "http://127.0.0.1:8000", "must be an https URL"),
        (SELF_HOSTED, f"{SELF_HOSTED}/v1", "must be an https URL"),
        (SELF_HOSTED, f"{SELF_HOSTED}/?", "must be an https URL"),
        (SELF_HOSTED, "http://user@localhost:8000", "must be an https URL"),
        (SELF_HOSTED, f"{SELF_HOSTED}/\x00", "must be an https URL"),
        # A tab and a trailing newline, which urlsplit drops, so that only
        # _plain_url's own character check keeps these from naming BASE_URL.
        (SELF_HOSTED, "http://local\thost:8000", "must be an https URL"),
        (SELF_HOSTED, f"{SELF_HOSTED}\n", "must be an https URL"),
        (SELF_HOSTED, "https://localhost:8000", PORT),
        (PLATFORM, "http://platform.example.com/", "must be an https URL"),
        (PLATFORM, "https://platform.example.com:8080/", PORT),
        (PLATFORM, "https://dev.api.futureagi.com/", "must use an allowed host"),
        # An https BASE_URL's host is allowed only when BASE_URL is on 443.
        (
            f"{PLATFORM}:8443",
            "https://platform.example.com/",
            "must use an allowed host",
        ),
    ],
)
def test_futureagi_base_url_must_be_the_platform_as_base_url_names_it(
    platform, base_url, reason
):
    check = _named("futureagi-eval", {"base_url": base_url})
    with override_settings(BASE_URL=platform):
        assert guardrail_settings_error(check) == f"{FUTUREAGI}.base_url {reason}"


@pytest.mark.unit
@pytest.mark.parametrize(
    "base_url",
    [
        "https://platform.example.com/v1",
        "https://platform.example.com:443/",
        "https://platform.example.com:8443/",
    ],
)
def test_futureagi_base_url_may_use_an_https_platform_host(base_url):
    # On an https BASE_URL, its host follows the rules of any https URL.
    check = _named("futureagi-eval", {"base_url": base_url})
    with override_settings(BASE_URL=PLATFORM):
        assert guardrail_settings_error(check) is None


@pytest.mark.unit
def test_vendor_defaults_and_settings_without_addresses_pass():
    assert guardrail_settings_error(_hook({"region": "eu-west-1"})) is None
    assert guardrail_settings_error(_hook({"domain": "aws.us.pangea.cloud"})) is None
    assert guardrail_settings_error(_hook({"url": "", "headers": {}})) is None
    regional = "https://bedrock-runtime.eu-west-1.amazonaws.com"
    assert guardrail_settings_error(_hook({"endpoint": regional})) is None
    assert alerting_settings_error(_channel(url="https://example.com/hook")) is None
    slack = _channel(type="slack", url="https://hooks.slack.com/services/a")
    assert alerting_settings_error(slack) is None


DYNAMOAI_DEFAULT = "https://api.dynamofl.com/moderation/analyze"


@pytest.mark.unit
@pytest.mark.parametrize(
    "name,provider,config",
    [
        ("presidio-pii", "presidio", {"endpoint": "http://localhost:5001"}),
        ("dynamoai-guard", "dynamoai", {"endpoint": DYNAMOAI_DEFAULT}),
        ("zscaler-guard", "zscaler", {"cloud": "zscaler.net"}),
    ],
)
def test_a_saved_gateway_default_counts_as_left_empty(name, provider, config):
    # The gateway uses these values for the key left empty. The patched
    # resolver has no answer for their hosts, so they pass only because no
    # lookup is made.
    (key,) = config
    assert guardrail_settings_error(_named(name, config)) is None
    assert guardrail_settings_error(_hook({"provider": provider, **config})) is None
    checks = [{"name": name, "enabled": True, "config": config}]
    assert guardrail_settings_error(checks, path="checks") is None
    # The same value is checked for any other provider.
    for other in (_hook(config), _named(name, {"provider": "lakera", **config})):
        refused = guardrail_settings_error(other)
        assert refused is not None
        assert refused.startswith("guardrails.checks.")
        assert refused.split(" ", 1)[0].endswith(f".config.{key}")


@pytest.mark.unit
def test_a_value_near_a_gateway_default_is_checked():
    presidio = _named("presidio-pii", {"endpoint": "http://localhost:5002"})
    assert guardrail_settings_error(presidio) == (
        "guardrails.checks.presidio-pii.config.endpoint must be an https URL"
    )
    zscaler = _named("zscaler-guard", {"cloud": "zscalertwo.net"})
    assert guardrail_settings_error(zscaler) == (
        "guardrails.checks.zscaler-guard.config.cloud could not be resolved"
    )


@pytest.mark.unit
def test_entries_stored_turned_off_are_not_checked():
    off = {"enabled": False, "config": {"endpoint": OUTBOUND_ENDPOINT}}
    on = {"enabled": True, "config": {"endpoint": OUTBOUND_ENDPOINT}}
    assert guardrail_settings_error({"checks": {"lakera-guard": off}}) is None
    rule = {"name": "custom-hook", **off}
    assert guardrail_settings_error({"rules": [rule]}) is None
    assert guardrail_settings_error([rule], path="checks") is None
    assert guardrail_settings_error(off, "config", "lakera-guard") is None
    channel = _channel(url="https://hookhost/a", enabled=False)
    assert alerting_settings_error(channel) is None
    # The entries left on keep their field paths.
    rules = [{"name": "custom-hook", **off}, {"name": "custom-hook", **on}]
    assert guardrail_settings_error({"rules": rules}) == (
        f"guardrails.rules[1].config.endpoint {NOT_PUBLIC}"
    )
    channels = [
        {"name": "a", "enabled": False, "url": "https://hookhost/a"},
        {"name": "b", "url": "https://hookhost/a"},
    ]
    assert alerting_settings_error({"channels": channels}) == (
        "alerting.channels[1].url must use a public host name"
    )


@pytest.mark.unit
def test_env_reference_in_an_entry_turned_off_is_not_checked(looked_up):
    # An entry turned off does not run, and turning it on checks it again,
    # so turning a check off is never refused for a "${NAME}" string under a
    # key that is stored as written.
    reference = {"enabled": False, "config": {"endpoint": "${SYNTHETIC_NAME}"}}
    refused = "must not be written as '${NAME}'"
    rule = {"name": "custom-hook", **reference}
    assert guardrail_settings_error({"checks": {"custom-hook": reference}}) is None
    assert guardrail_settings_error({"rules": [rule]}) is None
    assert guardrail_settings_error([rule], path="checks") is None
    assert guardrail_settings_error(reference, "config", "custom-hook") is None
    for value, path in (
        ({"checks": {"custom-hook": reference}}, "guardrails"),
        ([rule], "checks"),
    ):
        assert guardrail_env_reference_error(value, path) is None
    # The same entry left on is refused.
    on = {**reference, "enabled": True}
    assert guardrail_settings_error({"checks": {"custom-hook": on}}) == (
        f"{HOOK}.endpoint {refused}"
    )
    assert guardrail_env_reference_error([{**rule, "enabled": True}], "checks") == (
        f"checks[0].config.endpoint {refused}"
    )
    # An address in an entry turned off is neither refused nor looked up.
    off = {"enabled": False, "config": {"api_key": "a", "endpoint": OUTBOUND_ENDPOINT}}
    assert guardrail_settings_error({"checks": {"lakera-guard": off}}) is None
    assert looked_up == []


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(outbound_settings.SENSITIVE_KEYS))
def test_secret_key_reference_is_refused_in_an_entry_turned_off(looked_up, key):
    # A secret key is stored encrypted, so turning its entry on later could
    # not see the value: it is refused in an entry turned off too.
    reference = {"enabled": False, "config": {key: "${SYNTHETIC_NAME}"}}
    refused = "must not be written as '${NAME}'"
    rule = {"name": "custom-hook", **reference}
    for value, path, field in (
        ({"checks": {"custom-hook": reference}}, "guardrails", f"{HOOK}.{key}"),
        ({"rules": [rule]}, "guardrails", f"guardrails.rules[0].config.{key}"),
        ([rule], "checks", f"checks[0].config.{key}"),
    ):
        assert guardrail_settings_error(value, path) == f"{field} {refused}"
        assert guardrail_env_reference_error(value, path) == f"{field} {refused}"
    single = guardrail_settings_error(reference, "config", "custom-hook")
    assert single == f"config.config.{key} {refused}"
    # The value stored in place of an encrypted secret, a key written in
    # other case (stored as written), and custom headers are not refused
    # turned off.
    for config in (
        {key: "__encrypted__"},
        {key.upper(): "${SYNTHETIC_NAME}"},
        {"headers": {key: "${SYNTHETIC_NAME}"}},
    ):
        off = {"enabled": False, "config": config}
        assert guardrail_settings_error({"checks": {"custom-hook": off}}) is None
    assert looked_up == []


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(outbound_settings.SENSITIVE_KEYS))
def test_stored_secret_key_reference_turned_off_is_not_refused(looked_up, key):
    # A stored or merged value keeps a secret key as it was stored, so every
    # turn-on checks it, and an entry turned off is not refused for it.
    reference = {"enabled": False, "config": {key: "${SYNTHETIC_NAME}"}}
    refused = "must not be written as '${NAME}'"
    rule = {"name": "custom-hook", **reference}
    for value, path in (
        ({"checks": {"custom-hook": reference}}, "guardrails"),
        ({"fail_open": True, "checks": {"custom-hook": reference}}, "guardrails"),
        ({"rules": [rule]}, "guardrails"),
        ([rule], "checks"),
    ):
        assert guardrail_settings_error(value, path, submitted=False) is None
        assert guardrail_env_reference_error(value, path, submitted=False) is None
    off = guardrail_settings_error(reference, "config", "custom-hook", submitted=False)
    assert off is None
    # The same entry turned on is refused.
    on = {"checks": {"custom-hook": {**reference, "enabled": True}}}
    assert guardrail_settings_error(on, submitted=False) == f"{HOOK}.{key} {refused}"
    # What a request submits is refused for a secret key turned off, and for
    # no other key.
    section = {"checks": {"custom-hook": reference}}
    assert guardrail_secret_reference_error(section) == f"{HOOK}.{key} {refused}"
    plain = {"checks": {"custom-hook": _stored_reference(False)}}
    assert guardrail_secret_reference_error(plain) is None
    assert looked_up == []


@pytest.mark.unit
def test_entry_turned_off_with_a_reference_can_be_saved(looked_up):
    # What a request submits and what a save stores or merges are checked
    # alike under a key stored as written: an entry turned off is not
    # checked, and one turned on is.
    refused = "must not be written as '${NAME}'"
    off = _stored_reference(enabled=False)
    section = {"checks": {"lakera-guard": off}}
    rule = {"name": "lakera-guard", **off}
    assert guardrail_settings_error(section) is None
    assert guardrail_settings_error({"fail_open": True, **section}) is None
    assert guardrail_settings_error({"rules": [rule]}) is None
    assert guardrail_settings_error([rule], path="checks") is None
    assert guardrail_settings_error(off, "config", "lakera-guard") is None
    on = {"checks": {"lakera-guard": _stored_reference(enabled=True)}}
    assert guardrail_settings_error(on) == f"{REFERENCE_PATH} {refused}"
    assert looked_up == []


@pytest.mark.unit
def test_only_a_check_rule_or_channel_turned_off_is_skipped():
    path = "guardrails.checks.lakera-guard.config.endpoint"
    on = {"enabled": True, "config": {"endpoint": OUTBOUND_ENDPOINT}}
    section = {"enabled": False, "checks": {"lakera-guard": on}}
    assert guardrail_settings_error(section) == f"{path} {NOT_PUBLIC}"
    config = {"enabled": False, "endpoint": OUTBOUND_ENDPOINT}
    inner = {"enabled": True, "config": config}
    assert guardrail_settings_error({"checks": {"lakera-guard": inner}}) == (
        f"{path} {NOT_PUBLIC}"
    )
    for enabled in (None, 0, "false"):
        entry = {**on, "enabled": enabled}
        assert guardrail_settings_error({"checks": {"lakera-guard": entry}}) == (
            f"{path} {NOT_PUBLIC}"
        )


@pytest.mark.unit
def test_one_save_looks_each_host_up_once(monkeypatch):
    answer = outbound_settings.getaddrinfo
    hosts = []

    def counting_getaddrinfo(host, *args, **kwargs):
        hosts.append(host)
        return answer(host, *args, **kwargs)

    monkeypatch.setattr(outbound_settings, "getaddrinfo", counting_getaddrinfo)
    guardrails = {
        "checks": {
            "azure-content-safety": _check({"config": {"endpoint": CUSTOM_ENDPOINT}}),
            "llama-guard": _check({"config": {"endpoint": f"{CUSTOM_ENDPOINT}v1"}}),
        }
    }
    lookups = Lookups()
    assert guardrail_settings_error(guardrails, lookups=lookups) is None
    channel = _channel(url=f"{CUSTOM_ENDPOINT}hook")
    assert alerting_settings_error(channel, lookups=lookups) is None
    assert hosts == ["contoso-guard.example.com"]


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
def test_alert_channels_use_port_443_or_8443(dns):
    assert alerting_settings_error(_channel(url="https://example.com:8443/a")) is None
    assert alerting_settings_error(_channel(url="https://example.com:443/a")) is None
    assert alerting_settings_error(_channel(url="https://example.com:8080/a")) == (
        f"{CHANNEL}.url {PORT}"
    )


SYNTHETIC_HEADERS = {
    "Authorization": "Bearer synthetic-token",
    "X-Synthetic": "prefix ${SYNTHETIC} suffix",
    # A header named like an address key is a header, not an address.
    "url": "https://outbound.example.com/",
}


@pytest.mark.unit
def test_custom_headers_are_allowed(dns):
    channel = _channel(url="https://example.com/a", headers=SYNTHETIC_HEADERS)
    assert alerting_settings_error(channel) is None
    no_headers = _channel(url="https://example.com/a", headers={})
    assert alerting_settings_error(no_headers) is None
    hook = _hook({"url": CUSTOM_ENDPOINT, "headers": SYNTHETIC_HEADERS})
    assert guardrail_settings_error(hook) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "headers",
    [
        {"url": "https://10.0.0.5/", "X-Retry": 3},
        {"url": ["https://10.0.0.5/"], "X-Synthetic": None},
        {"endpoint": {"url": "https://10.0.0.5/"}},
    ],
)
def test_headers_with_values_of_any_type_are_not_addresses(dns, headers):
    # The gateway drops header values that are not strings and never reads
    # a URL from headers, so none of these is checked as an address.
    hook = _hook({"url": CUSTOM_ENDPOINT, "headers": headers})
    assert guardrail_settings_error(hook) is None
    channel = _channel(url="https://example.com/a", headers=headers)
    assert alerting_settings_error(channel) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "headers",
    [
        {"X-SYNTHETIC-NAME": "${SYNTHETIC_VALUE}"},
        {"${SYNTHETIC_NAME}": "SYNTHETIC_VALUE"},
        {"X-SYNTHETIC-NAME": ["${SYNTHETIC_VALUE}"]},
    ],
)
def test_header_written_as_a_reference_is_refused_by_path_only(dns, headers):
    reason = "must not contain a '${NAME}' name or value"
    channel = _channel(url="https://example.com/a", headers=headers)
    assert alerting_settings_error(channel) == f"{CHANNEL}.headers {reason}"
    hook = _hook({"url": CUSTOM_ENDPOINT, "headers": headers})
    refused = guardrail_settings_error(hook)
    assert refused == f"{HOOK}.headers {reason}"
    assert "SYNTHETIC" not in refused


@pytest.mark.unit
def test_a_check_named_headers_is_still_checked():
    named = _named("headers", {"url": "https://outbound.example.com/"})
    path = "guardrails.checks.headers.config.url"
    assert guardrail_settings_error(named) == f"{path} {NOT_PUBLIC}"


@pytest.mark.unit
def test_a_lookup_that_does_not_answer_in_time_is_refused(monkeypatch, resolvers):
    release = threading.Event()
    finished = threading.Event()

    def slow_getaddrinfo(host, port, *args, **kwargs):
        try:
            # A public answer once released, so only the time bound refuses.
            release.wait(5)
            return _answer(PUBLIC, port)
        finally:
            finished.set()

    monkeypatch.setattr(outbound_settings, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.05)
    try:
        assert alerting_settings_error(_channel(url="https://example.com/a")) == (
            f"{CHANNEL}.url could not be resolved"
        )
        # The check returned while the lookup was still waiting.
        assert not finished.is_set()
    finally:
        release.set()


@pytest.mark.unit
def test_lookups_that_outlive_their_save_do_not_pile_up(monkeypatch, resolvers):
    submit, slots = resolvers
    release = threading.Event()

    def slow_getaddrinfo(host, port, *args, **kwargs):
        release.wait(5)
        return _answer(PUBLIC, port)

    monkeypatch.setattr(outbound_settings, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.2)
    try:
        for index in range(SLOTS + 4):
            channel = _channel(url=f"https://hook{index}.example.com/a")
            assert alerting_settings_error(channel, lookups=Lookups(ORG_A)) == (
                f"{CHANNEL}.url could not be resolved"
            )
        # One lookup started per slot; the later saves waited for a slot
        # until their own deadline and left no work behind.
        assert submit.call_count == SLOTS
        assert slots.held(ORG_A) == SLOTS
    finally:
        release.set()
    # Each slot is free again once its lookup returns.
    waited_until = time.monotonic() + 5
    while slots.held(ORG_A) and time.monotonic() < waited_until:
        time.sleep(0.01)
    assert slots.held(ORG_A) == 0
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 5)
    channel = _channel(url="https://example.com/a")
    assert alerting_settings_error(channel, lookups=Lookups(ORG_A)) is None
    assert submit.call_count == SLOTS + 1


@pytest.mark.unit
def test_lookups_that_hang_hold_only_their_own_organizations_slots(
    monkeypatch, resolvers
):
    submit, slots = resolvers
    release = threading.Event()

    def hanging_getaddrinfo(host, port, *args, **kwargs):
        # Names under hang.example.com never answer until released.
        if host.endswith(".hang.example.com"):
            release.wait(5)
        return _answer(PUBLIC, port)

    monkeypatch.setattr(outbound_settings, "getaddrinfo", hanging_getaddrinfo)
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.2)
    refused = f"{CHANNEL}.url could not be resolved"
    try:
        # Organization A's saves name hosts that never answer, more of them
        # than A has slots.
        for index in range(SLOTS + 2):
            channel = _channel(url=f"https://h{index}.hang.example.com/a")
            assert alerting_settings_error(channel, lookups=Lookups(ORG_A)) == refused
        assert slots.held(ORG_A) == SLOTS
        assert submit.call_count == SLOTS
        # Organization B's save does not wait for A's slots or threads.
        monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 5)
        for org in (ORG_B, None):
            channel = _channel(url="https://example.com/a")
            assert alerting_settings_error(channel, lookups=Lookups(org)) is None
        guardrails = _azure({"endpoint": CUSTOM_ENDPOINT})
        assert guardrail_settings_error(guardrails, lookups=Lookups(ORG_B)) is None
        assert submit.call_count == SLOTS + 3
        # A's next save still waits only for A's own slots, which stay held.
        monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.2)
        channel = _channel(url="https://example.com/a")
        assert alerting_settings_error(channel, lookups=Lookups(ORG_A)) == refused
        assert submit.call_count == SLOTS + 3
        assert slots.held(ORG_A) == SLOTS
    finally:
        release.set()


@pytest.mark.unit
def test_one_account_runs_at_most_its_own_lookups_across_organizations(
    monkeypatch, resolvers
):
    submit, _ = resolvers
    # Two lookups per organization and three per account, so an organization
    # refused below is under its own limit and waits only for its account.
    slots = outbound_settings.ResolverSlots(2, 3, 64)
    monkeypatch.setattr(outbound_settings, "_RESOLVER_SLOTS", slots)
    release = threading.Event()

    def hanging_getaddrinfo(host, port, *args, **kwargs):
        # Names under hang.example.com never answer until released.
        if host.endswith(".hang.example.com"):
            release.wait(5)
        return _answer(PUBLIC, port)

    def save(url, org, account):
        lookups = Lookups(org, account)
        return alerting_settings_error(_channel(url=url), lookups=lookups)

    monkeypatch.setattr(outbound_settings, "getaddrinfo", hanging_getaddrinfo)
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.2)
    refused = f"{CHANNEL}.url could not be resolved"
    try:
        # Account 1 fills organization A's slots, then starts one lookup for
        # organization B: three in all, the account's limit.
        for org, count in ((ORG_A, 2), (ORG_B, 1)):
            for index in range(count):
                url = f"https://h{index}.hang.example.com/a"
                assert save(url, org, ACCOUNT_1) == refused
        assert slots.held_by_account(ACCOUNT_1) == 3
        assert (slots.held(ORG_A), slots.held(ORG_B)) == (2, 1)
        assert submit.call_count == 3
        # Organization B and a new organization C, each under its own limit,
        # wait for account 1's slots until their deadline and start nothing.
        for org in (ORG_B, ORG_C):
            assert save("https://example.com/a", org, ACCOUNT_1) == refused
        assert submit.call_count == 3
        assert slots.held_by_account(ACCOUNT_1) == 3
        assert slots.held(ORG_C) == 0
        # Another account's organization still saves.
        monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 5)
        assert save("https://example.com/a", ORG_D, ACCOUNT_2) is None
        assert submit.call_count == 4
    finally:
        release.set()


@pytest.mark.unit
def test_at_the_process_limit_a_lookup_is_refused_at_once(monkeypatch, resolvers):
    submit, _ = resolvers
    # Two lookups per organization and per account, and four in the process.
    slots = outbound_settings.ResolverSlots(2, 2, 4)
    monkeypatch.setattr(outbound_settings, "_RESOLVER_SLOTS", slots)
    release = threading.Event()

    def hanging_getaddrinfo(host, port, *args, **kwargs):
        # Names under hang.example.com never answer until released.
        if host.endswith(".hang.example.com"):
            release.wait(5)
        return _answer(PUBLIC, port)

    def save(url, org, account):
        lookups = Lookups(org, account)
        return alerting_settings_error(_channel(url=url), lookups=lookups)

    monkeypatch.setattr(outbound_settings, "getaddrinfo", hanging_getaddrinfo)
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.2)
    refused = f"{CHANNEL}.url could not be resolved"
    try:
        # Two accounts, each at its own limit, fill the process limit with
        # lookups that never answer.
        for org, account in ((ORG_A, ACCOUNT_1), (ORG_B, ACCOUNT_2)):
            for index in range(2):
                url = f"https://h{index}.hang.example.com/a"
                assert save(url, org, account) == refused
        assert slots.running() == 4
        assert submit.call_count == 4
        # A third account's organization, with no lookup of its own running,
        # is refused well before its deadline, and no thread is started.
        monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 5)
        started = time.monotonic()
        assert save("https://example.com/a", ORG_E, ACCOUNT_3) == refused
        assert time.monotonic() - started < 1
        assert submit.call_count == 4
        assert slots.held(ORG_E) == slots.held_by_account(ACCOUNT_3) == 0
    finally:
        release.set()
    # Once the lookups return, the same save goes through.
    waited_until = time.monotonic() + 5
    while slots.running() and time.monotonic() < waited_until:
        time.sleep(0.01)
    assert slots.running() == 0
    assert save("https://example.com/a", ORG_E, ACCOUNT_3) is None
    assert submit.call_count == 5


@pytest.mark.unit
def test_one_save_shares_one_deadline_across_its_lookups(monkeypatch, resolvers):
    def slow_getaddrinfo(host, port, *args, **kwargs):
        time.sleep(0.3)
        return _answer(PUBLIC, port)

    monkeypatch.setattr(outbound_settings, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.5)
    endpoints = {
        name: _check({"config": {"endpoint": f"https://{name}.example.com/"}})
        for name in ("first", "second", "third")
    }
    # Each lookup alone answers in time; the second one ends past the
    # save's deadline.
    assert guardrail_settings_error({"checks": endpoints}) == (
        "guardrails.checks.second.config.endpoint could not be resolved"
    )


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


@pytest.mark.unit
@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",
        "100.100.100.200",
        "fd00:ec2::254",
        "fd20:ce::254",
        "::ffff:169.254.169.254",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::a01:203",
    ],
)
def test_private_url_opt_in_still_refuses_metadata_and_nat64_addresses(
    monkeypatch, dns, address
):
    monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, "true")
    dns["contoso-guard.example.com"] = [address]
    assert guardrail_settings_error(_azure({"endpoint": CUSTOM_ENDPOINT})) == (
        f"{AZURE}.endpoint {NOT_LOCAL}"
    )
    assert alerting_settings_error(_channel(url=CUSTOM_ENDPOINT)) == (
        f"{CHANNEL}.url {NOT_LOCAL}"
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


@pytest.mark.unit
@pytest.mark.parametrize("window", [None, "", "1s", "5m", "1h30m", "1.5h", "1000ms"])
def test_alert_window_the_gateway_can_use_is_accepted(window):
    assert alert_rule_windows_error(_rule(window=window)) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "window",
    ["1ns", "59ns", "999ms", "0", "0s", "-5m", "five minutes", "5", " 5m", "5 m", 300],
)
def test_alert_window_the_gateway_cannot_use_is_refused(window):
    assert alert_rule_windows_error(_rule(window=window)) == (
        "alerting.rules[0].window must be a duration of at least 1s, such as 5m"
    )


@pytest.mark.unit
def test_alert_window_of_a_rule_turned_off_is_not_checked():
    assert alert_rule_windows_error(_rule(window="59ns", enabled=False)) is None


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "patched", [{"ip_acl": {"enabled": False}}, {"alerting": {"enabled": False}}]
)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_stored_unusable_alert_window_does_not_block_saves_that_do_not_run_it(
    push, auth_client, user, patched
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        alerting=_rule(window="59ns"),
    )
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/", patched, format="json"
    )
    assert response.status_code == 200, response.json()
    assert (2, True) in _versions(user)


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
@pytest.mark.parametrize(
    "route,payload",
    [
        ("toggle-guardrail", {"name": "lakera-guard", "enabled": False}),
        ("update-guardrail", {"name": "lakera-guard", "config": {"enabled": False}}),
        (
            "update-config",
            {"guardrails": {"checks": {"lakera-guard": {"enabled": False}}}},
        ),
    ],
)
@pytest.mark.parametrize(
    "stored",
    [
        _stored_lakera(enabled=True),
        # A "${NAME}" secret key an earlier save kept in plain form. Every
        # route turns the check off alike.
        {"checks": {"lakera-guard": _check(_stored_secret_reference(True))}},
    ],
)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_stored_check_can_still_be_turned_off(
    push, auth_client, user, route, payload, stored
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails=stored,
    )
    response = auth_client.post(
        f"/agentcc/gateways/default/{route}/", payload, format="json"
    )
    assert response.status_code == 200, response.json()
    assert [v for v, active in _versions(user) if active] == [2]
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.guardrails["checks"]["lakera-guard"]["enabled"] is False


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_check_left_off_is_checked_again_when_turned_on(push, auth_client, user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails=_stored_lakera(enabled=False),
    )
    url = "/agentcc/gateways/default/update-config/"
    # Other changes to the section are not refused for the check left off.
    other = auth_client.post(url, {"guardrails": {"fail_open": True}}, format="json")
    assert other.status_code == 200, other.json()
    on = {"guardrails": {"checks": {"lakera-guard": {"enabled": True}}}}
    _assert_refused(
        auth_client.post(url, on, format="json"),
        "guardrails.checks.lakera-guard.config.endpoint",
        "outbound.example.com",
    )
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
            {"headers": {"X-SYNTHETIC": "${SYNTHETIC}"}},
            "SYNTHETIC",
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


def _lakera_policy_check(enabled):
    return {
        "name": "lakera-guard",
        "enabled": enabled,
        "config": {"endpoint": OUTBOUND_ENDPOINT},
    }


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "change,enabled,is_active",
    [
        ({"checks": [_lakera_policy_check(False)]}, False, True),
        ({"is_active": False, "checks": [_lakera_policy_check(True)]}, True, False),
    ],
)
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_stored_policy_check_can_be_turned_off_with_its_checks(
    sync, push, auth_client, user, change, enabled, is_active
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    policy = _stored_policy(user.organization, scope="global", is_active=True)
    response = auth_client.patch(
        f"/agentcc/guardrail-policies/{policy.id}/", change, format="json"
    )
    assert response.status_code == 200, response.json()
    policy.refresh_from_db()
    assert (policy.checks[0]["enabled"], policy.is_active) == (enabled, is_active)


@pytest.mark.integration
@pytest.mark.api
def test_settings_save_with_entries_turned_off_is_accepted(auth_client, user):
    alerting = _channel(url="https://hookhost/a", enabled=False)
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        saved = auth_client.post(
            "/agentcc/org-configs/",
            {"guardrails": _stored_lakera(enabled=False), "alerting": alerting},
            format="json",
        )
    assert saved.status_code == 200, saved.json()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.guardrails["checks"]["lakera-guard"]["enabled"] is False
    assert config.alerting == alerting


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
                {
                    "config": {
                        "endpoint": "https://api.lakera.ai/v2/guard",
                        "api_key": "test-key",
                    }
                }
            ),
            "azure-content-safety": _check(
                {"config": {"endpoint": CUSTOM_ENDPOINT, "api_key": "test-key"}}
            ),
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
def test_port_8443_and_custom_headers_are_saved(auth_client, user):
    endpoint = "https://contoso-guard.example.com:8443/v1/guard"
    guardrails = _azure({"endpoint": endpoint, "api_key": "test-key"})
    alerting = _channel(
        url="https://example.com:8443/hook", headers={"x-synthetic": "synthetic"}
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    with patch("agentcc.views.gateway.push_org_config", return_value=True):
        response = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"guardrails": guardrails, "alerting": alerting},
            format="json",
        )
    assert response.status_code == 200, response.json()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    checks = config.guardrails["checks"]
    assert checks["azure-content-safety"]["config"]["endpoint"] == endpoint
    assert config.alerting == alerting


@pytest.mark.integration
@pytest.mark.api
def test_settings_save_looks_each_host_up_once(auth_client, user, looked_up):
    # The guardrails, the alerting channels and the stored org checks of one
    # save share one set of lookups.
    guardrails = _azure({"endpoint": CUSTOM_ENDPOINT, "api_key": "test-key"})
    alerting = _channel(url=f"{CUSTOM_ENDPOINT}hook")
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        saved = auth_client.post(
            "/agentcc/org-configs/",
            {"guardrails": guardrails, "alerting": alerting},
            format="json",
        )
    assert saved.status_code == 200, saved.json()
    assert looked_up == ["contoso-guard.example.com"]


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_save_routes_look_up_in_their_own_organizations_slots(
    gateway_push, sync, policy_push, auth_client, user, monkeypatch, resolvers
):
    # Org config create and activate, update-config, toggle-guardrail,
    # update-guardrail and policy create each take a slot of the saving
    # organization and of the user who saves, never the slots that checks
    # made without them share.
    _, slots = resolvers
    org = str(user.organization.pk)
    account = str(user.pk)
    answer = outbound_settings.getaddrinfo
    held = []

    def recording_getaddrinfo(host, *args, **kwargs):
        held.append(
            (
                slots.held(org),
                slots.held(None),
                slots.held_by_account(account),
                slots.held_by_account(None),
            )
        )
        return answer(host, *args, **kwargs)

    monkeypatch.setattr(outbound_settings, "getaddrinfo", recording_getaddrinfo)

    def assert_own_slots(route):
        # Each lookup the route made held a slot of this organization's and
        # of this user's, and none of the shared ones. (An earlier lookup's
        # slot can still be held for a moment after it answered.)
        assert held, route
        assert all(
            own >= 1 and shared == 0 and mine >= 1 and anyone == 0
            for own, shared, mine, anyone in held
        ), route
        held.clear()

    guardrails = _azure({"endpoint": CUSTOM_ENDPOINT, "api_key": "test-key"})
    alerting = _channel(url=f"{CUSTOM_ENDPOINT}hook")
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        created = auth_client.post(
            "/agentcc/org-configs/", {"guardrails": guardrails}, format="json"
        )
        assert created.status_code == 200, created.json()
        assert_own_slots("org-config create")
        older = AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=2,
            is_active=False,
            guardrails=AgentccOrgConfig.no_workspace_objects.get(
                organization=user.organization, is_active=True
            ).guardrails,
            alerting=alerting,
        )
        activated = auth_client.post(f"/agentcc/org-configs/{older.id}/activate/")
        assert activated.status_code == 200, activated.json()
        assert_own_slots("org-config activate")
    gateway = "/agentcc/gateways/default"
    updated = auth_client.post(
        f"{gateway}/update-config/", {"alerting": alerting}, format="json"
    )
    assert updated.status_code == 200, updated.json()
    assert_own_slots("update-config")
    toggled = auth_client.post(
        f"{gateway}/toggle-guardrail/",
        {"name": "azure-content-safety", "enabled": True},
        format="json",
    )
    assert toggled.status_code == 200, toggled.json()
    assert_own_slots("toggle-guardrail")
    updated_check = auth_client.post(
        f"{gateway}/update-guardrail/",
        {
            "name": "azure-content-safety",
            "config": {
                "enabled": True,
                "config": {"endpoint": CUSTOM_ENDPOINT, "api_key": "__encrypted__"},
            },
        },
        format="json",
    )
    assert updated_check.status_code == 200, updated_check.json()
    assert_own_slots("update-guardrail")
    policy = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "synthetic-policy",
            "scope": "global",
            "checks": [
                {
                    "name": "azure-content-safety",
                    "enabled": True,
                    "config": {"endpoint": CUSTOM_ENDPOINT},
                }
            ],
        },
        format="json",
    )
    assert policy.status_code == 200, policy.json()
    assert_own_slots("policy create")


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_guardrail_looks_each_host_up_once(push, auth_client, user, looked_up):
    # The payload and the merged entry it is saved as share one set of lookups.
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        created = auth_client.post(
            "/agentcc/org-configs/",
            {
                "guardrails": {
                    "checks": {
                        "pii-detection": _check({"config": {"entities": ["email"]}}),
                        "azure-content-safety": _check(
                            {
                                "enabled": False,
                                "config": {
                                    "endpoint": CUSTOM_ENDPOINT,
                                    "api_key": "test-key",
                                },
                            }
                        ),
                    }
                }
            },
            format="json",
        )
        assert created.status_code == 200, created.json()
    looked_up.clear()
    response = auth_client.post(
        "/agentcc/gateways/default/update-guardrail/",
        {
            "name": "azure-content-safety",
            "config": {
                "enabled": True,
                "config": {"endpoint": CUSTOM_ENDPOINT, "api_key": "__encrypted__"},
            },
        },
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert looked_up == ["contoso-guard.example.com"]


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
@pytest.mark.parametrize(
    "fields,leaf,path",
    [
        (
            {"guardrails": _hook({"url": "https://198.51.100.7/hook"})},
            "198.51.100.7",
            f"{HOOK}.url",
        ),
        (
            {"alerting": _channel(url="https://hookhost/a")},
            "hookhost",
            f"{CHANNEL}.url",
        ),
        (
            {
                "alerting": _channel(
                    url="https://example.com/a", headers={"X-SYNTHETIC": "${B}"}
                )
            },
            "X-SYNTHETIC",
            f"{CHANNEL}.headers",
        ),
    ],
)
def test_older_version_with_outbound_address_is_not_activated(
    auth_client, user, fields, leaf, path
):
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=False, **fields
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=2, is_active=True
    )
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    ) as push:
        response = auth_client.post(f"/agentcc/org-configs/{old.id}/activate/")
    _assert_refused(response, path, leaf)
    push.assert_not_called()
    old.refresh_from_db()
    assert not old.is_active


@pytest.mark.integration
@pytest.mark.api
def test_older_version_with_only_entries_turned_off_is_activated(auth_client, user):
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=False,
        guardrails=_stored_lakera(enabled=False),
        alerting=_channel(url="https://hookhost/a", enabled=False),
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=2, is_active=True
    )
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        response = auth_client.post(f"/agentcc/org-configs/{old.id}/activate/")
    assert response.status_code == 200, response.json()
    old.refresh_from_db()
    assert old.is_active


@pytest.mark.integration
@pytest.mark.api
def test_older_version_with_unusable_alert_window_is_activated(auth_client, user):
    old = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=False,
        alerting=_rule(window="59ns"),
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=2, is_active=True
    )
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        response = auth_client.post(f"/agentcc/org-configs/{old.id}/activate/")
    assert response.status_code == 200, response.json()
    old.refresh_from_db()
    assert old.is_active


# A check submitted turned off whose secret key is written as "${NAME}". The
# policy API stores a secret key encrypted, so such a submitted value is
# refused turned off too.
REFERENCE_OFF = {"enabled": False, "config": {"api_key": "${SYNTHETIC_NAME}"}}
# A section the Settings UI sends after switching off a check that holds a
# "${NAME}" value under a key stored as written: the UI keeps the stored
# config and flips only enabled.
REFERENCE_SECTION_OFF = {"checks": {"lakera-guard": _stored_reference(False)}}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "guardrails,path",
    [
        (
            {"checks": {"lakera-guard": REFERENCE_OFF}},
            "guardrails.checks.lakera-guard.config.api_key",
        ),
        (
            {"rules": [{"name": "lakera-guard", **REFERENCE_OFF}]},
            "guardrails.rules[0].config.api_key",
        ),
    ],
)
def test_settings_save_refuses_secret_reference_in_a_check_turned_off(
    auth_client, user, guardrails, path
):
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    ) as push:
        response = auth_client.post(
            "/agentcc/org-configs/", {"guardrails": guardrails}, format="json"
        )
    _assert_refused(response, path, "SYNTHETIC_NAME")
    push.assert_not_called()
    assert _versions(user) == []


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "guardrails",
    [
        # The check switched off, then Save & Activate.
        REFERENCE_SECTION_OFF,
        # Another setting of the section changed in the same save.
        {"fail_open": True, **REFERENCE_SECTION_OFF},
    ],
)
def test_settings_ui_save_with_a_reference_in_a_check_turned_off(
    auth_client, user, guardrails
):
    # The create route checks the submitted section whole, whatever an
    # earlier version stored, so no earlier version is needed here.
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        response = auth_client.post(
            "/agentcc/org-configs/", {"guardrails": guardrails}, format="json"
        )
    assert response.status_code == 200, response.json()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.version == 1
    assert config.guardrails["checks"]["lakera-guard"]["enabled"] is False
    # Turning it on again from the same UI is refused.
    on = {"checks": {"lakera-guard": _stored_reference(True)}}
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    ) as push:
        refused = auth_client.post(
            "/agentcc/org-configs/", {"guardrails": on}, format="json"
        )
    _assert_refused(refused, REFERENCE_PATH, "SYNTHETIC_NAME")
    push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "route,payload",
    [
        ("update-config", {"guardrails": REFERENCE_SECTION_OFF}),
        (
            "update-guardrail",
            {"name": "lakera-guard", "config": _stored_reference(False)},
        ),
    ],
)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_gateway_routes_accept_env_reference_in_a_check_turned_off(
    push, auth_client, user, route, payload
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    response = auth_client.post(
        f"/agentcc/gateways/default/{route}/", payload, format="json"
    )
    assert response.status_code == 200, response.json()
    assert [v for v, active in _versions(user) if active] == [2]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "route,payload,path",
    [
        (
            "update-config",
            {"guardrails": {"checks": {"lakera-guard": REFERENCE_OFF}}},
            "guardrails.checks.lakera-guard.config.api_key",
        ),
        (
            "update-guardrail",
            {"name": "lakera-guard", "config": REFERENCE_OFF},
            "config.config.api_key",
        ),
    ],
)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_gateway_routes_refuse_secret_reference_in_a_check_turned_off(
    push, auth_client, user, route, payload, path
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    response = auth_client.post(
        f"/agentcc/gateways/default/{route}/", payload, format="json"
    )
    _assert_refused(response, path, "SYNTHETIC_NAME")
    push.assert_not_called()
    assert _versions(user) == [(1, True)]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("is_active", [True, False])
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_policy_accepts_env_reference_in_a_check_turned_off(
    sync, push, auth_client, user, is_active
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    created = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "synthetic-policy",
            "scope": "global",
            "is_active": is_active,
            "checks": [{"name": "lakera-guard", **_stored_reference(False)}],
        },
        format="json",
    )
    assert created.status_code == 200, created.json()
    policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=user.organization, name="synthetic-policy"
    )
    assert policy.checks[0]["enabled"] is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("is_active", [True, False])
@pytest.mark.parametrize(
    "checks",
    [
        [{"name": "lakera-guard", **REFERENCE_OFF}],
        # The entry left on keeps the stored value that stands for a secret,
        # which a push replaces with the secret saved under its name: the
        # one the entry turned off holds.
        [
            {"name": "lakera-guard", **REFERENCE_OFF},
            {
                "name": "lakera-guard",
                "enabled": True,
                "config": {"api_key": "__encrypted__"},
            },
        ],
    ],
)
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_policy_refuses_secret_reference_in_a_check_turned_off(
    sync, push, auth_client, user, checks, is_active
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    created = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "synthetic-policy",
            "scope": "global",
            "is_active": is_active,
            "checks": checks,
        },
        format="json",
    )
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="synthetic-saved",
        checks=[],
        is_active=is_active,
    )
    patched = auth_client.patch(
        f"/agentcc/guardrail-policies/{policy.id}/", {"checks": checks}, format="json"
    )
    for response in (created, patched):
        _assert_refused(response, "checks[0].config.api_key", "SYNTHETIC_NAME")
    policy.refresh_from_db()
    assert policy.checks == []
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=user.organization, name="synthetic-policy"
    ).exists()
    push.assert_not_called()
    sync.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_inactive_policy_refuses_env_reference_in_a_check_left_on(
    sync, push, auth_client, user
):
    # The policy's checks do not run while it is inactive, but a secret key is
    # stored encrypted, so activating it later could not see the value.
    is_active = False
    checks = [
        {
            "name": "lakera-guard",
            "enabled": True,
            "config": {"api_key": "${SYNTHETIC_NAME}"},
        }
    ]
    created = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "synthetic-policy",
            "scope": "global",
            "is_active": is_active,
            "checks": checks,
        },
        format="json",
    )
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="synthetic-saved",
        checks=[],
        is_active=is_active,
    )
    patched = auth_client.patch(
        f"/agentcc/guardrail-policies/{policy.id}/", {"checks": checks}, format="json"
    )
    for response in (created, patched):
        _assert_refused(response, "checks[0].config.api_key", "SYNTHETIC_NAME")
    policy.refresh_from_db()
    assert policy.checks == []
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=user.organization, name="synthetic-policy"
    ).exists()
    push.assert_not_called()
    sync.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "enabled,payload",
    [
        (True, {"guardrails": {"checks": {"lakera-guard": {"enabled": False}}}}),
        (False, {"guardrails": {"fail_open": True}}),
    ],
)
@pytest.mark.parametrize("stored", [_stored_reference, _stored_secret_reference])
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_config_saves_with_a_stored_reference_left_off(
    push, auth_client, user, enabled, payload, stored
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={"checks": {"lakera-guard": stored(enabled)}},
    )
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/", payload, format="json"
    )
    assert response.status_code == 200, response.json()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.version == 2
    assert config.guardrails["checks"]["lakera-guard"]["enabled"] is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "route,payload",
    [
        (
            "update-config",
            {"guardrails": {"checks": {"lakera-guard": {"enabled": True}}}},
        ),
        ("update-guardrail", {"name": "lakera-guard", "config": {"enabled": True}}),
        ("toggle-guardrail", {"name": "lakera-guard", "enabled": True}),
    ],
)
@pytest.mark.parametrize("stored,path", STORED_REFERENCES)
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_stored_reference_left_off_is_refused_when_turned_on(
    push, auth_client, user, route, payload, stored, path
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={"checks": {"lakera-guard": stored(False)}},
    )
    response = auth_client.post(
        f"/agentcc/gateways/default/{route}/", payload, format="json"
    )
    _assert_refused(response, path, "SYNTHETIC_NAME")
    push.assert_not_called()
    assert _versions(user) == [(1, True)]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("stored,path", STORED_REFERENCES)
def test_older_version_with_a_reference_left_off_is_activated(
    auth_client, user, stored, path
):
    off = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=False,
        guardrails={"checks": {"lakera-guard": stored(False)}},
    )
    on = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=2,
        is_active=False,
        guardrails={"checks": {"lakera-guard": stored(True)}},
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=3, is_active=True
    )
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ):
        refused = auth_client.post(f"/agentcc/org-configs/{on.id}/activate/")
        activated = auth_client.post(f"/agentcc/org-configs/{off.id}/activate/")
    _assert_refused(refused, path, "SYNTHETIC_NAME")
    assert activated.status_code == 200, activated.json()
    assert sorted(_versions(user)) == [(1, True), (2, False), (3, False)]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("scope", ["global", "key"])
@pytest.mark.parametrize("stored", [_stored_reference, _stored_secret_reference])
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_stored_policy_with_a_reference_left_off_still_saves(
    sync, push, auth_client, user, scope, stored
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    key = _key(user.organization)
    checks = [{"name": "lakera-guard", **stored(False)}]
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="saved-before-checks",
        scope=scope,
        applied_keys=[str(key.id)] if scope == "key" else [],
        is_active=True,
        checks=checks,
    )
    url = f"/agentcc/guardrail-policies/{policy.id}/"
    patched = auth_client.patch(url, {"description": "synthetic"}, format="json")
    assert patched.status_code == 200, patched.json()
    applied = auth_client.post(
        f"{url}apply/", {"key_ids": [str(key.id)]}, format="json"
    )
    assert applied.status_code == 200, applied.json()
    policy.refresh_from_db()
    assert (policy.description, policy.scope) == ("synthetic", "key")
    assert policy.checks == checks


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.gateway.push_org_config", return_value=True)
def test_update_guardrail_lookup_time_starts_after_the_row_lock(
    push, auth_client, user, monkeypatch
):
    stored = _check(
        {
            "enabled": False,
            "config": {
                "endpoint": "https://api.lakera.ai/v2/guard",
                "api_key": "test-key",
            },
        }
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        guardrails={"checks": {"lakera-guard": stored}},
    )
    monkeypatch.setattr(outbound_settings, "RESOLVE_TIMEOUT_SECONDS", 0.5)
    update_org_config = AgentccGatewayViewSet._update_org_config

    def after_a_wait(self, *args, **kwargs):
        # Another save for the same organization holds the row lock for
        # longer than one lookup deadline.
        time.sleep(0.8)
        return update_org_config(self, *args, **kwargs)

    monkeypatch.setattr(AgentccGatewayViewSet, "_update_org_config", after_a_wait)
    response = auth_client.post(
        "/agentcc/gateways/default/update-guardrail/",
        {"name": "lakera-guard", "config": {"enabled": True}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert config.guardrails["checks"]["lakera-guard"]["enabled"] is True


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.views.guardrail_policy.push_org_config", return_value=True)
@patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
def test_key_policy_activation_looks_each_stored_host_up_once(
    sync, push, auth_client, user, looked_up
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True
    )
    key = _key(user.organization)
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="synthetic-key-policy",
        scope="key",
        applied_keys=[str(key.id)],
        is_active=False,
        checks=[
            {
                "name": "azure-content-safety",
                "enabled": True,
                "config": {"endpoint": CUSTOM_ENDPOINT},
            }
        ],
    )
    response = auth_client.patch(
        f"/agentcc/guardrail-policies/{policy.id}/", {"is_active": True}, format="json"
    )
    assert response.status_code == 200, response.json()
    assert looked_up == ["contoso-guard.example.com"]
