"""Regression tests for connector egress hostname validation and Daytona allowlists."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from simulate.services.harness_provider import _validate_known_hosted_egress
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import (
    _normalize_egress_domains,
    _resolved_egress_domains,
    _validate_egress_host,
    _validate_resolved_egress_domains,
)
from simulate.services.hosted_sandbox import (
    DaytonaSandboxRuntimeProvider,
    SandboxLaunchSpec,
    SandboxProviderConfigurationError,
)


class _Value:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _DaytonaClient:
    created = None

    def __init__(self, _config):
        self.sandbox = SimpleNamespace(
            id="daytona-sandbox",
            fs=SimpleNamespace(),
            process=SimpleNamespace(),
        )

    def create(self, params, *, timeout):
        type(self).created = (params, timeout)
        return self.sandbox


def _fake_daytona_module():
    error = type("DaytonaError", (Exception,), {})
    return SimpleNamespace(
        Daytona=_DaytonaClient,
        DaytonaConfig=_Value,
        CreateSandboxFromImageParams=_Value,
        CreateSandboxFromSnapshotParams=_Value,
        Image=SimpleNamespace(from_dockerfile=staticmethod(lambda value: value)),
        Resources=_Value,
        DaytonaError=error,
        DaytonaNotFoundError=type("DaytonaNotFoundError", (error,), {}),
        DaytonaConflictError=type("DaytonaConflictError", (error,), {}),
    )


def _launch_spec(**overrides) -> SandboxLaunchSpec:
    values = {
        "cpu_units": 4,
        "memory_mb": 8192,
        "disk_gb": 10,
        "ttl_seconds": 7200,
        "os_user": "svc-control",
        "labels": {"futureagi.job": "job-egress"},
        "allowed_domains": ("api.example.com",),
        "allowed_cidrs": (),
        "unrestricted_egress": False,
    }
    values.update(overrides)
    return SandboxLaunchSpec(**values)


@pytest.mark.parametrize(
    ("connector", "config", "target_secrets"),
    [
        (
            "vapi",
            {"api_base_url": "https://voice.example.com,host.docker.internal"},
            {"VAPI_API_KEY": "x"},
        ),
        (
            "vapi",
            {"websocket_url": "wss://*"},
            {"VAPI_API_KEY": "x"},
        ),
        (
            "vapi",
            {"api_base_url": "https://*.com"},
            {"VAPI_API_KEY": "x"},
        ),
        (
            "vapi",
            {"api_base_url": "https://host.docker.internal,sub.vapi.ai"},
            {"VAPI_API_KEY": "x"},
        ),
        (
            "retell",
            {"api_url": "https://a.example.com,10.0.0.5"},
            {"RETELL_API_KEY": "x"},
        ),
        (
            "retell",
            {"livekit_url": "wss://host.docker.internal,node.livekit.cloud"},
            {"RETELL_API_KEY": "x"},
        ),
        (
            "livekit",
            {"livekit_url": "wss://lk.example.com,host.docker.internal"},
            {},
        ),
        (
            "livekit",
            {},
            {"LIVEKIT_URL": "wss://lk.example.com,169.254.169.254"},
        ),
        (
            "livekit",
            {"livekit_url": "wss://*"},
            {},
        ),
    ],
)
def test_connector_url_malformed_or_wildcard_hosts_rejected(
    settings, connector, config, target_secrets
):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = {
        "agent": {
            "connector": connector,
            "mode": "connect_only",
            "config": config,
        },
        "security": {"allowed_egress_domains": []},
    }

    domains = _resolved_egress_domains(
        payload,
        target_secrets,
        {},
        None,
        browser_sites=(),
    )

    with pytest.raises(HostedHarnessError) as exc:
        _validate_resolved_egress_domains(domains)

    assert exc.value.code == "egress_domain_invalid"
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    ("connector", "config"),
    [
        ("vapi", {"api_base_url": "https://voice.example.com,host.docker.internal"}),
        ("vapi", {"websocket_url": "wss://*"}),
        ("vapi", {"api_base_url": "https://*.com"}),
        ("retell", {"api_url": "https://a.example.com,10.0.0.5"}),
        ("livekit", {"livekit_url": "wss://lk.example.com,host.docker.internal"}),
    ],
)
def test_admission_rejects_malformed_connector_egress_urls(settings, connector, config):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    payload = {
        "agent": {
            "connector": connector,
            "mode": "connect_only",
            "config": config,
            "secret_refs": {},
        },
        "security": {"allowed_egress_domains": []},
        "runtime": {"cpu_units": 2, "memory_mb": 4096, "disk_gb": 10},
    }

    with pytest.raises(HostedHarnessError) as exc:
        _validate_known_hosted_egress(
            payload, callback_url="https://platform.example.com/callback"
        )

    assert exc.value.code == "egress_domain_invalid"
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    "invalid_host",
    [
        "",
        " ",
        " api.example.com",
        "*",
        "*.",
        "*.com",
        "*.internal",
        "*.*.example.com",
        "foo*.example.com",
        "voice.example.com,host.docker.internal",
        "10.0.0.5,a.example.com",
        "a.example.com,foo.localhost",
        "a.example.com,b.example.com",
        "*.1.1.1.1",
        "01.01.01.01",
        "intranet",
        "-bad.example.com",
        "bad-.example.com",
        "a..example.com",
    ],
)
def test_validate_egress_host_rejects_invalid_hosts(invalid_host):
    with pytest.raises(HostedHarnessError) as exc:
        _validate_egress_host(invalid_host)

    assert exc.value.code == "egress_domain_invalid"
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    "private_host",
    [
        "localhost",
        "sub.localhost",
        "*.localhost",
        "host.docker.internal",
        "*.docker.internal",
        "host.containers.internal",
        "*.containers.internal",
        "metadata.google.internal",
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.1",
        "169.254.169.254",
        "::1",
        "::ffff:127.0.0.1",
        "fe80::1",
        "fc00::1",
    ],
)
def test_validate_egress_host_rejects_private_hosts(private_host):
    with pytest.raises(HostedHarnessError) as exc:
        _validate_egress_host(private_host)

    assert exc.value.code == "egress_domain_private"
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    "valid_host",
    [
        "api.example.com",
        "platform.example",
        "*.vapi.ai",
        "*.livekit.cloud",
        "*.turn.livekit.cloud",
        "1.1.1.1",
        "2606:4700:4700::1111",
    ],
)
def test_validate_egress_host_accepts_valid_hosts(valid_host):
    _validate_egress_host(valid_host)


def test_normalize_egress_domains_keeps_malformed_entries_for_validation():
    normalized = _normalize_egress_domains(
        ["*.vapi.ai", "host.docker.internal,sub.vapi.ai", "*.com", "api.vapi.ai"]
    )
    assert "api.vapi.ai" not in normalized
    assert "*.vapi.ai" in normalized
    assert "host.docker.internal,sub.vapi.ai" in normalized
    assert "*.com" in normalized


@pytest.mark.parametrize(
    "bad_domains",
    [
        ("voice.example.com,host.docker.internal",),
        ("a.example.com,10.0.0.5",),
        ("*",),
        ("*.com",),
        ("*.1.1.1.1",),
        ("api.example.com", "bad,entry.example.com"),
    ],
)
def test_daytona_provider_rejects_packed_or_wildcard_domains(
    settings, monkeypatch, bad_domains
):
    monkeypatch.setitem(sys.modules, "daytona", _fake_daytona_module())
    _DaytonaClient.created = None
    settings.DAYTONA_API_KEY = "key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_DOCKERFILE = ""

    provider = DaytonaSandboxRuntimeProvider()
    with pytest.raises(SandboxProviderConfigurationError):
        provider.create(_launch_spec(allowed_domains=bad_domains), timeout=300)

    assert _DaytonaClient.created is None


def test_daytona_provider_sends_validated_connector_domains_without_commas_or_star(
    settings, monkeypatch
):
    monkeypatch.setitem(sys.modules, "daytona", _fake_daytona_module())
    _DaytonaClient.created = None
    settings.DAYTONA_API_KEY = "key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_DOCKERFILE = ""
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []

    payload = {
        "agent": {
            "connector": "vapi",
            "mode": "connect_only",
            "config": {"api_base_url": "https://voice.example.com"},
        },
        "security": {"allowed_egress_domains": []},
    }
    domains = _resolved_egress_domains(
        payload, {"VAPI_API_KEY": "x"}, {}, None, browser_sites=()
    )
    _validate_resolved_egress_domains(domains)

    spec = _launch_spec(allowed_domains=tuple(sorted(domains)))
    provider = DaytonaSandboxRuntimeProvider()
    provider.create(spec, timeout=300)

    params, _ = _DaytonaClient.created
    assert params.domain_allow_list is not None
    assert all("," not in item and item != "*" for item in spec.allowed_domains)
    sent_entries = params.domain_allow_list.split(",")
    assert sent_entries == list(spec.allowed_domains)
    assert all(entry != "*" for entry in sent_entries)


def _gateway_material(url: str, *, with_agentcc_key: bool = True) -> dict[str, str]:
    """The gateway part of _platform_simulator_material, for a gateway at ``url``."""
    material = {
        "ALK_CLAUDE_GATEWAY_URL": url,
        "ALK_CLAUDE_GATEWAY_API_KEY": "x",
        "AGENTCC_BASE_URL": url,
    }
    if with_agentcc_key:
        material["AGENTCC_API_KEY"] = "x"
    return material


def _vapi_payload() -> dict:
    return {
        "agent": {
            "connector": "vapi",
            "mode": "connect_only",
            "config": {"api_base_url": "https://voice.example.com"},
        },
        "security": {"allowed_egress_domains": []},
    }


def test_single_label_platform_gateway_host_is_left_out_of_egress(settings):
    """A Compose stack's gateway service name cannot be an allow list entry; the launch
    still validates instead of failing with egress_domain_invalid."""
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []

    domains = _resolved_egress_domains(
        _vapi_payload(),
        {"VAPI_API_KEY": "x"},
        _gateway_material("http://agentcc-gateway:8080"),
        None,
        browser_sites=(),
    )

    assert "agentcc-gateway" not in domains
    assert "voice.example.com" in domains
    _validate_resolved_egress_domains(domains)


def test_dns_platform_gateway_host_stays_in_egress(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []

    domains = _resolved_egress_domains(
        _vapi_payload(),
        {"VAPI_API_KEY": "x"},
        _gateway_material("https://gateway.futureagi.test/v1", with_agentcc_key=False),
        None,
        browser_sites=(),
    )

    assert "gateway.futureagi.test" in domains
    _validate_resolved_egress_domains(domains)


def test_private_platform_gateway_host_is_still_refused(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []

    domains = _resolved_egress_domains(
        _vapi_payload(),
        {"VAPI_API_KEY": "x"},
        _gateway_material("http://10.0.0.5:8080"),
        None,
        browser_sites=(),
    )

    with pytest.raises(HostedHarnessError) as exc:
        _validate_resolved_egress_domains(domains)

    assert exc.value.code == "egress_domain_private"
