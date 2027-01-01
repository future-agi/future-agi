from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tracemalloc
import uuid
import zlib
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from datetime import timedelta
from types import ModuleType, SimpleNamespace
from typing import NamedTuple
from unittest.mock import Mock, patch
from urllib.parse import quote, urlparse

import pytest
from django.test import override_settings
from django.utils import timezone
from minio.error import S3Error

from simulate.models import (
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessManifest,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.models.test_execution import CallExecution
from simulate.selectors.agent_fix import ran_at
from simulate.services import harness_usage
from simulate.services.agent_setup import store_agent
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.harness_provider import serialize_job
from simulate.services.harness_usage import (
    harness_consumption,
    record_harness_usage,
    replay_harness_usage,
)
from simulate.services.hosted_harness import (
    PLATFORM_FAILURE_DOMAINS,
    STOPPED_WITH_RESULTS_MISSING,
    HostedHarnessError,
    NothingToLaunch,
    begin_scenarios,
    create_hosted_job,
    provision_scenarios,
    record_cleanup,
    register_attempt,
    request_cancellation,
    scope_dispatch_to_rerun,
    update_execution_counts,
)
from simulate.services.hosted_harness_diagnostics import cached_attempt_redaction_values
from simulate.services.hosted_harness_gateway import (
    _ADJUSTMENTS_PATH,
    _DISPATCH_UNCONFIRMED_GRACE_SECONDS,
    _SIMULATOR_SECRETS_PATH,
    BUNDLE_SOURCE_STALE,
    HostedHarnessGateway,
    HostedSourceAcquirer,
    _authoring_archive_for,
    _authoring_ttl_seconds,
    _connector_egress_domains,
    _execution_ttl_seconds,
    _known_simulator_egress_inputs,
    _normalize_egress_domains,
    _platform_simulator_material,
    _postgres_json_safe,
    _provider_egress_domains,
    _provider_import_authoring_material,
    _read_harness_spend,
    _resolved_egress_domains,
    _safe_source_member,
    _seed_contract_for,
    _source_mismatch_retried,
    _source_object_key,
    _validate_resolved_egress_domains,
    _webrtc_egress_cidrs,
    _with_browser_allowed_sites,
    _with_egress_allowed_hosts,
    attach_platform_browser_provider_secret_refs,
    attach_platform_simulator_secret_refs,
    detect_source_api_key_reads,
    detect_source_api_keys,
    detect_source_connectors,
    detect_source_credentials,
    guest_failure_cause,
    guest_job_document,
    pack_authoring_archive,
    prepare_dispatch_payload,
    resolve_authored_connector,
    resolve_platform_browser_provider_secrets,
    resolve_platform_simulator_secrets,
    store_source_archive,
    stored_upload_name,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.services.hosted_sandbox import (
    SandboxCommandNotSentError,
    SandboxConflictError,
    SandboxFileNotFoundError,
    SandboxNotFoundError,
    SandboxProviderError,
)
from simulate.tests.e2b_commands import (
    E2BBackedSandbox,
    StopAtCommand,
    fake_e2b_module,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload
from simulate.tests.sandbox_reads import (
    Oversized,
    RefusedRead,
    answer_read,
    reading_exec,
    refuse_read,
)
from simulate.tests.test_agent_setup_service import source_agent
from tfc.ee_loader import has_ee


@pytest.fixture(autouse=True)
def _no_conversation_runtime(monkeypatch):
    """A launch asks for the conversation's harness; tests never start one."""
    started: list[str] = []
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, _base_url: started.append(conversation_id),
    )
    return started


@pytest.fixture(autouse=True)
def _isolate_platform_simulator_environment(settings, monkeypatch):
    """Tests opt in explicitly instead of reading the developer machine's provider keys.

    Hosted runs require AgentCC, so every test starts with one configured; a test about its
    absence removes it.
    """
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    for name in (
        "AGENTCC_BASE_URL",
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_HARNESS_API_KEY",
        "ALK_HOSTED_AGENTCC_MODEL",
        "ALK_HARNESS",
        "ALK_HARNESS_MODEL",
        "SIMULATOR_STT_PROVIDER",
        "SIMULATOR_TTS_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")


def test_guest_failure_cause_preserves_legacy_runnable_entrypoint_blocker() -> None:
    assert guest_failure_cause(
        "runtime validation: attempt 5/5\n"
        "  - lookup_account: no runnable shipped entrypoint was identified; "
        "expose the real implementation as an importable callable or an HTTP service\n"
    ) == (
        "lookup_account: no runnable shipped entrypoint was identified; "
        "expose the real implementation as an importable callable or an HTTP service"
    )


def test_platform_simulator_material_uses_deployment_credentials_only(monkeypatch):
    monkeypatch.setenv("SIMULATOR_LLM_PROVIDER", "vertex")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "gemini-3.7-flash")
    monkeypatch.delenv("ALK_HARNESS", raising=False)
    monkeypatch.delenv("ALK_HARNESS_MODEL", raising=False)
    monkeypatch.setenv("ALK_HOSTED_AGENTCC_BASE_URL", "https://gateway.futureagi.test")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-key")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-key")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "platform-deepgram-secret")
    monkeypatch.setenv("CARTESIA_API_KEY", "platform-cartesia-secret")
    monkeypatch.setenv("LIVEKIT_URL", "wss://platform-livekit.example")
    monkeypatch.setenv("LIVEKIT_API_KEY", "platform-livekit-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "platform-livekit-secret")
    monkeypatch.setenv("LIVEKIT_OUTBOUND_TRUNK_ID", "ST_platform-outbound")
    monkeypatch.setenv("PSTN_CALLER_NUMBER", "+14155550123")

    values = _platform_simulator_material()

    # Behind the gateway neither the models nor speech need a vendor credential in the sandbox.
    assert "GOOGLE_CLOUD_PROJECT" not in values
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in values
    assert "DEEPGRAM_API_KEY" not in values
    assert "CARTESIA_API_KEY" not in values
    # Telephony is per job: a launch adds it only for a job whose caller uses it.
    telephony = {
        "LIVEKIT_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "SIP_OUTBOUND_TRUNK_ID",
        "SIP_OUTBOUND_FROM_NUMBER",
    }
    assert telephony.isdisjoint(values)
    assert values["ALK_HARNESS"] == "claude"
    assert values["ALK_HARNESS_MODEL"] == "vertex_ai/gemini-3.7-flash"
    assert values["ALK_CLAUDE_GATEWAY_URL"] == "https://gateway.futureagi.test"
    assert values["ALK_CLAUDE_GATEWAY_API_KEY"] == "harness-key"
    assert "ANTHROPIC_VERTEX_PROJECT_ID" not in values


def test_platform_simulator_defaults_to_gateway_authoring_and_gemini_caller(
    monkeypatch,
):
    monkeypatch.delenv("SIMULATOR_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("SIMULATOR_LLM_MODEL", raising=False)

    values = _platform_simulator_material()

    assert values["SIMULATOR_LLM_PROVIDER"] == "vertex"
    assert values["SIMULATOR_LLM_MODEL"] == "vertex_ai/gemini-3.8-flash"
    assert values["ALK_HARNESS"] == "claude"
    assert values["ALK_HARNESS_MODEL"] == "vertex_ai/gemini-3.7-flash"


def test_platform_authoring_backend_is_independent_from_simulated_caller(monkeypatch):
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "platform-internal-key")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "platform-harness-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("SIMULATOR_LLM_PROVIDER", "vertex")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "gemini-3.1-flash-lite")
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("ALK_HARNESS_MODEL", "claude-sonnet-4-6")
    values = _platform_simulator_material()

    assert values["ALK_HARNESS"] == "claude"
    assert values["ALK_HARNESS_MODEL"] == "claude-sonnet-4-6"
    assert values["SIMULATOR_LLM_PROVIDER"] == "vertex"
    assert values["SIMULATOR_LLM_MODEL"] == "gemini-3.1-flash-lite"
    assert values["AGENTCC_API_KEY"] == "platform-harness-key"


def test_claude_authoring_prefers_platform_owned_harness_key(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("ALK_HARNESS_MODEL", "vertex_ai/gemini-3.7-flash")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-service-key")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")

    values = _platform_simulator_material()

    assert values["AGENTCC_API_KEY"] == "harness-virtual-key"
    assert values["AGENTCC_BASE_URL"] == "https://gateway.example.test"
    assert "gateway.example.test" in _resolved_egress_domains(
        {"agent": {"connector": "auto"}, "security": {"allowed_egress_domains": []}},
        {},
        values,
        None,
        browser_sites=[],
    )


def test_platform_ambience_clips_reach_the_harness_and_its_egress(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-service-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.delenv("ALK_BACKGROUND_NOISE_CATALOG", raising=False)

    values = _platform_simulator_material()

    clips = json.loads(values["ALK_BACKGROUND_NOISE_CATALOG"])
    assert clips and all(
        clip["environment"] and clip["url"].startswith("https://") for clip in clips
    )
    domains = _resolved_egress_domains(
        {"agent": {"connector": "auto"}, "security": {"allowed_egress_domains": []}},
        {},
        values,
        None,
        browser_sites=[],
    )
    assert {urlparse(clip["url"]).hostname for clip in clips} <= domains


def test_caller_barge_in_rate_comes_from_platform_configuration(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "gemini")
    monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "0.2")
    values = _platform_simulator_material()
    assert values["HARNESS_CALLER_BARGE_IN_RATE"] == "0.2"


def test_authoring_duration_cap_reaches_the_sandbox(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "gemini")
    monkeypatch.setenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", "5400")
    values = _platform_simulator_material()
    assert values["ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS"] == "5400"


def test_overlap_live_proof_settings_reach_platform_simulator_material_when_set(
    monkeypatch,
):
    monkeypatch.setenv("ALK_HARNESS", "gemini")
    monkeypatch.delenv("ALK_OVERLAP_LIVE_PROOF", raising=False)
    monkeypatch.delenv("ALK_OVERLAP_LIVE_PROOF_LANES", raising=False)
    unset_values = _platform_simulator_material()
    assert "ALK_OVERLAP_LIVE_PROOF" not in unset_values
    assert "ALK_OVERLAP_LIVE_PROOF_LANES" not in unset_values

    monkeypatch.setenv("ALK_OVERLAP_LIVE_PROOF", "1")
    monkeypatch.setenv("ALK_OVERLAP_LIVE_PROOF_LANES", "2")
    set_values = _platform_simulator_material()
    assert set_values["ALK_OVERLAP_LIVE_PROOF"] == "1"
    assert set_values["ALK_OVERLAP_LIVE_PROOF_LANES"] == "2"


def test_a_deployment_catalogue_overrides_the_platform_clips(monkeypatch, tmp_path):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-service-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    inline = '[{"environment":"street","url":"https://clips.example.test/street.mp3"}]'
    monkeypatch.setenv("ALK_BACKGROUND_NOISE_CATALOG", inline)

    values = _platform_simulator_material()

    assert values["ALK_BACKGROUND_NOISE_CATALOG"] == inline

    path = tmp_path / "clips.json"
    path.write_text(inline, encoding="utf-8")
    monkeypatch.setenv("ALK_BACKGROUND_NOISE_CATALOG", str(path))

    values = _platform_simulator_material()

    assert values["ALK_BACKGROUND_NOISE_CATALOG"] == inline


def test_admission_counts_the_ambience_hosts_that_launch_adds(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-service-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.delenv("ALK_BACKGROUND_NOISE_CATALOG", raising=False)
    payload = {
        "agent": {"connector": "auto"},
        "security": {"allowed_egress_domains": []},
    }

    launched = _platform_simulator_material()
    clip_hosts = {
        urlparse(clip["url"]).hostname
        for clip in json.loads(launched["ALK_BACKGROUND_NOISE_CATALOG"])
    }

    assert clip_hosts <= _resolved_egress_domains(
        payload,
        {},
        _known_simulator_egress_inputs(),
        None,
        browser_sites=[],
    )


def test_claude_authoring_uses_separate_remote_gateway_key(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("ALK_HARNESS_MODEL", "vertex_ai/gemini-3.7-flash")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "local-internal-key")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "remote-virtual-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.futureagi.com")

    values = _platform_simulator_material()

    assert values["AGENTCC_API_KEY"] == "remote-virtual-key"
    assert values["ALK_CLAUDE_GATEWAY_API_KEY"] == "remote-virtual-key"
    assert "local-internal-key" not in values.values()
    assert values["AGENTCC_BASE_URL"] == "https://gateway.futureagi.com"


def test_hosted_runs_require_sandbox_reachable_gateway(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")
    monkeypatch.delenv("AGENTCC_BASE_URL", raising=False)

    with pytest.raises(HostedHarnessError) as exc:
        _platform_simulator_material()

    assert exc.value.code == "agentcc_not_configured"


def test_sandbox_authoring_refuses_internal_key_fallback(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-evaluator-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")

    with pytest.raises(HostedHarnessError) as exc:
        _platform_simulator_material()

    assert exc.value.code == "agentcc_not_configured"
    assert exc.value.status_code == 503
    assert "AGENTCC_HARNESS_API_KEY" in str(exc.value)
    assert "internal-evaluator-key" not in str(exc.value)


def test_provider_egress_includes_vertex_auth_and_both_model_regions():
    domains = _provider_egress_domains(
        {
            "GOOGLE_APPLICATION_CREDENTIALS_JSON": "<encrypted-at-rest>",
            "GOOGLE_CLOUD_LOCATION": "us-central1",
        }
    )

    assert domains == {
        "aiplatform.googleapis.com",
        "oauth2.googleapis.com",
        "us-central1-aiplatform.googleapis.com",
        "us-east5-aiplatform.googleapis.com",
    }


@pytest.mark.parametrize("location", ["eu", "us", "EU"])
def test_provider_egress_uses_vertex_multi_region_host(location):
    domains = _provider_egress_domains(
        {
            "GOOGLE_APPLICATION_CREDENTIALS_JSON": "<encrypted-at-rest>",
            "GOOGLE_CLOUD_LOCATION": location,
        }
    )

    assert domains == {
        "aiplatform.googleapis.com",
        "oauth2.googleapis.com",
        "us-east5-aiplatform.googleapis.com",
        f"aiplatform.{location.lower()}.rep.googleapis.com",
    }


def test_provider_egress_includes_scoped_claude_gateway():
    assert _provider_egress_domains(
        {
            "ALK_CLAUDE_GATEWAY_URL": "https://gateway.futureagi.com",
            "ALK_CLAUDE_GATEWAY_API_KEY": "opaque",
        }
    ) == {"gateway.futureagi.com"}


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"OPENAI_API_KEY": "k"}, {"api.openai.com"}),
        (
            {
                "OPENAI_API_KEY": "k",
                "OPENAI_BASE_URL": "https://gateway.example.com/v1",
            },
            {"gateway.example.com"},
        ),
        (
            {
                "ANTHROPIC_API_KEY": "k",
                "ANTHROPIC_BASE_URL": "https://gateway.example.com",
            },
            {"gateway.example.com"},
        ),
        (
            {
                "GEMINI_API_KEY": "k",
                "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            },
            {"gateway.example.com"},
        ),
        (
            {
                "GOOGLE_API_KEY": "k",
                "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            },
            {"gateway.example.com"},
        ),
        (
            {
                "GEMINI_API_KEY": "k",
                "GOOGLE_GEMINI_BASE_URL": "http://metadata.example.com",
            },
            {"generativelanguage.googleapis.com"},
        ),
        # A private base is never opened in egress: the provider's own host stays, as without a base.
        (
            {
                "OPENAI_API_KEY": "k",
                "OPENAI_BASE_URL": "http://metadata.example.com/v1",
            },
            {"api.openai.com"},
        ),
        (
            {
                "OPENAI_API_KEY": "k",
                "OPENAI_BASE_URL": "http://192.168.1.20:4000/v1",
            },
            {"api.openai.com"},
        ),
        # A plain public IP address is opened as it is.
        (
            {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "http://1.1.1.1:8080/v1"},
            {"1.1.1.1"},
        ),
        # An address spelled as a number is never opened, wherever it resolves.
        (
            {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "http://0177.0.0.1/v1"},
            {"api.openai.com"},
        ),
        (
            {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "http://0x7f000001/v1"},
            {"api.openai.com"},
        ),
        # A base that does not resolve from here is still the host the agent calls.
        (
            {
                "OPENAI_API_KEY": "k",
                "OPENAI_BASE_URL": "https://gateway.unresolved.example/v1",
            },
            {"gateway.unresolved.example"},
        ),
    ],
)
def test_provider_egress_follows_the_agent_s_base_url_as_preflight_probes_it(
    values, expected
):
    hosts = {
        "gateway.example.com": "93.184.215.14",
        "metadata.example.com": "169.254.169.254",
    }

    def resolve(host, *_args, **_kwargs):
        if host not in hosts:
            raise socket.gaierror(socket.EAI_NONAME, "unknown host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (hosts[host], 0))]

    with patch("agentcc.services.url_safety.socket.getaddrinfo", resolve):
        domains = _provider_egress_domains(values)
        assert domains == expected
        _validate_resolved_egress_domains(domains)


@pytest.mark.parametrize(
    ("base", "opened"),
    [
        ("https://gateway.example.com/v1", True),
        ("http://1.1.1.1:8080/v1", True),
        ("http://[2606:4700:4700::1111]/v1", True),
        ("http://01.01.01.01/v1", False),
        ("http://16843009/v1", False),
        ("http://0x01010101/v1", False),
    ],
)
def test_preflight_and_egress_make_the_same_decision_on_a_base_host(base, opened):
    """A base the credential check calls is the host the launch opens, and one it
    refuses is never opened, so a passing check never meets a closed egress."""
    from simulate.services.harness_credential_probes import (
        OPENAI_BASE_ALIASES,
        probe,
    )
    from simulate.services.hosted_harness_gateway import _base_url_host

    def resolve(host, *_args, **_kwargs):
        address = "93.184.215.14" if host == "gateway.example.com" else "1.1.1.1"
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        address = host if ":" in host else address
        return [(family, socket.SOCK_STREAM, 6, "", (address, 0))]

    values = {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": base}
    with (
        patch("agentcc.services.url_safety.socket.getaddrinfo", resolve),
        patch(
            "simulate.services.harness_credential_probes._request",
            return_value=Mock(status_code=200),
        ),
    ):
        checked = probe("openai", values).ok
        host = _base_url_host(values, OPENAI_BASE_ALIASES)

    assert checked is opened
    assert (host is not None) is opened


def test_a_private_gateway_the_deployment_allows_launches_as_without_a_base(
    monkeypatch,
):
    """A private gateway passes preflight where private provider URLs are allowed; egress never opens a private
    host, so the launch keeps the provider's own host and is not refused."""
    from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV

    monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, "true")
    domains = _provider_egress_domains(
        {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "http://192.168.1.20:4000/v1"}
    )

    assert domains == {"api.openai.com"}
    _validate_resolved_egress_domains(domains)


def _resolve_example_hosts(host, *_args, **_kwargs):
    hosts = {
        "llm.example.com": "93.184.215.14",
        "gateway.example.com": "93.184.215.14",
        "internal.example.com": "10.0.0.5",
    }
    if host not in hosts:
        raise socket.gaierror(socket.EAI_NONAME, "unknown host")
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (hosts[host], 0))]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (
            {"LLM_API_KEY": "k", "LLM_BASE_URL": "https://llm.example.com/v1"},
            {"llm.example.com"},
        ),
        # A tool's base URL opens too.
        (
            {
                "LLM_BASE_URL": "https://llm.example.com/v1",
                "CRM_BASE_URL": "https://gateway.example.com",
            },
            {"llm.example.com", "gateway.example.com"},
        ),
        # A known provider keeps its own host beside the agent's own base URL.
        (
            {"OPENAI_API_KEY": "k", "LLM_BASE_URL": "https://LLM.example.com/v1/"},
            {"api.openai.com", "llm.example.com"},
        ),
    ],
)
def test_an_agent_s_own_base_url_opens_its_host(values, expected):
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo", _resolve_example_hosts
    ):
        domains = _provider_egress_domains(values)

    assert domains == expected
    _validate_resolved_egress_domains(domains)


@pytest.mark.parametrize(
    "base",
    [
        # Not https.
        "http://llm.example.com/v1",
        "llm.example.com",
        # An address, never a domain.
        "https://1.1.1.1/v1",
        "https://[2606:4700:4700::1111]/v1",
        "https://0x7f000001/v1",
        # Loopback.
        "https://127.0.0.1/v1",
        "https://localhost:8080/v1",
        "https://[::1]/v1",
        # Private and link-local.
        "https://10.0.0.5/v1",
        "https://192.168.1.20/v1",
        "https://169.254.10.10/v1",
        "https://internal.example.com/v1",
        # Cloud metadata.
        "https://169.254.169.254/latest/meta-data",
        "https://metadata.google.internal/computeMetadata/v1",
    ],
)
def test_an_agent_s_own_base_url_never_opens_a_refused_host(base):
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo", _resolve_example_hosts
    ):
        domains = _provider_egress_domains({"LLM_API_KEY": "k", "LLM_BASE_URL": base})

    assert domains == set()


@pytest.mark.parametrize(
    "values",
    [
        # The collector's host stays closed.
        {"FI_BASE_URL": "https://gateway.example.com"},
        {"FI_TRACES_URL": "https://traces.example.com"},
        # A provider's base URL follows its own rule: not without its key, not when
        # another provider is selected.
        {"AGENTCC_BASE_URL": "https://gateway.example.com"},
        {"OPENAI_BASE_URL": "https://gateway.example.com/v1"},
        {"GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com"},
        {
            "GEMINI_API_KEY": "k",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "SIMULATOR_LLM_PROVIDER": "openai",
        },
        {
            "OPENAI_API_KEY": "k",
            "OPENAI_BASE_URL": "https://gateway.example.com/v1",
            "SIMULATOR_LLM_PROVIDER": "gemini",
        },
        {"SIMULATOR_ANTHROPIC_BASE_URL": "https://gateway.example.com"},
        {"GOOGLE_GENERATIVE_AI_BASE_URL": "https://gateway.example.com/v1beta"},
        {
            "SIMULATOR_GOOGLE_GENERATIVE_AI_BASE_URL": (
                "https://gateway.example.com/v1beta"
            )
        },
        {
            "GOOGLE_GENERATIVE_AI_API_KEY": "k",
            "GOOGLE_GENERATIVE_AI_BASE_URL": "https://gateway.example.com/v1beta",
            "SIMULATOR_LLM_PROVIDER": "openai",
        },
    ],
)
def test_a_provider_or_collector_base_url_is_not_opened_as_the_agent_s_own(values):
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo", _resolve_example_hosts
    ):
        assert _provider_egress_domains(values) == set()


@pytest.mark.parametrize(
    "values, expected",
    [
        (
            {"FI_API_KEY": "customer-key", "FI_SECRET_KEY": "customer-secret"},
            {"api.futureagi.com"},
        ),
        ({"FI_API_KEY": "customer-key"}, {"api.futureagi.com"}),
        ({"FI_API_KEY": "customer-key", "FI_BASE_URL": ""}, {"api.futureagi.com"}),
        (
            {"FI_API_KEY": "customer-key", "FI_BASE_URL": "https://fi.acme.example"},
            {"fi.acme.example"},
        ),
        ({"FI_API_KEY": ""}, set()),
        ({"FI_API_KEY": "   "}, set()),
        ({"SIMULATOR_FI_API_KEY": "platform-key"}, set()),
        (
            {"FI_API_KEY": "customer-key", "FI_BASE_URL": "http://fi.acme.example"},
            set(),
        ),
        ({"FI_API_KEY": "customer-key", "FI_BASE_URL": "https://1.2.3.4"}, set()),
        ({"FI_API_KEY": "customer-key", "FI_BASE_URL": "https://[2001:db8::1]"}, set()),
        ({"FI_API_KEY": "customer-key", "FI_BASE_URL": "http://127.0.0.1:8000"}, set()),
        (
            {"FI_API_KEY": "customer-key", "FI_BASE_URL": "https://169.254.169.254"},
            set(),
        ),
        ({"FI_API_KEY": "customer-key", "FI_BASE_URL": "not-a-url"}, set()),
        ({"FI_BASE_URL": "https://gateway.example.com"}, set()),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "https://traces.acme.example",
            },
            {"fi.acme.example", "traces.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_TRACES_URL": "https://traces.acme.example",
            },
            {"api.futureagi.com", "traces.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "",
            },
            {"fi.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "http://traces.acme.example",
            },
            {"fi.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "https://1.2.3.4",
            },
            {"fi.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "https://[2001:db8::1]",
            },
            {"fi.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "http://127.0.0.1:4319",
            },
            {"fi.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "https://169.254.169.254",
            },
            {"fi.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "https://fi.acme.example",
                "FI_TRACES_URL": "not-a-url",
            },
            {"fi.acme.example"},
        ),
        (
            {
                "FI_API_KEY": "customer-key",
                "FI_BASE_URL": "http://fi.acme.example",
                "FI_TRACES_URL": "https://traces.acme.example",
            },
            {"traces.acme.example"},
        ),
        (
            {
                "SIMULATOR_FI_API_KEY": "platform-key",
                "FI_TRACES_URL": "https://traces.acme.example",
            },
            set(),
        ),
        ({"FI_TRACES_URL": "https://traces.acme.example"}, set()),
    ],
)
def test_provider_egress_handles_customer_fi_api_key_and_fails_closed_on_unsafe_base_url(
    values, expected
):
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo", _resolve_example_hosts
    ):
        assert _provider_egress_domains(values) == expected


def test_provider_egress_includes_vapi_and_retell_call_hosts():
    assert _provider_egress_domains({"VAPI_API_KEY": "opaque"}) == {
        "*.vapi.ai",
    }


def _clear_agentcc_gateway_settings(settings):
    for name in (
        "AGENTCC_DEFAULT_BASE_URL",
        "AGENTCC_DEFAULT_BASE_URL_US",
        "AGENTCC_DEFAULT_BASE_URL_EU",
        "AGENTCC_DEFAULT_BASE_URL_DEV",
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "AGENTCC_GATEWAY_PUBLIC_URL",
        "AGENTCC_BASE_URL",
        "FUTUREAGI_CLOUD_GATEWAY_URL",
    ):
        setattr(settings, name, "")


def test_agentcc_probe_and_egress_use_default_cloud_gateway(settings):
    from simulate.services.harness_credential_probes import (
        AGENTCC_DEFAULT_HOST,
        PROVIDER_PROBES,
    )

    _clear_agentcc_gateway_settings(settings)

    request = PROVIDER_PROBES["agentcc"].build({"AGENTCC_API_KEY": " sk-agentcc-123 "})
    assert request.method == "GET"
    assert request.url == f"https://{AGENTCC_DEFAULT_HOST}/v1/models"
    assert request.headers["Authorization"] == "Bearer sk-agentcc-123"
    assert _provider_egress_domains({"AGENTCC_API_KEY": "sk-agentcc-123"}) == {
        AGENTCC_DEFAULT_HOST,
    }


@pytest.mark.parametrize(
    "base",
    [
        "https://gateway.example.com",
        "https://gateway.example.com/v1",
    ],
)
def test_agentcc_probe_and_egress_honor_public_custom_base(base):
    from simulate.services.harness_credential_probes import PROVIDER_PROBES

    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo",
        return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))
        ],
    ):
        request = PROVIDER_PROBES["agentcc"].build(
            {"AGENTCC_API_KEY": "sk-agentcc-123", "AGENTCC_BASE_URL": base}
        )
        assert request.url == "https://gateway.example.com/v1/models"
        assert _provider_egress_domains(
            {"AGENTCC_API_KEY": "sk-agentcc-123", "AGENTCC_BASE_URL": base}
        ) == {"gateway.example.com"}


@pytest.mark.parametrize(
    ("base", "resolved_ip"),
    [
        ("http://10.0.0.5:8080", "10.0.0.5"),
        ("https://internal-gateway.corp", "10.0.0.5"),
    ],
)
def test_agentcc_egress_fails_closed_for_private_base(base, resolved_ip):
    """A private literal or hostname resolving to a private IP must not open cloud gateway egress."""
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, 0))],
    ):
        assert (
            _provider_egress_domains(
                {"AGENTCC_API_KEY": "sk-agentcc-123", "AGENTCC_BASE_URL": base}
            )
            == set()
        )


@pytest.mark.parametrize(
    ("cloud_deployment", "expected_host"),
    [
        ("US", "gateway.us.futureagi.com"),
        ("EU", "gateway.eu.futureagi.com"),
        ("DEV", "gateway.dev.futureagi.com"),
    ],
)
def test_agentcc_egress_and_model_host_use_regional_deployment_config(
    settings, cloud_deployment, expected_host
):
    from simulate.services.hosted_harness_gateway import _is_model_api_host

    _clear_agentcc_gateway_settings(settings)
    settings.AGENTCC_DEFAULT_BASE_URL_US = "https://gateway.us.futureagi.com"
    settings.AGENTCC_DEFAULT_BASE_URL_EU = "https://gateway.eu.futureagi.com"
    settings.AGENTCC_DEFAULT_BASE_URL_DEV = "https://gateway.dev.futureagi.com"
    settings.CLOUD_DEPLOYMENT = cloud_deployment
    settings.REGION = "us"

    assert _provider_egress_domains({"AGENTCC_API_KEY": "sk-agentcc-123"}) == {
        expected_host,
    }
    assert _is_model_api_host(expected_host) is True
    assert _is_model_api_host(f"{expected_host}.") is True
    assert _is_model_api_host("gateway.futureagi.com") is True
    assert _is_model_api_host("crm.example.com") is False


def test_agentcc_egress_and_model_host_honor_hosted_gateway_env(settings):
    from simulate.services.hosted_harness_gateway import _is_model_api_host

    _clear_agentcc_gateway_settings(settings)
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.ALK_HOSTED_AGENTCC_BASE_URL = "https://gateway.dev.futureagi.com/v1"

    assert _provider_egress_domains({"AGENTCC_API_KEY": "sk-agentcc-123"}) == {
        "gateway.dev.futureagi.com",
    }
    assert _is_model_api_host("gateway.dev.futureagi.com") is True


@pytest.mark.parametrize(
    "internal_default",
    [
        "http://agentcc-gateway:8080",
        "http://10.0.0.5:8080",
        "http://localhost:8090",
    ],
)
def test_agentcc_egress_fails_closed_for_private_deployment_default(
    settings, internal_default
):
    _clear_agentcc_gateway_settings(settings)
    settings.CLOUD_DEPLOYMENT = ""
    settings.AGENTCC_BASE_URL = internal_default

    assert _provider_egress_domains({"AGENTCC_API_KEY": "sk-agentcc-123"}) == set()


def test_agentcc_preflight_readiness_marks_detected_key_missing():
    from simulate.services.harness_provider import _connector_credential_readiness

    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        source_api_keys=["AGENTCC_API_KEY"],
    )
    assert "AGENTCC_API_KEY" in readiness["missing"]


def test_readiness_requires_only_the_given_model_key():
    from simulate.services.harness_provider import _connector_credential_readiness

    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "OPENAI_API_KEY": "agent-version-secret:OPENAI_API_KEY"
                },
            },
        },
        source_api_keys=["AGENTCC_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        nullable_source_api_keys=[
            "AGENTCC_API_KEY",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
        ],
    )
    assert readiness["missing"] == []
    required_names = {
        item["environment_name"]
        for item in readiness["report"]["requirements"]
        if item["required"]
    }
    assert required_names == {"OPENAI_API_KEY"}


def test_webrtc_cidrs_apply_only_to_voice_connectors(settings):
    settings.ALK_HOSTED_WEBRTC_EGRESS_CIDRS = [
        "143.223.88.0/21",
        "216.39.248.0/21",
    ]

    assert _webrtc_egress_cidrs({"agent": {"connector": "retell"}}, {}) == (
        "143.223.88.0/21",
        "216.39.248.0/21",
    )
    assert _webrtc_egress_cidrs({"agent": {"connector": "retell_chat"}}, {}) == ()


def test_execution_ttl_preserves_authoring_and_call_budget(settings):
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200

    assert _execution_ttl_seconds({"max_duration_seconds": 600}) == 7200
    assert _execution_ttl_seconds({"max_duration_seconds": 5000}) == 8720


def test_daytona_authoring_ttl_preserves_legacy_forty_minute_envelope(settings):
    settings.ALK_HOSTED_AUTHORING_TIMEOUT = 11_100

    assert _authoring_ttl_seconds("daytona") == 2400
    assert _authoring_ttl_seconds("e2b") == 11_100


def test_provider_import_authoring_gets_only_the_matching_target_key():
    job = SimpleNamespace()
    payload = {"agent": {"connector": "retell", "mode": "provider_import"}}
    with patch(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        return_value={
            "RETELL_API_KEY": "retell-target-secret",
            "UNRELATED_AGENT_SECRET": "must-not-travel",
        },
    ):
        material, connector = _provider_import_authoring_material(job, payload)

    assert connector == "retell"
    assert material == {"RETELL_API_KEY": "retell-target-secret"}
    assert _provider_egress_domains({"RETELL_API_KEY": "opaque"}) == {
        "api.retellai.com",
        "turn.retellai.com",
        "*.livekit.cloud",
        "*.turn.livekit.cloud",
    }


def test_platform_simulator_secrets_are_namespaced_and_not_request_controlled(
    settings, monkeypatch, tmp_path
):
    adc = tmp_path / "vertex.json"
    adc.write_text('{"project_id":"futureagi"}', encoding="utf-8")
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {
        "SIMULATOR_DEEPGRAM_API_KEY": "DEEPGRAM_API_KEY",
        "SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS_JSON": (
            "GOOGLE_APPLICATION_CREDENTIALS_JSON"
        ),
    }
    monkeypatch.setenv("DEEPGRAM_API_KEY", "platform-deepgram")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc))

    resolved = resolve_platform_simulator_secrets()

    assert resolved == {
        "SIMULATOR_DEEPGRAM_API_KEY": "platform-deepgram",
        "SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS_JSON": '{"project_id":"futureagi"}',
    }


def test_platform_livekit_is_available_only_as_simulator_configuration(
    settings, monkeypatch
):
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {
        "SIMULATOR_LIVEKIT_URL": "LIVEKIT_URL",
        "SIMULATOR_LIVEKIT_API_KEY": "LIVEKIT_API_KEY",
        "SIMULATOR_LIVEKIT_API_SECRET": "LIVEKIT_API_SECRET",
    }
    monkeypatch.setenv("LIVEKIT_URL", "wss://platform-livekit.example")
    monkeypatch.setenv("LIVEKIT_API_KEY", "platform-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "platform-secret")

    assert resolve_platform_simulator_secrets() == {
        "SIMULATOR_LIVEKIT_URL": "wss://platform-livekit.example",
        "SIMULATOR_LIVEKIT_API_KEY": "platform-key",
        "SIMULATOR_LIVEKIT_API_SECRET": "platform-secret",
    }


def test_platform_simulator_refs_are_ephemeral_value_free_and_do_not_mutate_payload():
    payload = _payload()
    original = json.loads(json.dumps(payload))

    dispatched = attach_platform_simulator_secret_refs(
        payload,
        {"SIMULATOR_DEEPGRAM_API_KEY": "must-never-appear"},
    )

    assert payload == original
    assert dispatched["agent"]["secret_refs"]["SIMULATOR_DEEPGRAM_API_KEY"] == {
        "manager": "platform-config",
        "key": "SIMULATOR_DEEPGRAM_API_KEY",
        "purpose": "simulator_provider",
    }
    assert "must-never-appear" not in json.dumps(dispatched)


def test_resolved_egress_rejects_daytona_domain_overflow():
    with pytest.raises(
        HostedHarnessError, match="selected sandbox provider supports at most 20"
    ):
        _validate_resolved_egress_domains(
            {f"provider-{index}.example.com" for index in range(21)},
        )


def test_normalize_egress_domains_wildcard_coverage_keeps_apex():
    assert _normalize_egress_domains(
        [
            " Foo.Example.COM. ",
            "foo.example.com",
            "*.EXAMPLE.com.",
            "example.com.",
            "bar.other.test.",
        ]
    ) == {"*.example.com", "example.com", "bar.other.test"}


@pytest.mark.parametrize(
    ("alias", "domain"),
    [
        ("DEEPGRAM_API_KEY", "api.deepgram.com"),
        ("SIMULATOR_DEEPGRAM_API_KEY", "api.deepgram.com"),
        ("CARTESIA_API_KEY", "api.cartesia.ai"),
        ("OPENAI_API_KEY", "api.openai.com"),
        ("ANTHROPIC_API_KEY", "api.anthropic.com"),
        ("GOOGLE_GENERATIVE_AI_API_KEY", "generativelanguage.googleapis.com"),
        (
            "SIMULATOR_GOOGLE_GENERATIVE_AI_API_KEY",
            "generativelanguage.googleapis.com",
        ),
    ],
)
def test_provider_egress_includes_direct_and_simulator_aliases(alias, domain):
    assert _provider_egress_domains({alias: "configured"}) == {domain}


def test_provider_egress_follows_the_google_generative_ai_base_url():
    values = {
        "GOOGLE_GENERATIVE_AI_API_KEY": "k",
        "GOOGLE_GENERATIVE_AI_BASE_URL": "https://gateway.example.com/v1beta",
    }

    assert _provider_egress_domains(values) == {"gateway.example.com"}


def test_provider_egress_keeps_the_google_host_when_its_base_url_is_refused():
    values = {
        "GOOGLE_GENERATIVE_AI_API_KEY": "k",
        "GOOGLE_GENERATIVE_AI_BASE_URL": "https://internal.example.com/v1beta",
    }
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo", _resolve_example_hosts
    ):
        domains = _provider_egress_domains(values)

    assert domains == {"generativelanguage.googleapis.com"}


def test_provider_egress_skips_google_generative_ai_when_another_llm_is_selected():
    values = {
        "GOOGLE_GENERATIVE_AI_API_KEY": "k",
        "SIMULATOR_LLM_PROVIDER": "openai",
    }

    assert _provider_egress_domains(values) == set()


def test_provider_egress_uses_selected_simulator_audio_provider():
    domains = _provider_egress_domains(
        {
            "SIMULATOR_DEEPGRAM_API_KEY": "configured",
            "SIMULATOR_CARTESIA_API_KEY": "configured",
            "SIMULATOR_STT_PROVIDER": "deepgram",
            "SIMULATOR_TTS_PROVIDER": "deepgram",
        }
    )

    assert domains == {"api.deepgram.com"}


def test_provider_egress_keeps_default_deepgram_stt_when_only_tts_provider_is_set():
    domains = _provider_egress_domains(
        {
            "SIMULATOR_DEEPGRAM_API_KEY": "configured",
            "SIMULATOR_CARTESIA_API_KEY": "configured",
            "SIMULATOR_TTS_PROVIDER": "cartesia",
        }
    )

    assert domains == {"api.deepgram.com", "api.cartesia.ai"}


def test_provider_egress_excludes_deepgram_when_both_stt_and_tts_select_cartesia():
    domains = _provider_egress_domains(
        {
            "SIMULATOR_DEEPGRAM_API_KEY": "configured",
            "SIMULATOR_CARTESIA_API_KEY": "configured",
            "SIMULATOR_STT_PROVIDER": "cartesia",
            "SIMULATOR_TTS_PROVIDER": "cartesia",
        }
    )

    assert domains == {"api.cartesia.ai"}


def test_provider_egress_uses_selected_simulator_llm_provider():
    domains = _provider_egress_domains(
        {
            "SIMULATOR_GEMINI_API_KEY": "configured",
            "SIMULATOR_OPENAI_API_KEY": "configured",
            "SIMULATOR_LLM_PROVIDER": "openai",
        }
    )

    assert domains == {"api.openai.com"}


def test_livekit_cloud_connector_egress_is_wildcard_minimized(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = {
        "agent": {
            "connector": "livekit",
            "config": {"livekit_url": "wss://FOO.livekit.cloud."},
        },
        "security": {"allowed_egress_domains": []},
    }

    assert _resolved_egress_domains(payload, {}, {}, None, browser_sites=[]) == {
        "*.livekit.cloud",
        "*.turn.livekit.cloud",
    }


def test_self_hosted_livekit_connector_only_adds_signal_host(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = {
        "agent": {
            "connector": "livekit",
            "config": {"LIVEKIT_URL": "wss://voice.customer.example"},
        },
        "security": {"allowed_egress_domains": []},
    }

    assert _connector_egress_domains(payload, {}) == {"voice.customer.example"}


def test_livekit_secret_url_takes_precedence_over_configured_url():
    payload = {
        "agent": {
            "connector": "livekit",
            "config": {"livekit_url": "wss://config.example.test"},
        },
        "security": {"allowed_egress_domains": []},
    }

    assert _connector_egress_domains(
        payload, {"LIVEKIT_URL": "wss://resolved.example.test"}
    ) == {"resolved.example.test"}


def test_vapi_connector_adds_static_and_configured_endpoint_hosts():
    payload = {
        "agent": {
            "connector": "vapi",
            "config": {
                "api_base_url": "https://proxy.example.test",
                "websocketCallUrl": "wss://call.example.test/socket",
            },
        },
        "security": {"allowed_egress_domains": []},
    }

    assert _connector_egress_domains(payload, {}) == {
        "*.vapi.ai",
        "call.example.test",
        "proxy.example.test",
    }


@pytest.mark.parametrize("connector", ["vapi", "livekit"])
def test_vapi_call_control_hosts_survive_resolved_restricted_egress(
    settings, connector
):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = {
        "agent": {"connector": connector, "config": {}},
        "security": {"allowed_egress_domains": ["api.vapi.ai"]},
    }
    domains = _resolved_egress_domains(
        payload, {"VAPI_API_KEY": "opaque"}, browser_sites=[]
    )
    assert domains == {"*.vapi.ai"}
    _validate_resolved_egress_domains(domains)
    control_host = "aws-us-west-2-production1-phone-call-websocket.vapi.ai"
    assert any(
        domain.startswith("*.") and control_host.endswith(domain[1:])
        for domain in domains
    )
    assert "*" not in domains


def test_livekit_futureagi_eu_connector_adds_coturn_host():
    payload = {
        "agent": {
            "connector": "livekit",
            "config": {"livekit_url": "wss://livekit-eu.futureagi.com"},
        },
        "security": {"allowed_egress_domains": []},
    }

    assert _connector_egress_domains(payload, {}) == {
        "coturn.turn-eu.futureagi.com",
        "livekit-eu.futureagi.com",
        "turn-eu.futureagi.com",
    }


def test_retell_connector_includes_default_livekit_cloud_egress(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.RETELL_LIVEKIT_URL = "wss://retell-ai.example.livekit.cloud"
    payload = {
        "agent": {"connector": "retell", "config": {}},
        "security": {"allowed_egress_domains": []},
    }

    assert _resolved_egress_domains(payload, {}, {}, None, browser_sites=[]) == {
        "*.livekit.cloud",
        "*.turn.livekit.cloud",
        "api.retellai.com",
        "turn.retellai.com",
    }


def test_retell_job_allowlists_platform_simulator_livekit_signaling_and_turn(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.RETELL_LIVEKIT_URL = "wss://retell-ai.example.livekit.cloud"
    payload = {
        "agent": {"connector": "retell", "config": {}},
        "security": {"allowed_egress_domains": []},
    }
    simulator_env = {"LIVEKIT_URL": "wss://livekit-eu.futureagi.com"}

    assert _resolved_egress_domains(
        payload, {}, simulator_env, None, browser_sites=[]
    ) == {
        "*.livekit.cloud",
        "*.turn.livekit.cloud",
        "api.retellai.com",
        "turn.retellai.com",
        "livekit-eu.futureagi.com",
        "coturn.turn-eu.futureagi.com",
        "turn-eu.futureagi.com",
    }


def test_livekit_job_does_not_spend_egress_slots_on_platform_simulator_livekit(
    settings,
):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = {
        "agent": {"connector": "livekit", "config": {}},
        "security": {"allowed_egress_domains": []},
    }
    simulator_env = {"LIVEKIT_URL": "wss://livekit-eu.futureagi.com"}

    assert _resolved_egress_domains(
        payload,
        {"LIVEKIT_URL": "wss://tenant-abc.livekit.cloud"},
        simulator_env,
        None,
        browser_sites=[],
    ) == {"*.livekit.cloud", "*.turn.livekit.cloud"}


def test_auto_connector_resolves_livekit_and_adds_cloud_turn_edges():
    payload = {
        "agent": {"connector": "auto", "config": {}},
        "security": {"allowed_egress_domains": []},
    }

    assert _connector_egress_domains(
        payload, {"LIVEKIT_URL": "wss://tenant-abc.livekit.cloud"}
    ) == {
        "tenant-abc.livekit.cloud",
        "*.livekit.cloud",
        "*.turn.livekit.cloud",
    }


def test_resolved_egress_cap_applies_after_wildcard_minimization(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = {
        "agent": {"connector": "auto", "config": {}},
        "security": {
            "allowed_egress_domains": [
                "*.example.com",
                "foo.example.com",
                *[f"domain-{index}.example.test" for index in range(19)],
            ]
        },
    }

    domains = _resolved_egress_domains(payload, {}, {}, None, browser_sites=[])
    assert "foo.example.com" not in domains
    assert "example.com" not in domains
    assert len(domains) == 20
    _validate_resolved_egress_domains(domains)


def _browser_payload(sites, *, egress=()):
    return {
        "agent": {"connector": "auto", "config": {}},
        "security": {"allowed_egress_domains": list(egress)},
        "browser": {"allowed_sites": sites},
    }


def test_a_browser_environment_s_sites_join_the_sandbox_list(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = _browser_payload(["ignored.example.com"], egress=["api.agent.example"])

    # The union takes the sites it is given, the job's sites at its pin, not the payload's.
    assert _resolved_egress_domains(
        payload,
        {},
        {},
        None,
        browser_sites=["docs.example.org", "shop.example.com"],
    ) == {"api.agent.example", "shop.example.com", "docs.example.org"}


def test_the_union_can_t_be_built_without_saying_which_sites():
    # A caller that leaves the browser's sites out fails, rather than launching without them.
    with pytest.raises(TypeError):
        _resolved_egress_domains(_browser_payload([]), {}, {}, None)


def test_the_sites_count_against_the_sandbox_provider_s_list(settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    payload = _browser_payload(
        [], egress=[f"domain-{index}.example.test" for index in range(11)]
    )

    domains = _resolved_egress_domains(
        payload,
        {},
        {},
        None,
        browser_sites=[f"site{index}.example.com" for index in range(10)],
    )
    assert len(domains) == 21
    with pytest.raises(HostedHarnessError) as caught:
        _validate_resolved_egress_domains(domains, max_domains=20)
    # Refused with both counts, never cut to fit.
    assert caught.value.code == "egress_domain_limit_exceeded"
    assert "21" in caught.value.message and "20" in caught.value.message


def test_the_dispatched_job_names_the_sites_in_one_form_and_drops_client_metadata():
    payload = _payload()
    payload["browser"] = {"allowed_sites": ["Shop.Example.com", "docs.example.org"]}
    payload["metadata"] = {"browser_allowed_sites": ["sent.example.com"]}

    dispatched = prepare_dispatch_payload(payload, {}, job=None)
    assert dispatched["metadata"]["browser_allowed_sites"] == [
        "docs.example.org",
        "shop.example.com",
    ]
    assert payload["metadata"] == {"browser_allowed_sites": ["sent.example.com"]}


def test_a_dispatched_job_without_a_browser_carries_no_sites():
    payload = _payload()
    payload["metadata"] = {"browser_allowed_sites": ["sent.example.com"]}
    assert (
        "browser_allowed_sites"
        not in prepare_dispatch_payload(payload, {}, job=None)["metadata"]
    )


def test_the_job_names_the_browser_s_sites_for_the_kit():
    document = _with_browser_allowed_sites(
        {"metadata": {"other": 1}}, ["shop.example.com", "docs.example.org"]
    )
    assert document["metadata"] == {
        "other": 1,
        "browser_allowed_sites": ["shop.example.com", "docs.example.org"],
    }


def test_a_job_without_a_browser_carries_no_sites_even_when_sent_some():
    # The key is the platform's to set: one sent in the request's metadata never reaches the kit.
    sent = {"metadata": {"browser_allowed_sites": ["anything.example"], "other": 1}}
    assert _with_browser_allowed_sites(sent, []) == {"metadata": {"other": 1}}
    assert sent["metadata"]["browser_allowed_sites"] == ["anything.example"]


def test_authoring_archive_resolves_uploaded_source_by_explicit_key(tmp_path, settings):
    root = tmp_path / "authoring"
    scenario = root / "uploaded-agent" / "scenarios" / "one"
    scenario.mkdir(parents=True)
    (scenario / "scenario.json").write_text('{"name":"one"}', encoding="utf-8")
    stale = root / "uploaded-agent" / "webrtc-runs" / "old" / "postgres"
    stale.mkdir(parents=True)
    (stale / "pg_wal").write_bytes(b"must-not-upload")
    settings.ALK_HOSTED_BUNDLE_DIR = str(root)
    job = SimpleNamespace(
        payload={
            "source": {
                "kind": "archive",
                "archive_artifact_id": "0f95b074-d3db-47a1-a3a1-2e37991aa946",
            },
            "metadata": {"authoring_key": "uploaded-agent"},
        }
    )

    archive = _authoring_archive_for(job)

    assert archive is not None
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        assert "scenarios/one/scenario.json" in tar.getnames()
        assert "webrtc-runs/old/postgres/pg_wal" not in tar.getnames()


def test_fresh_authoring_archive_contains_contract_and_scenarios_only(tmp_path):
    root = tmp_path / "authoring"
    scenario = root / "scenarios" / "one"
    scenario.mkdir(parents=True)
    (root / "contract.json").write_text('{"agent":"ride"}', encoding="utf-8")
    (scenario / "scenario.json").write_text('{"name":"one"}', encoding="utf-8")
    ignored = root / "webrtc-runs" / "old"
    ignored.mkdir(parents=True)
    (ignored / "recording.wav").write_bytes(b"not an authoring input")

    body = pack_authoring_archive(root)

    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        assert sorted(archive.getnames()) == [
            "contract.json",
            "scenarios/one/scenario.json",
        ]


def test_fresh_authoring_archive_carries_generic_certification_sidecars(tmp_path):
    scenario = tmp_path / "scenarios" / "one"
    scenario.mkdir(parents=True)
    (tmp_path / "contract.json").write_text('{"agent":"ride"}', encoding="utf-8")
    (scenario / "scenario.json").write_text('{"name":"one"}', encoding="utf-8")
    (tmp_path / "runtime-validation.json").write_text(
        '{"status":"certified"}', encoding="utf-8"
    )
    evidence = tmp_path / "generic-harness"
    evidence.mkdir()
    (evidence / "certification.json").write_text(
        '{"status":"certified"}', encoding="utf-8"
    )

    body = pack_authoring_archive(tmp_path)

    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        assert "runtime-validation.json" in archive.getnames()
        assert "generic-harness/certification.json" in archive.getnames()


def test_authoring_stage_outputs_exposes_generic_certification_evidence():
    from simulate.services.hosted_harness_gateway import (
        authoring_stage_outputs_from_archive,
    )

    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        for name, value in {
            "generic-harness/certification.json": {
                "status": "certified",
                "fingerprint": "sha256:test",
            },
            "generic-harness/repair-history.json": {
                "results": [{"outcome": "applied"}]
            },
            "generic-harness/action-certification.json": {
                "actions": [{"action": "lookup", "status": "passed"}]
            },
        }.items():
            payload = json.dumps(value).encode()
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))

    outputs = authoring_stage_outputs_from_archive(body.getvalue())

    certification = next(item for item in outputs if item["kind"] == "certification")
    assert certification["summary"] == "certified · 1 repairs · 1 action probes"
    assert certification["data"]["certificate"]["fingerprint"] == "sha256:test"


def test_call_actor_stage_output_keeps_actors_without_a_channel():
    from simulate.services.hosted_harness_gateway import (
        authoring_stage_outputs_from_archive,
    )

    actors = {
        "actors": [
            {"id": "spouse", "name": "Sam", "channel": "audio_mix"},
            {
                "id": "claims_supervisor",
                "name": "Dana Brooks",
                "permitted_actions": ["approvals.put"],
            },
        ]
    }
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        payload = json.dumps(actors).encode()
        member = tarfile.TarInfo("actors.json")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))

    outputs = authoring_stage_outputs_from_archive(body.getvalue())

    listing = next(item for item in outputs if item["kind"] == "call_actors")
    assert [one["id"] for one in listing["data"]["call_actors"]] == [
        "spouse",
        "claims_supervisor",
    ]
    assert listing["summary"] == "2 actors"


def test_fresh_authoring_archive_rejects_missing_scenarios(tmp_path):
    (tmp_path / "contract.json").write_text("{}", encoding="utf-8")

    with pytest.raises(HostedHarnessError, match="without scenario artifacts"):
        pack_authoring_archive(tmp_path)


def test_postgres_json_safe_removes_nested_nul_bytes():
    assert _postgres_json_safe({"output": ["SQLite\x00data"]}) == {
        "output": ["SQLitedata"]
    }


def test_postgres_json_safe_removes_nul_bytes_from_keys_and_tuples():
    assert _postgres_json_safe(
        {"tool\x00name": {"out\x00": ("a\x00b", ["c\x00"])}}
    ) == {"toolname": {"out": ("ab", ["c"])}}


@pytest.mark.django_db
def test_unified_progress_freezes_authoring_for_saved_reruns(organization, monkeypatch):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="freeze-unified-authoring"
    )
    attempt = SimpleNamespace(id="attempt-1", job_id=job.id, attempt_number=1)
    files = {
        "/work/authoring/contract.json": b'{"modality":"voice"}',
        "/work/authoring/environment-bundle/environment-plan.json": b'{"runtime":{}}',
        "/work/authoring/scenarios.json": b'[{"scenario_key":"one"}]',
        "/work/authoring/harness-events.jsonl": b'{"event_id":"one","payload":{"text":"SQLite\\u0000data"}}\n',
        "/work/bundle/manifest.json": b'{"schema_version":"v2"}',
        "/tmp/authoring-rerun.tar.gz": b"frozen-authoring",
    }
    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=lambda path, timeout: (files[path],)),
        process=SimpleNamespace(exec=reading_exec(files)),
    )

    monkeypatch.setattr(
        "simulate.services.harness_usage.record_sandbox_runtime",
        lambda *args, **kwargs: None,
    )
    with patch(
        "simulate.services.hosted_harness_gateway.store_authoring_archive"
    ) as store:
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

    store.assert_called_once_with(job, b"frozen-authoring", advance_lifecycle=False)
    job.refresh_from_db()
    assert "\x00" not in json.dumps(job.stage_outputs)
    assert "SQLitedata" in json.dumps(job.stage_outputs)


@pytest.mark.django_db
def test_validation_evidence_written_after_the_first_freeze_is_frozen_again(
    organization, monkeypatch
):
    """Manifest and scenarios first, the invariant review later: the snapshot follows it once."""
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="freeze-late-invariants"
    )
    attempt = SimpleNamespace(id="attempt-1", job_id=job.id, attempt_number=1)
    files = {
        "/work/authoring/contract.json": b'{"modality":"voice"}',
        "/work/authoring/environment-bundle/environment-plan.json": b'{"runtime":{}}',
        "/work/authoring/scenarios.json": b'[{"scenario_key":"one"}]',
        "/work/bundle/manifest.json": b'{"schema_version":"v2"}',
        "/tmp/authoring-rerun.tar.gz": b"early-authoring",
    }
    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=lambda path, timeout: (files[path],)),
        process=SimpleNamespace(exec=reading_exec(files)),
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.record_sandbox_runtime",
        lambda *args, **kwargs: None,
    )

    def store(stored_job, body, **kwargs):
        key = f"harness-authoring/{stored_job.organization_id}/{stored_job.id}.tar.gz"
        payload = dict(stored_job.payload)
        payload["metadata"] = {**payload["metadata"], "authoring_object_key": key}
        type(stored_job).no_workspace_objects.filter(id=stored_job.id).update(
            payload=payload
        )
        frozen.append(body)
        return key

    frozen: list[bytes] = []
    with patch(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        side_effect=store,
    ):
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        assert frozen == [b"early-authoring"]

        files["/work/authoring/source-data-invariants.json"] = b'{"checks":[1]}'
        files["/tmp/authoring-rerun.tar.gz"] = b"final-authoring"
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

    assert frozen == [b"early-authoring", b"final-authoring"]


@pytest.mark.django_db
def test_rl_serve_written_after_the_certificate_is_frozen_again(
    organization, monkeypatch
):
    """The build writes rl-serve.json last, after the certificate a snapshot was already
    frozen with: the snapshot follows it once, so the lock knows what a sandbox serves."""
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="freeze-late-rl-serve"
    )
    attempt = SimpleNamespace(id="attempt-1", job_id=job.id, attempt_number=1)
    files = {
        "/work/authoring/contract.json": b'{"modality":"voice"}',
        "/work/authoring/environment-bundle/environment-plan.json": b'{"runtime":{}}',
        "/work/authoring/scenarios.json": b'[{"scenario_key":"one"}]',
        "/work/authoring/generic-harness/certification.json": b'{"certified":true}',
        "/work/bundle/manifest.json": b'{"schema_version":"v2"}',
        "/tmp/authoring-rerun.tar.gz": b"certified-authoring",
    }
    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=lambda path, timeout: (files[path],)),
        process=SimpleNamespace(exec=reading_exec(files)),
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.record_sandbox_runtime",
        lambda *args, **kwargs: None,
    )

    def store(stored_job, body, **kwargs):
        key = f"harness-authoring/{stored_job.organization_id}/{stored_job.id}.tar.gz"
        payload = dict(stored_job.payload)
        payload["metadata"] = {**payload["metadata"], "authoring_object_key": key}
        type(stored_job).no_workspace_objects.filter(id=stored_job.id).update(
            payload=payload
        )
        frozen.append(body)
        return key

    frozen: list[bytes] = []
    with patch(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        side_effect=store,
    ):
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        assert frozen == [b"certified-authoring"]

        files["/work/authoring/rl-serve.json"] = (
            b'{"version":1,"unserved":{"one":"kept as written for policy_conflict"}}'
        )
        files["/tmp/authoring-rerun.tar.gz"] = b"served-authoring"
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

    assert frozen == [b"certified-authoring", b"served-authoring"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("supports", "freezes"),
    [({"cases": 2, "asked": 3, "written": 2}, True), (None, False)],
)
def test_a_build_the_agent_supports_fewer_cases_for_freezes_with_what_it_wrote(
    organization, monkeypatch, supports, freezes
):
    """Asked for 3, the agent's plan holds about 2: the build is complete at 2, and only when its yield says so."""
    payload = _payload()
    payload["scenario_count"] = 3
    job, _ = create_hosted_job(
        organization, payload, idempotency_key=f"freeze-supported-{freezes}"
    )
    attempt = SimpleNamespace(id="attempt-1", job_id=job.id, attempt_number=1)
    files = {
        "/work/authoring/contract.json": b'{"modality":"voice"}',
        "/work/authoring/environment-bundle/environment-plan.json": b'{"runtime":{}}',
        "/work/authoring/scenarios.json": b'[{"scenario_key":"one"},{"scenario_key":"two"}]',
        "/work/bundle/manifest.json": b'{"schema_version":"v2"}',
        "/tmp/authoring-rerun.tar.gz": b"frozen-authoring",
    }
    if supports:
        files["/work/authoring/generic-harness/yield.json"] = json.dumps(
            {"supports": supports}
        ).encode()
    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=lambda path, timeout: (files[path],)),
        process=SimpleNamespace(exec=reading_exec(files)),
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.record_sandbox_runtime",
        lambda *args, **kwargs: None,
    )
    with patch(
        "simulate.services.hosted_harness_gateway.store_authoring_archive"
    ) as store:
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

    assert store.called is freezes


def test_voice_authoring_resolves_auto_connector_with_livekit_credentials(tmp_path):
    root = tmp_path / "authoring"
    scenario = root / "scenarios" / "one"
    scenario.mkdir(parents=True)
    (root / "contract.json").write_text('{"modality":"voice"}', encoding="utf-8")
    (scenario / "scenario.json").write_text('{"name":"one"}', encoding="utf-8")
    payload = _payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {
            "LIVEKIT_URL": {},
            "LIVEKIT_API_KEY": {},
            "LIVEKIT_API_SECRET": {},
        },
    }

    resolved = resolve_authored_connector(payload, pack_authoring_archive(root))

    assert resolved["agent"]["connector"] == "livekit"
    assert payload["agent"]["connector"] == "auto"


def test_authored_connector_never_overrides_explicit_or_ambiguous_input(tmp_path):
    root = tmp_path / "authoring"
    scenario = root / "scenarios" / "one"
    scenario.mkdir(parents=True)
    (root / "contract.json").write_text('{"modality":"voice"}', encoding="utf-8")
    (scenario / "scenario.json").write_text('{"name":"one"}', encoding="utf-8")
    body = pack_authoring_archive(root)
    explicit = _payload()
    explicit["agent"]["connector"] = "retell"
    ambiguous = _payload()
    ambiguous["agent"]["connector"] = "auto"

    assert resolve_authored_connector(explicit, body)["agent"]["connector"] == "retell"
    assert resolve_authored_connector(ambiguous, body)["agent"]["connector"] == "auto"


def _source_tarball(files: dict[str, str]) -> bytes:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(f"source/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return archive.getvalue()


def _thread_seconds(scan: Callable[[], object]) -> tuple[float, object]:
    """The scan's result and its CPU time on this thread, so neither other load on
    the machine nor other threads in the process count."""
    started = time.thread_time()
    result = scan()
    return time.thread_time() - started, result


def _assert_scan_grows_linearly(
    small: Callable[[], object], large: Callable[[], object], factor: int = 8
) -> tuple[object, object]:
    """``large`` scans an input ``factor`` times the size of ``small``'s. A linear
    scan costs about ``factor`` times as much, a quadratic one about ``factor**2``
    times; fail at three times linear. Small is timed at its best of three; large
    passes at its first run under the limit, so a slow one runs at most three
    times. Returns both scans' results."""
    small_seconds, small_result = min(
        (_thread_seconds(small) for _ in range(3)), key=lambda timed: timed[0]
    )
    assert small_seconds > 0, "the small scan is too fast to time"
    limit = 3 * factor * small_seconds
    for _ in range(3):
        large_seconds, large_result = _thread_seconds(large)
        if large_seconds < limit:
            return small_result, large_result
    raise AssertionError((small_seconds, large_seconds))


def test_source_scan_reads_manifests_and_code_but_not_prose():
    detected, scanned = detect_source_connectors(
        _source_tarball(
            {
                "pyproject.toml": '[project]\ndependencies = ["livekit-agents>=1.0"]\n',
                "README.md": "We retell every booking back to the rider.",
                "node_modules/@vapi-ai/web/index.js": "export const vapi = 1;",
                "app/tools.py": "VAPID_PUBLIC_KEY = 'push'\n",
            }
        )
    )

    assert detected == ["livekit"]
    assert scanned == 2
    assert detect_source_connectors(b"not a tarball") == ([], 0)


@pytest.mark.parametrize(
    "files",
    [
        {"env/feed.json": '[{"body": "For voice agents on Vapi, Retell or LiveKit"}]'},
        {"prompts/system.txt": "Retell the story. Compare Vapi with LiveKit.\n"},
        {"config.yaml": "topics: [vapi, retell, livekit]\n"},
        {"agent.py": 'PROMPT = "You know Vapi, Retell and LiveKit."\n'},
        {
            "agent.py": (
                '"""Port to Vapi later:\n    from vapi import Vapi\n"""\n'
                "# https://api.retellai.com needs RETELL_API_KEY\n"
            )
        },
        {"feed.json": '[{"body": "Set VAPI_API_KEY and call api.vapi.ai"}]'},
        {
            "feed.json": '[{"body": "npm i @livekit/agents, then wss://demo.livekit.cloud"}]'
        },
        {"prompts.txt": "Users ask about retell-sdk and livekit-agents.\n"},
        {"app.js": 'import retell from "./retell.js";\n'},
        {"agent.py": 'EXAMPLE = """\nfrom vapi import Vapi\n"""\n'},
        {".env.example": "VAPID_PUBLIC_KEY=\n", "push.ts": "process.env.VAPID_KEY;\n"},
    ],
)
def test_source_scan_ignores_a_provider_named_in_prose_or_data(files):
    connectors, _required, _scanned = detect_source_credentials(_source_tarball(files))

    assert connectors == []


@pytest.mark.parametrize(
    ("connector", "name", "text"),
    [
        ("vapi", "requirements.txt", "vapi_server_sdk>=3.0.0,<4\n"),
        ("vapi", "package.json", '{"dependencies": {"@vapi-ai/server-sdk": "^3"}}'),
        ("vapi", "agent.py", "from vapi import Vapi\n"),
        ("vapi", "client.py", 'BASE_URL = "https://api.vapi.ai"\n'),
        ("vapi", "server.ts", "const key = process.env.VAPI_API_KEY;\n"),
        ("vapi", ".env.example", "NEXT_PUBLIC_VAPI_PUBLIC_KEY=\n"),
        (
            "vapi",
            "assistant.json",
            '{"name": "Support", "firstMessage": "Hi there!",'
            ' "model": {"provider": "openai", "model": "gpt-4o"},'
            ' "voice": {"provider": "vapi", "voiceId": "Elliot"}}',
        ),
        ("retell", "requirements.txt", "retell-sdk==4.0.0\n"),
        ("retell", "package.json", '{"dependencies": {"retell-sdk": "^4"}}'),
        ("retell", "agent.py", "from retell import Retell\n"),
        (
            "retell",
            "call.py",
            'URL = "https://api.retellai.com/v2/create-phone-call"\n',
        ),
        ("retell", "agent.py", "key = os.environ['RETELL_API_KEY']\n"),
        (
            "livekit",
            "pyproject.toml",
            'dependencies = ["livekit-agents[openai]~=1.0"]\n',
        ),
        ("livekit", "package.json", '{"dependencies": {"@livekit/agents": "^1"}}'),
        ("livekit", "agent.py", "from livekit.agents import AgentSession\n"),
        ("livekit", "worker.py", 'URL = "wss://my-app.livekit.cloud"\n'),
        ("livekit", "docker-compose.yml", "environment:\n  - LIVEKIT_API_SECRET\n"),
        ("livekit", "requirements.txt", "livekit==1.0.12\n"),
        ("retell", "requirements-dev.txt", "Retell-SDK==4.0.0\n"),
        ("vapi", "app.tsx", 'import Vapi from "@vapi-ai/web";\n'),
        (
            "retell",
            "client.js",
            'const { RetellWebClient } = require("retell-client-js-sdk");\n',
        ),
        ("retell", "package.json", '{"dependencies": {"retell-client-js-sdk": "^3"}}'),
    ],
)
def test_source_scan_detects_a_connector_by_its_sdk_host_env_or_config(
    connector, name, text
):
    connectors, _required, _scanned = detect_source_credentials(
        _source_tarball({name: text})
    )

    assert connectors == [connector]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("uv.lock", '[[package]]\nname = "livekit-agents"\nversion = "1.0.0"\n'),
        ("yarn.lock", '"@vapi-ai/web@^2.0.0":\n  version "2.0.0"\n'),
        (
            "package-lock.json",
            '{"packages": {"node_modules/retell-sdk": {"version": "4.0.0"}}}',
        ),
        ("pnpm-lock.yaml", "packages:\n  '@livekit/agents@1.0.0':\n"),
    ],
)
def test_source_scan_does_not_detect_a_connector_from_a_lock_file(name, text):
    connectors, _required, _scanned = detect_source_credentials(
        _source_tarball({name: text})
    )

    assert connectors == []


@pytest.mark.parametrize("token", ["ab-", " -"])
@pytest.mark.parametrize("name", ["config.yaml", "requirements.txt", "feed.json"])
def test_source_scan_reads_a_long_token_in_linear_time(name, token):
    def archive(size):
        return _source_tarball({name: (token * size)[:size]})

    small, large = archive(64 * 1024), archive(512 * 1024)

    results = _assert_scan_grows_linearly(
        lambda: detect_source_credentials(small),
        lambda: detect_source_credentials(large),
    )
    for connectors, _required, scanned in results:
        assert (connectors, scanned) == ([], 1)


def test_source_scan_detects_explicit_vertex_adc_requirement():
    connectors, required_files, scanned = detect_source_credentials(
        _source_tarball(
            {
                "agent.py": (
                    "import os\n"
                    "credentials = os.environ['GOOGLE_APPLICATION_CREDENTIALS']\n"
                ),
                "requirements.txt": "google-cloud-aiplatform==1.71.1\n",
            }
        )
    )

    assert connectors == []
    assert required_files == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]
    assert scanned == 2


def test_source_scan_does_not_require_adc_for_google_sdk_or_api_key_mode():
    connectors, required_files, scanned = detect_source_credentials(
        _source_tarball(
            {
                "agent.py": (
                    "from google import genai\n"
                    "client = genai.Client(api_key=os.environ['GOOGLE_API_KEY'])\n"
                ),
                "README.md": "Set GOOGLE_APPLICATION_CREDENTIALS for Vertex mode.\n",
            }
        )
    )

    assert connectors == []
    assert required_files == []
    assert scanned == 1
    assert detect_source_credentials(b"not a tarball") == ([], [], 0)


def test_source_scan_lists_the_api_keys_the_code_reads():
    archive = _source_tarball(
        {
            "agent.py": (
                '"""Swap to Claude: os.getenv("ANTHROPIC_API_KEY")."""\n'
                "import os\n"
                "# To use Claude instead, set ANTHROPIC_API_KEY.\n"
                "# c = Anthropic(api_key=os.environ['ANTHROPIC_API_KEY'])\n"
                "client = OpenAI(api_key=os.environ['OPENAI_API_KEY'])  # not os.getenv('XAI_API_KEY')\n"
                "register(api_key=os.getenv('FI_API_KEY'))\n"
                "port = os.environ['PORT']\n"
                "\n"
                "def build():\n"
                '    """Or os.environ.get(\'MISTRAL_API_KEY\')."""\n'
                "    return os.environ.get('TOGETHER_API_KEY')\n"
            ),
            "settings.py": (
                "from os import environ\n"
                'groq = environ.get("GROQ_API_KEY", "")\n'
                'tts = environ.get("ELEVENLABS_API_KEY") or ""\n'
            ),
            "server.ts": (
                "// const claude = process.env.ANTHROPIC_API_KEY;\n"
                "/* const mistral = process.env['MISTRAL_API_KEY']; */\n"
                'const url = "https://api.example.com/v1";\n'
                "const tts = process.env.CARTESIA_API_KEY;\n"
                'const stt = process.env["DEEPGRAM_API_KEY"];\n'
            ),
            ".env.example": "GEMINI_API_KEY=\nFI_SECRET_KEY=\n",
            "README.md": "Set MISTRAL_API_KEY to use Mistral.\n",
            "node_modules/sdk/index.js": "process.env.COHERE_API_KEY",
        }
    )
    names = detect_source_api_keys(archive)

    # Nullable Python reads (getenv, environ.get) are not required: GROQ, TOGETHER.
    assert names == [
        "CARTESIA_API_KEY",
        "DEEPGRAM_API_KEY",
        "FI_API_KEY",
        "OPENAI_API_KEY",
    ]
    assert detect_source_api_keys(b"not a tarball") == []
    # They are optional instead; comments and docstrings still don't count.
    required, optional, nullable_required = detect_source_api_key_reads(archive)
    assert required == names
    assert optional == [
        "ELEVENLABS_API_KEY",
        "GROQ_API_KEY",
        "TOGETHER_API_KEY",
    ]
    # JS/TS process.env reads are nullable; Python os.environ[...] stays hard-required.
    assert nullable_required == ["CARTESIA_API_KEY", "DEEPGRAM_API_KEY"]


def test_model_keys_read_with_a_fallback_are_one_choice_not_required():
    from simulate.services.harness_provider import _connector_credential_readiness

    archive = _source_tarball(
        {
            "agent.py": (
                "import os\n"
                'openai_key = os.getenv("OPENAI_API_KEY", "")\n'
                'anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")\n'
                'stt = os.environ["DEEPGRAM_API_KEY"]\n'
            )
        }
    )
    required, optional, nullable_required = detect_source_api_key_reads(archive)

    assert required == ["DEEPGRAM_API_KEY"]
    assert optional == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    assert nullable_required == []

    readiness = _connector_credential_readiness(
        {
            "source": {
                "kind": "archive",
                "archive_artifact_id": "src-1",
            },
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "ANTHROPIC_API_KEY": {
                        "manager": "platform-vault",
                        "key": "anthropic",
                        "purpose": "target_provider",
                    }
                },
            },
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
    )

    assert readiness["missing"] == ["DEEPGRAM_API_KEY"]
    assert readiness["report"]["credential_choices"] == [
        {
            "id": "model_provider",
            "purpose": "Model provider API key",
            "satisfied": True,
            "options": [["ANTHROPIC_API_KEY"], ["OPENAI_API_KEY"]],
        }
    ]
    assert {
        item["environment_name"]: (item["required"], item["status"])
        for item in readiness["report"]["requirements"]
        if item["environment_name"] in {*required, *optional}
    } == {
        "ANTHROPIC_API_KEY": (True, "configured"),
        "DEEPGRAM_API_KEY": (True, "missing"),
        "OPENAI_API_KEY": (False, "optional"),
    }

    inline_only = _connector_credential_readiness(
        {
            "source": {
                "kind": "archive",
                "archive_artifact_id": "src-1",
                "environment_values": {"ANTHROPIC_API_KEY": "sk-ant-test"},
            },
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
    )
    assert inline_only["report"]["credential_choices"][0]["satisfied"] is False


def test_source_scan_marks_hard_python_read_non_nullable_even_if_also_read_in_js():
    archive = _source_tarball(
        {
            "agent.py": (
                "import os\n"
                "openai_key = os.environ['OPENAI_API_KEY']\n"
                "anthropic_key = os.environ['ANTHROPIC_API_KEY']\n"
            ),
            "web/client.ts": (
                "const a = process.env.OPENAI_API_KEY;\n"
                "const g = process.env.GEMINI_API_KEY;\n"
            ),
        }
    )

    required, optional, nullable_required = detect_source_api_key_reads(archive)

    assert required == ["ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"]
    assert optional == []
    assert nullable_required == ["GEMINI_API_KEY"]


def test_source_scan_requires_a_nullable_read_passed_straight_to_a_key_argument():
    archive = _source_tarball(
        {
            "agent.py": (
                "import os\n"
                "llm = anthropic.LLM(\n"
                '    model="claude-sonnet-4",\n'
                '    api_key=os.environ.get("ANTHROPIC_API_KEY"),\n'
                ")\n"
                'client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))\n'
                'cohere = Cohere(model="c", api_key=os.getenv("COHERE_API_KEY"))\n'
                'hub = Hub(token=getenv("HF_API_KEY"))\n'
                'vault = Vault(secret=environ.get("VAULT_API_KEY"), region="eu")\n'
                'groq = Groq(api_key=os.environ.get("GROQ_API_KEY", "x"))\n'
                'deep = DeepSeek(api_key=os.getenv("DEEPSEEK_API_KEY") or settings.key)\n'
                'xai = Grok(default_api_key=os.getenv("XAI_API_KEY"))\n'
                'self.api_key = os.getenv("PERPLEXITY_API_KEY")\n'
                'key = os.getenv("MISTRAL_API_KEY")\n'
                'together = Together(api_key=os.environ["TOGETHER_API_KEY"])\n'
                'gemini = Gemini(api_key=os.environ.get("GEMINI_API_KEY", "x"))\n'
                'stt = os.getenv("DEEPGRAM_API_KEY") or settings.stt_key\n'
                'tts = os.getenv("ELEVEN_API_KEY")\n'
            )
        }
    )

    assert detect_source_api_key_reads(archive) == (
        [
            "ANTHROPIC_API_KEY",
            "COHERE_API_KEY",
            "HF_API_KEY",
            "OPENAI_API_KEY",
            "TOGETHER_API_KEY",
            "VAULT_API_KEY",
        ],
        [
            "DEEPGRAM_API_KEY",
            "DEEPSEEK_API_KEY",
            "ELEVEN_API_KEY",
            "GEMINI_API_KEY",
            "GROQ_API_KEY",
            "MISTRAL_API_KEY",
            "PERPLEXITY_API_KEY",
            "XAI_API_KEY",
        ],
        [],
    )


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {
                "agent.py": (
                    "import os\n"
                    "from langchain_openai import ChatOpenAI\n"
                    'llm = ChatOpenAI(openai_api_key=os.getenv("LLM_KEY"))\n'
                )
            },
            id="prefixed-api-key-keyword",
        ),
        pytest.param(
            {
                "agent.py": (
                    "import os\n"
                    "from langchain_anthropic import ChatAnthropic\n"
                    'llm = ChatAnthropic(anthropic_api_key=os.environ["CLAUDE_KEY"])\n'
                )
            },
            id="anthropic-prefixed-keyword",
        ),
        pytest.param(
            {
                "agent.py": (
                    "import os\n"
                    "import httpx\n"
                    "from openai import OpenAI\n"
                    "client = OpenAI(\n"
                    "    http_client=httpx.Client(),\n"
                    '    api_key=os.environ["MY_KEY"],\n'
                    ")\n"
                )
            },
            id="key-after-a-nested-call",
        ),
        pytest.param(
            {"agent.py": "from openai import OpenAI\nclient = OpenAI(**cfg)\n"},
            id="python-kwargs-spread",
        ),
        pytest.param(
            {"agent.ts": "const client = new OpenAI({ ...options });\n"},
            id="js-object-spread",
        ),
        pytest.param(
            {
                "agent.ts": (
                    "const client = new Anthropic({\n"
                    "  baseURL: url(region()),\n"
                    "  apiKey: process.env.LLM_KEY,\n"
                    "});\n"
                )
            },
            id="js-api-key-option",
        ),
    ],
)
def test_source_scan_implies_no_sdk_key_when_the_call_passes_its_own(files):
    assert detect_source_api_key_reads(_source_tarball(files)) == ([], [], [])


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {
                "agent.py": (
                    "from anthropic import Anthropic\n"
                    "from openai import OpenAI\n"
                    "llm = OpenAI()\n"
                    "judge = Anthropic()\n"
                )
            },
            id="python",
        ),
        pytest.param(
            {"agent.ts": "const llm = new OpenAI();\nconst judge = new Anthropic();\n"},
            id="js",
        ),
    ],
)
def test_source_scan_requires_the_key_of_each_sdk_client_built_without_one(files):
    from simulate.services.harness_provider import _connector_credential_readiness

    required, optional, nullable_required = detect_source_api_key_reads(
        _source_tarball(files)
    )

    assert (required, optional, nullable_required) == (
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        [],
    )
    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
    )
    assert readiness["missing"] == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    assert readiness["report"]["credential_choices"] == []


def test_source_scan_requires_the_gemini_key_of_a_bare_genai_client():
    archive = _source_tarball(
        {"agent.py": "from google import genai\nclient = genai.Client()\n"}
    )

    assert detect_source_api_key_reads(archive) == (
        ["GEMINI_API_KEY"],
        ["GOOGLE_API_KEY"],
        [],
    )


def test_source_scan_keeps_a_google_key_optional_when_vertex_is_switched_off():
    archive = _source_tarball(
        {
            "agent.py": 'import os\nkey = os.getenv("GOOGLE_API_KEY")\n',
            ".env.example": "GOOGLE_GENAI_USE_VERTEXAI=FALSE\n",
        }
    )

    assert detect_source_api_key_reads(archive) == ([], ["GOOGLE_API_KEY"], [])


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        pytest.param(
            'openai_api_key: str = Field(..., env="LLM_KEY")',
            ([], [], []),
            id="env-renames-the-key",
        ),
        pytest.param(
            'llm: str = Field(..., env="DEEPGRAM_API_KEY")',
            (["DEEPGRAM_API_KEY"], [], []),
            id="env-names-a-key",
        ),
        pytest.param(
            'openai_api_key: str = Field(..., env=["LLM_KEY", "OPENAI_API_KEY"])',
            ([], [], []),
            id="env-list-is-skipped",
        ),
        pytest.param(
            "openai_api_key: str = Field(\n"
            '        validation_alias=AliasChoices("OPENAI_API_KEY", "LLM_API_KEY")\n'
            "    )",
            ([], [], []),
            id="alias-choices-are-skipped",
        ),
    ],
)
def test_source_scan_reads_settings_fields_by_their_env_name(field, expected):
    archive = _source_tarball(
        {
            "settings.py": (
                "from pydantic import AliasChoices, BaseSettings, Field\n"
                "\n"
                "class Settings(BaseSettings):\n"
                f"    {field}\n"
            )
        }
    )

    assert detect_source_api_key_reads(archive) == expected


@pytest.mark.parametrize(
    "settings_code",
    [
        pytest.param(
            "class Settings(BaseSettings):\n"
            '    model_config = SettingsConfigDict(env_prefix="APP_")\n'
            "    openai_api_key: str\n",
            id="own-prefix",
        ),
        pytest.param(
            "class Base(BaseSettings):\n"
            '    model_config = SettingsConfigDict(env_prefix="APP_")\n'
            "\n"
            "class Settings(Base):\n"
            "    openai_api_key: str\n",
            id="inherited-prefix",
        ),
    ],
)
def test_source_scan_reads_a_settings_key_under_its_env_prefix(settings_code):
    archive = _source_tarball(
        {
            "settings.py": (
                "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
                "\n" + settings_code
            )
        }
    )

    required, optional, nullable_required = detect_source_api_key_reads(archive)

    assert "OPENAI_API_KEY" not in {*required, *optional, *nullable_required}
    assert required == ["APP_OPENAI_API_KEY"]


@pytest.mark.parametrize(
    ("code", "key"),
    [
        pytest.param(
            "if (!process.env.DEEPGRAM_API_KEY) {\n"
            '  console.error("DEEPGRAM_API_KEY is required");\n'
            "  process.exit(1);\n"
            "}\n",
            "DEEPGRAM_API_KEY",
            id="log-then-exit",
        ),
        pytest.param(
            "if (!process.env.CARTESIA_API_KEY) {\n"
            '  logger.error("missing");\n'
            '  throw new Error("missing");\n'
            "}\n"
            "start();\n",
            "CARTESIA_API_KEY",
            id="log-then-throw",
        ),
        pytest.param(
            "const key = process.env.DEEPGRAM_API_KEY;\n"
            "if (!key) {\n"
            '  console.error("missing");\n'
            "  process.exit(1);\n"
            "}\n",
            "DEEPGRAM_API_KEY",
            id="bound-name-log-then-exit",
        ),
    ],
)
def test_source_scan_requires_a_js_key_whose_guard_logs_before_exiting(code, key):
    archive = _source_tarball({"agent.ts": code})

    assert detect_source_api_key_reads(archive) == ([key], [], [])


def test_source_scan_keeps_a_js_key_optional_when_its_guard_only_logs():
    archive = _source_tarball(
        {
            "agent.ts": (
                "if (!process.env.DEEPGRAM_API_KEY) {\n"
                '  console.warn("speech-to-text is off");\n'
                "}\n"
            )
        }
    )

    assert detect_source_api_key_reads(archive) == ([], ["DEEPGRAM_API_KEY"], [])


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        pytest.param(
            "const key = globalThis.process.env.DEEPGRAM_API_KEY;\n",
            (["DEEPGRAM_API_KEY"], [], ["DEEPGRAM_API_KEY"]),
            id="globalThis",
        ),
        pytest.param(
            "const key = global.process.env.DEEPGRAM_API_KEY;\n",
            (["DEEPGRAM_API_KEY"], [], ["DEEPGRAM_API_KEY"]),
            id="global",
        ),
        pytest.param(
            "const key = config.process.env.DEEPGRAM_API_KEY;\n",
            ([], [], []),
            id="other-object",
        ),
    ],
)
def test_source_scan_reads_process_env_through_the_global_object(code, expected):
    archive = _source_tarball({"agent.ts": code})

    assert detect_source_api_key_reads(archive) == expected


def test_source_scan_reads_an_agent_in_a_build_named_subfolder():
    archive = _source_tarball(
        {"build/agent/main.py": 'import os\nkey = os.environ["DEEPGRAM_API_KEY"]\n'}
    )

    assert detect_source_api_key_reads(archive, subfolder="build/agent") == (
        ["DEEPGRAM_API_KEY"],
        [],
        [],
    )


def test_a_subfolder_agent_does_not_take_keys_from_example_code_above_its_folder():
    archive = _source_tarball(
        {
            "examples/rag.py": 'import os\nkey = os.environ["GROQ_API_KEY"]\n',
            "examples/voice/agent.py": (
                'import os\nkey = os.environ["DEEPGRAM_API_KEY"]\n'
            ),
        }
    )

    assert detect_source_api_key_reads(archive, subfolder="examples/voice") == (
        ["DEEPGRAM_API_KEY"],
        [],
        [],
    )


_SHARED_EXAMPLE = {
    "examples/rag.py": 'import os\nkey = os.environ["GROQ_API_KEY"]\n',
    "examples/voice/shared.py": 'import os\nkey = os.environ["CARTESIA_API_KEY"]\n',
    "examples/voice/chaos/bot.py": "from shared import key\n",
    "examples/voice/e2e/customer.py": (
        'import os\nkey = os.environ["MISTRAL_API_KEY"]\n'
    ),
}


def test_a_subfolder_agent_reads_shared_code_in_the_folder_above_it():
    archive = _source_tarball(_SHARED_EXAMPLE)

    assert detect_source_api_key_reads(archive, subfolder="examples/voice/chaos") == (
        ["CARTESIA_API_KEY"],
        [],
        [],
    )


def test_an_uploaded_entry_reads_shared_code_in_the_folders_above_it():
    archive = _source_tarball(_SHARED_EXAMPLE)

    assert detect_source_api_key_reads(
        archive, entry="examples/voice/chaos/bot.py"
    ) == (["CARTESIA_API_KEY"], [], [])


def test_source_scan_skips_example_and_doc_folders_for_keys():
    archive = _source_tarball(
        {
            "src/agent.py": 'import os\nkey = os.environ["DEEPGRAM_API_KEY"]\n',
            "examples/chat/run.py": 'import os\nkey = os.environ["GROQ_API_KEY"]\n',
            "docs/quickstart.py": 'import os\nkey = os.environ["MISTRAL_API_KEY"]\n',
            "cookbook/Notebooks/demo.ts": "const key = process.env.OPENAI_API_KEY!;\n",
        }
    )

    assert detect_source_api_key_reads(archive) == (["DEEPGRAM_API_KEY"], [], [])


def test_an_agent_inside_an_examples_folder_still_has_its_keys_read():
    archive = _source_tarball(
        {
            "examples/voice/docs/setup.py": (
                'import os\nkey = os.environ["GROQ_API_KEY"]\n'
            ),
            "examples/voice/agent.py": (
                'import os\nkey = os.environ["DEEPGRAM_API_KEY"]\n'
            ),
        }
    )

    assert detect_source_api_key_reads(archive, subfolder="examples/voice/") == (
        ["DEEPGRAM_API_KEY"],
        [],
        [],
    )


def test_an_uploaded_agent_in_an_examples_folder_is_read_through_its_entry():
    archive = _source_tarball(
        {
            "examples/chaos/bot.py": (
                'import os\nkey = os.environ["DEEPGRAM_API_KEY"]\n'
            ),
            "examples/other/run.py": 'import os\nkey = os.environ["GROQ_API_KEY"]\n',
            "examples/chaos/docs/setup.py": (
                'import os\nkey = os.environ["MISTRAL_API_KEY"]\n'
            ),
        }
    )

    assert detect_source_api_key_reads(archive, entry="examples/chaos/bot.py") == (
        ["DEEPGRAM_API_KEY"],
        [],
        [],
    )


def test_source_scan_does_not_count_an_environ_assignment_as_a_read():
    archive = _source_tarball(
        {
            "agent.py": (
                "import os\n"
                'os.environ["OPENAI_API_KEY"] = "set-by-the-agent"\n'
                'os.environ["ANTHROPIC_API_KEY"] = os.getenv("LLM_KEY", "")\n'
            )
        }
    )

    assert detect_source_api_key_reads(archive) == ([], [], [])


@pytest.mark.parametrize(
    "settings_code",
    [
        pytest.param(
            "class AppSettings(BaseSettings):\n"
            f'    model_config = SettingsConfigDict(env_prefix="{"A" * 10_000}_")\n'
            + "".join(f"    f{index}_api_key: str\n" for index in range(500)),
            id="own-prefix",
        ),
        pytest.param(
            "class ParentSettings(BaseSettings):\n"
            "    class Config:\n"
            f'        env_prefix = "{"B" * 10_000}_"\n'
            "\n"
            "class ChildSettings(ParentSettings):\n"
            + "".join(f"    k{index}_api_key: str\n" for index in range(200)),
            id="inherited-prefix",
        ),
    ],
)
def test_source_scan_skips_a_settings_class_whose_env_prefix_is_too_long(
    settings_code,
):
    archive = _source_tarball(
        {
            "config.py": (
                "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
                "\n" + settings_code
            )
        }
    )

    assert detect_source_api_key_reads(archive) == ([], [], [])


def test_source_scan_reads_a_reversed_settings_chain_in_linear_time():
    from simulate.services.hosted_harness_gateway import (
        _python_extra_api_key_reads_in,
    )

    def code(depth):
        lines = [
            "from pydantic_settings import BaseSettings",
            f"class C{depth}(C{depth - 1}):",
            "    openai_api_key: str",
            *[f"class C{index}(C{index - 1}): 0" for index in range(depth - 1, 0, -1)],
            "class C0(BaseSettings): 0",
        ]
        return "\n".join(lines) + "\n"

    small, large = code(500), code(4_000)

    # The settings scanner alone, so the whole-file reads around it do not
    # dilute its growth; the whole scan is checked once below.
    results = _assert_scan_grows_linearly(
        lambda: _python_extra_api_key_reads_in(small),
        lambda: _python_extra_api_key_reads_in(large),
    )
    assert results == (({"OPENAI_API_KEY"}, set()), ({"OPENAI_API_KEY"}, set()))
    assert detect_source_api_key_reads(_source_tarball({"config.py": large})) == (
        ["OPENAI_API_KEY"],
        [],
        [],
    )


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        pytest.param(
            "openai_api_key: str = Field(..., alias=None)",
            (["OPENAI_API_KEY"], [], []),
            id="alias-none",
        ),
        pytest.param(
            "openai_api_key: str = Field(..., validation_alias=None)",
            (["OPENAI_API_KEY"], [], []),
            id="validation-alias-none",
        ),
        pytest.param(
            "other_api_key: str = Field(..., validation_alias=AliasPath('a', 0))\n"
            "    openai_api_key: str",
            (["OPENAI_API_KEY"], [], []),
            id="alias-path-beside-a-plain-field",
        ),
    ],
)
def test_source_scan_skips_only_the_settings_field_it_cannot_name(field, expected):
    archive = _source_tarball(
        {
            "settings.py": (
                "from pydantic import AliasPath, Field\n"
                "from pydantic_settings import BaseSettings\n"
                "\n"
                "class Settings(BaseSettings):\n"
                f"    {field}\n"
            )
        }
    )

    assert detect_source_api_key_reads(archive) == expected


def test_source_scan_reads_many_js_env_aliases_in_linear_time():
    from simulate.services.hosted_harness_gateway import _js_api_key_reads_in

    def code(aliases, size):
        binds = "".join(f"a{index}=Bun.env;" for index in range(aliases))
        tail = "const k = a0.OPENAI_API_KEY;\n"
        return binds + "a " * ((size - len(binds) - len(tail)) // 2) + tail

    small, large = code(500, 64 * 1024), code(4_000, 512 * 1024)

    # The JS scanner alone, so the whole-file reads around it do not dilute its
    # growth; the whole scan is checked once below.
    small_reads, large_reads = _assert_scan_grows_linearly(
        lambda: _js_api_key_reads_in(small),
        lambda: _js_api_key_reads_in(large),
    )
    assert small_reads == large_reads
    assert "OPENAI_API_KEY" in set().union(*large_reads)
    assert detect_source_api_key_reads(_source_tarball({"agent.js": large})) == (
        ["OPENAI_API_KEY"],
        [],
        ["OPENAI_API_KEY"],
    )


def test_source_scan_checks_js_key_guards_without_a_regex_per_name():
    import re

    code = "".join(
        f"const k{index} = process.env.OPENAI_API_KEY;\n" for index in range(600)
    ) + ('if (!k599) { throw new Error("missing"); }\n')
    archive = _source_tarball({"agent.ts": code})
    patterns: set[str] = set()
    search = re.search

    def tracking_search(pattern, string, flags=0):
        if isinstance(pattern, str):
            patterns.add(pattern)
        return search(pattern, string, flags)

    with patch.object(re, "search", side_effect=tracking_search):
        reads = detect_source_api_key_reads(archive)

    assert reads == (["OPENAI_API_KEY"], [], [])
    assert patterns == set()


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {".env.example": "GOOGLE_GENAI_USE_ENTERPRISE=true\n"}, id="enterprise"
        ),
        pytest.param(
            {"agent.ts": "const ai = new GoogleGenAI({ vertexai: true, project });\n"},
            id="js-vertexai-option",
        ),
        pytest.param(
            {"config.json": '{"GOOGLE_GENAI_USE_VERTEXAI": "true"}\n'}, id="json-flag"
        ),
    ],
)
def test_source_scan_asks_for_the_vertex_file_wherever_it_drops_google_keys(files):
    archive = _source_tarball(
        {**files, "agent.py": 'import os\nkey = os.getenv("GEMINI_API_KEY")\n'}
    )

    _connectors, required_files, _scanned = detect_source_credentials(archive)

    assert required_files == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]
    assert detect_source_api_key_reads(archive) == ([], [], [])


@pytest.mark.parametrize(
    "code",
    [
        pytest.param(
            "if (!process.env.OPENAI_API_KEY && !process.env.ANTHROPIC_API_KEY) {\n"
            '  throw new Error("Set OPENAI_API_KEY or ANTHROPIC_API_KEY");\n'
            "}\n",
            id="combined-negated-guard",
        ),
        pytest.param(
            'if (provider === "openai" && !process.env.OPENAI_API_KEY) {\n'
            '  throw new Error("OPENAI_API_KEY required");\n'
            "}\n"
            'if (provider === "anthropic" && !process.env.ANTHROPIC_API_KEY) {\n'
            '  throw new Error("ANTHROPIC_API_KEY required");\n'
            "}\n",
            id="provider-gated-guards",
        ),
        pytest.param(
            "const openaiKey = process.env.OPENAI_API_KEY;\n"
            "const anthropicKey = process.env.ANTHROPIC_API_KEY;\n"
            "if (!openaiKey && !anthropicKey) {\n"
            '  throw new Error("Set OPENAI_API_KEY or ANTHROPIC_API_KEY");\n'
            "}\n",
            id="bound-names-combined-guard",
        ),
    ],
)
def test_source_scan_keeps_a_js_compound_key_guard_one_choice(code):
    from simulate.services.harness_provider import _connector_credential_readiness

    required, optional, nullable_required = detect_source_api_key_reads(
        _source_tarball({"agent.ts": code})
    )

    assert nullable_required == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    readiness = _connector_credential_readiness(
        {
            "source": {
                "kind": "archive",
                "archive_artifact_id": "src-1",
            },
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "ANTHROPIC_API_KEY": {
                        "manager": "platform-vault",
                        "key": "anthropic",
                        "purpose": "target_provider",
                    }
                },
            },
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
    )
    assert readiness["missing"] == []
    assert readiness["report"]["credential_choices"] == [
        {
            "id": "model_provider",
            "purpose": "Model provider API key",
            "satisfied": True,
            "options": [["ANTHROPIC_API_KEY"], ["OPENAI_API_KEY"]],
        }
    ]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {
                "agent.ts": (
                    "const key = process.env.DEEPGRAM_API_KEY\n"
                    "  ? process.env.DEEPGRAM_API_KEY\n"
                    '  : "demo";\n'
                )
            },
            ([], ["DEEPGRAM_API_KEY"], []),
            id="ternary-fallback",
        ),
        pytest.param(
            {
                "agent.ts": (
                    "if (process.env.DEEPGRAM_API_KEY) {\n"
                    "  startSpeech(process.env.DEEPGRAM_API_KEY);\n"
                    "}\n"
                    "const tts = process.env.CARTESIA_API_KEY;\n"
                )
            },
            (["CARTESIA_API_KEY"], ["DEEPGRAM_API_KEY"], ["CARTESIA_API_KEY"]),
            id="presence-guarded-block",
        ),
        pytest.param(
            {
                "env.ts": (
                    'import { z } from "zod";\n'
                    "const envSchema = z.object({\n"
                    "  DEEPGRAM_API_KEY: z.string()\n"
                    "    .min(1)\n"
                    "    .optional(),\n"
                    "  ANTHROPIC_API_KEY: z.string()\n"
                    '    .default(""),\n'
                    "  OPENAI_API_KEY: z.string().min(1),\n"
                    "});\n"
                    "export const env = envSchema.parse(process.env);\n"
                )
            },
            (["OPENAI_API_KEY"], ["ANTHROPIC_API_KEY", "DEEPGRAM_API_KEY"], []),
            id="multi-line-zod-chain",
        ),
        pytest.param(
            {
                "schema.ts": (
                    'import { z } from "zod";\n'
                    "export const Body = z.object({\n"
                    "  OPENAI_API_KEY: z.string(),\n"
                    "});\n"
                    "const port = process.env.PORT;\n"
                )
            },
            ([], [], []),
            id="zod-schema-not-parsed-from-env",
        ),
    ],
)
def test_source_scan_keeps_a_js_key_optional_where_the_code_can_go_without(
    files, expected
):
    assert detect_source_api_key_reads(_source_tarball(files)) == expected


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {
                "agent.py": (
                    "import os\n"
                    "from langchain_openai import ChatOpenAI\n"
                    "llm = ChatOpenAI(\n"
                    '    model="gpt-4o",\n'
                    '    default_headers={"X-Note": "v1)"},\n'
                    '    api_key=os.environ["CUSTOM_KEY"],\n'
                    ")\n"
                )
            },
            id="python-paren-in-a-string",
        ),
        pytest.param(
            {
                "agent.ts": (
                    "const client = new OpenAI({\n"
                    '  defaultHeaders: { "X-Title": "1) first 2) second" },\n'
                    "  apiKey: process.env.CUSTOM_KEY,\n"
                    "});\n"
                )
            },
            id="js-parens-in-a-string",
        ),
        pytest.param(
            {"agent.py": 'PROMPT = "Do not build OpenAI() yourself; call the tool."\n'},
            id="sdk-name-in-a-string",
        ),
        pytest.param(
            {"providers.py": "class Groq(BaseProvider):\n    pass\n"},
            id="class-named-after-an-sdk",
        ),
        pytest.param(
            {"providers.py": "def Mistral(model):\n    return model\n"},
            id="function-named-after-an-sdk",
        ),
        pytest.param(
            {
                "agent.ts": (
                    'import { GoogleGenerativeAI } from "@google/generative-ai";\n'
                    "export function makeClient(key: string) {\n"
                    "  return new GoogleGenerativeAI(key);\n"
                    "}\n"
                )
            },
            id="positional-google-key",
        ),
    ],
)
def test_source_scan_implies_no_sdk_key_from_strings_definitions_or_positional_keys(
    files,
):
    assert detect_source_api_key_reads(_source_tarball(files)) == ([], [], [])


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {
                "agent.py": "from google import genai\nclient = genai.Client(vertexai=False)\n"
            },
            (["GEMINI_API_KEY"], ["GOOGLE_API_KEY"], []),
            id="vertexai-false",
        ),
        pytest.param(
            {"agent.py": "client = OpenAI(api_key=None)\n"},
            (["OPENAI_API_KEY"], [], []),
            id="api-key-none",
        ),
        pytest.param(
            {"agent.py": "client = OpenAI(timeout=2**3)\n"},
            (["OPENAI_API_KEY"], [], []),
            id="exponent-not-kwargs",
        ),
        pytest.param(
            {"agent.ts": "const google = createGoogleGenerativeAI();\n"},
            (["GOOGLE_GENERATIVE_AI_API_KEY"], [], []),
            id="vercel-google-provider",
        ),
        pytest.param(
            {
                "agent.py": (
                    "from google import genai\n"
                    "client = genai.Client()\n"
                    'llm = ChatGoogleGenerativeAI(model="gemini-2.0-flash")\n'
                )
            },
            (["GEMINI_API_KEY", "GOOGLE_API_KEY"], [], []),
            id="genai-client-beside-langchain-google",
        ),
    ],
)
def test_source_scan_implies_the_key_an_sdk_call_does_not_pass(files, expected):
    assert detect_source_api_key_reads(_source_tarball(files)) == expected


def test_source_scan_treats_multi_provider_sdk_file_as_model_provider_choice():
    from simulate.services.harness_provider import _connector_credential_readiness

    archive = _source_tarball(
        {
            "src/core/llm.py": (
                "def get_model(provider):\n"
                '    if provider == "anthropic":\n'
                '        return ChatAnthropic(model="claude-sonnet-4-20250514")\n'
                '    if provider == "azure":\n'
                '        return AzureChatOpenAI(azure_deployment="gpt-4o")\n'
                '    if provider == "google":\n'
                '        return ChatGoogleGenerativeAI(model="gemini-2.5-flash")\n'
                '    if provider == "groq":\n'
                '        return ChatGroq(model="llama-3.3-70b-versatile")\n'
                '    return ChatOpenAI(model="gpt-4o")\n'
            )
        }
    )
    required, optional, nullable_required = detect_source_api_key_reads(archive)
    expected_keys = [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
    ]
    assert required == expected_keys
    assert optional == []
    assert nullable_required == expected_keys

    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "OPENAI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "openai",
                        "purpose": "target_provider",
                    }
                },
            },
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
    )
    assert readiness["missing"] == []
    assert readiness["report"]["credential_choices"] == [
        {
            "id": "model_provider",
            "purpose": "Model provider API key",
            "satisfied": True,
            "options": [[key] for key in expected_keys],
        }
    ]


def test_multi_provider_selector_with_one_hard_provider_elsewhere_requires_only_hard_key():
    """Wave 2 (agent-service-toolkit shape): src/core/llm.py selects across 5 providers
    while helper files unconditionally build OpenAI(). Preflight must require ONLY
    OPENAI_API_KEY and keep the other 4 selector providers optional."""
    from simulate.services.harness_provider import _connector_credential_readiness

    archive = _source_tarball(
        {
            "src/core/llm.py": (
                "def get_model(provider):\n"
                '    if provider == "anthropic":\n'
                '        return ChatAnthropic(model="claude-sonnet-4-20250514")\n'
                '    if provider == "azure":\n'
                '        return AzureChatOpenAI(azure_deployment="gpt-4o")\n'
                '    if provider == "google":\n'
                '        return ChatGoogleGenerativeAI(model="gemini-2.5-flash")\n'
                '    if provider == "groq":\n'
                '        return ChatGroq(model="llama-3.3-70b-versatile")\n'
                '    return ChatOpenAI(model="gpt-4o")\n'
            ),
            "src/voice/providers/openai_stt.py": "client = OpenAI()\n",
            "src/voice/providers/openai_tts.py": "client = OpenAI()\n",
        }
    )
    required, optional, nullable_required = detect_source_api_key_reads(archive)
    assert required == [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
    ]
    assert optional == []
    assert nullable_required == [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
    ]

    with_openai = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "OPENAI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "openai",
                        "purpose": "target_provider",
                    }
                },
            },
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
    )
    assert with_openai["missing"] == []
    req_by_name = {
        item["environment_name"]: (item["required"], item["status"])
        for item in with_openai["report"]["requirements"]
        if item["environment_name"] in required
    }
    assert req_by_name == {
        "ANTHROPIC_API_KEY": (False, "optional"),
        "AZURE_OPENAI_API_KEY": (False, "optional"),
        "GOOGLE_API_KEY": (False, "optional"),
        "GROQ_API_KEY": (False, "optional"),
        "OPENAI_API_KEY": (True, "configured"),
    }

    without_openai = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
    )
    assert without_openai["missing"] == ["OPENAI_API_KEY"]


def test_multi_provider_selector_with_one_hard_provider_elsewhere_ignores_agent_scan_alternatives():
    """When an agent scan lists every model provider from a multi-provider selector repo
    alongside one hard-required provider (agent-service-toolkit shape), selector
    alternatives must stay optional instead of re-entering missing credentials."""
    from simulate.services.harness_provider import _connector_credential_readiness

    archive = _source_tarball(
        {
            "src/core/llm.py": (
                "def get_model(provider):\n"
                '    if provider == "anthropic":\n'
                '        return ChatAnthropic(model="claude-sonnet-4-20250514")\n'
                '    if provider == "azure":\n'
                '        return AzureChatOpenAI(azure_deployment="gpt-4o")\n'
                '    if provider == "google":\n'
                '        return ChatGoogleGenerativeAI(model="gemini-2.5-flash", vertexai=True)\n'
                '    if provider == "groq":\n'
                '        return ChatGroq(model="llama-3.3-70b-versatile")\n'
                '    return ChatOpenAI(model="gpt-4o")\n'
            ),
            "src/core/settings.py": (
                "from pydantic import SecretStr\n"
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    OPENAI_API_KEY: SecretStr | None = None\n"
                "    ANTHROPIC_API_KEY: SecretStr | None = None\n"
                "    AZURE_OPENAI_API_KEY: SecretStr | None = None\n"
                "    GROQ_API_KEY: SecretStr | None = None\n"
            ),
            "scripts/create_chroma_db.py": (
                'import os\nkey = os.environ["OPENAI_API_KEY"]\n'
            ),
        }
    )
    required, optional, nullable_required = detect_source_api_key_reads(archive)
    assert required == [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
    ]
    assert nullable_required == [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GROQ_API_KEY",
    ]

    scan_required = [
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
    ]
    with_openai = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "OPENAI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "openai",
                        "purpose": "target_provider",
                    }
                },
            },
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
        scan_required_envs=scan_required,
    )
    assert with_openai["missing"] == []
    assert with_openai["report"]["credential_choices"] == []
    req_by_name = {
        item["environment_name"]: (item["required"], item["status"])
        for item in with_openai["report"]["requirements"]
        if item["environment_name"] in scan_required
    }
    assert req_by_name == {
        "ANTHROPIC_API_KEY": (False, "optional"),
        "AZURE_OPENAI_API_KEY": (False, "optional"),
        "GROQ_API_KEY": (False, "optional"),
        "OPENAI_API_KEY": (True, "configured"),
    }

    without_openai = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
        scan_required_envs=scan_required,
    )
    assert without_openai["missing"] == ["OPENAI_API_KEY"]


def test_js_nullable_llm_key_beside_hard_model_key_stays_required_when_scan_names_it():
    """JS/TS plain process.env reads are classified as nullable even when unconditional.
    When an agent throws on missing OPENAI_API_KEY and always initializes Anthropic from
    process.env.ANTHROPIC_API_KEY, and the agent scan names ANTHROPIC_API_KEY as the lone
    nullable model key, preflight must keep ANTHROPIC_API_KEY required."""
    from simulate.services.harness_provider import _connector_credential_readiness

    archive = _source_tarball(
        {
            "src/agent.ts": (
                'if (!process.env.OPENAI_API_KEY) throw new Error("missing openai");\n'
                "const llm = new Anthropic({ apiKey: process.env.ANTHROPIC_API_KEY });\n"
            ),
        }
    )
    required, optional, nullable_required = detect_source_api_key_reads(archive)
    assert required == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    assert nullable_required == ["ANTHROPIC_API_KEY"]

    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "OPENAI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "openai",
                        "purpose": "target_provider",
                    }
                },
            },
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
        scan_required_envs=["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
    )
    assert readiness["missing"] == ["ANTHROPIC_API_KEY"]


def test_source_scan_keeps_single_provider_sdk_file_hard_required():
    from simulate.services.harness_provider import _connector_credential_readiness

    single_file = _source_tarball(
        {"agent.py": 'llm = ChatAnthropic(model="claude-sonnet-4-20250514")\n'}
    )
    required, optional, nullable_required = detect_source_api_key_reads(single_file)
    assert (required, optional, nullable_required) == (["ANTHROPIC_API_KEY"], [], [])

    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        source_api_keys=required,
        optional_source_api_keys=optional,
        nullable_source_api_keys=nullable_required,
    )
    assert readiness["missing"] == ["ANTHROPIC_API_KEY"]
    assert readiness["report"].get("credential_choices") in (None, [])

    # Two separate files each implying one provider stay hard-required.
    split_files = _source_tarball(
        {
            "a.py": 'llm = ChatAnthropic(model="claude-sonnet-4-20250514")\n',
            "b.py": 'llm = ChatOpenAI(model="gpt-4o")\n',
        }
    )
    assert detect_source_api_key_reads(split_files) == (
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        [],
    )

    # Always-on paired clients inside a single function with no branching stay hard.
    paired_in_fn = _source_tarball(
        {
            "agent.py": (
                "def build():\n"
                "    llm = OpenAI()\n"
                "    judge = Anthropic()\n"
                "    return llm, judge\n"
            )
        }
    )
    assert detect_source_api_key_reads(paired_in_fn) == (
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        [],
    )

    # Always-on paired clients across separate methods of a class stay hard.
    paired_methods = _source_tarball(
        {
            "agent.py": (
                "class Agent:\n"
                "    def __init__(self):\n"
                "        self.llm = OpenAI()\n"
                "    def judge(self):\n"
                "        return Anthropic()\n"
            )
        }
    )
    assert detect_source_api_key_reads(paired_methods) == (
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        [],
    )

    # Deeply nested Python expressions never crash preflight with RecursionError.
    deep_expr = _source_tarball(
        {
            "agent.py": (
                f"llm = OpenAI()\njudge = Anthropic()\nx = {'(' * 1500}1{')' * 1500}\n"
            )
        }
    )
    assert detect_source_api_key_reads(deep_expr) == (
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        [],
    )

    # Same-vendor Google keys (GEMINI_API_KEY + GOOGLE_API_KEY) do not form an OR choice.
    same_vendor_google = _source_tarball(
        {
            "agent.py": (
                "def make_google(mode):\n"
                '    if mode == "sdk":\n'
                "        return genai.Client()\n"
                '    return ChatGoogleGenerativeAI(model="gemini-2.5-flash")\n'
            )
        }
    )
    assert detect_source_api_key_reads(same_vendor_google) == (
        ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        [],
        [],
    )

    # Guard clause returning None before a paired return must stay hard-required.
    guard_then_paired_return = _source_tarball(
        {
            "agent.py": (
                "def build(x):\n"
                "    if not x:\n"
                "        return None\n"
                "    return OpenAI(), Anthropic()\n"
            )
        }
    )
    assert detect_source_api_key_reads(guard_then_paired_return) == (
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        [],
    )

    # Unrelated `if`, `else`, `??`, ternaries, or `export default` in JS must NOT
    # downgrade always-on clients (with or without semicolons).
    for js_always_on in (
        (
            "const x = maybe ?? 3\n"
            "const mode = flag ? 'a' : 'b'\n"
            "const llm = new OpenAI()\n"
            "const judge = new Anthropic()\n"
            "if (process.argv[2]) main()\n"
        ),
        (
            "class A {\n"
            "  constructor() {\n"
            "    if (debug) log('init')\n"
            "    this.o = new OpenAI()\n"
            "    this.a = new Anthropic()\n"
            "  }\n"
            "}\n"
        ),
        ("if (debug) log('x')\nopenai = new OpenAI()\nanthropic = new Anthropic()\n"),
        ("this.m = o.c ? 'a' : 'b'\nthis.o = new OpenAI()\nthis.a = new Anthropic()\n"),
        ("init(flag ? 1 : 2)\nnew OpenAI()\nnew Anthropic()\n"),
        (
            "const clients = { model: FAST ? 'mini' : 'gpt-4o', "
            "openai: new OpenAI(), anthropic: new Anthropic() };\n"
        ),
        ("createAgent(fast ? 'a' : 'b', new OpenAI(), new Anthropic());\n"),
        ("if (a) x()\nelse y()\nthis.o = new OpenAI()\nthis.a = new Anthropic()\n"),
        ("export default new Agent(new OpenAI(), new Anthropic());\n"),
        (
            "class Agent {\n"
            "  constructor() {\n"
            "    // TODO: retries?\n"
            "    this.openai = new OpenAI()\n"
            "    this.anthropic = new Anthropic()\n"
            "  }\n"
            "}\n"
        ),
        (
            "function setup() {\n"
            "  // which model?\n"
            "  openai = new OpenAI()\n"
            "  anthropic = new Anthropic()\n"
            "}\n"
        ),
        ("/* maybe? */\nthis.o = new OpenAI()\nthis.c = new Anthropic()\n"),
        ("// what?\nthis.o = new OpenAI()\nthis.c = new Anthropic()\n"),
    ):
        assert detect_source_api_key_reads(
            _source_tarball({"agent.ts": js_always_on})
        ) == (
            ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            [],
            [],
        )
        from simulate.services.hosted_harness_gateway import _split_js_sdk_implied_keys

        assert _split_js_sdk_implied_keys(
            js_always_on, {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}
        ) == ({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}, set())

    # Branched JS provider selectors (if/return and spaced ternary) form a choice.
    js_selector = _source_tarball(
        {
            "llm.ts": (
                "export function getModel(provider: string) {\n"
                '  if (provider === "anthropic") return new ChatAnthropic();\n'
                "  return new ChatOpenAI();\n"
                "}\n"
            )
        }
    )
    assert detect_source_api_key_reads(js_selector) == (
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
    )
    js_ternary = _source_tarball(
        {"llm.ts": "export const llm = useClaude ? new Anthropic() : new OpenAI();\n"}
    )
    assert detect_source_api_key_reads(js_ternary) == (
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        [],
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
    )

    # Vertex mode stripping Google from a branched selector leaves one provider -> stays hard.
    vertex_and_openai = _source_tarball(
        {
            "agent.py": (
                'GOOGLE_GENAI_USE_VERTEXAI = "true"\n'
                "def get_model(provider):\n"
                '    if provider == "google":\n'
                "        return genai.Client()\n"
                '    return ChatOpenAI(model="gpt-4o")\n'
            )
        }
    )
    assert detect_source_api_key_reads(vertex_and_openai) == (
        ["OPENAI_API_KEY"],
        [],
        [],
    )


def test_sdk_key_scan_reads_only_the_call_arguments():
    from simulate.services.hosted_harness_gateway import (
        _JS_CALL_KEY_ARG_PASSED,
        _JS_SDK_IMPLIED_KEY_PATTERNS,
        _sdk_implied_keys,
    )

    with_key = "const c = new OpenAI({ apiKey: k });\n" + "()" * 240_000
    without_key = "const c = new OpenAI({ baseURL: url(region()) });\n" + "()" * 240_000
    patterns = _JS_SDK_IMPLIED_KEY_PATTERNS[:1]

    tracemalloc.start()
    try:
        passed = _sdk_implied_keys(with_key, patterns, _JS_CALL_KEY_ARG_PASSED)
        missing = _sdk_implied_keys(without_key, patterns, _JS_CALL_KEY_ARG_PASSED)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert passed == (set(), set())
    assert missing == ({"OPENAI_API_KEY"}, set())
    assert peak < 2_000_000


def test_source_scan_reads_many_sdk_calls_within_its_caps():
    # 99,500 unclosed SDK calls: the scan looks at no more than _SDK_CALLS_MAX of
    # them per SDK, and at no more than _CALL_ARGS_MAX_CHARS of each call's
    # arguments, so its cost does not grow with the file.
    from simulate.services import hosted_harness_gateway as gateway

    archive = _source_tarball({"agent.py": ("Groq(" * 199 + "api_key=k") * 500})
    windows: list[int] = []
    matching_close = gateway._matching_close

    def tracking_close(code, start, limit):
        windows.append(limit - start)
        return matching_close(code, start, limit)

    with patch.object(gateway, "_matching_close", side_effect=tracking_close):
        reads = detect_source_api_key_reads(archive)

    assert reads == ([], [], [])
    assert 0 < len(windows) <= 50
    assert max(windows) <= 1000


def test_a_branch_between_two_google_sdks_is_not_a_model_key_choice():
    # GEMINI_API_KEY (the Google GenAI SDK) and GOOGLE_GENERATIVE_AI_API_KEY (the
    # Vercel AI SDK) are one vendor: choosing between them is not an OR choice.
    from simulate.services.hosted_harness_gateway import _split_js_sdk_implied_keys

    both = {"GEMINI_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"}
    js = (
        "export function getModel(mode: string) {\n"
        '  if (mode === "sdk") return new GoogleGenAI();\n'
        "  return createGoogleGenerativeAI();\n"
        "}\n"
    )
    assert _split_js_sdk_implied_keys(js, both) == (both, set())
    # The Google GenAI SDK also reads GOOGLE_API_KEY, which stays optional.
    assert detect_source_api_key_reads(_source_tarball({"llm.ts": js})) == (
        ["GEMINI_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"],
        ["GOOGLE_API_KEY"],
        [],
    )


def test_source_scan_does_not_extract_test_files():
    archive = _source_tarball(
        {
            "agent.py": 'import os\nkey = os.environ["OPENAI_API_KEY"]\n',
            "test_agent.py": 'import os\nkey = os.environ["ANTHROPIC_API_KEY"]\n',
            "web/agent.spec.ts": "const k = process.env.GROQ_API_KEY;\n",
        }
    )
    extracted: list[str] = []
    extract = tarfile.TarFile.extractfile

    def tracking_extract(self, member):
        extracted.append(member.name)
        return extract(self, member)

    with patch.object(tarfile.TarFile, "extractfile", tracking_extract):
        reads = detect_source_api_key_reads(archive)

    assert reads == (["OPENAI_API_KEY"], [], [])
    assert extracted == ["source/agent.py"]


def test_source_scans_return_nothing_when_the_archive_breaks_mid_file():
    archive = _source_tarball({"agent.py": 'key = os.environ["OPENAI_API_KEY"]\n'})

    class _Broken:
        def read(self):
            raise zlib.error("invalid stored block lengths")

    with patch.object(tarfile.TarFile, "extractfile", return_value=_Broken()):
        assert detect_source_api_key_reads(archive) == ([], [], [])
        assert detect_source_credentials(archive) == ([], [], 0)


_LIVEKIT_GOOGLE_AGENT = (
    "import os\n"
    "from livekit.agents import AgentSession\n"
    "from livekit.plugins import google\n"
    "# A dead fallback: Vertex is used whenever it is configured.\n"
    'GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")\n'
    "llm = google.LLM({llm})\n"
)


@pytest.mark.parametrize(
    ("llm", "adc"),
    [
        ('model="gemini-2.0-flash", api_key=GEMINI_API_KEY', []),
        (
            'model="gemini-2.0-flash", vertexai=True',
            ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
        ),
    ],
)
def test_livekit_preflight_reads_vertex_from_code_not_comments(llm, adc):
    archive = _source_tarball(
        {
            "agent.py": _LIVEKIT_GOOGLE_AGENT.format(llm=llm),
            ".env.example": (
                "LIVEKIT_URL=\n"
                "# For Vertex instead of an API key:\n"
                "# GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json\n"
            ),
            "requirements.txt": "livekit-agents[google]~=1.0  # GOOGLE_APPLICATION_CREDENTIALS\n",
        }
    )

    connectors, required_files, _scanned = detect_source_credentials(archive)

    assert connectors == ["livekit"]
    assert required_files == adc
    assert detect_source_api_keys(archive) == []


def test_source_scan_requires_adc_for_google_auth_default_and_uncommented_env():
    for files in (
        {"agent.py": "import google.auth\ncredentials, _ = google.auth.default()\n"},
        {"agent.py": 'os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = "/sa.json"\n'},
        {"server.ts": "const p = process.env.GOOGLE_APPLICATION_CREDENTIALS;\n"},
        {"server.ts": 'const p = process.env["GOOGLE_APPLICATION_CREDENTIALS"];\n'},
        {"Dockerfile": "ENV GOOGLE_APPLICATION_CREDENTIALS=/app/sa.json\n"},
        {"Dockerfile": "ENV GOOGLE_APPLICATION_CREDENTIALS /app/sa.json\n"},
        {"config.yaml": "GOOGLE_APPLICATION_CREDENTIALS: /app/sa.json\n"},
        {"config.yaml": "GOOGLE_APPLICATION_CREDENTIALS: ~/sa.json\n"},
        {"config.yaml": "env:\n  - GOOGLE_APPLICATION_CREDENTIALS=/app/sa.json\n"},
        {"config.json": '{\n  "GOOGLE_APPLICATION_CREDENTIALS": "/app/sa.json"\n}\n'},
        {".env.example": "GOOGLE_APPLICATION_CREDENTIALS=\n"},
        {".env.example": "export GOOGLE_APPLICATION_CREDENTIALS=\n"},
    ):
        _connectors, required_files, _scanned = detect_source_credentials(
            _source_tarball(files)
        )
        assert required_files == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"], files


@pytest.mark.parametrize(
    "files",
    [
        {"agent.py": 'path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")\n'},
        {"agent.py": "path = os.getenv('GOOGLE_APPLICATION_CREDENTIALS')\n"},
        {
            "openhands/sdk/settings/acp_providers.py": (
                'ProviderSpec(name="vertex", env_var="GOOGLE_APPLICATION_CREDENTIALS")\n'
            )
        },
        {
            "agent.py": (
                'VERTEX_ENV = ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT")\n'
            )
        },
        {"providers.json": '{"env_var": "GOOGLE_APPLICATION_CREDENTIALS"}\n'},
        {"providers.json": '{\n  "GOOGLE_APPLICATION_CREDENTIALS": null\n}\n'},
        {
            "providers.json": (
                '{\n  "GOOGLE_APPLICATION_CREDENTIALS": '
                '{"type": "string", "description": "optional"}\n}\n'
            )
        },
        {
            "providers.json": (
                '{\n  "GOOGLE_APPLICATION_CREDENTIALS": ["optional"]\n}\n'
            )
        },
        {
            "catalog.yaml": (
                "env_vars:\n"
                "  - GOOGLE_APPLICATION_CREDENTIALS\n"
                "  - GOOGLE_CLOUD_PROJECT\n"
            )
        },
        {
            "catalog.yaml": (
                "GOOGLE_APPLICATION_CREDENTIALS:\n  description: optional\n"
            )
        },
        {"catalog.yaml": "GOOGLE_APPLICATION_CREDENTIALS: null\n"},
        {"catalog.yaml": "GOOGLE_APPLICATION_CREDENTIALS: ~\n"},
        {"notes.txt": "GOOGLE_APPLICATION_CREDENTIALS - path to key (optional)\n"},
    ],
    ids=[
        "environ-get",
        "getenv",
        "provider-catalog-kwarg",
        "env-name-tuple",
        "json-value",
        "json-null",
        "json-object-value",
        "json-array-value",
        "yaml-name-list",
        "yaml-mapping-header",
        "yaml-null",
        "yaml-tilde-null",
        "txt-prose",
    ],
)
def test_source_scan_does_not_require_adc_for_nullable_or_catalog_mentions(files):
    _connectors, required_files, _scanned = detect_source_credentials(
        _source_tarball(files)
    )
    assert required_files == []


def test_source_scan_reads_api_keys_only_within_the_agents_reach():
    names = detect_source_api_keys(
        _source_tarball(
            {
                "agents/support/agent.py": "os.environ['ANTHROPIC_API_KEY']\n",
                "agents/billing/agent.py": "os.environ['OPENAI_API_KEY']\n",
            }
        ),
        subfolder="agents/support",
    )

    assert names == ["ANTHROPIC_API_KEY"]


_MONOREPO = {
    "README.md": "examples\n",
    "requirements.txt": "httpx==0.27.0\n",
    "examples/requirements.txt": "httpx==0.27.0\n",
    "examples/chat/server/bot.py": "import daily\n",
    "examples/chat/server/tools/search.py": "import httpx\n",
    "examples/chat/client/app.py": "import livekit\n",
    "examples/voice/agent.py": (
        "from livekit import agents\n"
        "credentials = os.environ['GOOGLE_APPLICATION_CREDENTIALS']\n"
    ),
    "examples/voice/requirements.txt": "google-cloud-aiplatform==1.71.1\n",
}


def test_a_subfolder_agent_is_not_asked_for_its_siblings_keys():
    connectors, required_files, scanned = detect_source_credentials(
        _source_tarball(_MONOREPO), subfolder="examples/chat/server"
    )

    assert connectors == []
    assert required_files == []
    assert scanned == 4


def test_a_subfolder_agent_reads_the_files_directly_above_it():
    files = {
        **_MONOREPO,
        "examples/chat/pyproject.toml": 'dependencies = ["livekit-agents"]\n',
    }

    connectors, _required, _scanned = detect_source_credentials(
        _source_tarball(files), subfolder="examples/chat/server/"
    )

    assert connectors == ["livekit"]


def test_without_a_subfolder_the_whole_source_is_read():
    connectors, required_files, scanned = detect_source_credentials(
        _source_tarball(_MONOREPO)
    )

    assert connectors == ["livekit"]
    assert required_files == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]
    assert scanned == len(_MONOREPO) - 1


def test_dispatch_payload_mirrors_only_livekit_url():
    payload = {"agent": {"connector": "livekit", "config": {}}}

    dispatched = prepare_dispatch_payload(
        payload,
        {
            "LIVEKIT_URL": "wss://customer.livekit.cloud",
            "LIVEKIT_API_KEY": "must-not-be-copied",
            "LIVEKIT_API_SECRET": "must-not-be-copied",
        },
    )

    assert dispatched["agent"]["config"] == {
        "livekit_url": "wss://customer.livekit.cloud"
    }
    assert dispatched["metadata"]["environment_value_names"] == [
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "LIVEKIT_URL",
    ]
    assert dispatched["metadata"]["generic_harness_v1"] is True
    assert payload["agent"]["config"] == {}
    assert "must-not-be-copied" not in json.dumps(dispatched)


def test_dispatch_payload_declares_resolved_adc_names_without_values():
    payload = {
        "agent": {"connector": "auto", "config": {}},
        "metadata": {"environment_value_names": ["MODEL_NAME"]},
    }

    dispatched = prepare_dispatch_payload(
        payload,
        {
            "GOOGLE_APPLICATION_CREDENTIALS_JSON": "must-not-be-copied",
            "GOOGLE_CLOUD_PROJECT": "futureagi",
        },
    )

    assert dispatched["metadata"]["environment_value_names"] == [
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "GOOGLE_CLOUD_PROJECT",
        "MODEL_NAME",
    ]
    assert dispatched["metadata"]["generic_harness_v1"] is True
    assert "must-not-be-copied" not in json.dumps(dispatched)
    assert payload["metadata"] == {"environment_value_names": ["MODEL_NAME"]}


@pytest.mark.parametrize("connector", ["vapi", "retell"])
def test_dispatch_phone_keeps_platform_dialer_out_of_target_config(connector):
    payload = {
        "agent": {"connector": connector, "config": {"phone_number": "+12345162722"}}
    }
    dispatched = prepare_dispatch_payload(
        payload, {}, simulator_secrets={"LIVEKIT_URL": "wss://platform.example"}
    )
    assert dispatched["agent"]["config"] == payload["agent"]["config"]
    assert "livekit_url" not in dispatched["agent"]["config"]


@pytest.mark.parametrize("connector", ["vapi", "retell"])
def test_dispatch_payload_uses_platform_livekit_url_for_provider_voice(connector):
    payload = {"agent": {"connector": connector, "config": {}}}

    dispatched = prepare_dispatch_payload(
        payload,
        {"VAPI_API_KEY": "target-only"},
        simulator_secrets={
            "LIVEKIT_URL": "wss://platform-livekit.example",
            "LIVEKIT_API_KEY": "must-not-be-copied",
            "LIVEKIT_API_SECRET": "must-not-be-copied",
        },
    )

    assert dispatched["agent"]["config"] == {
        "livekit_url": "wss://platform-livekit.example"
    }
    assert "must-not-be-copied" not in json.dumps(dispatched)


# ALK's HarnessJob refuses any non-empty value under a secret-looking key.
_ALK_SECRET_NAMES = {
    "api_key",
    "api_secret",
    "authorization",
    "credential",
    "credentials",
    "password",
    "private_key",
    "secret",
    "token",
}


def _alk_secret_paths(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            current = (*path, str(key))
            normalized = str(key).lower().replace("-", "_")
            if normalized in _ALK_SECRET_NAMES and item not in (None, "", {}, []):
                yield ".".join(current)
            yield from _alk_secret_paths(item, current)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _alk_secret_paths(item, (*path, str(index)))


def _chat_state_payload():
    return {
        "agent": {"connector": "auto", "config": {}},
        "metadata": {
            "authoring_revision": "rev-1",
            "conversation_checkpoints": {
                "conv-1": {"digest": "d", "draft_basis": {"token": "abc123"}}
            },
            "draft_saves": {"key-1": {"pieces": {}, "at": "2026-10-18"}},
            "evidence_adds": {
                "key-2": {"import": "i", "cases": ["c"], "saved": True, "at": "t"}
            },
        },
    }


def test_guest_job_document_drops_server_only_chat_state():
    payload = _chat_state_payload()

    document = guest_job_document(payload)

    assert document["metadata"] == {"authoring_revision": "rev-1"}
    assert list(_alk_secret_paths(document)) == []
    assert "conversation_checkpoints" in payload["metadata"]
    assert "draft_saves" in payload["metadata"]
    assert "evidence_adds" in payload["metadata"]


def test_guest_job_document_tells_the_guest_its_protected_evidence_bytes():
    budget = 5_368_709_120
    payload = {
        "schema_version": "futureagi.harness-job.v1",
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": budget,
        },
        "metadata": {},
    }

    document = guest_job_document(payload)

    assert document["artifacts"]["protected_evidence_bytes"] == budget // 10
    assert document["artifacts"]["max_artifact_bytes"] == budget
    assert "protected_evidence_bytes" not in payload["artifacts"]


def test_dispatch_and_certify_jobs_pass_alk_secret_check_with_chat_state():
    from simulate.services.harness_versioning.assembly import certify_job_payload

    payload = _chat_state_payload()

    dispatched = prepare_dispatch_payload(payload, {})
    certify = certify_job_payload(dispatched, 3)

    for document in (dispatched, certify):
        assert "conversation_checkpoints" not in document["metadata"]
        assert "draft_saves" not in document["metadata"]
        assert list(_alk_secret_paths(document)) == []
    assert payload == _chat_state_payload()


@pytest.mark.django_db
def test_gateway_clones_exact_commit_without_archiving_git_credentials(
    organization, monkeypatch, memory_storage
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="source-gateway"
    )
    observed_commands = []
    observed_token = []

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.GitHubAppTokenProvider.from_settings",
        lambda: SimpleNamespace(
            credential=lambda _: nullcontext("installation-secret-token")
        ),
    )
    monkeypatch.setattr(
        "integrations.services.github_app.installation_connected", lambda **_: True
    )

    def run(command, **kwargs):
        observed_commands.append(command)
        if kwargs.get("env", {}).get("GIT_CONFIG_VALUE_0"):
            observed_token.append(kwargs["env"]["GIT_CONFIG_VALUE_0"])
        if command[:2] == ["git", "init"]:
            checkout = command[-1]
            from pathlib import Path

            path = Path(checkout)
            path.mkdir(parents=True)
            (path / ".git").mkdir()
            (path / "agent.py").write_text("print('agent')", encoding="utf-8")
        if "rev-parse" in command:
            return SimpleNamespace(returncode=0, stdout="a" * 40 + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("simulate.services.hosted_harness_gateway.subprocess.run", run)
    archive, commit_sha = HostedSourceAcquirer().acquire(job)

    assert commit_sha == "a" * 40
    assert all(
        "installation-secret-token" not in " ".join(cmd) for cmd in observed_commands
    )
    # GitHub takes an installation token as Basic x-access-token, not Bearer.
    assert (
        observed_token
        == [
            "Authorization: Basic eC1hY2Nlc3MtdG9rZW46aW5zdGFsbGF0aW9uLXNlY3JldC10b2tlbg=="
        ]
        * 4
    )
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        names = set(tar.getnames())
    assert "source/agent.py" in names
    assert all(".git" not in name for name in names)
    assert list(memory_storage.objects.values()) == [archive]


class _ServedFiles(Mapping):
    """The files a test serves through its own ``fs.serve_file``, by path. A path it
    has no file for (``KeyError``) is absent."""

    def __init__(self, download):
        self._download = download

    def __getitem__(self, path):
        return self._download(path)

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0


def _served_download(fs):
    """The ``serve_file`` a test set on this fake filesystem, or None. It is a hook of
    the fake only, so a gateway read through ``download_file`` never reaches it."""
    return vars(fs).get("serve_file") if fs is not None else None


class _Filesystem:
    def __init__(self):
        self.uploads = {}

    def upload_file(self, content, path):
        self.uploads[path] = content

    def download_file(self, path, timeout=None):
        # Guest files are read capped or streamed, so a whole read is a call site that
        # went back to download_file: it must not get the bytes a test serves.
        if type(self).download_file is _Filesystem.download_file:
            raise RefusedRead(f"a sandbox file was read whole: {path}")
        # A subclass that answers whole reads itself (the seed filesystem in
        # test_build_lifecycle_fixes) still falls back to the command id here.
        return b"command-1"

    def download_file_stream(self, path, timeout=None):
        # An archive streams from the files a test serves through serve_file; without
        # them this fake has no archive to stream.
        served = _served_download(self)
        if served is None:
            raise AttributeError("download_file_stream")
        return iter([served(path, timeout)])


class _Process:
    def __init__(self, fs=None):
        self.fs = fs
        self.exec_calls = []
        self.sessions = []
        self.command_exit_code = None
        self.command_status = "running"
        self.entrypoint_output = ""
        self.process_output = ""

    def exec(self, command, **kwargs):
        # A bounded read answers from the files a test serves through fs.serve_file,
        # when it serves any.
        served = _served_download(self.fs)
        files = (
            _ServedFiles(served)
            if served is not None
            else {"/run/futureagi/entrypoint-command-id": b"command-1"}
        )
        if (answer := answer_read(files, command)) is not None:
            return answer
        self.exec_calls.append(command)
        result = self.process_output if "find /work/authoring" in command else ""
        return SimpleNamespace(exit_code=0, result=result)

    def create_session(self, session_id):
        self.sessions.append(session_id)

    def execute_session_command(self, session_id, request):
        self.session_request = request
        return SimpleNamespace(cmd_id="command-1")

    def get_session_command(self, session_id, command_id, request_timeout=None):
        return SimpleNamespace(
            exit_code=self.command_exit_code,
            status=self.command_status,
        )

    def get_session_command_logs(self, session_id, command_id, request_timeout=None):
        return SimpleNamespace(output=self.entrypoint_output)


class _Sandbox:
    def __init__(self):
        self.id = "sandbox-1"
        self.fs = _Filesystem()
        self.process = _Process(self.fs)


class _Daytona:
    name = "daytona"
    runtime_name = "alk-hosted-v1"
    runtime_digest = ""
    max_egress_domains = 20
    create_timeout_seconds = 300
    supports_adjustments = True

    def __init__(self):
        self.sandbox = _Sandbox()
        self.params = None
        self.deleted = False
        self.lifecycle = []

    def create(self, params, **kwargs):
        self.params = params
        return self.sandbox

    def renew_ttl(self, sandbox, ttl_seconds):
        self.lifecycle.append("renew_ttl")

    def get(self, sandbox_id, request_timeout=None):
        if self.deleted:
            raise SandboxNotFoundError("sandbox not found", status_code=404)
        return self.sandbox

    def delete(self, sandbox, **kwargs):
        self.lifecycle.append("delete")
        self.deleted = True


def _exited_gateway(client, monkeypatch):
    """A gateway reconciling a sandbox whose process exited 0. Its cleanup reads no
    diagnostics, spend or usage from the sandbox before deleting it."""
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(gateway, "inspect", lambda attempt: {"exit_code": 0})
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *args: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *args: None,
    )
    return gateway


@pytest.mark.django_db
def test_a_reviewed_build_archive_over_its_read_limit_fails_the_build_and_ends_it(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="reviewed-build-over-limit"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sandbox-1"
    ).attempt
    # Built from an accepted source review: the exited guest's workspace is published.
    job.refresh_from_db()
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        payload={
            **job.payload,
            "metadata": {
                **(job.payload.get("metadata") or {}),
                "build_source_selection": {"document_ids": [str(uuid.uuid4())]},
            },
        }
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.AUTHORING_ARCHIVE_MAX_BYTES", 1024
    )
    client = _Daytona()
    streamed, closed = [], []

    def download_file_stream(path, timeout=None):
        streamed.append(path)
        try:
            yield b"\0" * 1024
            yield b"\0"
            pytest.fail("read past the archive limit")
        finally:
            closed.append(path)

    client.sandbox.fs.download_file_stream = download_file_stream

    settled = _exited_gateway(client, monkeypatch).reconcile_completed(attempt)

    # The read stops at the limit and the build fails as an archive too large to
    # publish, which no retry changes; its sandbox is deleted.
    assert streamed == closed == ["/tmp/reviewed-build.tar.gz"]
    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == "archive_too_large"
    assert settled.terminal_at is not None
    attempt.refresh_from_db()
    assert attempt.terminal_stage == "failed"
    assert attempt.terminal_failure["code"] == "archive_too_large"
    assert attempt.cleanup_verified_at is not None
    assert client.lifecycle == ["delete"]


def test_a_packed_archive_read_that_fails_otherwise_is_raised():
    from simulate.services.hosted_harness_gateway import _read_packed_archive

    def download_file_stream(path, timeout=None):
        yield b"\0"
        raise SandboxProviderError("stream reset")

    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=download_file_stream)
    )

    # Only an archive over its limit is read as none; a failed read is tried again.
    with pytest.raises(SandboxProviderError, match="stream reset"):
        _read_packed_archive(
            SimpleNamespace(id="attempt-1"), sandbox, "/tmp/design.tar.gz", 1024
        )


def test_authoring_launch_uses_requested_resources(monkeypatch):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job = SimpleNamespace(id="job-1", payload=payload)
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._mark_stage", lambda *_: None
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda *_: (b"source", None),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._provider_import_authoring_material",
        lambda *_: ({}, ""),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {},
    )

    def capture_launch(spec, **_kwargs):
        assert (spec.cpu_units, spec.memory_mb, spec.disk_gb) == (2, 4096, 10)
        assert {"pypi.org", "files.pythonhosted.org"} <= set(spec.allowed_domains)
        raise RuntimeError("stop after resource admission")

    client.create = capture_launch
    with pytest.raises(RuntimeError, match="stop after resource admission"):
        gateway.author(job)


def test_authoring_launch_clamps_legacy_8cpu_resources_to_e2b_template(
    settings, monkeypatch
):
    from simulate.services.hosted_sandbox.e2b import E2BSandboxRuntimeProvider

    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["runtime"].update(cpu_units=8, memory_mb=16384, disk_gb=20)
    job = SimpleNamespace(id="job-legacy-8cpu", payload=payload)
    client = _Daytona()
    client.name = "e2b"
    client.max_egress_domains = None
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._mark_stage", lambda *_: None
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda *_: (b"source", None),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._provider_import_authoring_material",
        lambda *_: ({}, ""),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {},
    )

    def capture_launch(spec, **_kwargs):
        assert (spec.cpu_units, spec.memory_mb, spec.disk_gb) == (4, 8192, 10)
        E2BSandboxRuntimeProvider.validate_requested_resources(
            spec.cpu_units, spec.memory_mb, spec.disk_gb
        )
        raise RuntimeError("stop after resource admission")

    client.create = capture_launch
    with pytest.raises(RuntimeError, match="stop after resource admission"):
        gateway.author(job)


class _FailingDaytonaCreate(_Daytona):
    def create(self, params, **kwargs):
        self.params = params
        raise TimeoutError("sandbox create timed out")


class _ForbiddenDaytonaCreate(_Daytona):
    def create(self, params, **kwargs):
        self.params = params
        error = RuntimeError(
            "Failed to create sandbox: Organization is suspended: Depleted credits"
        )
        error.status_code = 403
        raise error


def test_offline_delivery_replays_durable_guest_spool(monkeypatch):
    artifact = b"result body"
    digest = __import__("hashlib").sha256(artifact).hexdigest()
    files = {
        f"outbound-spool/artifacts/{digest}.bin": artifact,
        f"outbound-spool/artifacts/{digest}.json": json.dumps(
            {
                "digest": digest,
                "kind": "result",
                "size": len(artifact),
                "content_type": "application/json",
                "scenario_key": "one",
            }
        ).encode(),
        "outbound-spool/events.spool.jsonl": (
            b'{"sequence":1,"type":"terminal","stage":"completed"}\n'
        ),
        "outbound-spool/receipts/receipt.json": b'{"digest":"receipt","scenario_key":"one"}',
        "outbound-spool/manifest.json": b'{"digest":"manifest"}',
    }
    archive_body = io.BytesIO()
    with tarfile.open(fileobj=archive_body, mode="w:gz") as archive:
        for name, body in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(body)
            archive.addfile(member, io.BytesIO(body))

    sandbox = _Sandbox()
    sandbox.fs.download_file_stream = lambda path, timeout=None: (
        archive_body.getvalue()[offset : offset + 64]
        for offset in range(0, len(archive_body.getvalue()), 64)
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=lambda *args, **kwargs: sandbox)
    attempt = SimpleNamespace(
        id="attempt-1",
        provider_ref="sandbox-1",
        job=SimpleNamespace(max_artifact_bytes=1024 * 1024),
    )
    replayed = []
    recovered_receipt_options = []

    def artifact_ingest(*args, **kwargs):
        replayed.append(("artifact", kwargs["stream"].read()))

    def receipt_ingest(*args, **kwargs):
        replayed.append(("receipt", args[1]))
        recovered_receipt_options.append(kwargs)

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_artifact",
        artifact_ingest,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_event_batch",
        lambda *args, **kwargs: replayed.append(("events", args[1])),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_result_receipt",
        receipt_ingest,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_manifest",
        lambda *args, **kwargs: replayed.append(("manifest", args[1])),
    )

    assert gateway._recover_offline_delivery(attempt) is True
    assert recovered_receipt_options[0]["recovered_artifact_ids"] == [digest]
    assert recovered_receipt_options[0]["digest_body"] == {
        "digest": "receipt",
        "scenario_key": "one",
    }
    assert [kind for kind, _ in replayed] == [
        "artifact",
        "events",
        "receipt",
        "manifest",
    ]
    assert replayed[0][1] == artifact


@pytest.mark.parametrize("overflow", ["compressed", "expanded"])
def test_offline_delivery_rejects_oversized_spool_before_replay(monkeypatch, overflow):
    max_bytes = 16 * 1024 * 1024
    closed = []

    def chunks(path, timeout=None):
        try:
            if overflow == "compressed":
                # A gzip header then empty stored blocks: it inflates to nothing, so only
                # the download cap can stop it.
                yield b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"
                chunk = b"\x00\x00\x00\xff\xff" * 13107
                for _ in range(max_bytes // len(chunk) + 1):
                    yield chunk
            else:
                body = io.BytesIO()
                with tarfile.open(fileobj=body, mode="w:gz") as archive:
                    member = tarfile.TarInfo("outbound-spool/artifacts/large.bin")
                    member.size = max_bytes + 1
                    archive.addfile(member, io.BytesIO(b"\0" * member.size))
                yield body.getvalue()
        finally:
            closed.append(True)

    sandbox = _Sandbox()
    sandbox.fs.download_file_stream = chunks
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=lambda *args, **kwargs: sandbox)
    attempt = SimpleNamespace(
        provider_ref="sandbox-1", job=SimpleNamespace(max_artifact_bytes=0)
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_artifact",
        lambda *args, **kwargs: pytest.fail("oversized spool must not be replayed"),
    )

    with pytest.raises(HostedHarnessError) as error:
        gateway._recover_offline_delivery(attempt)
    assert error.value.code == "offline_delivery_too_large"
    assert closed == [True]


class _CountingFile:
    def __init__(self, file, read, written):
        self._file, self._read, self._written = file, read, written

    def read(self, *args):
        data = self._file.read(*args)
        self._read.append(len(data))
        return data

    def write(self, data):
        self._written.append(len(data))
        return self._file.write(data)

    def __getattr__(self, name):
        return getattr(self._file, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self._file.close()


def _offline_recovery(monkeypatch, archive, *, max_artifact_bytes):
    """Gateway whose sandbox serves ``archive``, plus the bytes read from and written to its temp files."""
    read, written = [], []
    temporary_file = tempfile.TemporaryFile
    monkeypatch.setattr(
        tempfile,
        "TemporaryFile",
        lambda *args, **kwargs: _CountingFile(
            temporary_file(*args, **kwargs), read, written
        ),
    )
    sandbox = _Sandbox()
    sandbox.fs.download_file_stream = lambda path, timeout=None: iter([archive])
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=lambda *args, **kwargs: sandbox)
    attempt = SimpleNamespace(
        id="attempt-1",
        provider_ref="sandbox-1",
        job=SimpleNamespace(max_artifact_bytes=max_artifact_bytes),
    )
    return gateway, attempt, read, written


def test_offline_delivery_reads_the_spool_once_in_any_archive_order(monkeypatch):
    # `tar -czf` stores members in directory order, but replay reads them sorted by name.
    # Store them in reverse so every replay step would seek backwards through a gzip stream.
    bodies = {}
    for _ in range(40):
        body = os.urandom(32 * 1024)
        bodies[hashlib.sha256(body).hexdigest()] = body
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for digest in sorted(bodies, reverse=True):
            metadata = json.dumps(
                {
                    "digest": digest,
                    "kind": "recording",
                    "size": len(bodies[digest]),
                    "content_type": "audio/wav",
                    "scenario_key": "one",
                }
            ).encode()
            for name, data in (
                (f"outbound-spool/artifacts/{digest}.json", metadata),
                (f"outbound-spool/artifacts/{digest}.bin", bodies[digest]),
            ):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        manifest = tarfile.TarInfo("outbound-spool/manifest.json")
        manifest.size = 2
        archive.addfile(manifest, io.BytesIO(b"{}"))
    gateway, attempt, read, _ = _offline_recovery(
        monkeypatch, gzip.compress(raw.getvalue()), max_artifact_bytes=16 * 1024 * 1024
    )
    replayed = {}
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_artifact",
        lambda *args, **kwargs: replayed.update(
            {kwargs["digest"]: kwargs["stream"].read()}
        ),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_manifest",
        lambda *args, **kwargs: None,
    )

    assert gateway._recover_offline_delivery(attempt) is True
    assert replayed == bodies
    # Every artifact is read once from the inflated tar. Re-inflating the gzip stream on
    # each backward seek reads the spool roughly once per artifact instead.
    assert sum(len(body) for body in bodies.values()) <= sum(read)
    assert sum(read) <= 2 * len(raw.getvalue())


def test_offline_delivery_stops_inflating_a_spool_bomb_at_the_budget(monkeypatch):
    class Zeros(io.RawIOBase):
        def __init__(self, size):
            self.left = size

        def readinto(self, buffer):
            size = min(len(buffer), self.left)
            buffer[:size] = bytes(size)
            self.left -= size
            return size

    bomb = io.BytesIO()
    with tarfile.open(fileobj=bomb, mode="w:gz") as archive:
        member = tarfile.TarInfo("outbound-spool/artifacts/bomb.bin")
        # 16x the cap of a zero budget, about 256 KiB once gzipped.
        member.size = 256 * 1024 * 1024
        archive.addfile(member, Zeros(member.size))
    gateway, attempt, _, written = _offline_recovery(
        monkeypatch, bomb.getvalue(), max_artifact_bytes=0
    )
    max_bytes = 16 * 1024 * 1024

    tracemalloc.start()
    try:
        with pytest.raises(HostedHarnessError) as error:
            gateway._recover_offline_delivery(attempt)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert error.value.code == "offline_delivery_too_large"
    assert sum(written) <= max_bytes + 1024 * 1024
    assert peak < 8 * 1024 * 1024


def test_offline_delivery_rejects_a_sparse_member_larger_than_the_budget(monkeypatch):
    # A pax GNU-sparse header lets a 10 KiB tar claim a member larger than the budget, so
    # only the header-size cap, not the inflation cap, stops replay from reading it.
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        member = tarfile.TarInfo("outbound-spool/events.spool.jsonl")
        member.pax_headers = {
            "GNU.sparse.map": "0,0",
            "GNU.sparse.numblocks": "1",
            "GNU.sparse.realsize": str(16 * 1024 * 1024 + 1),
        }
        archive.addfile(member, io.BytesIO(b""))
    gateway, attempt, _, _ = _offline_recovery(
        monkeypatch, gzip.compress(raw.getvalue()), max_artifact_bytes=0
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_event_batch",
        lambda *args, **kwargs: pytest.fail("a sparse member must not be replayed"),
    )

    with pytest.raises(HostedHarnessError) as error:
        gateway._recover_offline_delivery(attempt)
    assert error.value.code == "offline_delivery_too_large"


@pytest.mark.parametrize("damage", ["truncated", "trailing", "second_member"])
def test_offline_delivery_rejects_a_damaged_gzip_stream_before_replay(
    monkeypatch, damage
):
    metadata = {
        "digest": "one",
        "kind": "recording",
        "size": 1,
        "content_type": "audio/wav",
        "scenario_key": "one",
    }
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name, data in (
            ("outbound-spool/artifacts/one.json", json.dumps(metadata).encode()),
            ("outbound-spool/artifacts/one.bin", b"x"),
            ("outbound-spool/manifest.json", b"{}"),
        ):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    tar = raw.getvalue()
    manifest_at = (
        tarfile.open(fileobj=io.BytesIO(tar))
        .getmember("outbound-spool/manifest.json")
        .offset
    )
    # Every case below inflates its first part to a tar that parses cleanly and holds a
    # replayable artifact, so only the stream check stands between it and a partial replay.
    if damage == "truncated":
        compressor = zlib.compressobj(wbits=zlib.MAX_WBITS | 16)
        body = compressor.compress(tar[:manifest_at]) + compressor.flush(
            zlib.Z_FULL_FLUSH
        )
        expected = EOFError
    elif damage == "trailing":
        body, expected = gzip.compress(tar) + b"\1", ValueError
    else:
        body = gzip.compress(tar[:manifest_at]) + gzip.compress(tar[manifest_at:])
        expected = ValueError
    gateway, attempt, _, _ = _offline_recovery(monkeypatch, body, max_artifact_bytes=0)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_artifact",
        lambda *args, **kwargs: pytest.fail("a damaged spool must not be replayed"),
    )

    with pytest.raises(expected):
        gateway._recover_offline_delivery(attempt)


@pytest.mark.django_db
def test_offline_spool_replay_accepts_manifest_with_already_acked_artifacts_omitted(
    organization,
):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="offline-spool-acked-omitted",
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    attempt = capability.attempt
    attempt.terminal_event_received = True
    attempt.terminal_stage = "completed"
    attempt.save(
        update_fields=["terminal_event_received", "terminal_stage", "updated_at"]
    )

    entries = []
    for kind, content_type, body in (
        ("build", "application/json", b'{"build":true}'),
        ("result", "application/json", b'{"result":true}'),
        ("log", "text/plain", b"done\n"),
        ("recording", "audio/wav", b"RIFF0000WAVE"),
    ):
        digest = hashlib.sha256(body).hexdigest()
        HostedHarnessArtifact.no_workspace_objects.create(
            job=job,
            sha256=digest,
            kind=kind,
            size=len(body),
            content_type=content_type,
            object_key=f"harness/{job.id}/artifacts/{digest}",
            scenario_key="one" if kind == "recording" else None,
        )
        entries.append(
            {
                "artifact_id": f"sha256:{digest}",
                "kind": kind,
                "size": len(body),
                "content_type": content_type,
            }
        )

    manifest = {
        "schema_version": "futureagi.harness-manifest.v1",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "entries": entries,
        "complete": True,
    }
    manifest["digest"] = canonical_digest(manifest)
    manifest_bytes = json.dumps(manifest).encode("utf-8")

    # ALK removes spool .json/.bin mirrors once the platform acks an upload, while
    # manifest.json still lists every acked artifact for the attempt.
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        member = tarfile.TarInfo("outbound-spool/manifest.json")
        member.size = len(manifest_bytes)
        archive.addfile(member, io.BytesIO(manifest_bytes))
    raw.seek(0)

    gateway = object.__new__(HostedHarnessGateway)
    with tarfile.open(fileobj=raw, mode="r:") as archive:
        replayed = gateway._replay_offline_spool(
            attempt, archive, max_bytes=16 * 1024 * 1024
        )

    assert replayed is True
    attempt.refresh_from_db()
    assert attempt.manifest_acked is True
    assert HostedHarnessManifest.no_workspace_objects.filter(
        attempt=attempt, digest=manifest["digest"]
    ).exists()


@pytest.mark.parametrize(
    ("probe", "pending"),
    [
        (SimpleNamespace(exit_code=1, result="futureagi-path-absent\n"), True),
        (SimpleNamespace(exit_code=0, result=""), False),
        (SimpleNamespace(exit_code=1), False),
        (
            SimpleNamespace(exit_code=1, result="futureagi-path-absent", stdout=""),
            False,
        ),
        (SimpleNamespace(exit_code=1, result="warning: futureagi-path-absent"), False),
    ],
    ids=["absent", "already-served", "unknown", "stderr-only", "not-the-probe-line"],
)
def test_offline_control_processes_scenario_registration(monkeypatch, probe, pending):
    request_path = "/work/outbound-spool/control/one.request.json"
    response_path = "/work/outbound-spool/control/one.response.json"
    request = {
        "job_id": "job-1",
        "attempt_id": "attempt-1",
        "attempt_number": 1,
        "payload": {"operation": "provision", "personas": [{"scenario_key": "a"}]},
    }
    uploads = {}
    reads = []
    probes = []

    def list_or_probe(command, **kwargs):
        if command.startswith("find "):
            return SimpleNamespace(exit_code=0, result=request_path)
        probes.append(command)
        return probe

    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=reading_exec({request_path: request}, list_or_probe, reads=reads)
        ),
        fs=SimpleNamespace(upload_file=lambda body, path: uploads.update({path: body})),
    )
    attempt = SimpleNamespace(id="attempt-1", job_id="job-1", attempt_number=1)
    monkeypatch.setattr(
        HostedHarnessJob.no_workspace_objects,
        "get",
        lambda id: SimpleNamespace(id=id),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness.provision_scenarios",
        lambda actual_attempt, payload: {
            "result": {
                "run_test_id": "run-test-1",
                "scenarios": [{"scenario_key": "a", "scenario_id": "scenario-1"}],
            }
        },
    )

    HostedHarnessGateway._sync_offline_control(attempt, sandbox)

    [command] = probes
    assert command.startswith(f"test -f {response_path} || ")
    if not pending:
        assert reads == []
        assert uploads == {}
        return
    assert [(read.kind, read.path) for read in reads] == [("head", request_path)]
    assert json.loads(uploads[response_path]) == {
        "result": {
            "run_test_id": "run-test-1",
            "scenarios": [{"scenario_key": "a", "scenario_id": "scenario-1"}],
        }
    }


@pytest.mark.django_db
def test_daytona_launch_failure_enters_durable_retry_wait(organization):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-timeout-retry"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _FailingDaytonaCreate()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""

    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    attempt.refresh_from_db()
    job.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.cleanup_verified_at is not None
    assert attempt.terminal_failure["code"] == "sandbox_launch_failed"
    assert attempt.terminal_failure["details"]["exception_type"] == "TimeoutError"
    assert job.state == HostedHarnessJob.State.RETRY_WAIT

    # The Temporal workflow polls the attempt returned by launch once to discover whether it
    # should relaunch.  A pre-create failure has no provider_ref, so reconciliation must return
    # the durable retry state without attempting a lookup for an empty sandbox id or overwriting
    # the original failure as ``sandbox_disappeared``.
    reconciled = gateway.reconcile_completed(attempt)
    attempt.refresh_from_db()
    assert reconciled.state == HostedHarnessJob.State.RETRY_WAIT
    assert attempt.terminal_failure["code"] == "sandbox_launch_failed"


def _counting_client(client):
    """The client, with every create it is asked for recorded in ``client.created``."""
    client.created = []
    create = client.create

    def counted(params, **kwargs):
        client.created.append(params)
        return create(params, **kwargs)

    client.create = counted
    return client


@pytest.mark.django_db
@pytest.mark.parametrize("create_fails", [False, True])
def test_stop_during_source_acquisition_creates_no_sandbox(
    organization, monkeypatch, settings, create_fails
):
    settings.ALK_HOSTED_BUILDER_SESSION = False
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="stop-launch")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _counting_client(
        _FailingDaytonaCreate() if create_fails else _Daytona()
    )

    def acquire(_acquirer, launching):
        request_cancellation(launching, "user_canceled")
        return b"source", launching.payload["source"]["commit_sha"]

    monkeypatch.setattr(HostedSourceAcquirer, "acquire", acquire)
    with pytest.raises(NothingToLaunch):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    # Nothing was provisioned or registered for the stopped job.
    assert gateway.client.created == []
    assert job.attempts.count() == 0
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CLEANING_UP

    ended = gateway.cancel(job, reason="user_canceled", await_seal=True)
    assert ended.state == HostedHarnessJob.State.CANCELED
    assert gateway.client.created == []
    assert gateway.client.deleted is False
    assert job.attempts.count() == 0


@pytest.mark.django_db
def test_stop_during_retry_wait_does_not_relaunch(organization, monkeypatch):
    attempt = _delivered_run(organization, "stop-retry-wait", receipts=0)
    job = attempt.job
    attempt.terminal_stage = "failed"
    attempt.save(update_fields=["terminal_stage"])
    cleaned = record_cleanup(
        attempt.id,
        provider_ref=attempt.provider_ref,
        verified_absent=True,
        retry_pending=True,
    )
    assert cleaned.state == HostedHarnessJob.State.RETRY_WAIT
    request_cancellation(job, "user_canceled")

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _counting_client(_Daytona())
    acquired = []
    monkeypatch.setattr(
        HostedSourceAcquirer,
        "acquire",
        lambda *args: acquired.append(args) or (b"source", ""),
    )
    with pytest.raises(NothingToLaunch):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert acquired == []
    assert gateway.client.created == []
    assert job.attempts.count() == 1
    ended = gateway.cancel(job, reason="user_canceled")
    assert ended.state == HostedHarnessJob.State.CANCELED
    assert job.attempts.count() == 1


@pytest.mark.django_db
def test_canceled_job_without_an_attempt_registers_none(organization):
    # The fallback cancel settled a job that never got an attempt; a launch still in
    # flight must not register one over it.
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="canceled-bare"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    ended = gateway.cancel(job, reason="user_canceled")
    assert ended.state == HostedHarnessJob.State.CANCELED
    terminal_at = HostedHarnessJob.no_workspace_objects.get(id=job.id).terminal_at

    with pytest.raises(NothingToLaunch):
        register_attempt(
            job.id,
            endpoint_base_url="https://platform.example.com",
            resume_launched=True,
        )

    job.refresh_from_db()
    assert job.attempts.count() == 0
    assert job.state == HostedHarnessJob.State.CANCELED
    assert job.terminal_at == terminal_at


@pytest.mark.django_db
@pytest.mark.parametrize("hang_up_fails", [False, True])
def test_a_failed_hang_up_on_a_stop_without_a_sandbox_is_a_failed_cleanup(
    organization, monkeypatch, hang_up_fails
):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="stop-phone")
    # A phone run against an agent's own endpoint: no sandbox, only a call to end.
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        payload={
            **job.payload,
            "source": {
                "kind": "remote",
                "endpoint": "https://agent.example.com",
                "visibility": "public",
            },
            "agent": {
                "connector": "phone",
                "config": {"phone_number": "+15550100"},
                "secret_refs": {},
            },
        }
    )

    def hang_up(_job):
        if hang_up_fails:
            raise RuntimeError("LiveKit temporarily unavailable")

    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", hang_up
    )
    gateway = object.__new__(HostedHarnessGateway)

    ended = gateway.cancel(job, reason="user_canceled")

    # The run ends either way; only a hang-up that went through confirms the call.
    assert ended.state == HostedHarnessJob.State.CANCELED
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CANCELED
    assert job.cancel_confirmed_by == (
        HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED
        if hang_up_fails
        else HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_ENDED
    )


@pytest.mark.django_db
@pytest.mark.parametrize("stopped", [False, True])
def test_begin_scenarios_does_not_write_running_over_a_stop(organization, stopped):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="stop-begin")
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sandbox-1"
    ).attempt
    provisioned = provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Stopped run",
            "personas": [
                {"scenario_key": "scenario-1", "name": "one", "description": "one"},
            ],
        },
    )
    if stopped:
        request_cancellation(job, "user_canceled")
    attempt.job.refresh_from_db()

    begin_scenarios(
        attempt,
        {
            "operation": "begin",
            "run_test_id": provisioned["result"]["run_test_id"],
            "scenario_keys": ["scenario-1"],
        },
    )

    job.refresh_from_db()
    # The execution is linked either way; a stopped job stays cleaning up.
    assert job.test_execution_id is not None
    assert job.state == (
        HostedHarnessJob.State.CLEANING_UP
        if stopped
        else HostedHarnessJob.State.RUNNING
    )


@pytest.mark.django_db
def test_stop_while_the_sandbox_is_created_keeps_the_stop(
    organization, monkeypatch, settings
):
    settings.ALK_HOSTED_BUILDER_SESSION = False
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="stop-in-create"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client

    def create_then_stop(params, **kwargs):
        request_cancellation(job, "user_canceled")
        return client.sandbox

    client.create = create_then_stop
    monkeypatch.setattr(HostedSourceAcquirer, "acquire", lambda *args: (b"source", ""))
    attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    attempt.refresh_from_db()
    job.refresh_from_db()
    # The sandbox is on record and removed; the job is not reopened or started.
    assert attempt.provider_ref == client.sandbox.id
    assert attempt.state != HostedHarnessAttempt.State.RUNNING
    assert client.deleted is True
    assert job.state == HostedHarnessJob.State.CLEANING_UP

    ended = gateway.cancel(job, reason="user_canceled")
    assert ended.state == HostedHarnessJob.State.CANCELED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stop_at", [None, "uploads", "prepare", "claim"])
def test_a_stop_during_the_uploads_never_starts_the_guest(
    organization, monkeypatch, stop_at
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key=f"stop-in-uploads-{stop_at}"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    sandbox = client.sandbox
    stops = []

    def stop(point):
        if point == stop_at and not stops:
            stops.append(point)
            request_cancellation(job, "user_canceled")

    # The Stop lands after the sandbox is recorded: during the source upload (before
    # the guest's token is issued), or while the uploads are unpacked (after it).
    def upload_file(content, path):
        if path == "/work/source.tar.gz":
            stop("uploads")
        _Filesystem.upload_file(sandbox.fs, content, path)

    def exec_command(command, **kwargs):
        if "tar -xzf /work/source.tar.gz" in command:
            stop("prepare")
        return _Process.exec(sandbox.process, command, **kwargs)

    if stop_at == "claim":
        from concurrent.futures import ThreadPoolExecutor

        from django.db import connections

        from simulate.services.hosted_harness import claim_dispatch

        def revoke():
            try:
                request_cancellation(job, "rl_key_revoked")
            finally:
                connections.close_all()

        def claim_after_stop(*args, **kwargs):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(revoke).result(timeout=10)
            stops.append("claim")
            return claim_dispatch(*args, **kwargs)

        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.claim_dispatch", claim_after_stop
        )
    monkeypatch.setattr(sandbox.fs, "upload_file", upload_file)
    monkeypatch.setattr(sandbox.process, "exec", exec_command)
    asked = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._ask_harness_to_build",
        lambda *args, **kwargs: asked.append(args),
    )
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    attempt.refresh_from_db()
    job.refresh_from_db()
    if stop_at is None:
        # Without a Stop the same launch starts the guest and asks for the build.
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert len(asked) == 1
        return
    assert stops == [stop_at]
    # The sandbox is on record and removed; no guest started and no build was asked.
    assert attempt.provider_ref == sandbox.id
    assert attempt.state == HostedHarnessAttempt.State.PROVISIONING
    assert attempt.terminal_failure is None
    assert not hasattr(sandbox.process, "session_request")
    assert asked == []
    assert client.deleted is True
    assert job.state == HostedHarnessJob.State.CLEANING_UP
    capability_uploaded = "/run/futureagi/capabilities.json" in sandbox.fs.uploads
    assert capability_uploaded == (stop_at in {"prepare", "claim"})

    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    ended = gateway.cancel(job, reason="user_canceled")
    assert ended.state == HostedHarnessJob.State.CANCELED


@pytest.mark.django_db
def test_stop_during_teardown_of_a_completed_attempt_keeps_it_completed(
    organization, monkeypatch
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="stop-completed")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    # An adaptation is completed by its guest's own ending: without one, a completed
    # build with no saved scenarios would end FAILED and prove nothing here.
    job.refresh_from_db()
    metadata = {**(job.payload.get("metadata") or {}), "adaptation": {"mode": "run"}}
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        payload={**job.payload, "metadata": metadata}
    )
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        terminal_event_received=True, terminal_stage="completed"
    )

    gateway.cancel(job, reason="user_canceled")

    attempt.refresh_from_db()
    job.refresh_from_db()
    assert gateway.client.deleted is True
    assert job.cancel_requested_at is not None
    assert attempt.terminal_stage == "completed"
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.current_stage == "completed"


@pytest.mark.django_db
def test_daytona_permanent_provider_rejection_fails_without_retry(organization):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-provider-rejection"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _ForbiddenDaytonaCreate()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""

    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    attempt.refresh_from_db()
    job.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.cleanup_verified_at is not None
    assert attempt.terminal_failure["details"] == {
        "provider": "daytona",
        "exception_type": "RuntimeError",
        "provider_status_code": 403,
        "provider_reason": "organization_suspended_depleted_credits",
    }
    assert job.state == HostedHarnessJob.State.FAILED
    assert job.attempts.count() == 1


_ENTRYPOINTS = (
    "python -m fi.alk.harness.hosted_authoring_entrypoint ",
    "python -m fi.alk.harness.hosted_entrypoint ",
)


def assert_only_the_entrypoints_are_harness_steps(steps):
    """In every chain the steps that start an agent-learning-kit entrypoint, and no others, are
    harness steps, and the run's entrypoint is the last one: without the grant it would run every
    customer process as one fixed user, without a word."""
    assert steps[-1].harness
    assert steps[-1].command.startswith("python -m fi.alk.harness.hosted_entrypoint ")
    for step in steps:
        assert step.harness == any(entry in step.command for entry in _ENTRYPOINTS), (
            step.command
        )


@pytest.mark.django_db
@pytest.mark.parametrize("unrestricted", [False, True])
def test_daytona_launch_uploads_contract_files_and_starts_one_session(
    organization, settings, monkeypatch, unrestricted
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="launch-gateway")
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = unrestricted
    simulator_values = {
        "ALK_HARNESS": "vertex-gemini",
        "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": "harness-virtual-key",
        "SIMULATOR_STT_PROVIDER": "deepgram",
        "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS": "3600",
    }
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: simulator_values,
    )

    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert attempt.provider_ref == "sandbox-1"
    exports = client.sandbox.process.session_request.env
    assert exports["ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS"] == "3600"
    assert (
        client.params.cpu_units,
        client.params.memory_mb,
        client.params.disk_gb,
    ) == (
        6,
        12_288,
        20,
    )
    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert dispatched["runtime"]["cpu_units"] == client.params.cpu_units
    assert dispatched["runtime"]["memory_mb"] == client.params.memory_mb
    assert set(client.sandbox.fs.uploads) >= {
        "/work/source.tar.gz",
        "/work/job.json",
        "/run/futureagi/secrets.json",
        _SIMULATOR_SECRETS_PATH,
        "/run/futureagi/capabilities.json",
        "/run/futureagi/entrypoint-command-id",
    }
    assert "/run/futureagi/simulator-vertex-sa.json" not in client.sandbox.fs.uploads
    assert client.sandbox.process.sessions == ["alk-harness"]
    assert json.loads(client.sandbox.fs.uploads["/run/futureagi/secrets.json"]) == {}
    uploaded_simulator = json.loads(client.sandbox.fs.uploads[_SIMULATOR_SECRETS_PATH])
    assert uploaded_simulator["AGENTCC_API_KEY"] != "harness-virtual-key"
    assert uploaded_simulator["AGENTCC_API_KEY"].startswith("sk-ephemeral-")
    assert (
        uploaded_simulator["ALK_CLAUDE_GATEWAY_API_KEY"]
        == uploaded_simulator["AGENTCC_API_KEY"]
    )
    assert {
        k: v
        for k, v in uploaded_simulator.items()
        if k
        not in {
            "AGENTCC_API_KEY",
            "ALK_CLAUDE_GATEWAY_API_KEY",
            "ALK_SIMULATOR_FUNDING",
        }
    } == {k: v for k, v in simulator_values.items() if k != "AGENTCC_API_KEY"}
    assert b"harness-virtual-key" not in (
        client.sandbox.process.session_request.command.encode()
    )
    assert "--await-harness" in client.sandbox.process.session_request.command
    # Only the two agent-learning-kit entrypoints may run each customer process as its own user:
    # the bundle author between them holds no such means.
    request = client.sandbox.process.session_request
    assert_only_the_entrypoints_are_harness_steps(request.steps)
    harness = [step.command for step in request.steps if step.harness]
    assert len(harness) == 2
    assert harness[0].startswith("if [ ! -f /work/authoring/contract.json ]; then ")
    assert "python -m fi.alk.harness.hosted_authoring_entrypoint " in harness[0]
    assert harness[1].startswith("python -m fi.alk.harness.hosted_entrypoint ")
    assert [step for step in request.steps if "bundle_author_v2" in step.command] == [
        step for step in request.steps if not step.harness
    ]
    assert (
        client.sandbox.process.session_request.env["ALK_HARNESS_MODEL"]
        == "gemini-3.7-flash"
    )
    assert job.conversation.messages.get().content.startswith(
        "Build the test environment"
    )
    assert "; fi &&" in client.sandbox.process.session_request.command
    # Authoring and call execution are distinct bounded phases. The sandbox must survive the
    # former rather than using only the 10-minute call-runtime budget plus two minutes.
    assert client.params.ttl_seconds == 7200
    prepare_command = client.sandbox.process.exec_calls[0]
    assert not prepare_command.startswith("mkdir -p /work/authoring")
    assert (
        "if [ -f /work/authoring.tar.gz ]; then mkdir -p /work/authoring"
        in prepare_command
    )
    assert client.params.unrestricted_egress is unrestricted
    assert set(client.params.allowed_domains) == {
        "agent.example.com",
        "*.vapi.ai",
        "gateway.example.test",
        "ingest.example.com",
        "platform.example.com",
    }
    # Controlled egress: the harness points the agent at a proxy that refuses every host outside this list.
    # Unrestricted egress explicitly writes None so ALK does not fall back to security.allowed_egress_domains.
    assert "egress_allowed_hosts" in dispatched["metadata"]
    allowed = dispatched["metadata"]["egress_allowed_hosts"]
    assert allowed == (None if unrestricted else sorted(client.params.allowed_domains))
    assert "egress_allowed_hosts" not in (job.payload.get("metadata") or {})


@pytest.mark.django_db
@pytest.mark.parametrize("unrestricted", [False, True])
def test_a_browser_environment_s_launch_hands_the_kit_its_sites(
    organization, settings, monkeypatch, unrestricted
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["browser"] = {"allowed_sites": ["shop.example.com", "docs.example.org"]}
    job, _ = create_hosted_job(organization, payload, idempotency_key="launch-browser")
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = unrestricted
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    # The kit holds its browser to these sites, whether or not the sandbox's egress is enforced.
    assert dispatched["metadata"]["browser_allowed_sites"] == [
        "docs.example.org",
        "shop.example.com",
    ]
    if unrestricted:
        assert client.params.unrestricted_egress is True
    else:
        assert {"shop.example.com", "docs.example.org"} <= set(
            client.params.allowed_domains
        )
        assert {"shop.example.com", "docs.example.org"} <= set(
            dispatched["metadata"]["egress_allowed_hosts"]
        )


@pytest.mark.django_db
@pytest.mark.parametrize("simulation_only", [False, True])
@pytest.mark.parametrize(
    "source, reaches",
    [
        ({"kind": "archive", "archive_artifact_id": "a", "visibility": "public"}, True),
        (
            {
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "visibility": "public",
            },
            True,
        ),
        (
            {
                "kind": "remote",
                "endpoint": "https://agent.example.com",
                "visibility": "public",
            },
            False,
        ),
    ],
)
def test_a_code_agents_build_reaches_the_package_indexes_it_installs_from(
    organization, settings, monkeypatch, source, reaches, simulation_only
):
    """A build of a code agent's environment installs the agent's own code to check what it
    builds, so its sandbox reaches PyPI and GitHub: without them the agent's `pip install` fails
    when the sandbox drops the connection. A simulation-only code run installs the agent's
    packages when it starts, so it reaches the package indexes but not GitHub. Remote runs
    reach neither."""
    payload = _payload()
    payload["source"] = source
    payload["metadata"] = {
        **payload.get("metadata", {}),
        "simulation_only": simulation_only,
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key=f"build-egress-{source['kind']}"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(f"{_GATEWAY}._platform_simulator_material", dict)
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    reached = {"pypi.org", "files.pythonhosted.org", "github.com"} & set(
        client.params.allowed_domains
    )
    if not reaches:
        expected = set()
    elif simulation_only:
        expected = {"pypi.org", "files.pythonhosted.org"}
    else:
        expected = {"pypi.org", "files.pythonhosted.org", "github.com"}
    assert reached == expected


@pytest.mark.django_db
def test_a_fresh_build_runs_the_staged_pipeline_when_the_builder_session_is_off(
    organization, settings, monkeypatch
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-gateway-staged"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_BUILDER_SESSION = False
    simulator_values = {
        "ALK_HARNESS": "vertex-gemini",
        "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": "harness-virtual-key",
        "DEEPGRAM_API_KEY": "platform-simulator-deepgram",
    }
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: simulator_values,
    )

    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    command = client.sandbox.process.session_request.command
    assert "--await-harness" not in command and "--adjustments" in command
    assert not job.conversation.messages.filter(
        content__startswith="Build the test environment"
    ).exists()


def _launch_and_read_job_json(
    organization, settings, *, requested_parallelism, provider_name="daytona"
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["runtime"]["parallelism"] = requested_parallelism
    payload["scenario_count"] = requested_parallelism
    payload["runtime"].update(
        cpu_units=4 if provider_name == "e2b" else 8,
        memory_mb=8192,
        disk_gb=10,
    )
    job, _ = create_hosted_job(
        organization, payload, idempotency_key=f"parallelism-{requested_parallelism}"
    )
    client = _Daytona()
    if provider_name == "e2b":
        client.name = "e2b"
        client.runtime_name = settings.ALK_E2B_TEMPLATE_REFERENCE
        client.runtime_digest = settings.ALK_E2B_TEMPLATE_BUILD_ID
        client.max_egress_domains = None
    else:
        client.runtime_digest = "sha256:good"
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:good"
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    # Platform simulator config is deployment material; these tests are about the
    # admitted parallelism the guest receives, not what the sandbox is given.
    simulator_values = {
        "ALK_HARNESS": "vertex-gemini",
        "ALK_HARNESS_MODEL": "gemini-2.5-flash",
    }
    with patch(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        return_value=simulator_values,
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    job.refresh_from_db()
    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    return job, dispatched, client


@pytest.mark.django_db
def test_daytona_launch_clamps_guest_parallelism_when_disabled(organization, settings):
    # Flag off => W>1 is denied by the shared guard. The guest must be launched at
    # the ADMITTED W=1 even though the requested value stays on job.payload so a
    # later rerun re-evaluates against the then-current flag/digest.
    settings.HARNESS_PARALLELISM_ENABLED = False
    settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["sha256:good"]
    settings.ALK_DAYTONA_DOCKERFILE = ""

    job, dispatched, _client = _launch_and_read_job_json(
        organization, settings, requested_parallelism=4
    )

    assert dispatched["runtime"]["parallelism"] == 1
    assert job.payload["runtime"]["parallelism"] == 4


@pytest.mark.django_db
def test_daytona_launch_passes_admitted_parallelism_when_enabled(
    organization, settings
):
    # Flag on and the registered digest is allowlisted => W>1 is admitted, so the
    # guest receives the requested W unchanged.
    settings.HARNESS_PARALLELISM_ENABLED = True
    settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["sha256:good"]
    settings.ALK_DAYTONA_DOCKERFILE = ""

    job, dispatched, _client = _launch_and_read_job_json(
        organization, settings, requested_parallelism=4
    )

    assert dispatched["runtime"]["parallelism"] == 4
    assert job.payload["runtime"]["parallelism"] == 4


@pytest.mark.django_db
def test_e2b_standard_resources_reach_guest_admission(organization, settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.HARNESS_PARALLELISM_ENABLED = True
    settings.HARNESS_RESOURCE_PROFILES = []
    settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-123"]
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10

    job, dispatched, _client = _launch_and_read_job_json(
        organization, settings, requested_parallelism=2, provider_name="e2b"
    )

    assert job.payload["runtime"]["parallelism"] == 2
    assert dispatched["runtime"]["parallelism"] == 2


@pytest.mark.django_db
def test_launch_sizes_the_sandbox_from_the_rebudgeted_run_limit(organization, settings):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["runtime"]["parallelism"] = 4
    payload["scenario_count"] = 40
    payload["runtime"].update(
        cpu_units=8,
        memory_mb=8192,
        disk_gb=10,
        max_duration_seconds=3600,
    )
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="rebudget-launch-ttl"
    )
    job.payload = {
        **job.payload,
        "metadata": {**(job.payload.get("metadata") or {}), "simulation_only": True},
    }
    job.save(update_fields=["payload", "updated_at"])
    client = _Daytona()
    client.runtime_digest = "sha256:good"
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:good"
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.HARNESS_PARALLELISM_ENABLED = False
    settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["sha256:good"]
    settings.ALK_DAYTONA_DOCKERFILE = ""
    settings.HARNESS_RESOURCE_PROFILES = []
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    simulator_values = {
        "ALK_HARNESS": "vertex-gemini",
        "ALK_HARNESS_MODEL": "gemini-2.5-flash",
    }
    with patch(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        return_value=simulator_values,
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert client.params.ttl_seconds == 3600 + 40 * 360 + 120
    job.refresh_from_db()
    assert job.payload["runtime"]["max_duration_seconds"] == 14400


@pytest.mark.django_db
def test_e2b_launch_clamps_legacy_oversized_stored_job(organization, settings):
    from simulate.services.hosted_sandbox.e2b import E2BSandboxRuntimeProvider

    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.HARNESS_PARALLELISM_ENABLED = True
    settings.HARNESS_RESOURCE_PROFILES = []
    settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-123"]
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["scenario_count"] = 8
    payload["runtime"].update(
        parallelism=8,
        cpu_units=8,
        memory_mb=16384,
        disk_gb=20,
    )
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="legacy-8cpu-e2b-clamp"
    )
    client = _Daytona()
    client.name = "e2b"
    client.runtime_name = settings.ALK_E2B_TEMPLATE_REFERENCE
    client.runtime_digest = settings.ALK_E2B_TEMPLATE_BUILD_ID
    client.max_egress_domains = None
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:good"
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    simulator_values = {
        "ALK_HARNESS": "vertex-gemini",
        "ALK_HARNESS_MODEL": "gemini-2.5-flash",
    }
    with patch(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        return_value=simulator_values,
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    job.refresh_from_db()
    spec = client.params
    assert (spec.cpu_units, spec.memory_mb, spec.disk_gb) == (4, 8192, 10)
    E2BSandboxRuntimeProvider.validate_requested_resources(
        spec.cpu_units, spec.memory_mb, spec.disk_gb
    )
    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert (
        dispatched["runtime"]["cpu_units"],
        dispatched["runtime"]["memory_mb"],
        dispatched["runtime"]["disk_gb"],
        dispatched["runtime"]["parallelism"],
    ) == (4, 8192, 10, 4)
    assert (
        job.payload["runtime"]["cpu_units"],
        job.payload["runtime"]["memory_mb"],
        job.payload["runtime"]["disk_gb"],
        job.payload["runtime"]["parallelism"],
    ) == (8, 16384, 20, 8)


@pytest.mark.django_db
def test_unified_provider_import_authoring_receives_one_shot_target_key(
    organization, settings, monkeypatch
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {
        "connector": "retell",
        "mode": "provider_import",
        "config": {"agent_id": "source-retell-agent"},
        "secret_refs": {"RETELL_API_KEY": {}},
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="unified-provider-import-authoring"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda _self, _job: {
            "RETELL_API_KEY": "retell-target-secret",
            "UNRELATED_AGENT_SECRET": "must-not-enter-authoring-file",
        },
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {},
    )

    gateway.launch(job, endpoint_base_url="https://platform.example.com")

    one_shot_path = "/run/futureagi/authoring-target-secrets.json"
    assert json.loads(client.sandbox.fs.uploads[one_shot_path]) == {
        "RETELL_API_KEY": "retell-target-secret"
    }
    command = client.sandbox.process.session_request.command
    assert f"--target-secrets {one_shot_path}" in command
    assert "--provider-profile-cache /work/provider-import-profile.json" in command
    assert "retell-target-secret" not in command
    assert (
        "must-not-enter-authoring-file"
        not in client.sandbox.fs.uploads[one_shot_path].decode()
    )
    assert one_shot_path in client.sandbox.process.exec_calls[0]


@pytest.mark.django_db
def test_daytona_adjustment_is_persisted_and_delivered_to_active_authoring(
    organization, settings, tmp_path
):
    payload = _payload()
    payload["scenario_count"] = 2
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="adjust-gateway")
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    dockerfile = tmp_path / "Dockerfile.hosted"
    dockerfile.write_text("FROM python:3.12-slim\n", encoding="utf-8")
    gateway.dockerfile = str(dockerfile)
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = False
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")
    job.refresh_from_db()
    attempt = HostedHarnessAttempt.no_workspace_objects.get(
        job=job, attempt_number=job.current_attempt_number
    )
    assert attempt.snapshot_name == "alk-hosted-v1"

    adjusted = gateway.adjust(
        job,
        {
            "instruction": "Create 1 more scenario covering discounts",
            "client_request_id": "browser-1",
            "scenario_delta": 1,
        },
    )

    assert adjusted.scenario_count == 3
    records = [
        json.loads(line)
        for line in client.sandbox.fs.uploads["/run/futureagi/adjustments.jsonl"]
        .decode()
        .splitlines()
    ]
    assert records[0]["target_stage"] == "scenarios"
    assert records[0]["scenario_delta"] == 1
    assert records[0]["status"] == "pending"
    assert adjusted.payload["metadata"]["adjustments"] == records
    assert adjusted.payload["scenario_count"] == 3


@pytest.mark.django_db
def test_adjustment_goes_to_the_stage_the_chat_names(organization, settings, tmp_path):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="adjust-named-stage"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    dockerfile = tmp_path / "Dockerfile.hosted"
    dockerfile.write_text("FROM python:3.12-slim\n", encoding="utf-8")
    gateway.dockerfile = str(dockerfile)
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = False
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")
    job.refresh_from_db()

    adjusted = gateway.adjust(
        job,
        {
            "instruction": "Identity needs a date of birth; update the scenario callers too",
            "client_request_id": "chat-1",
            "target_stage": "environment",
        },
    )

    assert (
        adjusted.payload["metadata"]["adjustments"][-1]["target_stage"] == "environment"
    )


@pytest.mark.django_db
def test_daytona_retry_replays_persisted_adjustments_before_authoring(
    organization, settings
):
    payload = _payload()
    payload["scenario_count"] = 2
    payload["metadata"] = {
        "adjustments": [
            {
                "adjustment_id": "adjustment-1",
                "instruction": "Create one more discount scenario",
                "target_stage": "scenarios",
                "scenario_delta": 1,
                "status": "applied",
            }
        ]
    }
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="retry-adjustment-replay"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]

    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    replayed = [
        json.loads(line)
        for line in client.sandbox.fs.uploads[_ADJUSTMENTS_PATH].decode().splitlines()
    ]
    assert replayed == payload["metadata"]["adjustments"]
    assert client.sandbox.process.session_request is not None


@pytest.mark.django_db
def test_daytona_adjustment_takes_the_scenario_count_it_is_given(
    organization, settings, tmp_path
):
    payload = _payload()
    payload["scenario_count"] = 2
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="adjust-word-number"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    dockerfile = tmp_path / "Dockerfile.hosted"
    dockerfile.write_text("FROM python:3.12-slim\n", encoding="utf-8")
    gateway.dockerfile = str(dockerfile)
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = False
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")
    job.refresh_from_db()

    adjusted = gateway.adjust(
        job,
        {
            "instruction": "Cover discounts",
            "client_request_id": "browser-word-1",
            "scenario_delta": 1,
        },
    )

    assert adjusted.scenario_count == 3
    assert adjusted.payload["scenario_count"] == 3
    assert adjusted.payload["metadata"]["adjustments"][0]["scenario_delta"] == 1


@pytest.mark.django_db
def test_daytona_livekit_launch_uses_coturn_domain_allowlist(
    organization, settings, monkeypatch
):
    payload = _payload()
    payload["agent"]["connector"] = "livekit"
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-livekit-webrtc"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = [
        "ingest.example.com",
        "coturn.turn-eu.futureagi.com",
    ]
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {},
    )

    gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert client.params.allowed_cidrs == ()
    assert set(client.params.allowed_domains) == {
        "agent.example.com",
        "coturn.turn-eu.futureagi.com",
        "ingest.example.com",
        "platform.example.com",
    }


@pytest.mark.django_db
def test_gateway_polls_diagnostics_to_s3_and_finalizes_before_cleanup(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="polled-diagnostics"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-1",
        snapshot_name="alk-hosted-v1",
    ).attempt
    client = _Daytona()
    process = client.sandbox.process
    process.entrypoint_output = (
        "\x01\x02\x1b[31mproduction prod true 13 target-secret "
        "custom-secret-value\x1b[0m\nwaiting"
    )
    process.process_output = "worker simulator-secret\nready"
    uploaded = []

    class _Storage:
        def put_object(self, **kwargs):
            client.lifecycle.append("upload")
            uploaded.append(kwargs["data"].read())

    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _Storage(),
    )
    resolver_calls = []

    def _resolve_target_secrets(_resolver, _job):
        resolver_calls.append(_job.id)
        return {
            "TARGET_API_KEY": "target-secret",
            "SHORT_API_KEY": "prod",
            "FEATURE_FLAG": "true",
            "STRIPE_SK": "custom-secret-value",
        }

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        _resolve_target_secrets,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {"SIMULATOR_API_KEY": "simulator-secret"},
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client

    assert gateway.reconcile_completed(attempt) is None
    attempt.refresh_from_db()
    running = json.loads(gzip.decompress(uploaded[-1]))
    assert running["final"] is False
    assert running["entrypoint_log"] == (
        "production prod true 13 [REDACTED] [REDACTED]\nwaiting"
    )
    assert running["process_logs"] == "worker [REDACTED]\nready"
    assert attempt.diagnostics_final is False
    assert attempt.diagnostics_object_key.endswith(f"/{attempt.id}.json.gz")
    assert client.deleted is False

    process.command_exit_code = 2
    process.command_status = "finished"
    process.entrypoint_output += "\nfatal"
    gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    final = json.loads(gzip.decompress(uploaded[-1]))
    assert final["final"] is True
    assert final["exit_code"] == 2
    assert final["entrypoint_log"].endswith("fatal")
    assert attempt.diagnostics_final is True
    assert attempt.diagnostics_size == len(uploaded[-1])
    assert client.lifecycle[-2:] == ["upload", "delete"]
    assert resolver_calls == [job.id]
    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=False):
        assert serialize_job(job)["runtime"] == {
            "sandbox_id": "sandbox-1",
            "diagnostics": {
                "object_key": attempt.diagnostics_object_key,
                "sha256": attempt.diagnostics_sha256,
                "size": attempt.diagnostics_size,
                "captured_at": attempt.diagnostics_captured_at.isoformat(),
                "final": True,
                "error": "",
            },
        }


@pytest.mark.django_db
def test_cancel_signals_guest_before_provider_delete(organization, monkeypatch):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="cancel-gateway")
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")
    cleanup_order = []
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms",
        lambda _: cleanup_order.append("livekit"),
    )

    def delete_and_record(_attempt, *, after_provider_cleanup=None):
        cleanup_order.append("sandbox")
        if after_provider_cleanup is not None:
            after_provider_cleanup()
        return job

    monkeypatch.setattr(gateway, "_delete_and_record", delete_and_record)

    gateway.cancel(job, reason="user_canceled")

    assert (
        b'"reason":"user_canceled"'
        in client.sandbox.fs.uploads["/run/futureagi/cancel.json"]
    )
    assert any(
        "pkill -TERM -f '[f]i.alk.harness.hosted_entrypoint'" in command
        for command in client.sandbox.process.exec_calls
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.get(job=job)
    assert attempt.terminal_stage == "canceled"
    assert attempt.terminal_reason == "user_canceled"
    assert attempt.terminal_failure is None
    assert cleanup_order == ["livekit", "sandbox", "livekit"]


@pytest.mark.django_db
def test_cancel_deletes_when_guest_signal_fails(organization, monkeypatch):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="cancel-signal-failure"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    def fail_upload(_content, _path):
        raise RuntimeError("guest control channel unavailable")

    monkeypatch.setattr(client.sandbox.fs, "upload_file", fail_upload)

    canceled = gateway.cancel(job, reason="user_canceled")

    assert client.deleted is True
    assert canceled.state == HostedHarnessJob.State.CANCELED


@pytest.mark.django_db
def test_cancel_retries_room_cleanup_after_sandbox_is_already_deleted(
    organization, monkeypatch
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="cancel-room-cleanup-retry"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    cleanup_attempts = []

    # The pre-delete hangup is best effort; the verified pass after the sandbox
    # is gone is the one whose failure must be retried.
    def cleanup(_job):
        cleanup_attempts.append(str(_job.id))
        if len(cleanup_attempts) == 2:
            raise RuntimeError("LiveKit temporarily unavailable")

    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", cleanup
    )

    with pytest.raises(RuntimeError, match="LiveKit temporarily unavailable"):
        gateway.cancel(job, reason="user_canceled")

    attempt = HostedHarnessAttempt.no_workspace_objects.get(job=job)
    assert client.deleted is True
    assert attempt.cleanup_verified_at is None

    canceled = gateway.cancel(job, reason="user_canceled")

    assert cleanup_attempts == [str(job.id)] * 4
    assert canceled.state == HostedHarnessJob.State.CANCELED
    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is not None


@pytest.mark.django_db
def test_cancel_immediately_projects_cleaning_up_stage(organization):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="cancel-visible-stage"
    )

    canceled = request_cancellation(job, "user_canceled")

    assert canceled.state == HostedHarnessJob.State.CLEANING_UP
    assert canceled.current_stage == HostedHarnessJob.State.CLEANING_UP
    assert canceled.cancel_requested_at is not None


@pytest.mark.django_db
def test_reconcile_relaunches_infra_failure_until_budget_then_fails(
    organization, monkeypatch
):
    from simulate.services.hosted_harness import record_cleanup

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="retry-gateway")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""

    def _fake_delete(attempt, *, retry_pending=False):
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    acquire = patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    )

    # Attempt 1 crashes (exit 2): infrastructure failure, 1 < 2 -> RETRY_WAIT.
    with acquire:
        attempt1 = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    assert attempt1.attempt_number == 1
    monkeypatch.setattr(gateway, "inspect", lambda _: {"exit_code": 2, "logs": "boom"})
    retried = gateway.reconcile_completed(attempt1)
    assert retried.state == HostedHarnessJob.State.RETRY_WAIT
    # A build's product is its bundle, not call results: it retries whole.
    assert "rerun_execution_keys" not in retried.payload["metadata"]

    # Relaunch a fresh attempt; register_attempt supersedes attempt 1.
    with acquire:
        attempt2 = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    assert attempt2.attempt_number == 2
    # Attempt 2 crashes again: budget spent (2 not < 2) -> terminal FAILED.
    assert gateway.reconcile_completed(attempt2).state == HostedHarnessJob.State.FAILED


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=900)
def test_reconcile_tolerates_brief_daytona_toolbox_outage(organization, monkeypatch):

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="brief-toolbox-outage"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-1",
    ).attempt
    attempt.heartbeat_at = timezone.now() - timedelta(minutes=4)
    attempt.save(update_fields=["heartbeat_at", "updated_at"])
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: (_ for _ in ()).throw(
            SandboxProviderError("toolbox unavailable", status_code=502)
        ),
    )
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda *args, **kwargs: pytest.fail("recent outage must not delete sandbox"),
    )

    assert gateway.reconcile_completed(attempt) is None
    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.REGISTERED
    assert attempt.terminal_failure is None


@pytest.mark.django_db
def test_reconcile_replaces_daytona_sandbox_after_toolbox_grace(
    organization, monkeypatch
):

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="stale-toolbox-outage"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-1",
    ).attempt
    attempt.heartbeat_at = timezone.now() - timedelta(minutes=4)
    attempt.save(update_fields=["heartbeat_at", "updated_at"])
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: (_ for _ in ()).throw(
            SandboxProviderError("toolbox unavailable", status_code=502)
        ),
    )
    captured = {}

    def _fake_delete(stale_attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            stale_attempt.id,
            provider_ref=str(stale_attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)

    reconciled = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.terminal_failure["domain"] == "infrastructure"
    assert attempt.terminal_failure["code"] == "sandbox_unreachable"
    assert captured["retry_pending"] is True
    assert reconciled.state == HostedHarnessJob.State.RETRY_WAIT


@pytest.mark.django_db
def test_reconcile_waits_when_daytona_deletion_is_already_in_progress(
    organization, monkeypatch
):

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="toolbox-delete-in-progress"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-1",
    ).attempt
    attempt.heartbeat_at = timezone.now() - timedelta(minutes=4)
    attempt.save(update_fields=["heartbeat_at", "updated_at"])
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: (_ for _ in ()).throw(
            SandboxProviderError("toolbox unavailable", status_code=502)
        ),
    )
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            SandboxConflictError("sandbox state change in progress", status_code=409)
        ),
    )

    assert gateway.reconcile_completed(attempt) is None
    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.terminal_failure["code"] == "sandbox_unreachable"


_NO_FILE = object()  # an older guest image writes no cause file


@pytest.mark.django_db
@pytest.mark.parametrize(
    "exit_code,guest_cause,stored",
    [
        (3, _NO_FILE, None),
        (78, _NO_FILE, "unknown"),
        (78, None, "unknown"),
        (78, "agent_exited_before_ready", "agent_exited_before_ready"),
        (78, "chat_target_timeout", "chat_target_timeout"),
        (78, "dependency_not_ready_in_time", "dependency_not_ready_in_time"),
        (78, "chat_ingress_unsupported", "chat_ingress_unsupported"),
        (78, "egress_blocked", "egress_blocked"),
        (78, "unsupported_chat_ingress", "unknown"),
        (78, "RuntimeError: a held-back case", "unknown"),
        (78, ["agent_exited_before_ready"], "unknown"),
    ],
)
def test_reconcile_terminal_and_authoring_exits_never_retry(
    organization, monkeypatch, exit_code, guest_cause, stored
):
    from simulate.services.hosted_harness import record_cleanup

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="noretry-gateway")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured = {}

    def _fake_delete(attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    acquire = patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    )

    with acquire:
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    observation = {"exit_code": exit_code, "logs": ""}
    if guest_cause is not _NO_FILE:
        observation["failure_cause"] = guest_cause
    monkeypatch.setattr(gateway, "inspect", lambda _: observation)
    assert gateway.reconcile_completed(attempt).state != (
        HostedHarnessJob.State.RETRY_WAIT
    )
    assert captured["retry_pending"] is False

    attempt.refresh_from_db()
    assert (attempt.terminal_failure or {}).get("cause") == stored
    if stored == "egress_blocked":
        assert attempt.terminal_failure["domain"] == "agent"
        assert attempt.terminal_failure["code"] == "egress_blocked"
        assert attempt.terminal_failure["retryable"] is False
    elif exit_code == 78:
        assert attempt.terminal_failure["domain"] == "environment"
        assert attempt.terminal_failure["code"] == "authoring_runtime_validation_failed"


@pytest.mark.parametrize(
    "exit_code,result,cause",
    [
        (0, '{"cause": "agent_not_ready_in_time"}', "agent_not_ready_in_time"),
        (0, '{"cause": "chat_ingress_unsupported"}', "chat_ingress_unsupported"),
        (0, '{"cause": null}', None),
        (1, "", None),  # an older guest image wrote no file
        (0, "not json", None),
        (0, '["agent_exited_before_ready"]', None),
    ],
)
def test_guest_failure_cause_is_a_bounded_read_that_never_raises(
    exit_code, result, cause
):
    from simulate.services.harness_failure_attribution import GuestFailureRecord

    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(exit_code=exit_code, result=result)

    sandbox = SimpleNamespace(process=SimpleNamespace(exec=run))
    attempt = SimpleNamespace(id="attempt-1")

    expected = GuestFailureRecord(cause=cause) if cause is not None else None
    assert HostedHarnessGateway._guest_failure_cause(attempt, sandbox) == expected
    assert commands == ["head -c 8193 /run/futureagi/failure-cause.json 2>/dev/null"]


def test_guest_failure_cause_reads_none_when_the_provider_fails():
    def run(command, **kwargs):
        raise TimeoutError("toolbox unavailable")

    sandbox = SimpleNamespace(process=SimpleNamespace(exec=run))

    assert (
        HostedHarnessGateway._guest_failure_cause(
            SimpleNamespace(id="attempt-1"), sandbox
        )
        is None
    )


@pytest.mark.django_db
def test_reconcile_exit_78_chat_ingress_unsupported_is_non_retryable_and_ee_free(
    organization, monkeypatch
):
    from simulate.pydantic_schemas.agent_fix import FailureOwner
    from simulate.selectors.agent_fix import check_failure
    from simulate.selectors.held_back import (
        coding_agent_failure_message,
        person_failure_message,
    )
    from simulate.services.hosted_harness import record_cleanup
    from simulate.services.hosted_harness_gateway import (
        UNKNOWN_FAILURE_CAUSE,
        FailureCause,
        closed_failure_cause,
    )
    from simulate.tests.test_hosted_harness_runner_billing_guard import block_ee_usage

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="chat-ingress-unsupported"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured = {}

    def _fake_delete(attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    detail = "unsupported_chat_ingress: interactive console REPL uses input()"
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 78,
            "logs": f"RuntimeValidationError: {detail}\n",
            "failure_cause": FailureCause.CHAT_INGRESS_UNSUPPORTED,
        },
    )

    monkeypatch.setattr("simulate.services.harness_usage.is_oss", lambda: True)
    with (
        block_ee_usage(),
        patch(
            "simulate.services.harness_versioning.assembly.mark_failed"
        ) as mark_failed,
    ):
        reconciled_job = gateway.reconcile_completed(attempt)
        assert (
            closed_failure_cause(FailureCause.CHAT_INGRESS_UNSUPPORTED)
            == FailureCause.CHAT_INGRESS_UNSUPPORTED
        )
        assert closed_failure_cause("unsupported_chat_ingress") == UNKNOWN_FAILURE_CAUSE

        attempt.refresh_from_db()
        terminal_failure = attempt.terminal_failure
        coding_message = coding_agent_failure_message(terminal_failure)
        with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=False):
            person_message = person_failure_message(terminal_failure)
        attributed_failure = check_failure(terminal_failure)

    mark_failed.assert_called_once()

    assert reconciled_job.state == HostedHarnessJob.State.FAILED
    assert captured["retry_pending"] is False
    assert terminal_failure["domain"] == "environment"
    assert terminal_failure["stage"] == "validating_environment"
    assert terminal_failure["code"] == "authoring_runtime_validation_failed"
    assert terminal_failure["cause"] == FailureCause.CHAT_INGRESS_UNSUPPORTED
    assert detail in terminal_failure["message"]
    assert attributed_failure is not None
    assert attributed_failure.owner == FailureOwner.USER
    assert f"(cause: {FailureCause.CHAT_INGRESS_UNSUPPORTED})" in coding_message
    assert "input()" not in coding_message
    assert f"(cause: {FailureCause.CHAT_INGRESS_UNSUPPORTED})" in person_message
    assert detail in person_message


def _setup_source_mismatch_reconcile(
    organization, monkeypatch, *, idempotency_key: str, mark_hit: bool = True
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key=idempotency_key)
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured: dict[str, bool] = {}

    def _fake_delete(attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    if mark_hit:
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            payload={
                **job.payload,
                "metadata": {
                    **job.payload.get("metadata", {}),
                    "assembly": {"outcome": "hit", "key": "k"},
                },
            }
        )
        attempt.refresh_from_db()
        attempt.job.refresh_from_db()

    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 78,
            "logs": (
                "bundle_source_mismatch: the cached environment bundle was built "
                f"from other agent source (expected {'e' * 64}, found {'f' * 64})\n"
            ),
        },
    )
    monkeypatch.setattr("simulate.services.harness_usage.is_oss", lambda: True)
    return job, gateway, attempt, captured


@pytest.mark.django_db
def test_reconcile_source_mismatch_on_a_hit_is_retried_once(organization, monkeypatch):
    from simulate.selectors.held_back import (
        coding_agent_failure_message,
        person_failure_message,
    )
    from simulate.tests.test_hosted_harness_runner_billing_guard import block_ee_usage

    _job, gateway, attempt, captured = _setup_source_mismatch_reconcile(
        organization, monkeypatch, idempotency_key="source-mismatch-hit"
    )

    with (
        block_ee_usage(),
        patch(
            "simulate.services.harness_versioning.assembly.mark_failed"
        ) as mark_failed,
    ):
        reconciled_job = gateway.reconcile_completed(attempt)

    mark_failed.assert_called_once()
    attempt.refresh_from_db()
    terminal_failure = attempt.terminal_failure
    assert captured["retry_pending"] is True
    assert terminal_failure["code"] == "bundle_source_mismatch"
    assert terminal_failure["domain"] == "environment"
    assert terminal_failure["stage"] == "validating_environment"
    assert terminal_failure["retryable"] is True
    assert terminal_failure["message"] == BUNDLE_SOURCE_STALE
    assert reconciled_job.state == HostedHarnessJob.State.RETRY_WAIT
    assert coding_agent_failure_message(terminal_failure) == BUNDLE_SOURCE_STALE
    assert person_failure_message(terminal_failure) == BUNDLE_SOURCE_STALE


@pytest.mark.django_db
def test_reconcile_source_mismatch_is_not_retried_a_second_time(
    organization, monkeypatch
):
    from simulate.tests.test_hosted_harness_runner_billing_guard import block_ee_usage

    job, gateway, attempt, captured = _setup_source_mismatch_reconcile(
        organization, monkeypatch, idempotency_key="source-mismatch-second"
    )
    HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=2,
        token_hash=hashlib.sha256(b"t-prior-source-mismatch").hexdigest(),
        fence_hash=hashlib.sha256(b"f-prior-source-mismatch").hexdigest(),
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.FAILED,
        terminal_failure={"code": "bundle_source_mismatch"},
    )

    with (
        block_ee_usage(),
        patch("simulate.services.harness_versioning.assembly.mark_failed"),
    ):
        reconciled_job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    terminal_failure = attempt.terminal_failure
    assert captured["retry_pending"] is False
    assert terminal_failure["code"] == "bundle_source_mismatch"
    assert terminal_failure["retryable"] is False
    assert reconciled_job.state == HostedHarnessJob.State.FAILED


@pytest.mark.django_db
def test_source_mismatch_without_a_cached_hit_keeps_todays_classification(
    organization, monkeypatch
):
    from simulate.tests.test_hosted_harness_runner_billing_guard import block_ee_usage

    _job, gateway, attempt, captured = _setup_source_mismatch_reconcile(
        organization,
        monkeypatch,
        idempotency_key="source-mismatch-no-hit",
        mark_hit=False,
    )

    with (
        block_ee_usage(),
        patch("simulate.services.harness_versioning.assembly.mark_failed"),
    ):
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    terminal_failure = attempt.terminal_failure
    assert terminal_failure["code"] == "authoring_runtime_validation_failed"
    assert captured["retry_pending"] is False
    assert "cause" in terminal_failure


@pytest.mark.django_db
def test_source_mismatch_retried_counts_only_other_attempts(organization):
    now = timezone.now()
    job_a, _ = create_hosted_job(
        organization, _payload(), idempotency_key="source-mismatch-retried-a"
    )
    job_b, _ = create_hosted_job(
        organization, _payload(), idempotency_key="source-mismatch-retried-b"
    )
    attempt_a1 = HostedHarnessAttempt.no_workspace_objects.create(
        job=job_a,
        attempt_number=1,
        token_hash=hashlib.sha256(b"t-smr-a1").hexdigest(),
        fence_hash=hashlib.sha256(b"f-smr-a1").hexdigest(),
        expires_at=now + timedelta(hours=1),
        state=HostedHarnessAttempt.State.FAILED,
        terminal_failure={"code": "bundle_source_mismatch"},
    )
    assert _source_mismatch_retried(attempt_a1) is False

    HostedHarnessAttempt.no_workspace_objects.create(
        job=job_b,
        attempt_number=1,
        token_hash=hashlib.sha256(b"t-smr-b1").hexdigest(),
        fence_hash=hashlib.sha256(b"f-smr-b1").hexdigest(),
        expires_at=now + timedelta(hours=1),
        state=HostedHarnessAttempt.State.FAILED,
        terminal_failure={"code": "bundle_source_mismatch"},
    )
    assert _source_mismatch_retried(attempt_a1) is False

    HostedHarnessAttempt.no_workspace_objects.create(
        job=job_a,
        attempt_number=2,
        token_hash=hashlib.sha256(b"t-smr-a2").hexdigest(),
        fence_hash=hashlib.sha256(b"f-smr-a2").hexdigest(),
        expires_at=now + timedelta(hours=1),
        state=HostedHarnessAttempt.State.FAILED,
        terminal_failure={"code": "bundle_source_mismatch"},
    )
    assert _source_mismatch_retried(attempt_a1) is True


def _refusal(**overrides):
    return {
        "domain": "agent",
        "stage": "understanding_agent",
        "code": "agent_type_unsupported",
        "message": "browser agents are not supported yet",
        "retryable": False,
        "details": {"agent_type": "browser"},
        **overrides,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("refusal_file", "expected_code", "expected_retry"),
    [
        (_refusal(), "agent_type_unsupported", False),
        (
            _refusal(
                domain="artifact",
                stage="validating_runtime",
                code="bundle_changed_by_certification",
            ),
            "bundle_changed_by_certification",
            False,
        ),
        (
            _refusal(code="subfolder_not_found", stage="acquiring_source"),
            "subfolder_not_found",
            False,
        ),
        (
            _refusal(code="source_unreachable", retryable=True),
            "source_unreachable",
            False,
        ),
        (
            _refusal(
                domain="infrastructure",
                stage="acquiring_source",
                code="source_unreachable",
                retryable=True,
            ),
            "source_unreachable",
            True,
        ),
        (
            _refusal(domain="artifact", code="artifact_unreadable"),
            "artifact_unreadable",
            False,
        ),
        (_refusal(retryable="no"), "guest_crashed", True),
        (_refusal(domain="nowhere"), "guest_crashed", True),
        ("invalid", "guest_crashed", True),
        (None, "guest_crashed", True),
    ],
)
def test_reconcile_reads_the_refusal_file_before_the_exit_code(
    organization, monkeypatch, refusal_file, expected_code, expected_retry
):
    from simulate.services.hosted_harness import record_cleanup

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="refusal-gateway")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured = {}

    def _fake_delete(attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    acquire = patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    )
    with acquire:
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {"exit_code": 1, "logs": "", "refusal_file": refusal_file},
    )

    gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.terminal_failure["code"] == expected_code
    assert captured["retry_pending"] is expected_retry
    if expected_code != "guest_crashed":
        assert attempt.terminal_failure["domain"] == refusal_file["domain"]
        assert attempt.terminal_failure["stage"] == refusal_file["stage"]
        assert attempt.terminal_failure["message"] == refusal_file["message"]
        assert attempt.terminal_failure["retryable"] is refusal_file["retryable"]
        assert attempt.terminal_failure["details"] == refusal_file["details"]
    else:
        assert attempt.terminal_failure["domain"] == "infrastructure"


@pytest.mark.django_db
def test_a_failure_the_platform_set_is_not_retried_for_a_retryable_refusal(
    organization, monkeypatch
):
    from simulate.services.hosted_harness import record_cleanup

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="kept-refusal")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured = {}

    def _fake_delete(attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    acquire = patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    )
    with acquire:
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    kept = {
        "domain": "agent",
        "stage": "running",
        "code": "credentials_rejected",
        "message": "The agent's credentials were rejected",
        "details": {"set_by": "platform"},
    }
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        terminal_failure=kept
    )
    attempt.refresh_from_db()
    refusal = _refusal(
        domain="infrastructure",
        stage="acquiring_source",
        code="source_unreachable",
        retryable=True,
    )
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {"exit_code": 1, "logs": "", "refusal_file": refusal},
    )

    gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "credentials_rejected"
    assert captured["retry_pending"] is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("refusal_file", "marks_cache_failed"),
    [
        (_refusal(), False),
        (_refusal(code="subfolder_not_found", stage="acquiring_source"), False),
        (
            _refusal(
                domain="agent",
                stage="validating_environment",
                code="egress_blocked",
                details={"blocked_hosts": ["api.stripe.com"]},
            ),
            True,
        ),
        ("unreadable", False),
        (None, True),
    ],
)
def test_only_a_runtime_validation_failure_marks_the_bundle_cache_failed(
    organization, monkeypatch, refusal_file, marks_cache_failed
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="exit78-cache")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    monkeypatch.setattr(gateway, "_delete_and_record", lambda *_, **__: None)
    acquire = patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    )
    with acquire:
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {"exit_code": 78, "logs": "", "refusal_file": refusal_file},
    )

    with patch(
        "simulate.services.harness_versioning.assembly.mark_failed"
    ) as mark_failed:
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert mark_failed.called is marks_cache_failed
    if isinstance(refusal_file, dict):
        assert attempt.terminal_failure["code"] == refusal_file["code"]
        if refusal_file["code"] == "egress_blocked":
            from simulate.selectors.held_back import person_failure_message

            message = person_failure_message(attempt.terminal_failure)
            assert "api.stripe.com" in message
            assert "Additional egress domains" in message
    else:
        assert attempt.terminal_failure["code"] == "authoring_runtime_validation_failed"


@pytest.mark.django_db
def test_reconcile_keeps_a_failure_the_platform_set_over_a_crash_exit(
    organization, monkeypatch
):
    from simulate.services.hosted_harness import (
        _fail_attempt_from_platform,
        record_cleanup,
    )

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="kept-gateway")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured = {}

    def _fake_delete(attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    acquire = patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    )
    with acquire:
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    _fail_attempt_from_platform(
        attempt,
        stage="understanding_agent",
        code="subfolder_ignored",
        message="the harness read the repository root",
    )
    monkeypatch.setattr(gateway, "inspect", lambda _: {"exit_code": 1, "logs": ""})

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "subfolder_ignored"
    assert job.failure["code"] == "subfolder_ignored"
    assert job.state == HostedHarnessJob.State.FAILED


@pytest.mark.django_db
def test_a_failure_the_platform_set_takes_no_guest_cause_at_exit_78(
    organization, monkeypatch
):
    from simulate.services.hosted_harness import (
        _fail_attempt_from_platform,
        record_cleanup,
    )

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="kept-cause")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda attempt, *, retry_pending=False: record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        ),
    )
    acquire = patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    )
    with acquire:
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    _fail_attempt_from_platform(
        attempt,
        stage="understanding_agent",
        code="subfolder_ignored",
        message="the harness read the repository root",
    )
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 78,
            "logs": "",
            "failure_cause": "agent_exited_before_ready",
        },
    )

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    # The platform's failure keeps its own words: a guest cause would replace them on every reader.
    assert attempt.terminal_failure["code"] == "subfolder_ignored"
    assert "cause" not in attempt.terminal_failure
    assert "cause" not in job.failure


def test_read_failure_file_tells_absent_from_malformed():
    from simulate.services.hosted_harness_gateway import read_failure_file
    from simulate.services.hosted_sandbox import (
        SandboxFileNotFoundError,
        SandboxProviderError,
    )

    def _sandbox(body):
        files = {} if body is None else {"/work/authoring/failure.json": body}
        return SimpleNamespace(process=SimpleNamespace(exec=reading_exec(files)))

    assert read_failure_file(_sandbox(None)) is None
    assert read_failure_file(_sandbox(SandboxFileNotFoundError("gone"))) is None
    assert (
        read_failure_file(_sandbox(SandboxProviderError("timed out"))) == "unreadable"
    )
    assert read_failure_file(_sandbox(b"")) is None
    assert read_failure_file(_sandbox(b"not json")) == "invalid"
    assert read_failure_file(_sandbox(b"\xff\xfe")) == "invalid"
    assert read_failure_file(_sandbox(json.dumps(_refusal()).encode())) == _refusal()
    assert read_failure_file(_sandbox(Oversized(200 * 1024 * 1024))) == "unreadable"


@pytest.mark.django_db
def test_inspect_reads_the_refusal_file_only_on_a_failed_exit(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="inspect-refusal"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-1",
        snapshot_name="alk-hosted-v1",
    ).attempt
    client = _Daytona()
    process = client.sandbox.process
    reads = []
    process.exec = reading_exec(
        {
            "/run/futureagi/entrypoint-command-id": b"command-1",
            "/work/authoring/failure.json": json.dumps(_refusal()).encode(),
        },
        process.exec,
        reads=reads,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedHarnessGateway._capture_diagnostics",
        lambda *args, **kwargs: None,
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client

    assert "refusal_file" not in gateway.inspect(attempt)
    process.command_exit_code = 0
    process.command_status = "finished"
    assert "refusal_file" not in gateway.inspect(attempt)
    assert "/work/authoring/failure.json" not in {read.path for read in reads}

    process.command_exit_code = 1
    observation = gateway.inspect(attempt)

    assert observation["exit_code"] == 1
    assert observation["refusal_file"] == _refusal()


_EVENTS_PATH = "/work/authoring/harness-events.jsonl"


def _failed_poll(organization, monkeypatch, files, key):
    """Poll once a run whose guest exited 1 with ``files`` in its sandbox.

    Returns the job as the poll left it, the observation, each bounded read, and each
    path downloaded whole.
    """
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=key)
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-1",
        snapshot_name="alk-hosted-v1",
    ).attempt
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        current_stage="queued"
    )
    client = _Daytona()
    process = client.sandbox.process
    process.command_exit_code = 1
    process.command_status = "finished"
    reads = []
    process.exec = reading_exec(
        {"/run/futureagi/entrypoint-command-id": b"command-1", **files},
        process.exec,
        reads=reads,
    )
    downloads = []
    whole = client.sandbox.fs.download_file

    def download(path, timeout=None):
        # Recorded before the fake raises its RefusedRead.
        downloads.append(path)
        return whole(path, timeout)

    client.sandbox.fs.download_file = download
    monkeypatch.setattr(
        HostedHarnessGateway, "_capture_diagnostics", lambda *args, **kwargs: None
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    observation = gateway.inspect(attempt)
    job.refresh_from_db()
    return job, observation, reads, downloads


@pytest.mark.django_db
def test_a_poll_reads_oversized_guest_files_only_up_to_their_limits(
    organization, monkeypatch
):
    from simulate.services import hosted_harness_gateway as module

    record = module._GUEST_RECORD_MAX_BYTES + 1
    limits = {
        "/work/usage.json": module._USAGE_JOURNAL_MAX_BYTES + 1,
        "/work/authoring/cost.json": record,
        "/work/builder-cost.json": record,
        "/work/authoring/failure.json": record,
    }
    huge = Oversized(200 * 1024 * 1024)
    files = dict.fromkeys([*limits, _EVENTS_PATH], huge)

    job, observation, reads, downloads = _failed_poll(
        organization, monkeypatch, files, "inspect-oversized"
    )

    # Every one of them went through a capped read, none through a whole download.
    assert downloads == []
    for path, count in limits.items():
        assert [(r.kind, r.count) for r in reads if r.path == path] == [("head", count)]
    events = [read for read in reads if read.path == _EVENTS_PATH]
    assert [(read.kind, read.count) for read in events] == [
        ("events", module._HARNESS_EVENTS_TAIL_BYTES)
    ]
    # A file over its limit reads as unreadable: nothing from it is kept.
    assert observation["refusal_file"] == "unreadable"
    assert "harness_spend" not in (job.payload.get("metadata") or {})


@pytest.mark.django_db
def test_a_poll_still_reads_guest_files_of_an_ordinary_size(organization, monkeypatch):
    events = [
        {"type": "harness.stage.started", "payload": {"stage": "scenarios"}},
        {"event_id": "e-1", "type": "model.turn", "sequence": 1, "payload": {"n": 1}},
    ]
    files = {
        "/work/authoring/contract.json": b'{"modality":"voice"}',
        "/work/authoring/cost.json": _ledger("build-environment", 0.5),
        "/work/authoring/failure.json": json.dumps(_refusal()).encode(),
        _EVENTS_PATH: "".join(json.dumps(event) + "\n" for event in events),
    }

    job, observation, _reads, downloads = _failed_poll(
        organization, monkeypatch, files, "inspect-ordinary"
    )

    assert not set(files) & set(downloads)
    assert observation["refusal_file"] == _refusal()
    assert job.payload["metadata"]["harness_spend"]["total_usd"] == 0.5
    # The stage the pipeline last started wins over what the files alone would say.
    assert job.current_stage == "generating_scenarios"
    activity = next(item for item in job.stage_outputs if item["kind"] == "activity")
    assert activity["events"] == [
        {
            "event_id": None,
            "event_type": "harness.stage.started",
            "sequence": None,
            "payload": {"stage": "scenarios"},
        },
        {
            "event_id": "e-1",
            "event_type": "model.turn",
            "sequence": 1,
            "payload": {"n": 1},
        },
    ]


@pytest.mark.django_db
def test_a_long_event_log_shows_its_latest_events_and_keeps_its_stage(
    organization, monkeypatch
):
    from simulate.services import hosted_harness_gateway as module

    started = {"type": "harness.stage.started", "payload": {"stage": "scenarios"}}
    later = [
        {"event_id": f"e-{n}", "type": "model.turn", "payload": {"text": "x" * 1000}}
        for n in range(400)
    ]
    log = "".join(json.dumps(event) + "\n" for event in [started, *later])
    assert len(log) > module._HARNESS_EVENTS_TAIL_BYTES

    job, _observation, reads, _downloads = _failed_poll(
        organization, monkeypatch, {_EVENTS_PATH: log}, "inspect-long-events"
    )

    events = {(read.kind, read.count) for read in reads if read.path == _EVENTS_PATH}
    assert events == {("events", module._HARNESS_EVENTS_TAIL_BYTES)}
    # The stage event is older than the tail read, and still sets the stage.
    assert job.current_stage == "generating_scenarios"
    activity = next(item for item in job.stage_outputs if item["kind"] == "activity")
    # The latest 200, each whole: the line the byte limit cut is dropped.
    assert [event["event_id"] for event in activity["events"]] == [
        f"e-{n}" for n in range(200, 400)
    ]


_WORLD_MANIFEST = "/work/authoring/manifest.json"


@pytest.mark.django_db
def test_a_saved_world_moves_a_build_without_stage_events_to_scenarios(
    organization, monkeypatch
):
    files = {
        "/work/authoring/contract.json": b'{"modality":"voice"}',
        _WORLD_MANIFEST: b'{"world": "saved"}',
    }

    job, _observation, _reads, _downloads = _failed_poll(
        organization, monkeypatch, files, "inspect-world-saved"
    )

    assert job.current_stage == "generating_scenarios"


@pytest.mark.django_db
def test_a_stage_event_back_to_the_world_wins_over_a_saved_world(
    organization, monkeypatch
):
    events = [
        {"type": "harness.stage.started", "payload": {"stage": "scenarios"}},
        {"type": "harness.stage.started", "payload": {"stage": "environment"}},
    ]
    files = {
        "/work/authoring/contract.json": b'{"modality":"voice"}',
        _WORLD_MANIFEST: b'{"world": "saved"}',
        _EVENTS_PATH: "".join(json.dumps(event) + "\n" for event in events),
    }

    job, _observation, _reads, _downloads = _failed_poll(
        organization, monkeypatch, files, "inspect-world-rewound"
    )

    assert job.current_stage == "generating_environment"


@pytest.mark.django_db
def test_reconcile_legacy_authoring_exit_is_not_reported_as_guest_crash(
    organization, monkeypatch
):
    from simulate.services.hosted_harness import record_cleanup

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="authoring-exit1-gateway"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured = {}

    def _fake_delete(attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 1,
            "logs": "No world was saved.\nautomatic run stopped: environment failed",
            "process_logs": "",
        },
    )

    gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert captured["retry_pending"] is False
    assert attempt.terminal_failure["domain"] == "environment"
    assert attempt.terminal_failure["stage"] == "generating_environment"
    assert attempt.terminal_failure["code"] == "authoring_failed"


@pytest.mark.django_db
def test_reconcile_exit0_refreshes_terminal_delivery_flags(organization, monkeypatch):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="terminal-refresh-gateway"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        stale_attempt = gateway.launch(
            job, endpoint_base_url="https://platform.example.com"
        )

    # Model the ingestion requests committing after launch returned but before the provider poll
    # observed process exit.  `stale_attempt` deliberately still carries both False values.
    HostedHarnessAttempt.no_workspace_objects.filter(id=stale_attempt.id).update(
        terminal_event_received=True,
        manifest_acked=True,
        terminal_stage="completed",
        terminal_failure=None,
    )
    assert stale_attempt.terminal_event_received is False
    assert stale_attempt.manifest_acked is False

    captured = {}

    def fake_delete(attempt, *, retry_pending=False):
        captured["attempt"] = attempt
        return attempt.job

    monkeypatch.setattr(gateway, "_delete_and_record", fake_delete)
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {"exit_code": 0, "logs": "", "process_logs": ""},
    )

    gateway.reconcile_completed(stale_attempt)

    refreshed = captured["attempt"]
    assert refreshed.terminal_event_received is True
    assert refreshed.manifest_acked is True
    assert refreshed.terminal_stage == "completed"
    assert refreshed.terminal_failure is None


def _delivered_run(
    organization, key: str, *, receipts: int, parallelism: int = 1
) -> HostedHarnessAttempt:
    """A two-call Run of a saved environment holding its first ``receipts`` results and no
    acknowledged manifest."""
    environment, _ = create_hosted_job(
        organization, _payload(), idempotency_key=f"{key}-environment"
    )
    payload = _payload()
    payload["scenario_count"] = 2
    # Enough CPU for that many worlds side by side.
    payload["runtime"].update(parallelism=parallelism, cpu_units=2 * parallelism)
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sandbox-1"
    ).attempt
    keys = ["scenario-1", "scenario-2"]
    provisioned = provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Delivered run",
            "personas": [
                {"scenario_key": name, "name": name, "description": name}
                for name in keys
            ],
        },
    )
    attempt.job.refresh_from_db()
    begin_scenarios(
        attempt,
        {
            "operation": "begin",
            "run_test_id": provisioned["result"]["run_test_id"],
            "scenario_keys": keys,
        },
    )
    registrations = HostedHarnessScenario.no_workspace_objects.filter(job=job).order_by(
        "scenario_key"
    )
    for number, registration in enumerate(registrations):
        # A Run's call hangs off its execution, not off the scenario it was built from.
        call = registration.call_execution
        HostedHarnessScenario.no_workspace_objects.filter(id=registration.id).update(
            call_execution=None
        )
        execution = HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=registration,
            execution_key=f"{registration.scenario_key}:0",
            trial_index=0,
            call_execution=call,
        )
        if number < receipts:
            _receive(attempt, execution)
    job.refresh_from_db()
    # The executions a Run sends its guest, which a relaunch can narrow.
    metadata = {
        **(job.payload.get("metadata") or {}),
        "execution_manifest": [
            {"execution_key": f"{name}:0", "scenario_key": name, "trial_index": 0}
            for name in keys
        ],
    }
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        environment=environment, payload={**job.payload, "metadata": metadata}
    )
    return attempt


@pytest.mark.django_db
@pytest.mark.parametrize("stop_first", [False, True])
def test_stop_and_retryable_cleanup_cancel_the_run_in_either_order(
    organization, stop_first
):
    attempt = _delivered_run(organization, "stop-retry-cleanup", receipts=0)
    job = attempt.job
    sandbox_payload = {
        **job.payload,
        "agent": {**(job.payload.get("agent") or {}), "connector": "auto"},
    }
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        payload=sandbox_payload
    )
    job.payload = sandbox_payload
    attempt.terminal_stage = "failed"
    attempt.save(update_fields=["terminal_stage"])
    if stop_first:
        request_cancellation(job, "user_canceled")

    cleaned = record_cleanup(
        attempt.id,
        provider_ref=attempt.provider_ref,
        verified_absent=True,
        retry_pending=True,
    )
    if stop_first:
        assert cleaned.state == HostedHarnessJob.State.CANCELED
    else:
        assert cleaned.state == HostedHarnessJob.State.RETRY_WAIT
        request_cancellation(job, "user_canceled")

    # A verified sandbox needs no provider contact, including on a repeated Stop.
    gateway = object.__new__(HostedHarnessGateway)
    ended = gateway.cancel(job, reason="user_canceled")
    assert ended.state == HostedHarnessJob.State.CANCELED
    replay = gateway.cancel(job, reason="user_canceled")
    assert replay.terminal_at == ended.terminal_at
    job.refresh_from_db()
    assert job.current_stage == HostedHarnessJob.State.CANCELED
    assert job.cancel_confirmed_at is not None
    assert job.test_execution.status == TestExecution.ExecutionStatus.CANCELLED
    calls = CallExecution.objects.filter(test_execution_id=job.test_execution_id)
    assert list(calls.values_list("status", flat=True)) == [
        CallExecution.CallStatus.CANCELLED,
        CallExecution.CallStatus.CANCELLED,
    ]


def _receive(attempt: HostedHarnessAttempt, execution: HostedHarnessExecution) -> None:
    HostedHarnessReceipt.no_workspace_objects.create(
        job_id=attempt.job_id,
        attempt=attempt,
        scenario=execution.source_scenario,
        execution=execution,
        attempt_number=attempt.attempt_number,
        digest=f"sha256:{uuid.uuid4().hex * 2}",
        status="passed",
        body={},
    )
    CallExecution.objects.filter(id=execution.call_execution_id).update(
        status=CallExecution.CallStatus.COMPLETED
    )


def _deliver_terminal(attempt: HostedHarnessAttempt, stage: str) -> None:
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        terminal_event_received=True,
        terminal_stage=stage,
        state=HostedHarnessAttempt.State.FINALIZING,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("receipts", [2, 1], ids=["every-result-in", "one-missing"])
def test_a_stop_after_the_guest_completed_keeps_it_completed_only_with_every_result(
    organization, receipts
):
    attempt = _delivered_run(
        organization, f"stop-completed-{receipts}", receipts=receipts
    )
    _deliver_terminal(attempt, "completed")
    request_cancellation(attempt.job, "user_canceled")

    job = record_cleanup(
        attempt.id,
        provider_ref=str(attempt.provider_ref),
        verified_absent=True,
        details={"provider": "test"},
    )

    attempt.refresh_from_db()
    if receipts == 2:
        assert job.state == HostedHarnessJob.State.COMPLETED
        assert attempt.terminal_stage == "completed"
        return
    # A result never arrived: the Run is canceled with a reason, keeping the one in.
    assert job.state == HostedHarnessJob.State.CANCELED
    assert attempt.terminal_stage == "canceled"
    assert attempt.terminal_reason == STOPPED_WITH_RESULTS_MISSING
    assert attempt.state == HostedHarnessAttempt.State.CANCELED
    assert HostedHarnessReceipt.no_workspace_objects.filter(job=job).count() == 1
    calls = CallExecution.objects.filter(test_execution_id=job.test_execution_id)
    assert sorted(calls.values_list("status", flat=True)) == sorted(
        [CallExecution.CallStatus.COMPLETED, CallExecution.CallStatus.CANCELLED]
    )


@pytest.mark.django_db
@pytest.mark.parametrize("lands", [True, False], ids=["lands", "never-lands"])
def test_a_stop_after_the_guest_completed_waits_bounded_for_its_results(
    organization, monkeypatch, settings, lands
):
    settings.HARNESS_CANCEL_SEAL_SECONDS = 10
    attempt = _delivered_run(organization, f"stop-completed-wait-{lands}", receipts=1)
    _deliver_terminal(attempt, "completed")
    missing = HostedHarnessExecution.no_workspace_objects.get(
        job_id=attempt.job_id, execution_key="scenario-2:0"
    )
    clock = {"t": 0.0}

    def sleep(seconds):
        clock["t"] += seconds
        received = HostedHarnessReceipt.no_workspace_objects.filter(execution=missing)
        if lands and not received.exists():
            _receive(attempt, missing)

    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    # The guest has already exited: only its results are waited on here.
    gateway.client.sandbox.process.command_exit_code = 0
    # The offline spool holds nothing more: only live delivery can land the result.
    monkeypatch.setattr(
        gateway, "_recover_offline_delivery", lambda _attempt, **_kwargs: False
    )
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda stopped, **_kwargs: record_cleanup(
            stopped.id, provider_ref=str(stopped.provider_ref), verified_absent=True
        ),
    )

    ended = gateway.cancel(attempt.job, reason="user_canceled", await_seal=True)

    # The result that landed in the window is kept and the Run completes; with one
    # still missing at the end of the window, the Run is canceled.
    assert ended.state == (
        HostedHarnessJob.State.COMPLETED if lands else HostedHarnessJob.State.CANCELED
    )
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(job_id=attempt.job_id)
    assert receipts.count() == (2 if lands else 1)
    assert clock["t"] == (2 if lands else 10)


@pytest.mark.django_db
@pytest.mark.parametrize("spooled", [2, 1], ids=["all-in-spool", "spool-lacks-one"])
def test_a_stop_after_the_guest_completed_replays_its_offline_spool_first(
    organization, monkeypatch, settings, spooled
):
    settings.HARNESS_CANCEL_SEAL_SECONDS = 10
    attempt = _delivered_run(
        organization, f"stop-completed-spool-{spooled}", receipts=0
    )
    _deliver_terminal(attempt, "completed")
    rows = HostedHarnessExecution.no_workspace_objects.filter(job_id=attempt.job_id)
    executions = list(rows.order_by("execution_key"))
    clock = {"t": 0.0}

    def sleep(seconds):
        # Live delivery never lands: the results exist only in the offline spool.
        clock["t"] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    # The guest has already exited: only its results are waited on here.
    gateway.client.sandbox.process.command_exit_code = 0
    order = []

    def recover(stopped, *, within=None):
        # Stands in for the spool replay: it ingests the receipts the spool holds.
        order.append(("recover", within))
        for execution in executions[:spooled]:
            _receive(stopped, execution)
        return True

    def delete(stopped, **_kwargs):
        order.append("delete")
        return record_cleanup(
            stopped.id, provider_ref=str(stopped.provider_ref), verified_absent=True
        )

    monkeypatch.setattr(gateway, "_recover_offline_delivery", recover)
    monkeypatch.setattr(gateway, "_delete_and_record", delete)

    ended = gateway.cancel(attempt.job, reason="user_canceled", await_seal=True)

    # The spool is replayed once, inside the seal window, before the sandbox goes.
    assert order == [("recover", 10.0), "delete"]
    attempt.refresh_from_db()
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(job_id=attempt.job_id)
    assert receipts.count() == spooled
    if spooled == 2:
        assert ended.state == HostedHarnessJob.State.COMPLETED
        assert attempt.terminal_stage == "completed"
        assert clock["t"] == 0
        return
    # The spool lacked a result: the Run is canceled, keeping the one it held.
    assert ended.state == HostedHarnessJob.State.CANCELED
    assert attempt.terminal_stage == "canceled"
    assert attempt.terminal_reason == STOPPED_WITH_RESULTS_MISSING
    assert clock["t"] == 10


def test_offline_recovery_on_a_stop_stays_inside_its_window(monkeypatch):
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)
    calls = {}

    def exec_(_command, **kwargs):
        calls["exec"] = kwargs
        return SimpleNamespace(exit_code=1)

    sandbox = SimpleNamespace(process=SimpleNamespace(exec=exec_))

    def get(_ref, request_timeout=None):
        calls["get"] = request_timeout
        return sandbox

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=get)
    attempt = SimpleNamespace(id="attempt-1", provider_ref="sandbox-1")

    # No spool: nothing to replay, and each provider call was capped by the window.
    assert gateway._recover_offline_delivery(attempt, within=30) is False
    assert calls == {"get": 15, "exec": {"timeout": 30}}

    # Less than a second left: no provider call is made at all.
    calls.clear()
    with pytest.raises(TimeoutError):
        gateway._recover_offline_delivery(attempt, within=0.5)
    assert calls == {}


def _spool_archive(files: dict[str, bytes]) -> bytes:
    """``files`` packed as the guest packs its spool: one gzipped tar."""
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return body.getvalue()


def _windowed_recovery(monkeypatch, stream, *, max_artifact_bytes=0):
    """A gateway whose spool exists and is served by ``stream(clock)``, on a fake
    clock at 0, recording the timeout each provider call was given."""
    clock = {"t": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    timeouts = {}

    def exec_(_command, **kwargs):
        timeouts["exec"] = kwargs["timeout"]
        return SimpleNamespace(exit_code=0, result="")

    def download(_path, timeout=None):
        timeouts["download"] = timeout
        return stream(clock)

    sandbox = SimpleNamespace(
        process=SimpleNamespace(exec=exec_),
        fs=SimpleNamespace(download_file_stream=download),
    )

    def get(_ref, request_timeout=None):
        timeouts["get"] = request_timeout
        return sandbox

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=get)
    attempt = SimpleNamespace(
        id="attempt-1",
        provider_ref="sandbox-1",
        job=SimpleNamespace(max_artifact_bytes=max_artifact_bytes),
    )
    return gateway, attempt, clock, timeouts


@pytest.mark.parametrize("stop", ["window", "size"])
def test_offline_recovery_on_a_stop_caps_its_download(monkeypatch, stop):
    pulled = []
    closed = threading.Event()

    def stream(clock):
        # A gzip header, then empty stored blocks without end: it inflates to
        # nothing, so only the window or the byte cap can stop the download.
        chunk = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"
        try:
            while True:
                if stop == "window":
                    clock["t"] += 10  # A slow download: ten seconds a chunk.
                pulled.append(len(chunk))
                yield chunk
                chunk = b"\x00\x00\x00\xff\xff" * 13107
        finally:
            closed.set()

    gateway, attempt, clock, timeouts = _windowed_recovery(monkeypatch, stream)
    for name in ("ingest_artifact", "ingest_event_batch", "ingest_manifest"):
        monkeypatch.setattr(
            f"simulate.services.hosted_harness_ingestion.{name}",
            lambda *args, **kwargs: pytest.fail("a cut download must not replay"),
        )

    if stop == "window":
        with pytest.raises(TimeoutError):
            gateway._recover_offline_delivery(attempt, within=25)
        # The reader thread closes the stream once it sees the consumer gone.
        assert closed.wait(timeout=10)
        # Every provider call, the download included, was capped by the window,
        # and the stream stopped at the first chunk that arrived past it.
        assert timeouts == {"get": 15, "exec": 25, "download": 25}
        # The reader thread may prefetch past the chunk that tripped the window.
        assert len(pulled) >= 3
        assert clock["t"] >= 30
    else:
        with pytest.raises(HostedHarnessError) as error:
            gateway._recover_offline_delivery(attempt, within=1000)
        assert error.value.code == "offline_delivery_too_large"
        assert closed.wait(timeout=10)
        # A window longer than every cap leaves the caps as they are, and the
        # byte cap still stops the download at the first chunk past it.
        assert timeouts == {"get": 15, "exec": 120, "download": 180}
        max_bytes = 16 * 1024 * 1024
        # The reader thread runs at most a couple of chunks ahead of the consumer.
        assert max_bytes < sum(pulled) <= max_bytes + 4 * 65535


# The spool's entries in replay order: two artifacts, 101 events in batches of 100
# and 1, two receipts, the manifest.
_SPOOL_ENTRIES = ["one", "two", 100, 1, "a", "b", "manifest"]


@pytest.mark.parametrize(
    "slow",
    ["one", "two", 100, 1, "a", "b", None],
    ids=[
        "first-artifact",  # The check before each artifact stops the second.
        "last-artifact",  # The check before reading the events file stops it.
        "first-batch",  # The check before each batch stops the second.
        "last-batch",  # The check before each receipt stops the first.
        "first-receipt",  # The check before each receipt stops the second.
        "last-receipt",  # Only the check before the manifest stops it.
        "none",
    ],
)
def test_offline_replay_on_a_stop_ends_with_its_window(monkeypatch, slow):
    files = {}
    for digest in ("one", "two"):
        files[f"outbound-spool/artifacts/{digest}.json"] = json.dumps(
            {"digest": digest, "kind": "log", "size": 1, "content_type": "text/plain"}
        ).encode()
        files[f"outbound-spool/artifacts/{digest}.bin"] = b"x"
    events_name = "outbound-spool/events.spool.jsonl"
    events = (json.dumps({"sequence": n}) for n in range(101))
    files[events_name] = "\n".join(events).encode()
    files["outbound-spool/receipts/a.json"] = b'{"scenario_key":"a"}'
    files["outbound-spool/receipts/b.json"] = b'{"scenario_key":"b"}'
    files["outbound-spool/manifest.json"] = b'{"digest":"manifest"}'
    archive = _spool_archive(files)
    gateway, attempt, clock, _ = _windowed_recovery(
        monkeypatch, lambda _clock: iter([archive]), max_artifact_bytes=1024 * 1024
    )
    replayed, opened = [], []

    def ran(entry):
        replayed.append(entry)
        if entry == slow:
            clock["t"] = 31  # This ingestion runs past the 30 second window.

    ingestion = "simulate.services.hosted_harness_ingestion"
    monkeypatch.setattr(
        f"{ingestion}.ingest_artifact", lambda *_args, digest, **_kwargs: ran(digest)
    )
    monkeypatch.setattr(
        f"{ingestion}.ingest_event_batch",
        lambda _attempt, batch, **_kwargs: ran(len(batch)),
    )
    monkeypatch.setattr(
        f"{ingestion}.ingest_result_receipt",
        lambda _attempt, receipt, **_kwargs: ran(receipt["scenario_key"]),
    )
    monkeypatch.setattr(
        f"{ingestion}.ingest_manifest", lambda *_args, **_kwargs: ran("manifest")
    )
    extract = tarfile.TarFile.extractfile

    def extractfile(self, member):
        opened.append(member.name)
        return extract(self, member)

    monkeypatch.setattr(tarfile.TarFile, "extractfile", extractfile)

    recovered = gateway._recover_offline_delivery(attempt, within=30)

    # The entry in progress when the window ends finishes; no later entry starts,
    # the manifest included, and a cut replay reports the spool as not recovered.
    cut = len(_SPOOL_ENTRIES) if slow is None else _SPOOL_ENTRIES.index(slow) + 1
    assert replayed == _SPOOL_ENTRIES[:cut]
    assert recovered is (slow is None)
    # Ended during the artifacts, the replay never even reads the events file.
    assert (events_name in opened) is (slow not in ("one", "two"))


@pytest.mark.django_db
@pytest.mark.parametrize("slow", ["scenario-1", "scenario-2"], ids=["first", "last"])
def test_a_spool_replay_cut_by_its_window_cancels_only_with_a_result_missing(
    organization, monkeypatch, settings, slow
):
    settings.HARNESS_CANCEL_SEAL_SECONDS = 10
    attempt = _delivered_run(organization, "stop-completed-slow-spool", receipts=0)
    _deliver_terminal(attempt, "completed")
    executions = {
        execution.source_scenario.scenario_key: execution
        for execution in HostedHarnessExecution.no_workspace_objects.filter(
            job_id=attempt.job_id
        ).select_related("source_scenario")
    }
    archive = _spool_archive(
        {
            f"outbound-spool/receipts/{key}.json": json.dumps(
                {"scenario_key": key}
            ).encode()
            for key in sorted(executions)
        }
        | {"outbound-spool/manifest.json": b'{"digest":"manifest"}'}
    )
    clock = {"t": 0.0}

    def sleep(seconds):
        # Live delivery never lands: the results exist only in the offline spool.
        clock["t"] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    order = []

    def receipt(stopped, body, **_kwargs):
        # Stands in for ingestion: it saves the result; the slow one then runs past
        # the window.
        order.append(body["scenario_key"])
        _receive(stopped, executions[body["scenario_key"]])
        if body["scenario_key"] == slow:
            clock["t"] += 11

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_result_receipt", receipt
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_manifest",
        lambda *args, **kwargs: pytest.fail("a cut replay must not seal the spool"),
    )
    warned = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.logger.warning",
        lambda message, *_args, **_kwargs: warned.append(message),
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    # The guest has already exited: only its results are waited on here.
    gateway.client.sandbox.process.command_exit_code = 0
    gateway.client.sandbox.fs.download_file_stream = lambda path, timeout=None: iter(
        [archive]
    )

    def delete(stopped, **_kwargs):
        order.append("delete")
        return record_cleanup(
            stopped.id, provider_ref=str(stopped.provider_ref), verified_absent=True
        )

    monkeypatch.setattr(gateway, "_delete_and_record", delete)

    ended = gateway.cancel(attempt.job, reason="user_canceled", await_seal=True)

    # The real spool recovery ran inside the seal window and stopped replaying when
    # it ended, the manifest never replayed, and no seal wait follows the spent
    # window.
    assert clock["t"] == 11
    attempt.refresh_from_db()
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(job_id=attempt.job_id)
    kept = sorted(receipts.values_list("execution__execution_key", flat=True))
    timed_out = "hosted_cancel_seal_timeout attempt=%s" in warned
    if slow == "scenario-2":
        # Only the manifest was cut: no result is missing, so the Stop is the normal
        # cleanup of a completed Run, and the seal did not time out.
        assert order == ["scenario-1", "scenario-2", "delete"]
        assert kept == ["scenario-1:0", "scenario-2:0"]
        assert ended.state == HostedHarnessJob.State.COMPLETED
        assert attempt.terminal_stage == "completed"
        assert not timed_out
        return
    # The result it never replayed is missing, so the Run is canceled with the one
    # it kept.
    assert order == ["scenario-1", "delete"]
    assert kept == ["scenario-1:0"]
    assert ended.state == HostedHarnessJob.State.CANCELED
    assert attempt.terminal_stage == "canceled"
    assert attempt.terminal_reason == STOPPED_WITH_RESULTS_MISSING
    assert timed_out


@pytest.mark.django_db
@pytest.mark.parametrize("fails", ["lookup", "tar", "download", "replay"])
def test_a_spool_recovery_that_raises_on_a_stop_still_cancels_the_run(
    organization, monkeypatch, settings, caplog, fails
):
    settings.HARNESS_CANCEL_SEAL_SECONDS = 10
    # The first result arrived live; the second exists only in the offline spool.
    attempt = _delivered_run(organization, f"stop-spool-raises-{fails}", receipts=1)
    _deliver_terminal(attempt, "completed")
    archive = _spool_archive(
        {
            "outbound-spool/receipts/scenario-2.json": b'{"scenario_key":"scenario-2"}',
            "outbound-spool/manifest.json": b'{"digest":"manifest"}',
        }
    )
    clock = {"t": 0.0}

    def sleep(seconds):
        # Live delivery never lands the second result.
        clock["t"] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    raised = []

    def fail(where):
        # An unexpected error whose text carries a token and a phone number.
        raised.append(where)
        raise RuntimeError("Bearer sk-live-0123456789 caller +15551234567")

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    # The guest has already exited: only its results are waited on here.
    gateway.client.sandbox.process.command_exit_code = 0
    sandbox = gateway.client.sandbox
    get, exec_ = gateway.client.get, sandbox.process.exec

    def lookup(ref, request_timeout=None):
        # Only the recovery's lookup carries a timeout; the Stop's own does not.
        if fails == "lookup" and request_timeout is not None:
            fail("lookup")
        return get(ref, request_timeout=request_timeout)

    def pack(command, **kwargs):
        if fails == "tar" and "tar -czf" in command:
            fail("tar")
        return exec_(command, **kwargs)

    def download(_path, timeout=None):
        if fails == "download":
            fail("download")
        return iter([archive])

    gateway.client.get = lookup
    sandbox.process.exec = pack
    sandbox.fs.download_file_stream = download
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_result_receipt",
        lambda *_args, **_kwargs: fail("replay"),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.ingest_manifest",
        lambda *args, **kwargs: pytest.fail("a failed replay must not seal the spool"),
    )
    order = []

    def delete(stopped, **_kwargs):
        order.append("delete")
        return record_cleanup(
            stopped.id, provider_ref=str(stopped.provider_ref), verified_absent=True
        )

    monkeypatch.setattr(gateway, "_delete_and_record", delete)
    caplog.set_level("DEBUG")

    ended = gateway.cancel(attempt.job, reason="user_canceled", await_seal=True)

    # The recovery raised once, and the Stop still completed: the live wait ran its
    # whole window after it, the sandbox was deleted, and the Run is canceled for
    # the missing result, keeping the one that arrived.
    assert raised == [fails]
    assert clock["t"] == 10
    assert order == ["delete"]
    attempt.refresh_from_db()
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(job_id=attempt.job_id)
    kept = sorted(receipts.values_list("execution__execution_key", flat=True))
    assert kept == ["scenario-1:0"]
    assert ended.state == HostedHarnessJob.State.CANCELED
    assert attempt.terminal_stage == "canceled"
    assert attempt.terminal_reason == STOPPED_WITH_RESULTS_MISSING
    # The failure is logged by its type alone: neither the error's text nor a
    # traceback, which could carry a token or the guest's data.
    assert "hosted stop spool recovery failed" in caplog.text
    assert "error=RuntimeError" in caplog.text
    assert "sk-live" not in caplog.text
    assert "5551234567" not in caplog.text
    gateway_records = [
        record
        for record in caplog.records
        if record.name == "simulate.hosted_harness_gateway"
    ]
    assert not any(record.exc_info for record in gateway_records)


@pytest.mark.django_db
def test_a_failed_phone_hang_up_on_a_stop_in_retry_backoff_still_cancels_the_run(
    organization, monkeypatch
):
    attempt = _delivered_run(organization, "stop-retry-wait-hang-up", receipts=0)
    job = attempt.job
    attempt.terminal_stage = "failed"
    attempt.save(update_fields=["terminal_stage"])
    cleaned = record_cleanup(
        attempt.id,
        provider_ref=attempt.provider_ref,
        verified_absent=True,
        retry_pending=True,
    )
    assert cleaned.state == HostedHarnessJob.State.RETRY_WAIT
    hang_ups = []

    def hang_up(_job):
        hang_ups.append(_job.id)
        raise RuntimeError("LiveKit temporarily unavailable")

    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", hang_up
    )
    gateway = object.__new__(HostedHarnessGateway)

    ended = gateway.cancel(job, reason="user_canceled")

    # The run is settled before the hang-up is tried, so its failure cannot leave the
    # job cleaning up; the stop is recorded as a failed cleanup, not as ended.
    assert hang_ups == [job.id]
    assert ended.state == HostedHarnessJob.State.CANCELED
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CANCELED
    assert job.cancel_confirmed_by == HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED


def _exited_cleanly(monkeypatch) -> tuple[HostedHarnessGateway, dict]:
    """A gateway whose guest exited 0 and whose offline spool holds nothing more."""
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    captured = {}

    def fake_delete(attempt, *, retry_pending=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", fake_delete)
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {"exit_code": 0, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gateway, "_recover_offline_delivery", lambda _: False)
    return gateway, captured


@pytest.mark.django_db
def test_reconcile_exit0_keeps_a_scored_run_whose_manifest_was_lost(
    organization, monkeypatch
):
    attempt = _delivered_run(organization, "scored-run-lost-manifest", receipts=2)
    _deliver_terminal(attempt, "completed")
    gateway, captured = _exited_cleanly(monkeypatch)

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert captured["retry_pending"] is False
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.failure is None
    assert attempt.state == HostedHarnessAttempt.State.COMPLETED
    assert attempt.terminal_failure is None
    # Nothing stands in for the manifest: the attempt still records that it never came.
    assert attempt.manifest_acked is False
    assert not attempt.manifests.exists()
    job.test_execution.refresh_from_db()
    assert job.test_execution.status == "evaluating"


@pytest.mark.django_db
def test_reconcile_exit0_completes_a_scored_run_whose_terminal_event_was_lost(
    organization, monkeypatch
):
    attempt = _delivered_run(organization, "scored-run-lost-terminal", receipts=2)
    gateway, captured = _exited_cleanly(monkeypatch)

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    # Kept as a Run whose manifest was lost is kept. No relaunch, so no call runs or
    # is charged a second time.
    assert captured["retry_pending"] is False
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.failure is None
    assert job.attempts.count() == 1
    assert attempt.state == HostedHarnessAttempt.State.COMPLETED
    assert attempt.terminal_failure is None
    # The ending is the platform's conclusion and says so; no guest sent it.
    assert attempt.terminal_event_received is False
    assert (attempt.terminal_stage, attempt.terminal_reason) == (
        "completed",
        "terminal_event_lost",
    )
    job.test_execution.refresh_from_db()
    assert job.test_execution.status == "evaluating"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("terminal_stage", "receipts", "retried"),
    [
        ("completed", 1, True),  # a result never arrived
        (None, 1, True),  # neither a result nor the terminal event arrived
        ("canceled", 2, False),  # the guest's own ending is not retried
    ],
)
def test_reconcile_exit0_retries_a_run_only_when_its_results_are_missing(
    organization, monkeypatch, terminal_stage, receipts, retried
):
    attempt = _delivered_run(
        organization, f"run-missing-{terminal_stage}", receipts=receipts
    )
    if terminal_stage:
        _deliver_terminal(attempt, terminal_stage)
    gateway, captured = _exited_cleanly(monkeypatch)

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "terminal_delivery_incomplete"
    assert captured["retry_pending"] is retried
    assert job.state == (
        HostedHarnessJob.State.RETRY_WAIT if retried else HostedHarnessJob.State.FAILED
    )


@pytest.mark.django_db
def test_reconcile_exit0_relaunches_only_the_calls_without_a_result(
    organization, monkeypatch
):
    first = _delivered_run(organization, "run-missing-relaunch", receipts=1)
    _deliver_terminal(first, "completed")
    gateway, _ = _exited_cleanly(monkeypatch)
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    # Launch sends the guest what scope_dispatch_to_rerun leaves of the job's document:
    # the call whose result was lost, not the call that already has its result.
    job = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    dispatched = scope_dispatch_to_rerun(job.payload)
    assert [
        entry["execution_key"] for entry in dispatched["metadata"]["execution_manifest"]
    ] == ["scenario-2:0"]
    assert dispatched["scenario_count"] == 1
    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    ).attempt
    _receive(
        second,
        HostedHarnessExecution.no_workspace_objects.get(
            job_id=first.job_id, execution_key="scenario-2:0"
        ),
    )
    _deliver_terminal(second, "completed")

    job = gateway.reconcile_completed(second)

    # The first attempt's result and the relaunch's together finish the Run.
    assert job.state == HostedHarnessJob.State.COMPLETED
    update_execution_counts(job)
    job.refresh_from_db()
    assert (job.completed_count, job.failed_count) == (2, 0)


@override_settings(
    HARNESS_PARALLELISM_ENABLED=True, ALK_DAYTONA_DOCKERFILE="/hosted/Dockerfile"
)
@pytest.mark.django_db
def test_relaunch_of_one_lost_call_keeps_the_runs_parallelism(
    organization, monkeypatch
):
    first = _delivered_run(
        organization, "run-missing-relaunch-w2", receipts=1, parallelism=2
    )
    _deliver_terminal(first, "completed")
    gateway, _ = _exited_cleanly(monkeypatch)
    gateway.reconcile_completed(first)

    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    )
    _receive(
        second.attempt,
        HostedHarnessExecution.no_workspace_objects.get(
            job_id=first.job_id, execution_key="scenario-2:0"
        ),
    )
    _deliver_terminal(second.attempt, "completed")
    job = gateway.reconcile_completed(second.attempt)

    # The relaunch runs its one call alone, but the Run's calls ran two at a time:
    # running fewer calls is no clamp.
    assert second.admitted_parallelism == 1
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert ran_at(job) == 2
    assert "parallelism_clamped" not in job.payload["metadata"]


@override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=False)
@pytest.mark.django_db
def test_reconcile_exit0_scores_the_run_from_its_calls_when_the_relaunch_runs_out(
    organization, monkeypatch
):
    first = _delivered_run(organization, "run-missing-relaunch-spent", receipts=1)
    _deliver_terminal(first, "completed")
    gateway, _ = _exited_cleanly(monkeypatch)
    gateway.reconcile_completed(first)
    # The relaunch, the last the budget allows, loses the one call it was sent.
    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    ).attempt
    _deliver_terminal(second, "completed")

    job = gateway.reconcile_completed(second)

    assert job.state == HostedHarnessJob.State.FAILED
    assert job.failure["code"] == "terminal_delivery_incomplete"
    calls = {
        execution.execution_key: execution.call_execution
        for execution in HostedHarnessExecution.no_workspace_objects.filter(
            job=job
        ).select_related("call_execution")
    }
    assert calls["scenario-1:0"].status == CallExecution.CallStatus.COMPLETED
    assert calls["scenario-2:0"].status == CallExecution.CallStatus.FAILED
    assert calls["scenario-2:0"].ended_reason == job.failure["message"]
    # The Run is not failed: it is scored from the call that has its result, as after
    # an in-run re-run.
    job.test_execution.refresh_from_db()
    assert job.test_execution.status == "evaluating"


# The losses the platform retries, by the failure code each records on the attempt.
_LOSSES = {
    "guest_crashed": {"exit_code": 2, "logs": "boom", "process_logs": ""},
    "evidence_undeliverable": {"exit_code": 4, "logs": "", "process_logs": ""},
    "sandbox_disappeared": SandboxNotFoundError("sandbox not found", status_code=404),
    "sandbox_unreachable": SandboxProviderError("toolbox unavailable", status_code=502),
}


def _lost_by(monkeypatch, code: str) -> HostedHarnessGateway:
    """A gateway whose guest's attempt ends in the loss that records ``code``."""
    gateway, _ = _exited_cleanly(monkeypatch)
    loss = _LOSSES[code]

    def inspect(_attempt):
        if isinstance(loss, Exception):
            raise loss
        return loss

    monkeypatch.setattr(gateway, "inspect", inspect)
    return gateway


def _dispatched(job: HostedHarnessJob) -> list[str]:
    """The executions launch sends the job's next guest."""
    job.refresh_from_db()
    manifest = scope_dispatch_to_rerun(job.payload)["metadata"]["execution_manifest"]
    return [entry["execution_key"] for entry in manifest]


def _run_calls(
    attempt: HostedHarnessAttempt,
    tokens: dict[str, int],
    interrupted: dict[str, str] | None = None,
) -> None:
    """What a guest does with the calls it is sent: report each call's usage and deliver
    each call's result through the platform's own receipt ingestion. A call in
    ``interrupted`` ends errored in that failure domain."""
    interrupted = interrupted or {}
    now = timezone.now().isoformat()
    # A guest's report extends its previous one, so calls can land in more than one go.
    reported = (
        HostedHarnessAttempt.no_workspace_objects.get(id=attempt.id).usage_report or {}
    ).get("records", [])
    record_harness_usage(
        attempt,
        {
            "schema_version": "futureagi.harness-usage.v1",
            "operation": "report",
            "records": reported
            + [
                {
                    "id": str(uuid.uuid4()),
                    "action": "text_call",
                    "scenario_key": key,
                    "amount": amount,
                    "funding": "platform",
                    "occurred_at": now,
                    "outcome": "completed",
                }
                for key, amount in tokens.items()
            ],
        },
        emit=False,
    )
    for key in tokens:
        execution = HostedHarnessExecution.no_workspace_objects.select_related(
            "source_scenario"
        ).get(job_id=attempt.job_id, execution_key=key)
        body = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(attempt.job_id),
            "attempt_id": str(attempt.id),
            "attempt_number": attempt.attempt_number,
            "scenario_key": key,
            "scenario_id": str(execution.source_scenario.scenario_id),
            "scenario_attempt": attempt.attempt_number,
            "world_index": None,
            "status": "errored" if key in interrupted else "passed",
            "sub_goals": [],
            "evaluations": [],
            "call": {"started_at": now, "ended_at": now, "duration_ms": 1000},
            "failure": {
                "domain": interrupted[key],
                "stage": "call",
                "code": "call_interrupted",
                "message": "the call was cut off",
            }
            if key in interrupted
            else None,
        }
        body["digest"] = canonical_digest(body)
        ingest_result_receipt(attempt, body, replay_usage=False)


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("code", sorted(_LOSSES))
def test_a_retry_after_a_loss_runs_only_the_calls_without_a_result(
    organization, monkeypatch, code
):
    attempt = _delivered_run(organization, f"run-loss-{code}", receipts=1)

    job = _lost_by(monkeypatch, code).reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == code
    assert job.state == HostedHarnessJob.State.RETRY_WAIT
    # The call that already has its result is not run again.
    assert _dispatched(job) == ["scenario-2:0"]


@pytest.mark.django_db
def test_a_retry_after_a_loss_with_no_result_in_runs_every_call(
    organization, monkeypatch
):
    attempt = _delivered_run(organization, "run-loss-nothing-in", receipts=0)

    job = _lost_by(monkeypatch, "guest_crashed").reconcile_completed(attempt)

    assert job.state == HostedHarnessJob.State.RETRY_WAIT
    assert _dispatched(job) == ["scenario-1:0", "scenario-2:0"]
    # Nothing narrowed, so the Run is not marked as a re-run of some of its calls.
    assert "rerun_execution_keys" not in job.payload["metadata"]


@pytest.mark.django_db
def test_a_result_that_lands_before_cleanup_is_not_run_again(organization):
    attempt = _delivered_run(organization, "run-loss-late-result", receipts=2)
    # The gateway decided to retry while one result was still in flight.
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        terminal_stage="failed",
        terminal_failure={"domain": "infrastructure", "code": "sandbox_unreachable"},
    )

    job = record_cleanup(
        attempt.id,
        provider_ref=str(attempt.provider_ref),
        verified_absent=True,
        retry_pending=True,
        details={"provider": "test"},
    )

    # Nothing is left to run, and the failure was the platform's, not the guest's: the Run is
    # kept, not relaunched and not failed.
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.failure is None
    attempt.refresh_from_db()
    assert attempt.terminal_reason == "terminal_event_lost"


def _completed_run_with_a_lost_result(organization, key: str, *, lost: bool):
    """A two-call Run whose guest started both calls, then ended completed with its
    manifest acknowledged. With ``lost``, scenario-2's result never reached the
    platform, so the manifest's backfill records it as the platform's failure."""
    from simulate.models import HostedHarnessEvent
    from simulate.services.hosted_harness_ingestion import _backfill_missing_receipts

    attempt = _delivered_run(organization, key, receipts=1 if lost else 2)
    for sequence, name in enumerate(["scenario-1:0", "scenario-2:0"], start=1):
        payload = {"scenario_key": name, "world_index": 0, "scenario_attempt": 1}
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"{key}-started-{sequence}",
            attempt=attempt,
            sequence=sequence,
            stage="running",
            event_type="scenario_started",
            payload=payload,
            digest=canonical_digest(payload),
            emitted_at=timezone.now(),
        )
    _deliver_terminal(attempt, "completed")
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        manifest_acked=True
    )
    attempt.refresh_from_db()
    _backfill_missing_receipts(attempt)
    return attempt


def _assert_the_lost_result_is_the_platforms(job: HostedHarnessJob) -> None:
    """Never charged, and not the agent's failure on the run page."""
    receipt = HostedHarnessReceipt.no_workspace_objects.get(
        job=job, execution__execution_key="scenario-2:0"
    )
    failure = receipt.body["failure"]
    assert receipt.status == "errored"
    assert failure["domain"] == "platform_sync"
    assert failure["code"] == "result_not_received"
    assert not harness_usage.is_billable_receipt(
        receipt.status, receipt.body.get("call"), failure["domain"]
    )
    call = receipt.execution.call_execution
    call.refresh_from_db()
    assert call.status == CallExecution.CallStatus.FAILED
    assert call.call_metadata["hosted_harness_receipt"]["failure"]["domain"] == (
        "platform_sync"
    )


@pytest.mark.django_db
def test_a_completed_run_with_a_lost_result_settles_completed_without_a_rerun(
    organization, monkeypatch
):
    attempt = _completed_run_with_a_lost_result(
        organization, "run-lost-result-exit0", lost=True
    )
    gateway, captured = _exited_cleanly(monkeypatch)

    job = gateway.reconcile_completed(attempt)

    assert captured["retry_pending"] is False
    assert job.state == HostedHarnessJob.State.COMPLETED
    _assert_the_lost_result_is_the_platforms(job)


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize(
    "lost, settled",
    [
        (False, HostedHarnessJob.State.COMPLETED),
        # Deliberate: a started call has no result, so the Run is not reported
        # completed even though its guest said it was.
        (True, HostedHarnessJob.State.FAILED),
    ],
    ids=["all-delivered", "one-lost"],
)
def test_an_unreachable_sandbox_with_no_retry_left_fails_only_a_run_with_a_lost_result(
    organization, monkeypatch, lost, settled
):
    attempt = _completed_run_with_a_lost_result(
        organization, f"run-unreachable-lost-{lost}", lost=lost
    )
    gateway = _lost_by(monkeypatch, "sandbox_unreachable")
    monkeypatch.setattr(gateway, "_should_retry", lambda *args: False)

    job = gateway.reconcile_completed(attempt)

    assert job.state == settled
    if lost:
        attempt.refresh_from_db()
        assert attempt.terminal_failure["code"] == "sandbox_unreachable"
        _assert_the_lost_result_is_the_platforms(job)


def _retried_after_a_loss(organization, monkeypatch, name: str, code: str):
    """A two-call Run whose first attempt ran one call (100 tokens) before ``code``
    ended it, and whose retry ran what it was sent (10 tokens per call)."""
    first = _delivered_run(organization, name, receipts=0)
    _run_calls(first, {"scenario-1:0": 100})
    gateway = _lost_by(monkeypatch, code)
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    ).attempt
    # The retry's guest runs what it is sent, and every call it runs is charged.
    _run_calls(second, dict.fromkeys(_dispatched(second.job), 10))
    _deliver_terminal(second, "completed")
    monkeypatch.setattr(
        gateway, "inspect", lambda _: {"exit_code": 0, "logs": "", "process_logs": ""}
    )

    job = gateway.reconcile_completed(second)

    assert job.state == HostedHarnessJob.State.COMPLETED
    return first, second, job


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("code", sorted(_LOSSES))
def test_a_call_with_a_result_is_charged_once_across_a_retry(
    organization, monkeypatch, code
):
    *_, job = _retried_after_a_loss(
        organization, monkeypatch, f"run-loss-charged-once-{code}", code
    )

    # The billed events are built from the same records: the first call's 100 tokens
    # once, the second call's 10.
    assert harness_consumption(job)["text_sim_tokens"] == 110


@pytest.mark.django_db
@pytest.mark.skipif(not has_ee("ee.usage"), reason="emits ee usage events")
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("code", sorted(_LOSSES))
def test_a_retried_run_bills_each_call_under_one_event_id_on_every_replay(
    organization, monkeypatch, code
):
    from ee.usage.services import emitter

    first, second, _ = _retried_after_a_loss(
        organization, monkeypatch, f"run-loss-billing-identity-{code}", code
    )
    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)

    replays = []
    for _ in range(2):
        events.clear()
        replay_harness_usage(first)
        replay_harness_usage(second)
        replays.append(
            sorted(
                (event.properties["scenario_key"], event.amount, event.event_id)
                for event in events
                if event.event_type == "text_call"
            )
        )

    # Billing deduplicates on the event id. Each call is billed once, under the id of
    # the attempt that ran it, and a replay sends the same ids again.
    assert [(key, amount) for key, amount, _ in replays[0]] == [
        ("scenario-1:0", 100),
        ("scenario-2:0", 10),
    ]
    assert replays[1] == replays[0]


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("domain", sorted(PLATFORM_FAILURE_DOMAINS))
def test_a_call_the_platform_interrupted_runs_again_and_is_charged_once(
    organization, monkeypatch, domain
):
    first = _delivered_run(organization, f"run-interrupted-{domain}", receipts=0)
    # Both calls have a receipt, but the platform's own failure ended the second.
    _run_calls(
        first,
        {"scenario-1:0": 100, "scenario-2:0": 50},
        interrupted={"scenario-2:0": domain},
    )
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    ).attempt
    # The interrupted call has no result, so it runs again; the other does not.
    assert _dispatched(second.job) == ["scenario-2:0"]
    _run_calls(second, dict.fromkeys(_dispatched(second.job), 10))
    _deliver_terminal(second, "completed")
    monkeypatch.setattr(
        gateway, "inspect", lambda _: {"exit_code": 0, "logs": "", "process_logs": ""}
    )

    job = gateway.reconcile_completed(second)

    assert job.state == HostedHarnessJob.State.COMPLETED
    # The interrupted receipt's 50 tokens are never charged: each call is charged once,
    # 100 for the first and 10 for the second's re-run.
    assert harness_consumption(job)["text_sim_tokens"] == 110


@pytest.mark.django_db
@pytest.mark.skipif(not has_ee("ee.usage"), reason="emits ee usage events")
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
def test_a_call_the_simulator_failed_keeps_its_result_across_a_retry(
    organization, monkeypatch
):
    from ee.usage.services import emitter

    first = _delivered_run(organization, "run-simulator-failed", receipts=0)
    # The simulator's own failure is a result, unlike the platform's: it is kept and
    # charged, and only the call with no receipt runs again.
    _run_calls(first, {"scenario-1:0": 100}, interrupted={"scenario-1:0": "simulator"})
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    ).attempt
    assert _dispatched(second.job) == ["scenario-2:0"]
    _run_calls(second, dict.fromkeys(_dispatched(second.job), 10))
    _deliver_terminal(second, "completed")
    monkeypatch.setattr(
        gateway, "inspect", lambda _: {"exit_code": 0, "logs": "", "process_logs": ""}
    )

    job = gateway.reconcile_completed(second)

    assert job.state == HostedHarnessJob.State.COMPLETED
    assert harness_consumption(job)["text_sim_tokens"] == 110
    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    replays = []
    for _ in range(2):
        events.clear()
        replay_harness_usage(first)
        replay_harness_usage(second)
        replays.append(
            sorted(
                (event.properties["scenario_key"], event.amount, event.event_id)
                for event in events
                if event.event_type == "text_call"
            )
        )
    # One event per call, each under its own id, and the same ids on the second replay.
    assert [(key, amount) for key, amount, _ in replays[0]] == [
        ("scenario-1:0", 100),
        ("scenario-2:0", 10),
    ]
    assert len({event_id for _key, _amount, event_id in replays[0]}) == 2
    assert replays[1] == replays[0]


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
def test_a_late_result_after_a_failed_poll_keeps_the_run_without_that_failure(
    organization, monkeypatch
):
    attempt = _delivered_run(organization, "run-late-after-failed-poll", receipts=1)
    gateway = _lost_by(monkeypatch, "sandbox_unreachable")

    def delete_in_progress(_attempt, **_kwargs):
        raise SandboxConflictError("sandbox state change in progress", status_code=409)

    monkeypatch.setattr(gateway, "_delete_and_record", delete_in_progress)
    # Poll 1: unreachable with one result missing, and its delete still in progress.
    assert gateway.reconcile_completed(attempt) is None
    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "sandbox_unreachable"
    # The missing result lands late; by poll 2 the sandbox is gone.
    _receive(
        attempt,
        HostedHarnessExecution.no_workspace_objects.get(
            job_id=attempt.job_id, execution_key="scenario-2:0"
        ),
    )

    def gone(_attempt):
        raise SandboxNotFoundError("sandbox not found", status_code=404)

    monkeypatch.setattr(gateway, "inspect", gone)

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert job.state == HostedHarnessJob.State.COMPLETED
    # Every result is in: poll 1's failure does not describe the Run that is kept.
    assert attempt.terminal_failure is None
    assert job.failure is None


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("attempts", [2, 1], ids=["retry-left", "retry-spent"])
@pytest.mark.parametrize("lands", [True, False], ids=["last-lands", "still-missing"])
@pytest.mark.parametrize("code", sorted(_LOSSES))
def test_a_result_landing_while_the_sandbox_is_deleted_keeps_the_run(
    organization, monkeypatch, code, lands, attempts
):
    attempt = _delivered_run(
        organization, f"run-lands-during-delete-{code}-{lands}-{attempts}", receipts=1
    )
    payload = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id).payload
    HostedHarnessJob.no_workspace_objects.filter(id=attempt.job_id).update(
        payload={
            **payload,
            "retry": {**payload["retry"], "max_infrastructure_attempts": attempts},
        }
    )
    gateway = _lost_by(monkeypatch, code)

    def cleanup_after_the_last_result(attempt_id, **kwargs):
        # The platform recorded its failure with one result missing; the last result lands
        # while the sandbox is deleted (or found gone), before cleanup is recorded.
        if lands:
            _receive(
                attempt,
                HostedHarnessExecution.no_workspace_objects.get(
                    job_id=attempt.job_id, execution_key="scenario-2:0"
                ),
            )
        return record_cleanup(attempt_id, **kwargs)

    def delete(lost, *, retry_pending=False, **_kwargs):
        return cleanup_after_the_last_result(
            lost.id,
            provider_ref=str(lost.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(f"{_GATEWAY}.record_cleanup", cleanup_after_the_last_result)
    monkeypatch.setattr(gateway, "_delete_and_record", delete)

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    if lands:
        # On the last attempt the budget allows too: every result is in.
        assert job.state == HostedHarnessJob.State.COMPLETED
        assert job.failure is None
        assert attempt.terminal_failure is None
        assert attempt.state == HostedHarnessAttempt.State.COMPLETED
    elif attempts > 1:
        # A result is still missing: the platform's failure stands and only that call runs.
        assert job.state == HostedHarnessJob.State.RETRY_WAIT
        assert _dispatched(job) == ["scenario-2:0"]
    else:
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.failure["code"] == code


@pytest.mark.django_db
@pytest.mark.parametrize(
    "ending",
    [
        ({"terminal_event_received": True, "terminal_stage": "failed"}, "FAILED"),
        ({"terminal_stage": "canceled"}, "CANCELED"),
    ],
    ids=["guest-reported-failure", "cancellation"],
)
def test_cleanup_with_every_result_in_keeps_a_guest_failure_or_a_cancellation(
    organization, ending
):
    fields, state = ending
    attempt = _delivered_run(organization, f"run-own-ending-{state}", receipts=2)
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        terminal_failure={"domain": "agent", "code": "guest_failed"}, **fields
    )

    job = record_cleanup(
        attempt.id,
        provider_ref=str(attempt.provider_ref),
        verified_absent=True,
        retry_pending=True,
        details={"provider": "test"},
    )

    assert job.state == getattr(HostedHarnessJob.State, state)


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
def test_a_narrowed_retry_counts_the_calls_it_kept(organization, monkeypatch):
    # The agent answered in both calls; these stub receipts carry no transcript.
    monkeypatch.setattr(
        "simulate.services.test_executor.conversation_presence_signals",
        lambda _call: (2, True, True),
    )
    first = _delivered_run(organization, "run-narrowed-call-counts", receipts=1)
    assert _lost_by(monkeypatch, "guest_crashed").reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    ).attempt

    _run_calls(second, dict.fromkeys(_dispatched(second.job), 10))

    job = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    execution = TestExecution.objects.get(id=job.test_execution_id)
    # Both calls are done: the one the retry kept and the one it ran again.
    assert execution.completed_calls == 2
    assert job.completed_count == 2


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("attempts", [2, 1], ids=["retry-left", "retry-spent"])
@pytest.mark.parametrize("code", sorted(_LOSSES))
def test_a_loss_after_every_result_is_in_keeps_the_scored_run(
    organization, monkeypatch, code, attempts
):
    attempt = _delivered_run(organization, f"run-all-in-{code}-{attempts}", receipts=0)
    _run_calls(attempt, {"scenario-1:0": 100, "scenario-2:0": 10})
    payload = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id).payload
    HostedHarnessJob.no_workspace_objects.filter(id=attempt.job_id).update(
        payload={
            **payload,
            "retry": {**payload["retry"], "max_infrastructure_attempts": attempts},
        }
    )

    job = _lost_by(monkeypatch, code).reconcile_completed(attempt)

    attempt.refresh_from_db()
    # Nothing is relaunched, so no call runs or is charged a second time, and the
    # attempt ends as the platform's conclusion, as when only its terminal event is lost.
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.failure is None
    assert attempt.state == HostedHarnessAttempt.State.COMPLETED
    assert attempt.terminal_failure is None
    assert (attempt.terminal_stage, attempt.terminal_reason) == (
        "completed",
        "terminal_event_lost",
    )
    assert harness_consumption(job)["text_sim_tokens"] == 110
    job.test_execution.refresh_from_db()
    assert job.test_execution.status == "evaluating"


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("code", ["evidence_undeliverable", "sandbox_unreachable"])
def test_a_loss_after_the_guest_reported_its_own_failure_relaunches_nothing(
    organization, monkeypatch, code
):
    attempt = _delivered_run(organization, f"run-own-failure-{code}", receipts=2)
    _deliver_terminal(attempt, "failed")

    job = _lost_by(monkeypatch, code).reconcile_completed(attempt)

    # The guest's failed ending is its own, and every call has its result: a relaunch
    # would only run and charge them again.
    assert job.state == HostedHarnessJob.State.FAILED
    assert job.failure["code"] == code


@pytest.mark.django_db
def test_a_result_landing_after_cleanup_keeps_its_call_out_of_the_retry(
    organization, monkeypatch
):
    first = _delivered_run(organization, "run-lands-after-cleanup", receipts=0)
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    first.job.refresh_from_db()
    assert first.job.credentials_revoked_through == 0
    # Cleanup found no result in, so the retry was to run both calls.
    assert _dispatched(first.job) == ["scenario-1:0", "scenario-2:0"]
    # The first call's result lands after cleanup, before the retry registers.
    _run_calls(first, {"scenario-1:0": 100})

    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    ).attempt

    # The retry runs only the call still without a result.
    assert _dispatched(second.job) == ["scenario-2:0"]
    _run_calls(second, dict.fromkeys(_dispatched(second.job), 10))
    _deliver_terminal(second, "completed")
    monkeypatch.setattr(
        gateway, "inspect", lambda _: {"exit_code": 0, "logs": "", "process_logs": ""}
    )
    job = gateway.reconcile_completed(second)
    assert job.state == HostedHarnessJob.State.COMPLETED
    # Each call is charged once: 100 for the first, 10 for the second.
    assert harness_consumption(job)["text_sim_tokens"] == 110


@pytest.mark.django_db
def test_a_retry_whose_last_result_lands_after_cleanup_runs_nothing(
    organization, monkeypatch
):
    first = _delivered_run(organization, "run-last-lands-after-cleanup", receipts=0)
    _run_calls(first, {"scenario-1:0": 100})
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    assert _dispatched(first.job) == ["scenario-2:0"]
    # The one call the retry was for delivers its result after cleanup.
    _run_calls(first, {"scenario-2:0": 50})

    with pytest.raises(HostedHarnessError) as raised:
        register_attempt(
            first.job_id,
            endpoint_base_url="https://platform.example",
            provider_ref="sandbox-2",
        )

    assert raised.value.code == "retry_already_delivered"
    job = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    # Nothing is registered or run again: the Run ends with the attempt that delivered
    # every result, and each call is charged once.
    assert job.attempts.count() == 1
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.failure is None
    first.refresh_from_db()
    assert first.state == HostedHarnessAttempt.State.COMPLETED
    assert first.terminal_failure is None
    assert harness_consumption(job)["text_sim_tokens"] == 150
    # The workflow polls the attempt launch hands back and reads the ended Run.
    assert gateway.reconcile_completed(first).state == HostedHarnessJob.State.COMPLETED


def _relaunch(monkeypatch, gateway, first, *, lands: dict[str, int]):
    """Launch the retry of ``first``'s job, with the results in ``lands`` arriving from
    ``first`` while launch acquires the source, after cleanup and before registration."""
    client = _Daytona()
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    for name, value in (
        ("_authoring_archive_for", lambda _job: None),
        ("_platform_simulator_material", lambda: {}),
        ("_resolved_egress_domains", lambda *_args, **_kwargs: {"platform.example"}),
    ):
        monkeypatch.setattr(f"simulate.services.hosted_harness_gateway.{name}", value)

    def acquire(*_args):
        _run_calls(first, lands)
        return b"source", None

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        acquire,
    )
    job = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    launched = gateway.launch(job, endpoint_base_url="https://platform.example")
    return launched, client


@pytest.mark.django_db
def test_a_retry_launch_sends_only_the_calls_still_without_a_result(
    organization, monkeypatch
):
    first = _delivered_run(organization, "run-launch-after-cleanup", receipts=0)
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )

    second, client = _relaunch(monkeypatch, gateway, first, lands={"scenario-1:0": 100})

    assert second.attempt_number == 2
    document = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert [
        entry["execution_key"] for entry in document["metadata"]["execution_manifest"]
    ] == ["scenario-2:0"]
    assert document["scenario_count"] == 1


@pytest.mark.django_db
def test_worker_in_source_acquisition_cannot_take_a_new_rerun(
    organization, monkeypatch
):
    first = _delivered_run(organization, "launch-old-cycle", receipts=0)
    gateway = _lost_by(monkeypatch, "guest_crashed")
    job = gateway.reconcile_completed(first)
    assert job.state == HostedHarnessJob.State.RETRY_WAIT
    payload = {
        **job.payload,
        "metadata": {**job.payload["metadata"], "attempt_cycle_start": 2},
    }

    def queue_new_cycle(*_args):
        HostedHarnessJob.no_workspace_objects.filter(pk=job.pk).update(
            state=HostedHarnessJob.State.QUEUED, payload=payload
        )

    # _relaunch calls _run_calls during source acquisition, after the early read.
    monkeypatch.setattr(sys.modules[__name__], "_run_calls", queue_new_cycle)
    with pytest.raises(HostedHarnessError) as raised:
        _relaunch(monkeypatch, gateway, first, lands={})
    assert raised.value.code == "launch_cycle_superseded"
    job.refresh_from_db()
    assert job.attempts.count() == 1
    assert job.state == HostedHarnessJob.State.QUEUED
    assert job.payload == payload
    assert gateway.client.params is None


@pytest.mark.django_db
def test_a_rerun_of_a_launch_that_never_registered_still_fences_that_launch(
    organization, monkeypatch, settings
):
    from simulate.services.hosted_harness import launch_cycle, next_run_cycle

    settings.ALK_HOSTED_BUILDER_SESSION = False
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="unregistered-launch"
    )
    first_cycle = launch_cycle(job)
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _counting_client(_Daytona())
    rerun: dict[str, int] = {}

    def acquire(_acquirer, launching):
        # This launch timed out while it acquired the source. Its recovery failed the
        # job before any attempt existed, and a person ran it again meanwhile.
        HostedHarnessJob.no_workspace_objects.filter(pk=launching.pk).update(
            state=HostedHarnessJob.State.FAILED
        )
        stored = HostedHarnessJob.no_workspace_objects.get(pk=launching.pk)
        assert stored.current_attempt_number == 0
        rerun.update(next_run_cycle(stored))
        HostedHarnessJob.no_workspace_objects.filter(pk=launching.pk).update(
            state=HostedHarnessJob.State.QUEUED,
            payload={
                **stored.payload,
                "metadata": {**(stored.payload.get("metadata") or {}), **rerun},
            },
        )
        return b"source", launching.payload["source"]["commit_sha"]

    monkeypatch.setattr(HostedSourceAcquirer, "acquire", acquire)
    with pytest.raises(HostedHarnessError) as raised:
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    # The rerun's retry budget starts where the timed-out launch's did; only its fence
    # moved on, and the old launch registers and provisions nothing for it.
    assert raised.value.code == "launch_cycle_superseded"
    assert rerun["attempt_cycle_start"] == first_cycle
    assert gateway.client.created == []
    assert job.attempts.count() == 0
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.QUEUED
    assert launch_cycle(job) == first_cycle + 1


@pytest.mark.django_db(transaction=True)
def test_stale_workflow_failure_leaves_queued_calls_alone(
    organization, temporal_test_server_options
):
    import asyncio

    from temporalio.exceptions import ApplicationError

    from simulate.services.hosted_harness import next_run_cycle
    from simulate.temporal.activities.hosted_harness_gateway import (
        record_hosted_harness_launch_failure,
    )
    from simulate.tests.test_hosted_launch_failures import (
        RefusedSourceActivities,
        _run_gateway,
    )

    attempt = _delivered_run(organization, "old-workflow-failure", receipts=0)
    job = attempt.job
    job.refresh_from_db()
    job.payload["metadata"].update(next_run_cycle(job))
    job.state = HostedHarnessJob.State.QUEUED
    job.save(update_fields=["state", "payload"])
    attempt.cleanup_verified_at = timezone.now()
    attempt.save(update_fields=["cleanup_verified_at"])
    calls = CallExecution.no_workspace_objects.filter(test_execution=job.test_execution)
    before = list(calls.order_by("pk").values_list("pk", "status", "error_message"))
    refused = RefusedSourceActivities(
        ApplicationError("old refusal", non_retryable=True)
    )
    refused.record = record_hosted_harness_launch_failure
    result = asyncio.run(
        _run_gateway(refused, str(job.id), temporal_test_server_options, cycle_start=1)
    )
    assert result.state == "superseded"
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.QUEUED
    assert job.failure is None
    assert before and before == list(
        calls.order_by("pk").values_list("pk", "status", "error_message")
    )


@pytest.mark.django_db
def test_a_retry_launch_with_every_result_in_launches_nothing(
    organization, monkeypatch
):
    first = _delivered_run(organization, "run-launch-all-in", receipts=0)
    _run_calls(first, {"scenario-1:0": 100})
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )

    launched, client = _relaunch(
        monkeypatch, gateway, first, lands={"scenario-2:0": 50}
    )

    # Launch hands back the attempt that delivered every result, and no sandbox exists.
    assert launched.id == first.id
    assert client.params is None
    job = gateway.reconcile_completed(launched)
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.attempts.count() == 1
    assert harness_consumption(job)["text_sim_tokens"] == 150


@pytest.mark.django_db
def test_a_replayed_launch_after_the_retry_settled_launches_nothing(
    organization, monkeypatch
):
    first = _delivered_run(organization, "run-replayed-settled-launch", receipts=0)
    _run_calls(first, {"scenario-1:0": 100})
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    launched, client = _relaunch(
        monkeypatch, gateway, first, lands={"scenario-2:0": 50}
    )
    assert launched.id == first.id
    settled = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    assert settled.state == HostedHarnessJob.State.COMPLETED

    # The launch's response is lost, and the workflow runs the launch again.
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda *_args: (b"source", None),
    )
    replayed = gateway.launch(
        HostedHarnessJob.no_workspace_objects.get(id=first.job_id),
        endpoint_base_url="https://platform.example",
    )

    # It hands back the attempt the Run ended with: nothing is registered, launched or
    # charged again, and the ended Run is left as it was.
    assert replayed.id == first.id
    assert client.params is None
    job = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    assert job.attempts.count() == 1
    assert (job.state, job.current_stage, job.terminal_at, job.payload) == (
        settled.state,
        settled.current_stage,
        settled.terminal_at,
        settled.payload,
    )
    assert harness_consumption(job)["text_sim_tokens"] == 150
    assert gateway.reconcile_completed(replayed).state == (
        HostedHarnessJob.State.COMPLETED
    )


@pytest.mark.django_db
def test_legacy_provisioning_guest_with_a_receipt_is_not_superseded(
    organization, monkeypatch
):
    from simulate.services.hosted_sandbox.e2b import E2BProcess

    attempt = _delivered_run(organization, "legacy-dispatch", receipts=1)
    HostedHarnessAttempt.no_workspace_objects.filter(pk=attempt.pk).update(
        state=HostedHarnessAttempt.State.PROVISIONING
    )
    gateway = object.__new__(HostedHarnessGateway)
    replayed = gateway.launch(attempt.job, endpoint_base_url="https://platform.example")
    assert replayed.pk == attempt.pk
    assert replayed.job.attempts.count() == 1

    # On E2B, a worker from before recovery tokens named its command's wrapper and exit
    # file by a random token of its own, and died before it saved the command id: the
    # sandbox holds no acknowledgement file at all.
    e2b = fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", e2b)
    token = uuid.uuid4().hex
    directory = "/run/futureagi/provider-commands"
    wrapper = (
        f"mkdir -p {directory}; set +e; "
        "( python -m fi.alk.harness.hosted_entrypoint /work/job.json ) "
        f"> {directory}/{token}.log 2>&1; _futureagi_code=$?; "
        f"printf '%s' \"$_futureagi_code\" > {directory}/{token}.exit; "
        'exit "$_futureagi_code"'
    )
    processes = [
        SimpleNamespace(
            pid=12,
            cmd="/bin/bash",
            args=["-l", "-c", "python -m fi.alk.harness.hosted_chat_entrypoint"],
        ),
        SimpleNamespace(pid=73, cmd="/bin/bash", args=["-l", "-c", wrapper]),
    ]

    def provider_read(path, **_kwargs):
        raise e2b.FileNotFoundException(path)

    def download_file(path, timeout=None):
        raise SandboxFileNotFoundError(path)

    provider = SimpleNamespace(
        sandbox_id="sandbox-1",
        files=SimpleNamespace(read=provider_read),
        commands=SimpleNamespace(
            list=lambda **_kwargs: processes,
            run=lambda *_a, **_kw: (_ for _ in ()).throw(
                SandboxFileNotFoundError("/run/futureagi/entrypoint-command-id")
            ),
        ),
    )
    gateway.client = _e2b()
    gateway.client.sandbox = SimpleNamespace(
        id="sandbox-1",
        fs=SimpleNamespace(download_file=download_file),
        process=E2BProcess(provider, "svc-control"),
    )
    monkeypatch.setattr(gateway, "_sync_offline_control", lambda *_: None)
    monkeypatch.setattr(gateway, "_sync_authoring_progress", lambda *_: None)
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *_, **kw: None)
    # Quiet for longer than any grace, so a guest the poll could not identify is lost.
    quiet_since = timezone.now() - timedelta(
        seconds=_DISPATCH_UNCONFIRMED_GRACE_SECONDS + 60
    )
    HostedHarnessAttempt.no_workspace_objects.filter(pk=attempt.pk).update(
        heartbeat_at=quiet_since
    )

    # The poll finds the original guest's command and observes it running, instead of
    # deleting its sandbox and running its calls again.
    assert gateway.reconcile_completed(replayed) is None
    assert not gateway.client.deleted
    replayed.refresh_from_db()
    assert replayed.state == HostedHarnessAttempt.State.PROVISIONING
    assert replayed.cleanup_verified_at is None
    assert replayed.heartbeat_at > quiet_since
    assert replayed.job.attempts.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("loss", ["worker", "reply", "ack_write"])
def test_replay_after_guest_delivers_before_command_ack(
    organization, monkeypatch, loss
):
    class WorkerDied(BaseException):
        pass

    first = _delivered_run(organization, "dispatch-claim", receipts=0)
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == HostedHarnessJob.State.RETRY_WAIT
    submit = _Process.execute_session_command
    submissions = []

    def submit_then_stop(process, session, request):
        command = submit(process, session, request)
        current = first.job.attempts.latest("attempt_number")
        submissions.append((current.pk, current.state))
        _run_calls(current, {"scenario-1:0": 100})
        if loss == "reply":
            raise TimeoutError("submission response lost")
        if loss == "worker":
            raise WorkerDied()
        return command

    upload = _Filesystem.upload_file
    failed_writes = []

    def save(fs, content, path):
        if loss == "ack_write" and path.endswith("/entrypoint-command-id"):
            if content != b"pending":
                failed_writes.append(content)
                raise OSError("acknowledgement not saved")
        upload(fs, content, path)

    monkeypatch.setattr(_Filesystem, "upload_file", save)
    monkeypatch.setattr(_Process, "execute_session_command", submit_then_stop)
    if loss != "worker":
        _relaunch(monkeypatch, gateway, first, lands={})
    else:
        with pytest.raises(WorkerDied):
            _relaunch(monkeypatch, gateway, first, lands={})
    from simulate.services.hosted_sandbox.daytona import DaytonaProcessProxy

    sandbox = gateway.client.sandbox
    sandbox.fs.download_file = lambda path, timeout: sandbox.fs.uploads[path]
    monkeypatch.setattr(
        f"{_GATEWAY}.entrypoint_command_id",
        lambda sb, _timeout: (
            sb.fs.uploads["/run/futureagi/entrypoint-command-id"].decode().strip()
        ),
    )
    get_session = Mock(
        return_value=SimpleNamespace(commands=[SimpleNamespace(id="command-1")])
    )
    sandbox.process.get_session = get_session
    polled = []

    def observe(session_id, command_id, **kwargs):
        assert (session_id, command_id) == ("alk-harness", "command-1")
        polled.append(command_id)
        return SimpleNamespace(exit_code=None, status="running")

    sandbox.process.get_session_command = observe
    sandbox.process = DaytonaProcessProxy(sandbox.process)
    assert failed_writes == ([b"command-1"] if loss == "ack_write" else [])
    # Temporal starts launch again without knowing whether submit returned.
    replayed = gateway.launch(first.job, endpoint_base_url="https://platform.example")
    assert submissions == [(replayed.pk, HostedHarnessAttempt.State.RUNNING)]
    assert replayed.attempt_number == 2
    assert replayed.cleanup_verified_at is None
    assert not gateway.client.deleted
    assert first.job.attempts.count() == 2
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(job=first.job)
    assert receipts.get().attempt_id == replayed.pk
    assert harness_consumption(replayed.job)["text_sim_tokens"] == 100

    # Poll the provider session even though neither worker saved the command id.
    get_session.reset_mock()
    polled.clear()
    monkeypatch.delattr(gateway, "inspect")
    monkeypatch.setattr(gateway, "_sync_authoring_progress", lambda *_: None)
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *_, **kw: None)
    assert gateway.reconcile_completed(replayed) is None
    get_session.assert_called_once()
    assert polled == ["command-1"]


@pytest.mark.django_db
@override_settings(ALK_HOSTED_BUILDER_SESSION=True)
def test_replay_delivers_the_waiting_build_request_once(organization, monkeypatch):
    from simulate.services import hosted_harness_gateway as service

    class WorkerDied(BaseException):
        pass

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="waiting-build"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    sandbox = gateway.client.sandbox
    monkeypatch.setattr(
        HostedSourceAcquirer, "acquire", lambda *_: (b"source", "a" * 40)
    )
    submit = Mock(wraps=sandbox.process.execute_session_command)
    monkeypatch.setattr(sandbox.process, "execute_session_command", submit)
    url = "https://platform.example"
    with (
        patch.object(service, "_ask_harness_to_build", side_effect=WorkerDied),
        pytest.raises(WorkerDied),
    ):
        gateway.launch(job, endpoint_base_url=url)

    attempt = job.attempts.get()
    assert "--await-harness" in sandbox.process.session_request.command
    requests = service.HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job_id=job.id, client_request_id=f"build-{attempt.id}"
    )
    assert not requests.exists()
    for _ in range(2):
        assert gateway.launch(job, endpoint_base_url=url).pk == attempt.pk
    assert requests.count() == 1
    submit.assert_called_once()
    assert not gateway.client.deleted


@pytest.mark.django_db
@override_settings(ALK_HOSTED_BUILDER_SESSION=True)
def test_a_poll_that_cannot_send_the_waiting_request_keeps_it_for_the_next(
    organization, monkeypatch
):
    from simulate.services import hosted_harness_gateway as service
    from simulate.services.hosted_harness import pending_follow_up

    class WorkerDied(BaseException):
        pass

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="waiting-build-poll"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    monkeypatch.setattr(
        HostedSourceAcquirer, "acquire", lambda *_: (b"source", "a" * 40)
    )
    url = "https://platform.example"
    with (
        patch.object(service, "_ask_harness_to_build", side_effect=WorkerDied),
        pytest.raises(WorkerDied),
    ):
        gateway.launch(job, endpoint_base_url=url)

    attempt = job.attempts.get()
    stale = timezone.now() - timedelta(minutes=5)
    HostedHarnessAttempt.no_workspace_objects.filter(pk=attempt.pk).update(
        heartbeat_at=stale
    )
    monkeypatch.setattr(gateway, "_sync_offline_control", lambda *_: None)
    monkeypatch.setattr(gateway, "_sync_authoring_progress", lambda *_: None)
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *_, **kw: None)
    requests = service.HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job_id=job.id, client_request_id=f"build-{attempt.id}"
    )

    # The request cannot be sent on this poll: the guest is still observed running.
    with patch.object(
        service, "_ask_harness_to_build", side_effect=RuntimeError("refused")
    ):
        assert gateway.reconcile_completed(attempt) is None
    attempt.refresh_from_db()
    stored = HostedHarnessJob.no_workspace_objects.get(pk=job.pk)
    assert pending_follow_up(stored, attempt) == "build"
    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert attempt.heartbeat_at > stale
    assert not requests.exists()
    assert not gateway.client.deleted

    # The next poll sends it once and forgets it.
    assert gateway.reconcile_completed(attempt) is None
    stored.refresh_from_db()
    assert pending_follow_up(stored, attempt) is None
    assert requests.count() == 1
    assert not gateway.client.deleted


@pytest.mark.django_db
@override_settings(ALK_HOSTED_BUILDER_SESSION=True)
@pytest.mark.parametrize("resolved", ["a" * 40, "b" * 40], ids=["same", "moved"])
def test_registration_keeps_the_source_pin_the_job_holds(
    organization, monkeypatch, resolved
):
    request = _payload()
    pinned = request["source"]["commit_sha"]
    moved = resolved != pinned
    if moved:
        # The job names only its branch, so each launch resolves the commit itself.
        request["source"].pop("commit_sha")
    job, _ = create_hosted_job(
        organization, request, idempotency_key=f"source-pin-{resolved[0]}"
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _counting_client(_Daytona())
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""

    def acquire(_acquirer, launching):
        if moved:
            # This launch has read the unpinned job. Meanwhile an overlapping launch
            # accepts the commit it resolved and pins the job; the branch then moves,
            # so this launch resolves another commit.
            stored = HostedHarnessJob.no_workspace_objects.get(pk=launching.pk)
            HostedHarnessJob.no_workspace_objects.filter(pk=launching.pk).update(
                payload={
                    **stored.payload,
                    "source": {**stored.payload["source"], "commit_sha": pinned},
                }
            )
        return b"source", resolved

    monkeypatch.setattr(HostedSourceAcquirer, "acquire", acquire)
    url = "https://platform.example"

    if moved:
        with pytest.raises(HostedHarnessError) as raised:
            gateway.launch(job, endpoint_base_url=url)
        # Registration refuses the other commit under the job's lock: the pin stays,
        # and this launch registers and provisions nothing.
        assert raised.value.code == "source_pin_changed"
        assert job.attempts.count() == 0
        assert gateway.client.created == []
    else:
        # The same commit registers and starts the guest as before.
        attempt = gateway.launch(job, endpoint_base_url=url)
        assert attempt.attempt_number == 1
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert attempt.source_digest == pinned
        assert job.attempts.count() == 1
        assert len(gateway.client.created) == 1
    job.refresh_from_db()
    assert job.payload["source"]["commit_sha"] == pinned


@pytest.mark.django_db
@override_settings(ALK_HOSTED_BUILDER_SESSION=True)
def test_registration_keeps_fields_saved_while_the_launch_prepared(
    organization, monkeypatch
):
    request = _payload()
    # Names only its branch, so the commit the launch resolves is its own edit.
    request["source"].pop("commit_sha")
    job, _ = create_hosted_job(organization, request, idempotency_key="source-merge")
    commit = "b" * 40
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _counting_client(_Daytona())
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    # Seeded, so the launch marks the job's metadata as well.
    monkeypatch.setattr(f"{_GATEWAY}._authoring_archive_for", lambda _job: None)
    monkeypatch.setattr(f"{_GATEWAY}._seed_contract_for", lambda _job: b"{}")

    def acquire(_acquirer, launching):
        # This launch has read the job. Meanwhile the agent's subfolder and its config
        # are saved to the stored row, in sections the launch edits too.
        stored = HostedHarnessJob.no_workspace_objects.get(pk=launching.pk)
        HostedHarnessJob.no_workspace_objects.filter(pk=launching.pk).update(
            payload={
                **stored.payload,
                "source": {**stored.payload["source"], "subfolder": "app"},
                "agent": {**stored.payload["agent"], "config": {"language": "en"}},
            }
        )
        return b"source", commit

    monkeypatch.setattr(HostedSourceAcquirer, "acquire", acquire)
    # The launch merges its edits into the locked row before sandbox creation; it stops
    # once that has committed.
    with (
        patch.object(
            HostedHarnessGateway,
            "_delete_superseded_attempts_by_ids",
            side_effect=_Stopped,
        ),
        pytest.raises(_Stopped),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example")

    job.refresh_from_db()
    assert gateway.client.created == []
    # What was saved meanwhile stays, and the launch's own edits land beside it.
    assert job.payload["source"]["subfolder"] == "app"
    assert job.payload["agent"]["config"] == {"language": "en"}
    assert job.payload["source"]["commit_sha"] == commit
    assert job.payload["metadata"]["seeded_contract"] is True


def _with_infrastructure_budget(attempt: HostedHarnessAttempt, budget: int) -> None:
    payload = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id).payload
    HostedHarnessJob.no_workspace_objects.filter(id=attempt.job_id).update(
        payload={
            **payload,
            "retry": {**payload["retry"], "max_infrastructure_attempts": budget},
        }
    )


def _relaunch_with_submission(monkeypatch, organization, key: str, submit):
    """A retry launched with ``submit`` in place of the provider's session execute, with
    infrastructure budget left for another retry after it."""
    first = _delivered_run(organization, key, receipts=0)
    _with_infrastructure_budget(first, 3)
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == HostedHarnessJob.State.RETRY_WAIT
    monkeypatch.setattr(_Process, "execute_session_command", submit)
    launched, _client = _relaunch(monkeypatch, gateway, first, lands={})
    launched.refresh_from_db()
    return gateway, launched


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("refusal", "retried"),
    [
        (
            SandboxProviderError(
                "Organization is suspended: Depleted credits", status_code=403
            ),
            False,
        ),
        (
            SandboxCommandNotSentError(
                "isolation probe failed before the command was sent"
            ),
            True,
        ),
    ],
    ids=["provider-4xx", "not-sent"],
)
def test_a_refused_dispatch_takes_its_claim_back_and_fails_now(
    organization, monkeypatch, refusal, retried
):
    submissions = []

    def refuse(_process, _session, request):
        submissions.append(request)
        raise refusal

    _gateway, launched = _relaunch_with_submission(
        monkeypatch, organization, f"refused-dispatch-{retried}", refuse
    )

    # Nothing started, so the attempt is not left running as an unconfirmed dispatch.
    assert len(submissions) == 1
    assert launched.attempt_number == 2
    assert launched.state == HostedHarnessAttempt.State.FAILED
    assert launched.cleanup_verified_at is not None
    failure = launched.terminal_failure
    assert failure["code"] == "sandbox_launch_failed"
    assert failure["message"] == "sandbox failed before the guest entrypoint started"
    job = HostedHarnessJob.no_workspace_objects.get(id=launched.job_id)
    assert job.attempts.count() == 2
    if retried:
        # A failure before the send keeps the bounded retry.
        assert job.state == HostedHarnessJob.State.RETRY_WAIT
    else:
        # A 4xx fails now, with budget left, and keeps the provider's diagnosis.
        assert job.state == HostedHarnessJob.State.FAILED
        assert failure["details"]["provider_status_code"] == 403
        reason = failure["details"]["provider_reason"]
        assert reason == "organization_suspended_depleted_credits"


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=900)
@pytest.mark.parametrize("earlier_expiry", [False, True])
@pytest.mark.parametrize(
    "lost",
    [
        SandboxProviderError("bad gateway", status_code=502),
        TimeoutError("submission timed out"),
    ],
    ids=["provider-5xx", "timeout"],
)
def test_an_unconfirmed_dispatch_expires_after_its_grace_and_retries(
    organization, monkeypatch, lost, earlier_expiry
):
    from simulate.services.hosted_sandbox.daytona import DaytonaProcessProxy

    def lose_reply(_process, _session, _request):
        raise lost

    key = f"unconfirmed-dispatch-{type(lost).__name__}"
    gateway, launched = _relaunch_with_submission(
        monkeypatch, organization, key, lose_reply
    )
    # The command may have started: the claim stands, and the sandbox is polled.
    assert launched.state == HostedHarnessAttempt.State.RUNNING
    claimed_at = launched.heartbeat_at
    assert claimed_at is not None

    # No command id was saved, and the provider's session holds none.
    sandbox = gateway.client.sandbox
    sandbox.fs.download_file = lambda path, timeout: sandbox.fs.uploads[path]
    monkeypatch.setattr(
        f"{_GATEWAY}.entrypoint_command_id",
        lambda sb, _timeout: (
            sb.fs.uploads["/run/futureagi/entrypoint-command-id"].decode().strip()
        ),
    )
    get_session = Mock(return_value=SimpleNamespace(commands=[]))
    sandbox.process.get_session = get_session
    sandbox.process = DaytonaProcessProxy(sandbox.process)
    monkeypatch.delattr(gateway, "inspect")
    monkeypatch.setattr(gateway, "_sync_offline_control", lambda *_: None)
    monkeypatch.setattr(gateway, "_sync_authoring_progress", lambda *_: None)

    # Within the grace the poll waits, and does not refresh the claim's heartbeat.
    assert gateway.reconcile_completed(launched) is None
    launched.refresh_from_db()
    assert launched.state == HostedHarnessAttempt.State.RUNNING
    assert launched.heartbeat_at == claimed_at

    # Once the grace from the claim has passed, the attempt is lost and retried, long
    # before its lease would end.
    updates = (
        {"expires_at": timezone.now() - timedelta(seconds=1)}
        if earlier_expiry
        else {
            "heartbeat_at": claimed_at
            - timedelta(seconds=_DISPATCH_UNCONFIRMED_GRACE_SECONDS + 1)
        }
    )
    HostedHarnessAttempt.no_workspace_objects.filter(pk=launched.pk).update(**updates)
    launched.refresh_from_db()
    if not earlier_expiry:
        assert launched.expires_at > timezone.now()
    job = gateway.reconcile_completed(launched)

    assert job.state == HostedHarnessJob.State.RETRY_WAIT
    launched.refresh_from_db()
    assert launched.terminal_failure["code"] == "sandbox_unreachable"
    assert launched.cleanup_verified_at is not None
    assert job.attempts.count() == 2


@pytest.mark.django_db
def test_a_replayed_launch_hands_back_the_attempt_it_started(organization, monkeypatch):
    first = _delivered_run(organization, "run-replayed-started-launch", receipts=0)
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    second, client = _relaunch(monkeypatch, gateway, first, lands={"scenario-1:0": 100})
    assert second.attempt_number == 2
    assert second.state == HostedHarnessAttempt.State.RUNNING
    client.params = None

    # The launch's response is lost while the retry's guest runs, and the workflow runs
    # the launch again.
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda *_args: (b"source", None),
    )
    replayed = gateway.launch(
        HostedHarnessJob.no_workspace_objects.get(id=first.job_id),
        endpoint_base_url="https://platform.example",
    )

    # The running retry is handed back, not superseded by a third attempt.
    assert replayed.id == second.id
    assert client.params is None
    job = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    assert job.current_attempt_number == 2
    assert job.attempts.count() == 2
    second.refresh_from_db()
    assert second.state == HostedHarnessAttempt.State.RUNNING


@pytest.mark.django_db
@pytest.mark.parametrize("stage", ["failed", "canceled"])
def test_a_late_guest_ending_settled_at_registration_leaves_the_attempt_ended(
    organization, monkeypatch, stage
):
    first = _delivered_run(organization, f"run-late-{stage}-ending", receipts=0)
    _run_calls(first, {"scenario-1:0": 100})
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    # After cleanup, the guest's own ending lands, then the last result.
    _deliver_terminal(first, stage)
    _run_calls(first, {"scenario-2:0": 50})

    with pytest.raises(HostedHarnessError) as raised:
        register_attempt(
            first.job_id,
            endpoint_base_url="https://platform.example",
            provider_ref="sandbox-2",
        )

    assert raised.value.code == "retry_already_delivered"
    ended = {
        "failed": HostedHarnessAttempt.State.FAILED,
        "canceled": HostedHarnessAttempt.State.CANCELED,
    }[stage]
    first.refresh_from_db()
    # The guest's ending is its own, and the attempt is over, not left finalizing.
    assert first.terminal_stage == stage
    assert first.state == ended
    job = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    assert job.state == ended
    assert job.attempts.count() == 1


@pytest.mark.django_db(transaction=True)
def test_a_last_result_racing_the_retry_registration_settles_one_way(
    organization, monkeypatch
):
    """A receipt and a registration lock the same attempt and job; whichever goes
    first, the other sees what it did. (The two can't be forced into the narrow window
    inside one locking statement, so this checks the outcome, not the lock order.)"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal", lambda _id: True
    )
    first = _delivered_run(organization, "run-race-registration", receipts=0)
    _run_calls(first, {"scenario-1:0": 100})
    gateway = _lost_by(monkeypatch, "guest_crashed")
    assert gateway.reconcile_completed(first).state == (
        HostedHarnessJob.State.RETRY_WAIT
    )
    barrier = Barrier(2)

    def race(step, done: str) -> str:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                step()
            except HostedHarnessError as exc:
                return exc.code
            return done
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        landed = pool.submit(
            race, lambda: _run_calls(first, {"scenario-2:0": 50}), "landed"
        )
        registered = pool.submit(
            race,
            lambda: register_attempt(
                first.job_id,
                endpoint_base_url="https://platform.example",
                provider_ref="sandbox-2",
            ),
            "registered",
        )
        outcome = (landed.result(timeout=60), registered.result(timeout=60))

    job = HostedHarnessJob.no_workspace_objects.get(id=first.job_id)
    if outcome[1] == "retry_already_delivered":
        # The result landed first: the Run ends with it, and nothing runs again.
        assert outcome[0] == "landed"
        assert job.state == HostedHarnessJob.State.COMPLETED
        assert job.attempts.count() == 1
    else:
        # The retry registered first: the late result of the superseded attempt is
        # refused, and the retry runs that call.
        assert outcome == ("attempt_superseded", "registered")
        assert job.current_attempt_number == 2
        assert _dispatched(job) == ["scenario-2:0"]


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("lands", [True, False], ids=["last-lands", "still-missing"])
def test_a_later_poll_keeps_a_completed_ending_the_guest_already_sent(
    organization, monkeypatch, lands
):
    attempt = _delivered_run(organization, f"run-kept-ending-{lands}", receipts=1)
    gateway = _lost_by(monkeypatch, "sandbox_unreachable")
    # Poll 1: the guest is running and sends its completed ending.
    monkeypatch.setattr(gateway, "inspect", lambda _: {"exit_code": None})
    _deliver_terminal(attempt, "completed")
    assert gateway.reconcile_completed(attempt) is None

    # Poll 2: the sandbox is unreachable with a result still missing, and its delete is
    # still in progress.
    def unreachable(_attempt):
        raise SandboxProviderError("toolbox unavailable", status_code=502)

    def delete_in_progress(_attempt, **_kwargs):
        raise SandboxConflictError("sandbox state change in progress", status_code=409)

    monkeypatch.setattr(gateway, "inspect", unreachable)
    monkeypatch.setattr(gateway, "_delete_and_record", delete_in_progress)
    assert gateway.reconcile_completed(attempt) is None
    if lands:
        _receive(
            attempt,
            HostedHarnessExecution.no_workspace_objects.get(
                job_id=attempt.job_id, execution_key="scenario-2:0"
            ),
        )

    # Poll 3: the sandbox is gone.
    def gone(_attempt):
        raise SandboxNotFoundError("sandbox not found", status_code=404)

    monkeypatch.setattr(gateway, "inspect", gone)
    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    if lands:
        # Every result is in: the guest's own completed ending is the Run's, with no failure.
        assert job.state == HostedHarnessJob.State.COMPLETED
        assert job.failure is None
        assert attempt.terminal_failure is None
        assert (attempt.terminal_event_received, attempt.terminal_stage) == (
            True,
            "completed",
        )
        assert job.attempts.count() == 1
    else:
        # A result never arrived: the platform's failure stands.
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.failure["code"] == "sandbox_unreachable"


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("ending", ["gone", "deleted"])
def test_a_completed_ending_outlasts_two_unreachable_polls_before_the_last_result(
    organization, monkeypatch, ending
):
    attempt = _delivered_run(organization, f"run-two-unreachable-{ending}", receipts=1)
    gateway = _lost_by(monkeypatch, "sandbox_unreachable")
    deleted = gateway._delete_and_record
    _deliver_terminal(attempt, "completed")

    def delete_in_progress(_attempt, **_kwargs):
        raise SandboxConflictError("sandbox state change in progress", status_code=409)

    monkeypatch.setattr(gateway, "_delete_and_record", delete_in_progress)
    # Two polls, 15 s apart, find the sandbox unreachable with a result still missing and
    # its delete still in progress.
    assert gateway.reconcile_completed(attempt) is None
    assert gateway.reconcile_completed(attempt) is None
    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "sandbox_unreachable"
    assert attempt.terminal_failure["details"]["guest_stage"] == "completed"

    _receive(
        attempt,
        HostedHarnessExecution.no_workspace_objects.get(
            job_id=attempt.job_id, execution_key="scenario-2:0"
        ),
    )
    # The next poll finds the sandbox gone, or still unreachable with its delete verified.
    if ending == "gone":

        def gone(_attempt):
            raise SandboxNotFoundError("sandbox not found", status_code=404)

        monkeypatch.setattr(gateway, "inspect", gone)
    else:
        monkeypatch.setattr(gateway, "_delete_and_record", deleted)
    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    # Every result is in: the guest's own completed ending is the Run's, with no failure.
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.failure is None
    assert attempt.terminal_failure is None
    assert (attempt.terminal_event_received, attempt.terminal_stage) == (
        True,
        "completed",
    )
    assert attempt.state == HostedHarnessAttempt.State.COMPLETED
    assert job.attempts.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("ending", [None, "before_receipt", "after_receipt"])
def test_last_result_after_terminal_cleanup_settles_without_another_poll(
    organization, monkeypatch, ending
):
    from simulate.services.hosted_harness_ingestion import ingest_event_batch

    attempt = _delivered_run(organization, "late-result-alone", receipts=1)
    job = HostedHarnessJob.no_workspace_objects.get(pk=attempt.job_id)
    job.payload["retry"]["max_infrastructure_attempts"] = 1
    job.save(update_fields=["payload"])
    gateway = _lost_by(monkeypatch, "sandbox_disappeared")
    assert gateway.reconcile_completed(attempt).state == HostedHarnessJob.State.FAILED

    def deliver_ending():
        payload = {"stage": "completed"}
        event = {
            "type": "terminal",
            "event_id": str(uuid.uuid4()),
            "job_id": str(job.pk),
            "attempt_id": str(attempt.pk),
            "attempt_number": attempt.attempt_number,
            "sequence": 1,
            "emitted_at": timezone.now(),
            "stage": "completed",
            "payload": payload,
            "digest": canonical_digest(payload),
        }
        stage = {"from": "running", "to": "finalizing"}
        progress = {
            **event,
            "type": "stage_changed",
            "event_id": str(uuid.uuid4()),
            "stage": "finalizing",
            "payload": stage,
            "digest": canonical_digest(stage),
        }
        event["sequence"] = 2
        assert ingest_event_batch(attempt, [progress, event])["rejected"] == []
        attempt.refresh_from_db()
        assert attempt.state != HostedHarnessAttempt.State.FINALIZING

    if ending == "before_receipt":
        deliver_ending()
    _run_calls(attempt, {"scenario-2:0": 50})
    if ending == "after_receipt":
        deliver_ending()
    job.refresh_from_db()
    attempt.refresh_from_db()
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.failure is None
    assert job.current_stage == "completed"
    assert attempt.state == HostedHarnessAttempt.State.COMPLETED
    assert gateway.reconcile_completed(attempt).state == job.state


@pytest.mark.django_db
def test_a_late_last_result_takes_the_failed_run_along(organization, monkeypatch):
    attempt = _delivered_run(organization, "late-result-run-follows", receipts=1)
    _with_infrastructure_budget(attempt, 1)
    gateway = _lost_by(monkeypatch, "sandbox_disappeared")
    job = gateway.reconcile_completed(attempt)
    assert job.state == HostedHarnessJob.State.FAILED
    job.test_execution.refresh_from_db()
    assert job.test_execution.status == TestExecution.ExecutionStatus.FAILED

    _run_calls(attempt, {"scenario-2:0": 50})

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.COMPLETED
    # The Run is not left failed under a completed job: it is scored from its calls.
    job.test_execution.refresh_from_db()
    assert job.test_execution.status == TestExecution.ExecutionStatus.EVALUATING
    assert job.test_execution.error_reason is None
    assert job.test_execution.completed_at is None


@pytest.mark.django_db
def test_a_late_guest_failure_never_demotes_a_completed_run(organization, monkeypatch):
    attempt = _delivered_run(organization, "late-failure-completed-run", receipts=2)
    gateway = _lost_by(monkeypatch, "sandbox_disappeared")
    # Every result is in, so the platform keeps the Run without the guest's ending.
    job = gateway.reconcile_completed(attempt)
    assert job.state == HostedHarnessJob.State.COMPLETED
    job.test_execution.refresh_from_db()
    run_status = job.test_execution.status
    assert run_status != TestExecution.ExecutionStatus.FAILED

    # The guest's own failed ending lands after cleanup, through event ingestion.
    attempt.refresh_from_db()
    ended = attempt.state
    failure = {
        "domain": "agent",
        "stage": "running",
        "code": "guest_failed",
        "message": "the guest ended failed",
    }
    payload = {"stage": "failed", "failure": failure}
    ending = {
        "type": "terminal",
        "event_id": str(uuid.uuid4()),
        "job_id": str(job.pk),
        "attempt_id": str(attempt.pk),
        "attempt_number": attempt.attempt_number,
        "sequence": 1,
        "emitted_at": timezone.now(),
        "stage": "failed",
        "payload": payload,
        "digest": canonical_digest(payload),
    }
    assert ingest_event_batch(attempt, [ending])["rejected"] == []

    # The failure stays on the attempt's record for diagnostics.
    attempt.refresh_from_db()
    assert attempt.terminal_event_received is True
    assert (attempt.terminal_stage, attempt.terminal_failure) == ("failed", failure)
    assert attempt.state == ended

    # A poll that was already in flight records the sandbox's absence again.
    recorded = record_cleanup(
        attempt.id,
        provider_ref=str(attempt.provider_ref),
        verified_absent=True,
        details={"provider": "test"},
    )

    job.refresh_from_db()
    for settled in (recorded, job):
        assert settled.state == HostedHarnessJob.State.COMPLETED
        assert settled.failure is None
    job.test_execution.refresh_from_db()
    assert job.test_execution.status == run_status
    assert HostedHarnessAttempt.no_workspace_objects.get(pk=attempt.pk).state == ended


@pytest.mark.django_db
def test_a_poll_replayed_after_a_late_ending_and_result_reads_them(
    organization, monkeypatch
):
    attempt = _delivered_run(organization, "run-replayed-poll", receipts=1)
    payload = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id).payload
    # The last attempt the budget allows.
    HostedHarnessJob.no_workspace_objects.filter(id=attempt.job_id).update(
        payload={
            **payload,
            "retry": {**payload["retry"], "max_infrastructure_attempts": 1},
        }
    )
    gateway = _lost_by(monkeypatch, "sandbox_disappeared")
    assert gateway.reconcile_completed(attempt).state == HostedHarnessJob.State.FAILED

    # The guest's completed ending and its last result land after cleanup, and the poll's
    # response was lost, so the workflow polls the attempt again.
    _receive(
        attempt,
        HostedHarnessExecution.no_workspace_objects.get(
            job_id=attempt.job_id, execution_key="scenario-2:0"
        ),
    )
    _deliver_terminal(attempt, "completed")
    job = gateway.reconcile_completed(attempt)

    assert job.state == HostedHarnessJob.State.COMPLETED
    assert job.failure is None
    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.COMPLETED


@pytest.mark.django_db
@override_settings(ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS=0)
@pytest.mark.parametrize("code", ["sandbox_disappeared", "sandbox_unreachable"])
def test_a_guest_failure_landing_while_the_provider_is_asked_stays_failed(
    organization, monkeypatch, code
):
    attempt = _delivered_run(
        organization, f"run-failed-during-inspect-{code}", receipts=2
    )
    gateway = _lost_by(monkeypatch, code)
    loss = _LOSSES[code]

    def inspect(_attempt):
        # The guest's failed ending lands while the provider call is in flight.
        _deliver_terminal(attempt, "failed")
        raise loss

    monkeypatch.setattr(gateway, "inspect", inspect)

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert job.state == HostedHarnessJob.State.FAILED
    assert attempt.terminal_stage == "failed"
    assert attempt.terminal_reason != "terminal_event_lost"
    assert job.attempts.count() == 1


@pytest.mark.django_db
def test_a_crash_retry_that_runs_out_scores_the_run_from_its_calls(
    organization, monkeypatch
):
    first = _delivered_run(organization, "run-loss-spent", receipts=1)
    gateway = _lost_by(monkeypatch, "guest_crashed")
    gateway.reconcile_completed(first)
    # The retry, the last the budget allows, crashes before the one call it was sent.
    second = register_attempt(
        first.job_id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-2",
    ).attempt

    job = gateway.reconcile_completed(second)

    assert job.state == HostedHarnessJob.State.FAILED
    assert job.failure["code"] == "guest_crashed"
    statuses = dict(
        HostedHarnessExecution.no_workspace_objects.filter(job=job).values_list(
            "execution_key", "call_execution__status"
        )
    )
    assert statuses == {
        "scenario-1:0": CallExecution.CallStatus.COMPLETED,
        "scenario-2:0": CallExecution.CallStatus.FAILED,
    }
    # As after an in-run re-run, the Run is scored from the call that has its result.
    job.test_execution.refresh_from_db()
    assert job.test_execution.status == "evaluating"


@pytest.mark.django_db(transaction=True)
def test_fresh_lease_starts_chat_once_for_concurrent_messages(
    organization, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    from simulate.services.hosted_harness_conversation import ensure_conversation
    from simulate.services.hosted_harness_gateway import _CHAT_SESSION

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="fresh-chat")
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    ).attempt
    attempt.provider_ref = "sandbox-1"
    attempt.state = HostedHarnessAttempt.State.RUNNING
    attempt.save()
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash"},
    )
    barrier = Barrier(2)

    def start():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return gateway.ensure_conversation_runtime(
                job,
                conversation=conversation,
                endpoint_base_url="https://platform.example",
            ).state
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(start) for _ in range(2)]
        states = [future.result(timeout=30) for future in futures]
    # The loser of the start claim waits on it instead of launching a second process; the
    # lease stays starting until the launched process polls.
    assert states == ["starting", "starting"]
    assert client.sandbox.process.sessions == [_CHAT_SESSION]
    assert "hosted_chat_entrypoint" in client.sandbox.process.session_request.command
    assert (
        client.sandbox.process.session_request.env["ALK_HARNESS_MODEL"]
        == "gemini-3.7-flash"
    )
    # A build runs as a chat turn: its spend is in the chat's ledger, which the attempt's
    # cleanup reads.
    assert (
        client.sandbox.process.session_request.env["ALK_SPEND_JOURNAL"]
        == "/work/builder-cost.json"
    )
    assert client.deleted is False
    # What the builder writes after the lock-down stays the harness's own: the workspace is
    # closed before chat starts, and chat writes with a private umask.
    prepare = next(
        call for call in client.sandbox.process.exec_calls if "/work/authoring" in call
    )
    assert "chmod -R go-rwx /work/authoring" in prepare
    assert client.sandbox.process.session_request.command.startswith("umask 077 && ")


@pytest.mark.django_db
def test_chat_sandbox_job_document_omits_server_only_chat_state(
    organization, monkeypatch
):
    from simulate.services.hosted_harness_conversation import ensure_conversation

    job, _ = create_hosted_job(organization, _payload(), idempotency_key="chat-doc")
    job.payload = {
        **job.payload,
        "metadata": {
            **(job.payload.get("metadata") or {}),
            **_chat_state_payload()["metadata"],
        },
    }
    # A finished job's chat gets a sandbox of its own, sent the job document.
    job.state = HostedHarnessJob.State.FAILED
    job.current_stage = "failed"
    job.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    conversation = ensure_conversation(job)
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    for name, value in (
        ("load_workspace_archive", lambda _conversation: None),
        ("_authoring_archive_for", lambda _job: None),
        ("_platform_simulator_material", lambda: {}),
        ("_resolved_egress_domains", lambda *_args, **_kwargs: {"platform.example"}),
    ):
        monkeypatch.setattr(f"simulate.services.hosted_harness_gateway.{name}", value)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda *_: (b"source", None),
    )

    gateway.ensure_conversation_runtime(
        job, conversation=conversation, endpoint_base_url="https://platform.example"
    )

    document = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert "conversation_checkpoints" not in document["metadata"]
    assert "draft_saves" not in document["metadata"]
    assert list(_alk_secret_paths(document)) == []


@pytest.mark.django_db
def test_hosted_execution_cancel_signals_workflow_without_deleting_sandbox(
    organization, monkeypatch
):
    from simulate.models import RunTest, TestExecution
    from simulate.views.run_test import TestExecutionCancelView

    run = RunTest.objects.create(name="Cancel hosted run", organization=organization)
    execution = TestExecution.objects.create(run_test=run)
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="cancel-workflow"
    )
    job.test_execution = execution
    job.save(update_fields=["test_execution"])
    signaled = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: signaled.append(job_id),
    )
    with patch.object(HostedHarnessGateway, "cancel") as delete_fallback:
        result = TestExecutionCancelView()._cancel_with_temporal(execution)
    assert result["success"] is True
    assert signaled == [str(job.id)]
    delete_fallback.assert_not_called()
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CLEANING_UP
    assert job.cancel_reason == "user_canceled"


_OBSERVE_NAMES = (
    "HARNESS_OBSERVABILITY",
    "HARNESS_OBSERVABILITY_API_KEY",
    "HARNESS_OBSERVABILITY_SECRET_KEY",
    "HARNESS_OBSERVABILITY_PROJECT",
    "HARNESS_OBSERVABILITY_URL",
    "FI_API_KEY",
    "FI_SECRET_KEY",
    "FI_HARNESS_PROJECT",
)


def _set_observe_env(
    monkeypatch, flag, *, api_key="observe-key", secret="observe-secret"
):
    for name in _OBSERVE_NAMES:
        monkeypatch.delenv(name, raising=False)
    if flag is not None:
        monkeypatch.setenv("HARNESS_OBSERVABILITY", flag)
    if api_key:
        monkeypatch.setenv("FI_API_KEY", api_key)
        monkeypatch.setenv("HARNESS_OBSERVABILITY_API_KEY", f"harness-{api_key}")
    if secret:
        monkeypatch.setenv("FI_SECRET_KEY", secret)
        monkeypatch.setenv("HARNESS_OBSERVABILITY_SECRET_KEY", f"harness-{secret}")
    monkeypatch.setenv("FI_HARNESS_PROJECT", "hosted-harness")


@pytest.mark.parametrize(
    "flag", [None, "", "off", "0", "false", "maybe", "on", "ON ", "true", "1", " Yes "]
)
def test_platform_simulator_material_keeps_the_harness_untraced(monkeypatch, flag):
    _set_observe_env(monkeypatch, flag)

    values = _platform_simulator_material()

    # A hosted run grades without the Observe keys, so they stay on the platform, and
    # self-tracing, which needs them, stays off whatever the deployment asks for.
    assert "FI_API_KEY" not in values
    assert "FI_SECRET_KEY" not in values
    assert "FI_BASE_URL" not in values
    assert "FI_HARNESS_PROJECT" not in values
    assert "HARNESS_OBSERVABILITY_API_KEY" not in values
    assert "HARNESS_OBSERVABILITY_SECRET_KEY" not in values
    assert "observe-key" not in values.values()
    assert "observe-secret" not in values.values()
    assert "harness-observe-key" not in values.values()
    assert "harness-observe-secret" not in values.values()
    assert values["HARNESS_OBSERVABILITY_PROJECT"] == "hosted-harness"
    assert values["HARNESS_OBSERVABILITY"] == "off"


def test_platform_simulator_material_falls_back_when_observability_project_is_whitespace(
    monkeypatch,
):
    _set_observe_env(monkeypatch, "off")
    monkeypatch.setenv("HARNESS_OBSERVABILITY_PROJECT", "   ")

    values = _platform_simulator_material()

    assert values["HARNESS_OBSERVABILITY_PROJECT"] == "hosted-harness"

    monkeypatch.setenv("HARNESS_OBSERVABILITY_PROJECT", "  custom-project  ")
    values = _platform_simulator_material()

    assert values["HARNESS_OBSERVABILITY_PROJECT"] == "custom-project"


def test_the_collector_host_is_not_added_for_the_harness(monkeypatch):
    monkeypatch.setenv("ALK_HOSTED_FI_BASE_URL", "https://collector.example.test")
    payload = {
        "agent": {"connector": "auto"},
        "security": {"allowed_egress_domains": []},
    }

    # The address still travels; the harness has no keys to call it with, so its
    # host is not added to the egress list on the harness's account.
    for flag in (None, "off", "on"):
        _set_observe_env(monkeypatch, flag)
        values = _platform_simulator_material()
        assert "FI_BASE_URL" not in values
        assert values["HARNESS_OBSERVABILITY_URL"] == "https://collector.example.test"
        assert "collector.example.test" not in _resolved_egress_domains(
            payload,
            {},
            values,
            None,
            browser_sites=[],
        )


def test_platform_simulator_prefers_public_callback_for_hosted_observability(
    monkeypatch,
):
    monkeypatch.delenv("HARNESS_OBSERVABILITY_URL", raising=False)
    monkeypatch.delenv("ALK_HOSTED_FI_BASE_URL", raising=False)
    monkeypatch.setenv("HARNESS_PUBLIC_BASE_URL", "https://platform.example.test")
    monkeypatch.setenv("FI_BASE_URL", "http://backend:80")

    values = _platform_simulator_material()

    assert "FI_BASE_URL" not in values
    assert values["HARNESS_OBSERVABILITY_URL"] == "https://platform.example.test"


def test_platform_simulator_prefers_harness_observability_url_and_project(monkeypatch):
    monkeypatch.setenv(
        "HARNESS_OBSERVABILITY_URL", "https://internal-observe.example.test"
    )
    monkeypatch.setenv("HARNESS_OBSERVABILITY_PROJECT", "harness-obs-proj")
    monkeypatch.setenv("ALK_HOSTED_FI_BASE_URL", "https://collector.example.test")
    monkeypatch.setenv("FI_HARNESS_PROJECT", "legacy-proj")

    values = _platform_simulator_material()

    assert (
        values["HARNESS_OBSERVABILITY_URL"] == "https://internal-observe.example.test"
    )
    assert values["HARNESS_OBSERVABILITY_PROJECT"] == "harness-obs-proj"
    assert "FI_BASE_URL" not in values
    assert "FI_HARNESS_PROJECT" not in values


# ---------------------------------------------------------------------------
# Observability export decided at launch
# ---------------------------------------------------------------------------

_GATEWAY = "simulate.services.hosted_harness_gateway"
_EXPORT_SNAPSHOT = "alk-hosted-v1"
_COLLECTOR = "https://collector.example.com"
_EXPORT_API_KEY = "export-api-key-0001"
_EXPORT_SECRET_KEY = "export-secret-key-0001"
_LEAK_SENTINEL = "LEAK-SENTINEL-DO-NOT-LOG"
_INGEST_API_ALIAS = "FI_SIMULATION_INGEST_API_KEY"
_INGEST_SECRET_ALIAS = "FI_SIMULATION_INGEST_SECRET_KEY"
_INGEST_PAIR = {
    _INGEST_API_ALIAS: _EXPORT_API_KEY,
    _INGEST_SECRET_ALIAS: _EXPORT_SECRET_KEY,
}


class _ExportCredentials(NamedTuple):
    api_key: str
    secret_key: str
    enabled: bool


class _CredentialsThatFailAfterTheKeys:
    """Hands out both key values, then fails when asked whether the key is enabled."""

    api_key = _EXPORT_API_KEY
    secret_key = _EXPORT_SECRET_KEY

    @property
    def enabled(self):
        raise RuntimeError(_LEAK_SENTINEL)


class _Logs:
    """Stands in for the module's structlog logger and keeps what it was told."""

    def __init__(self):
        self.records = []

    def __getattr__(self, level):
        def log(event, *args, **kwargs):
            self.records.append((level, event, kwargs))

        return log

    def events(self, name):
        return [(level, kw) for level, event, kw in self.records if event == name]

    def text(self):
        return repr(self.records)


class _OrderedDaytona(_Daytona):
    """A sandbox client that writes sandbox creation and every upload into one list."""

    def __init__(self, events):
        super().__init__()
        self.events = events
        stored = self.sandbox.fs.upload_file

        def upload(content, path):
            events.append(("upload", path))
            stored(content, path)

        self.sandbox.fs.upload_file = upload

    def create(self, params, **kwargs):
        self.events.append(("create", None))
        return super().create(params, **kwargs)


class _StopAfterJobJson(Exception):
    pass


class _StoppingFilesystem(_Filesystem):
    """Keeps the uploads, then ends the call once the job document is in."""

    def upload_file(self, content, path):
        super().upload_file(content, path)
        if path == "/work/job.json":
            raise _StopAfterJobJson


def _mark_text(mark):
    return mark.get("OTEL_RESOURCE_ATTRIBUTES", "")


class _ExportWorld:
    """A launchable job and every collaborator the export decision reads, at its seam.

    The database holds the agent, its observability row, the observability project and the
    job. The three producers owned by other tickets (the agent summary, the hidden
    simulation project and the key resolver) are stand-ins that record how they were
    called; the hidden project's row is made in the database when the stand-in is called.
    With ``hidden="real"`` the hidden project is made by the real function instead. With
    ``summary="real"`` the agent's setup is read from the versions the test stores.
    """

    def __init__(
        self,
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        *,
        tag="a",
        bind="metadata",
        instrumentation="opentelemetry",
        kind="source",
        declared=None,
        provider="enabled",
        project="live",
        snapshot_setting=_EXPORT_SNAPSHOT,
        measure_setting=_EXPORT_SNAPSHOT,
        collector=_COLLECTOR,
        credentials="ok",
        summary="stub",
        summary_raises=False,
        hidden="ok",
        cap_at_baseline=False,
        base_domains=("ingest.example.com",),
        customer_domains=("agent.example.com",),
        stale_mark=None,
        library_missing=(),
        environment_values=None,
        agent_config=None,
    ):
        from model_hub.models.ai_model import AIModel
        from simulate.models import AgentDefinition, RunTest
        from tracer.models.observability_provider import (
            ObservabilityProvider,
            ProviderChoices,
        )
        from tracer.models.project import Project

        self.organization = organization
        self.workspace = workspace
        self.declared = dict(declared or {})
        self.events = []
        self.hidden = None
        self.hidden_calls = []
        self.summary_calls = []
        self.summary_versions = []
        self.credential_calls = []
        self.logs = _Logs()
        self.collector = collector

        project_workspace = None if project == "no_workspace" else workspace
        project_organization = organization
        if project == "other_org":
            from accounts.models.organization import Organization

            project_organization = Organization.objects.create(name="Project owner org")
        self.project = Project.no_workspace_objects.create(
            name=f"Support Bot {tag}",
            organization=project_organization,
            workspace=project_workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        if project == "no_workspace":
            # A save hook gives every project a workspace, so a legacy row without one can only be
            # made by an update that skips the hook.
            Project.no_workspace_objects.filter(id=self.project.id).update(
                workspace=None
            )
            self.project.refresh_from_db()
        if project == "deleted":
            self.project.deleted = True
            self.project.save()
        self.provider = None
        if provider != "missing":
            self.provider = ObservabilityProvider.no_workspace_objects.create(
                project=self.project,
                provider=ProviderChoices.OTHERS,
                organization=organization,
                workspace=workspace,
                enabled=provider in {"enabled", "deleted"},
            )
            if provider == "deleted":
                self.provider.deleted = True
                self.provider.save()
        self.agent = AgentDefinition.no_workspace_objects.create(
            agent_name=f"Code agent {tag}",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="A code agent",
            organization=organization,
            workspace=workspace,
            languages=["en"],
            observability_provider=self.provider,
        )

        payload = _payload()
        payload["source"] = {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        }
        if environment_values:
            payload["source"]["environment_values"] = dict(environment_values)
        if agent_config:
            payload["agent"]["config"] = {
                **(payload["agent"].get("config") or {}),
                **agent_config,
            }
        payload["security"]["allowed_egress_domains"] = list(customer_domains)
        payload["agent"]["secret_refs"] = {
            alias: {
                "manager": "platform-vault",
                "key": f"vault-{alias}",
                "purpose": "target_provider",
            }
            for alias in self.declared
        }
        if stale_mark is not None:
            payload["metadata"]["customer_code_environment"] = dict(stale_mark)
        bound_id = {
            "metadata": str(self.agent.id),
            "bad_id": "not-a-uuid",
            "other_org": None,
            "deleted": None,
        }.get(bind)
        if bind == "other_org":
            from accounts.models.organization import Organization

            stranger = AgentDefinition.no_workspace_objects.create(
                agent_name="Other tenant",
                agent_type=AgentDefinition.AgentTypeChoices.TEXT,
                inbound=True,
                description="x",
                organization=Organization.objects.create(name="Other tenant org"),
                languages=["en"],
            )
            bound_id = str(stranger.id)
        if bind == "deleted":
            self.agent.deleted = True
            self.agent.save()
            bound_id = str(self.agent.id)
        if bound_id:
            payload["metadata"]["agent_definition_id"] = bound_id
        self.job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"export-{tag}-{uuid.uuid4().hex[:8]}",
            workspace=workspace,
        )
        if bind == "run_test":
            run_test = RunTest.objects.create(
                name=f"Bound run {tag}",
                organization=organization,
                agent_definition=self.agent,
            )
            self.job.run_test = run_test
            self.job.save(update_fields=["run_test"])

        self.client = _OrderedDaytona(self.events)
        self.gateway = object.__new__(HostedHarnessGateway)
        self.gateway.client = self.client
        self.gateway.snapshot = _EXPORT_SNAPSHOT
        self.gateway.snapshot_digest = "sha256:good"
        self.client.runtime_digest = "sha256:good"
        settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = list(base_domains)
        settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
        settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200

        for name in (
            "ALK_HOSTED_FI_BASE_URL",
            "HARNESS_PUBLIC_BASE_URL",
            "FI_BASE_URL",
        ):
            monkeypatch.delenv(name, raising=False)
        if collector is not None:
            monkeypatch.setenv("ALK_HOSTED_FI_BASE_URL", collector)
        settings.ALK_HOSTED_OBSERVABILITY_EXPORT_SNAPSHOTS = (
            [snapshot_setting] if snapshot_setting else []
        )
        settings.ALK_HOSTED_OBSERVABILITY_MEASURE_SNAPSHOTS = (
            [measure_setting] if measure_setting else []
        )
        monkeypatch.setattr(f"{_GATEWAY}.structlog_logger", self.logs)
        monkeypatch.setattr(
            f"{_GATEWAY}.PlatformSecretResolver.resolve",
            lambda _self, _job: dict(self.declared),
        )

        summary_module = ModuleType("simulate.services.agent_setup")

        def launched_agent_summary(agent_definition_id, *, agent_version_id):
            self.summary_calls.append(agent_definition_id)
            self.summary_versions.append(agent_version_id)
            if summary_raises:
                raise RuntimeError(_LEAK_SENTINEL)
            return SimpleNamespace(kind=kind, instrumentation=instrumentation)

        summary_module.launched_agent_summary = launched_agent_summary
        if summary == "stub":
            monkeypatch.setitem(
                sys.modules, "simulate.services.agent_setup", summary_module
            )

        ingest_module = ModuleType("tracer.services.collector_ingest")
        ingest_module.ExportCredentials = _ExportCredentials

        # Keyword-only, like the real one, so a positional call fails here too.
        def get_or_create_export_credentials(
            *, organization_id, workspace_id, agent_definition_id
        ):
            self.events.append(("key", None))
            self.credential_calls.append(
                (organization_id, workspace_id, agent_definition_id)
            )
            if credentials == "raises":
                raise RuntimeError(_LEAK_SENTINEL)
            if credentials == "none":
                return None
            if credentials == "fails_after_the_keys":
                return _CredentialsThatFailAfterTheKeys()
            if credentials == "no_api_key":
                return _ExportCredentials("", _EXPORT_SECRET_KEY, True)
            if credentials == "no_secret_key":
                return _ExportCredentials(_EXPORT_API_KEY, "", True)
            return _ExportCredentials(
                _EXPORT_API_KEY, _EXPORT_SECRET_KEY, credentials != "disabled"
            )

        ingest_module.get_or_create_export_credentials = (
            get_or_create_export_credentials
        )
        monkeypatch.setitem(
            sys.modules, "tracer.services.collector_ingest", ingest_module
        )

        if hidden != "real":
            from tracer.services.simulation_project import SimulationProjectError

            def ensure_simulation_project(agent):
                self.events.append(("hidden", None))
                self.hidden_calls.append(agent.id)
                if hidden == "raises":
                    raise SimulationProjectError(_LEAK_SENTINEL)
                hidden_workspace = agent.workspace
                if hidden == "other_workspace":
                    from accounts.models.workspace import Workspace

                    hidden_workspace = Workspace.objects.create(
                        name="Simulation workspace",
                        organization=agent.organization,
                        is_default=False,
                        is_active=True,
                        created_by=user,
                    )
                row = Project.with_simulation.create(
                    name=f"fi-simulation-{agent.id}",
                    organization=agent.organization,
                    workspace=hidden_workspace,
                    model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                    trace_type="observe",
                    simulation_agent=agent,
                )
                if hidden == "no_workspace":
                    Project.with_simulation.filter(id=row.id).update(workspace=None)
                    row = Project.with_simulation.get(id=row.id)
                self.hidden = row
                return row

            # Only the function is replaced: other modules import names from this one.
            monkeypatch.setattr(
                "tracer.services.simulation_project.ensure_simulation_project",
                ensure_simulation_project,
            )
        for module in library_missing:
            monkeypatch.setitem(sys.modules, module, None)

        self.simulator_values = {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        }
        monkeypatch.setattr(
            f"{_GATEWAY}._platform_simulator_material",
            lambda: dict(self.simulator_values),
        )
        if cap_at_baseline:
            self.client.max_egress_domains = len(self.baseline_domains())

    def baseline_domains(self):
        return _resolved_egress_domains(
            self.job.payload,
            dict(self.declared),
            self.simulator_values,
            "platform.example.com",
            browser_sites=[],
        )

    def launch(self):
        self.attempt = self.gateway.launch(
            self.job, endpoint_base_url="https://platform.example.com"
        )
        return self

    @property
    def uploads(self):
        return self.client.sandbox.fs.uploads

    @property
    def job_json(self):
        return json.loads(self.uploads["/work/job.json"])

    @property
    def mark(self):
        return self.job_json["metadata"]["customer_code_environment"]

    @property
    def secrets(self):
        return json.loads(self.uploads["/run/futureagi/secrets.json"])

    @property
    def refs(self):
        return self.job_json["agent"]["secret_refs"]

    @property
    def domains(self):
        return set(self.client.params.allowed_domains)

    def export_log(self):
        return self.logs.events("observability_export_unavailable")


def _assert_launched_without_export(world, declared_secrets=None):
    """The run was made, marked, and given nothing of the export."""
    assert world.attempt.state == HostedHarnessAttempt.State.RUNNING
    mark = world.mark
    assert set(mark) == {"OTEL_RESOURCE_ATTRIBUTES"}
    assert "fi.simulation.origin=simulation" in _mark_text(mark)
    assert "project_name" not in _mark_text(mark)
    assert world.secrets == (declared_secrets or {})
    assert not any(
        ref.get("purpose") == "observability_export" for ref in world.refs.values()
    )
    assert "collector.example.com" not in world.domains
    assert _EXPORT_API_KEY.encode() not in world.uploads["/work/job.json"]
    assert _LEAK_SENTINEL not in world.logs.text()


@pytest.mark.django_db
def test_all_three_job_uploads_carry_the_mark_and_the_row_does_not(
    organization, workspace, user, settings, monkeypatch
):
    from tracer.services.simulation_mark import customer_code_environment

    stale = {"OTEL_STALE_VALUE": "from the row"}
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        bind="run_test",
        stale_mark=stale,
    ).launch()
    job = world.job
    expected = customer_code_environment(
        organization_id=str(job.organization_id),
        job_id=str(job.id),
        run_id=str(job.run_id),
        run_test_id=str(job.run_test_id),
        test_execution_id=None,
        project_name=world.hidden.name,
        collector_url=_COLLECTOR,
        export="our_keys",
        instrumentation="opentelemetry",
    )
    # The launch's document carries exactly the function's dictionary, in place of the
    # value the stored request had.
    assert world.mark == expected
    assert world.mark != stale
    # The object the launch was handed first, then the stored row.
    for read_back in (False, True):
        if read_back:
            job.refresh_from_db()
        assert job.payload["metadata"]["customer_code_environment"] == stale
        assert "fi.simulation" not in json.dumps(job.payload)

    # Authoring and chat are never bound: the mark, and no export, no log line.
    for upload_document in (_authoring_document, _chat_document):
        logs = _Logs()
        monkeypatch.setattr(f"{_GATEWAY}.structlog_logger", logs)
        document, source_job = upload_document(monkeypatch)
        mark = document["metadata"]["customer_code_environment"]
        assert mark == customer_code_environment(
            organization_id=str(source_job.organization_id),
            job_id=str(source_job.id),
            run_id=str(source_job.run_id),
            run_test_id=None,
            test_execution_id=None,
        )
        assert set(mark) == {"OTEL_RESOURCE_ATTRIBUTES"}
        assert "project_name" not in mark["OTEL_RESOURCE_ATTRIBUTES"]
        assert "fi.simulation.origin=simulation" in mark["OTEL_RESOURCE_ATTRIBUTES"]
        assert logs.events("observability_export_unavailable") == []
        assert logs.events("simulation_mark_unavailable") == []
        assert source_job.payload["metadata"]["customer_code_environment"] == stale


def _unbound_job():
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["metadata"] = {
        "customer_code_environment": {"OTEL_STALE_VALUE": "from the row"}
    }
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        run_test_id=None,
        test_execution_id=None,
        payload=payload,
        # A job with no environment of its own stands in for one.
        environment=None,
    )


def _browser_job(monkeypatch, sites):
    unbound = _unbound_job

    def job_with_sites():
        job = unbound()
        job.payload["browser"] = {"allowed_sites": sites}
        job.payload["metadata"]["browser_allowed_sites"] = ["sent.example.com"]
        return job

    monkeypatch.setattr(sys.modules[__name__], "_unbound_job", job_with_sites)


def test_a_build_s_job_names_the_sites_for_the_kit_s_check(monkeypatch):
    _browser_job(monkeypatch, ["Shop.Example.com", "docs.example.org"])
    client_params = {}
    original = _Daytona.create

    def capture(self, params, **kwargs):
        client_params["allowed_domains"] = params.allowed_domains
        return original(self, params, **kwargs)

    monkeypatch.setattr(_Daytona, "create", capture)
    document, _job = _authoring_document(monkeypatch)

    # The kit refuses a browser agent's build without sites, so the build's job names them.
    assert document["metadata"]["browser_allowed_sites"] == [
        "docs.example.org",
        "shop.example.com",
    ]
    # The browser starts only at a run: the build's own egress list does not take the sites.
    assert "shop.example.com" not in set(client_params["allowed_domains"])


def test_a_chat_sandbox_s_job_names_the_sites_and_its_list_takes_them(monkeypatch):
    _browser_job(monkeypatch, ["Shop.Example.com", "docs.example.org"])
    client_params = {}
    original = _Daytona.create

    def capture(self, params, **kwargs):
        client_params["allowed_domains"] = params.allowed_domains
        return original(self, params, **kwargs)

    monkeypatch.setattr(_Daytona, "create", capture)
    document, _job = _chat_document(monkeypatch)

    assert document["metadata"]["browser_allowed_sites"] == [
        "docs.example.org",
        "shop.example.com",
    ]
    assert {"shop.example.com", "docs.example.org"} <= set(
        client_params["allowed_domains"]
    )


@pytest.mark.parametrize("upload_document", ["authoring", "chat"])
def test_a_job_without_a_browser_never_passes_on_sites_it_was_sent(
    monkeypatch, upload_document
):
    unbound = _unbound_job

    def job_sent_sites():
        job = unbound()
        job.payload["metadata"]["browser_allowed_sites"] = ["sent.example.com"]
        return job

    monkeypatch.setattr(sys.modules[__name__], "_unbound_job", job_sent_sites)
    document, _job = (
        _authoring_document if upload_document == "authoring" else _chat_document
    )(monkeypatch)
    assert "browser_allowed_sites" not in document["metadata"]


def _authoring_document(monkeypatch, events=None):
    job = _unbound_job()
    client = _Daytona() if events is None else _OrderedDaytona(events)
    client.sandbox.fs = _StoppingFilesystem()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(f"{_GATEWAY}._mark_stage", lambda *_: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._provider_import_authoring_material", lambda *_: ({}, "")
    )
    monkeypatch.setattr(f"{_GATEWAY}._platform_simulator_material", lambda: {})
    with pytest.raises(_StopAfterJobJson):
        gateway.author(job)
    return json.loads(client.sandbox.fs.uploads["/work/job.json"]), job


def _chat_document(monkeypatch, events=None, source=None):
    job = _unbound_job()
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources", lambda _job: False
    )
    if source is not None:
        job.payload["source"] = source
    client = _Daytona() if events is None else _OrderedDaytona(events)
    client.sandbox.fs = _StoppingFilesystem()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.issue_conversation_capability",
        lambda *_a, **_k: SimpleNamespace(
            document={"conversation": "x"},
            lease=SimpleNamespace(id=uuid.uuid4(), fence_hash="test-lease-fence"),
        ),
    )
    monkeypatch.setattr(f"{_GATEWAY}._platform_simulator_material", lambda: {})
    monkeypatch.setattr(
        f"{_GATEWAY}.get_waiting_slot_enqueued_at", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.acquire_platform_slot",
        lambda *_a, **_kw: SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(f"{_GATEWAY}.refresh_acquiring_lease", lambda *_a, **_kw: None)
    monkeypatch.setattr(f"{_GATEWAY}.activate_slot", lambda *_a, **_kw: None)
    monkeypatch.setattr(f"{_GATEWAY}.release_slot", lambda *_a, **_kw: 0)
    monkeypatch.setattr(
        f"{_GATEWAY}.release_slot_by_provider_ref", lambda *_a, **_kw: 0
    )
    with pytest.raises(_StopAfterJobJson):
        gateway._start_chat_sandbox(
            job,
            conversation=SimpleNamespace(id=uuid.uuid4(), job_id=job.id),
            endpoint_base_url="https://platform.example.com",
        )
    return json.loads(client.sandbox.fs.uploads["/work/job.json"]), job


@pytest.mark.parametrize(
    "source, reaches",
    [
        ({"kind": "archive", "archive_artifact_id": "a", "visibility": "public"}, True),
        (
            {
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "visibility": "public",
            },
            True,
        ),
        (None, False),  # a remote agent
        ({"kind": "provider", "visibility": "public"}, False),
    ],
)
def test_a_chat_sandbox_with_code_reaches_the_package_indexes_the_builder_installs_from(
    monkeypatch, source, reaches
):
    """The builder installs and starts the agent's own code in its chat sandbox to check the
    environment, so a job with code reaches PyPI and GitHub as the build does: without them an
    agent's `pip install` fails when the sandbox drops the connection. A provider or remote
    agent's chat keeps its own list."""
    document, _job = _chat_document(monkeypatch, source=source)
    reached = {"pypi.org", "files.pythonhosted.org", "github.com"} & set(
        document["metadata"]["egress_allowed_hosts"]
    )
    assert reached == (
        {"pypi.org", "files.pythonhosted.org", "github.com"} if reaches else set()
    )


def test_a_build_and_a_chat_send_every_key_the_environment_gave(monkeypatch):
    """So a new case never takes a removed one's key and inherits its runs: a build seeds them as the chat does."""
    monkeypatch.setattr(
        f"{_GATEWAY}._with_used_scenario_keys",
        lambda document, _job: {
            **document,
            "metadata": {
                **(document.get("metadata") or {}),
                "used_scenario_keys": ["removed-case"],
            },
        },
    )
    for upload_document in (_authoring_document, _chat_document):
        document, _job = upload_document(monkeypatch)
        assert document["metadata"]["used_scenario_keys"] == ["removed-case"]


def test_authoring_and_chat_documents_carry_the_mark_even_when_the_function_fails(
    monkeypatch,
):
    # The upload of these two is the only place the mark can be lost, so a failing
    # function must give them an empty dictionary rather than stop the call.
    def explode(**_kwargs):
        raise RuntimeError(_LEAK_SENTINEL)

    monkeypatch.setattr(
        "tracer.services.simulation_mark.customer_code_environment", explode
    )
    for upload_document in (_authoring_document, _chat_document):
        logs = _Logs()
        monkeypatch.setattr(f"{_GATEWAY}.structlog_logger", logs)
        document, job = upload_document(monkeypatch)
        assert document["metadata"]["customer_code_environment"] == {}
        assert logs.events("simulation_mark_unavailable") == [
            ("warning", {"job_id": str(job.id), "reason": "raised"})
        ]
        assert _LEAK_SENTINEL not in logs.text()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tag, bind, word",
    [
        ("otel", "metadata", "opentelemetry"),
        ("traceai", "run_test", "traceai"),
    ],
)
def test_export_environment_and_keys_for_a_bound_source_agent_with_observability_on(
    tag, bind, word, organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag=tag,
        bind=bind,
        instrumentation=word,
    ).launch()
    mark = world.mark
    attributes = _mark_text(mark)
    # The hidden project's name, never the observability project's.
    assert f"project_name={quote(world.hidden.name, safe='')}" in attributes
    assert quote(world.project.name, safe="") not in attributes
    assert world.hidden.name != world.project.name
    assert "fi.simulation.origin=simulation" in attributes
    assert "OTEL_EXPORTER_OTLP_PROTOCOL" not in mark
    assert world.export_log() == []
    # The document and the stored request: the refs and the dictionary are on the
    # sandbox's copy only.
    # Checked on the object the launch was handed, then on the stored row: a shared
    # nested dictionary would otherwise be written to without ever being saved.
    for read_back in (False, True):
        if read_back:
            world.job.refresh_from_db()
        assert "customer_code_environment" not in world.job.payload["metadata"]
        stored_refs = world.job.payload["agent"]["secret_refs"]
        assert not any(
            r["purpose"] == "observability_export" for r in stored_refs.values()
        )
        assert stored_refs == {}
    assert world.domains >= {"collector.example.com"}
    assert world.hidden_calls == [world.agent.id]
    assert world.summary_calls == [world.agent.id]
    # The key is the agent's, found by the hidden project's workspace.
    assert world.credential_calls == [
        (str(organization.id), str(world.hidden.workspace_id), str(world.agent.id))
    ]
    assert mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert mark["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == f"{_COLLECTOR}/v1/traces"
    expected_names = {
        "OTEL_RESOURCE_ATTRIBUTES",
        "FI_SIMULATION_EXPORT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    }
    if word == "traceai":
        assert mark["FI_TRACES_URL"] == _COLLECTOR
        assert mark["FI_BASE_URL"] == _COLLECTOR
        expected_names.update({"FI_TRACES_URL", "FI_BASE_URL"})
    assert set(mark) == expected_names
    # The same two secrets for both words, and none of the names an SDK reads.
    assert world.secrets == _INGEST_PAIR
    assert {
        alias: ref
        for alias, ref in world.refs.items()
        if ref["purpose"] == "observability_export"
    } == {
        alias: {
            "manager": "platform-config",
            "key": alias,
            "purpose": "observability_export",
        }
        for alias in _INGEST_PAIR
    }
    assert set(world.refs) == set(_INGEST_PAIR)
    # A key value never rides in the document, a log line, or an exception message.
    document = world.uploads["/work/job.json"]
    assert _EXPORT_API_KEY.encode() not in document
    assert _EXPORT_SECRET_KEY.encode() not in document
    assert _EXPORT_API_KEY not in world.logs.text()
    # The launch-time redaction set holds each value.
    redacted = cached_attempt_redaction_values(world.attempt.id)
    assert {_EXPORT_API_KEY, _EXPORT_SECRET_KEY} <= set(redacted)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tag, declared, model_hosts",
    [
        ("untraced", None, "gateway.example.test"),
        # The agent's own exporter keeps its own endpoint: ours is under a name it never reads.
        (
            "untraced-own",
            {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://theirs.example"},
            "gateway.example.test",
        ),
        # A model base URL the agent declares is a model host too; a tool's URL is not.
        (
            "untraced-llm",
            {
                "LLM_BASE_URL": "https://LLM.example/v1",
                "CRM_BASE_URL": "https://crm.example",
            },
            "gateway.example.test,llm.example",
        ),
    ],
)
def test_an_untraced_agent_is_measured_through_names_its_own_exporters_never_read(
    tag, declared, model_hosts, organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag=tag,
        instrumentation="none",
        declared=declared,
    ).launch()
    mark = world.mark

    assert world.export_log() == []
    assert set(mark) == {
        "OTEL_RESOURCE_ATTRIBUTES",
        "FI_SIMULATION_EXPORT",
        "FI_SIMULATION_INSTRUMENT",
        "FI_SIMULATION_TRACES_ENDPOINT",
        "FI_SIMULATION_MODEL_HOSTS",
    }
    assert mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert mark["FI_SIMULATION_INSTRUMENT"] == "traceai"
    assert mark["FI_SIMULATION_TRACES_ENDPOINT"] == f"{_COLLECTOR}/v1/traces"
    # Every hosted model call goes to the platform's gateway: a request there outside a
    # measured SDK call reads partial in the sandbox, never as a lower cost.
    assert mark["FI_SIMULATION_MODEL_HOSTS"] == model_hosts
    # Into the hidden project, under the agent's ingest key, as a traced agent's spans are.
    assert f"project_name={quote(world.hidden.name, safe='')}" in _mark_text(mark)
    assert {alias: world.secrets.get(alias) for alias in _INGEST_PAIR} == _INGEST_PAIR
    # The agent's own endpoint, when it set one, reaches it as it gave it.
    assert world.secrets == {**_INGEST_PAIR, **(declared or {})}
    assert world.domains >= {"collector.example.com"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tag, where",
    [
        ("untraced-env", "environment_values"),
        ("untraced-config", "agent_config"),
    ],
)
def test_a_model_base_url_set_outside_the_run_s_secrets_is_measured_too(
    tag, where, organization, workspace, user, settings, monkeypatch
):
    """A model base URL the run sets as a plain environment value, or the agent's
    config holds, is a model host as a secret one is; a CRM URL beside it is not."""
    declared = {
        "OPENAI_BASE_URL": "https://Models.example.test/v1",
        "CRM_BASE_URL": "https://crm.example.test",
    }
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag=tag,
        instrumentation="none",
        **{where: declared},
    ).launch()

    assert (
        world.mark["FI_SIMULATION_MODEL_HOSTS"]
        == "gateway.example.test,models.example.test"
    )


def test_an_internationalized_model_host_is_measured_by_its_ascii_name():
    """The run's mark carries ASCII only: a model host in another script is named by
    its IDNA A-label, and one with no such form is left out, never the whole mark."""
    from simulate.services.hosted_harness_gateway import _model_hosts

    hosts = _model_hosts(
        {
            "OPENAI_BASE_URL": "https://модели.example.test/v1",
            "LLM_BASE_URL": "https://broken..example.test/v1",
        },
        {"AGENTCC_BASE_URL": "https://gateway.example.test"},
    )

    assert hosts == ("gateway.example.test", "xn--d1acjlcm.example.test")


@pytest.mark.django_db
def test_an_internationalized_model_host_keeps_the_run_measured(
    organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="untraced-idna",
        instrumentation="none",
        environment_values={"OPENAI_BASE_URL": "https://Модели.example.test/v1"},
    ).launch()

    assert (
        world.mark["FI_SIMULATION_MODEL_HOSTS"]
        == "gateway.example.test,xn--d1acjlcm.example.test"
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tag, options",
    [
        ("off-disabled", {"provider": "disabled"}),
        ("off-missing", {"provider": "missing"}),
        ("off-deleted", {"provider": "deleted"}),
        ("off-project", {"project": "deleted"}),
        ("off-org", {"project": "other_org"}),
    ],
)
def test_an_untraced_agent_is_measured_whatever_its_observability_switch_says(
    tag, options, organization, workspace, user, settings, monkeypatch
):
    # Measuring records the models, tokens and timing only, never prompts or replies, so the
    # switch does not stop it. A traced agent's switch still does (see _REFUSALS).
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag=tag,
        instrumentation="none",
        **options,
    ).launch()

    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert world.mark["FI_SIMULATION_INSTRUMENT"] == "traceai"
    assert world.secrets == _INGEST_PAIR
    # The spans go to the hidden project, never to the agent's own.
    assert quote(world.project.name, safe="") not in _mark_text(world.mark)


def _store_versions(agent, *instrumentations):
    """One version per word, oldest first, each with a stored source setup that traces so."""
    versions = []
    for number, instrumentation in enumerate(instrumentations, start=1):
        version = agent.create_version(
            description="", commit_message=f"v{number}", status="active"
        )
        if instrumentation is not None:
            store_agent(
                agent_version_id=version.id,
                agent=source_agent(instrumentation=instrumentation),
                sdk_version="0.2.3",
            )
        versions.append(version)
    return versions


@pytest.mark.django_db
@pytest.mark.parametrize(
    "pinned, newest, measured",
    [
        # A newer version that traces nothing does not measure an older traced one past
        # its switch: the older one's own setup records prompts and replies.
        ("traceai", "none", False),
        # A newer traced version does not stop an older untraced one being measured.
        ("none", "traceai", True),
    ],
)
def test_the_version_a_run_launches_decides_its_export(
    pinned, newest, measured, organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag=f"pin-{pinned}",
        summary="real",
        provider="disabled",
    )
    launched, _newer = _store_versions(world.agent, pinned, newest)
    world.job.agent_version = launched
    world.job.save(update_fields=["agent_version"])

    world.launch()

    if measured:
        assert world.export_log() == []
        assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    else:
        assert world.export_log() == [
            ("info", {"job_id": str(world.job.id), "reason": "observability_off"})
        ]
        assert "FI_SIMULATION_EXPORT" not in world.mark


@pytest.mark.django_db
def test_a_run_pinned_to_a_version_with_no_stored_setup_reads_the_agent_s_own(
    organization, workspace, user, settings, monkeypatch
):
    # A version made by a push stores no setup; the agent's newest stored one decides.
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="pin-pushed",
        summary="real",
        provider="disabled",
    )
    _stored, pushed = _store_versions(world.agent, "none", None)
    world.job.agent_version = pushed
    world.job.save(update_fields=["agent_version"])

    world.launch()

    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"


@pytest.mark.django_db
@pytest.mark.parametrize("listed_in", ["settings", "environment"])
@pytest.mark.parametrize(
    "allowlist, instrumentation, refusal",
    [
        ("EXPORT", "traceai", "snapshot_unsupported"),
        ("MEASURE", "none", "not_instrumented"),
    ],
)
def test_the_snapshot_allowlists_are_read_from_django_settings(
    allowlist,
    instrumentation,
    refusal,
    listed_in,
    organization,
    workspace,
    user,
    settings,
    monkeypatch,
):
    in_settings = _EXPORT_SNAPSHOT if listed_in == "settings" else ""
    option = "snapshot_setting" if allowlist == "EXPORT" else "measure_setting"
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag=f"{allowlist}-{listed_in}",
        instrumentation=instrumentation,
        **{option: in_settings},
    )
    # The process environment says the opposite of the setting; the setting decides.
    monkeypatch.setenv(
        f"ALK_HOSTED_OBSERVABILITY_{allowlist}_SNAPSHOTS",
        "" if in_settings else _EXPORT_SNAPSHOT,
    )

    world.launch()

    if in_settings:
        assert world.export_log() == []
        assert "FI_SIMULATION_EXPORT" in world.mark
    else:
        assert world.export_log() == [
            ("info", {"job_id": str(world.job.id), "reason": refusal})
        ]


@pytest.mark.django_db
@pytest.mark.parametrize("instrumentation", ["traceai", "opentelemetry"])
def test_a_snapshot_that_cannot_measure_still_exports_a_traced_agent(
    instrumentation, organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag=f"nomeasure-{instrumentation[:4]}",
        instrumentation=instrumentation,
        measure_setting="",
    ).launch()

    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert "FI_SIMULATION_INSTRUMENT" not in world.mark
    assert world.secrets == _INGEST_PAIR


@pytest.mark.django_db
@pytest.mark.parametrize("flag", [None, "off", "on"])
def test_the_harness_flag_never_changes_the_agents_own_export(
    flag, organization, workspace, user, settings, monkeypatch
):
    from tracer.services.simulation_mark import customer_code_environment

    backend_key = "backend-observe-key-0001"
    _set_observe_env(monkeypatch, flag, api_key=backend_key)
    # Same world as the bound-source export test above, except that the platform simulator
    # material is the real one for the four harness names, so the flag can reach the launch.
    world = _ExportWorld(organization, workspace, user, settings, monkeypatch)
    real_values = _platform_simulator_material()
    world.simulator_values.update(
        {name: real_values[name] for name in _OBSERVE_NAMES if name in real_values}
    )
    world.launch()

    # The export is the one the flag-free test above expects: the hidden project, the
    # collector, the two ingest aliases with the export's own values.
    job = world.job
    assert world.export_log() == []
    assert world.mark == customer_code_environment(
        organization_id=str(job.organization_id),
        job_id=str(job.id),
        run_id=str(job.run_id),
        run_test_id=None,
        test_execution_id=None,
        project_name=world.hidden.name,
        collector_url=_COLLECTOR,
        export="our_keys",
        instrumentation="opentelemetry",
    )
    assert world.secrets == _INGEST_PAIR
    assert set(world.refs) == set(_INGEST_PAIR)
    assert "collector.example.com" in world.domains
    assert world.credential_calls == [
        (str(organization.id), str(world.hidden.workspace_id), str(world.agent.id))
    ]
    # The backend's key is never the agent's: not among the plan's secrets, the document or
    # the agent's secrets file.
    assert backend_key not in world.secrets.values()
    assert backend_key.encode() not in world.uploads["/work/job.json"]
    assert backend_key.encode() not in world.uploads["/run/futureagi/secrets.json"]
    # Nor the harness's: its own file holds neither key, and it never traces itself.
    harness_file = json.loads(world.uploads[_SIMULATOR_SECRETS_PATH])
    assert "FI_API_KEY" not in harness_file
    assert "FI_SECRET_KEY" not in harness_file
    assert backend_key.encode() not in world.uploads[_SIMULATOR_SECRETS_PATH]
    assert harness_file["HARNESS_OBSERVABILITY"] == "off"


@pytest.mark.django_db
def test_the_observability_project_is_never_written_and_only_the_hidden_one_is_made(
    organization, workspace, user, settings, monkeypatch
):
    from tracer.models.project import Project

    world = _ExportWorld(
        organization, workspace, user, settings, monkeypatch, tag="untouched"
    )
    before = Project.no_workspace_objects.get(id=world.project.id)
    projects_before = set(Project.with_simulation.values_list("id", flat=True))
    world.launch()
    assert world.export_log() == []
    after = Project.no_workspace_objects.get(id=world.project.id)
    assert (after.name, after.updated_at) == (before.name, before.updated_at)
    projects_after = set(Project.with_simulation.values_list("id", flat=True))
    assert projects_after - projects_before == {world.hidden.id}
    assert projects_before <= projects_after
    # The hidden project is left out of the managers the rest of the application reads.
    assert world.hidden.id not in set(
        Project.no_workspace_objects.values_list("id", flat=True)
    )


@pytest.mark.django_db
def test_an_observability_project_without_a_workspace_still_exports_to_the_hidden_one(
    organization, workspace, user, settings, monkeypatch
):
    # The row only gates the export; only the hidden project's workspace is read.
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="legacy",
        project="no_workspace",
    ).launch()
    assert world.project.workspace_id is None
    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert world.secrets == _INGEST_PAIR


@pytest.mark.django_db
def test_the_key_is_asked_for_by_the_hidden_projects_workspace_when_it_is_another_one(
    organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="elsewhere",
        hidden="other_workspace",
    ).launch()
    assert world.hidden.workspace_id is not None
    assert world.hidden.workspace_id != world.project.workspace_id
    assert world.hidden.workspace_id != world.agent.workspace_id
    assert world.credential_calls == [
        (str(organization.id), str(world.hidden.workspace_id), str(world.agent.id))
    ]
    assert world.export_log() == []
    assert world.secrets == _INGEST_PAIR


@pytest.mark.django_db
def test_the_launch_through_the_real_hidden_project_function(
    organization, workspace, user, settings, monkeypatch
):
    from tracer.models.project import Project
    from tracer.services.simulation_project import simulation_project_name

    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="real",
        hidden="real",
    ).launch()
    assert world.export_log() == []
    name = simulation_project_name(world.agent.id)
    assert f"project_name={quote(name, safe='')}" in _mark_text(world.mark)
    hidden = Project.with_simulation.get(simulation_agent=world.agent)
    assert hidden.name == name
    assert hidden.workspace_id == workspace.id
    assert world.credential_calls == [
        (str(organization.id), str(hidden.workspace_id), str(world.agent.id))
    ]
    # The other managers leave the hidden project out, so a read through one of them
    # cannot be how the launch found it.
    assert hidden.id not in set(
        Project.no_workspace_objects.values_list("id", flat=True)
    )

    # Another job for the same agent finds the project and makes no second one.
    payload = json.loads(json.dumps(world.job.payload))
    payload.pop("run_id")
    world.job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"export-real-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    world.launch()
    assert world.export_log() == []
    assert f"project_name={quote(name, safe='')}" in _mark_text(world.mark)
    assert Project.with_simulation.filter(simulation_agent=world.agent).count() == 1


@pytest.mark.django_db
def test_a_deleted_hidden_project_warns_and_the_launch_goes_on_without_the_export(
    organization, workspace, user, settings, monkeypatch
):
    from tracer.models.project import Project
    from tracer.services.simulation_project import ensure_simulation_project

    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="gone",
        hidden="real",
    )
    hidden = ensure_simulation_project(world.agent)
    Project.with_simulation.filter(id=hidden.id).update(deleted=True)
    world.launch()
    assert world.export_log() == [
        (
            "warning",
            {"job_id": str(world.job.id), "reason": "SimulationProjectError"},
        )
    ]
    assert world.credential_calls == []
    _assert_launched_without_export(world)


@pytest.mark.django_db
def test_the_hidden_project_is_made_before_the_key_and_both_before_the_sandbox_exists(
    organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization, workspace, user, settings, monkeypatch, tag="order"
    ).launch()
    names = [name for name, _ in world.events]
    assert names.count("hidden") == 1
    assert names.count("key") == 1
    # The key is asked for the hidden project's workspace, so the project comes first.
    assert names.index("hidden") < names.index("key")
    # Before the sandbox is created, so before the first upload (and the attempt row).
    assert names.index("key") < names.index("create")
    assert names.index("key") < names.index("upload")


@pytest.mark.django_db
def test_a_trailing_slash_on_the_collector_never_doubles_the_traces_path(
    organization, workspace, user, settings, monkeypatch
):
    for tag, slashes in (("slash1", "/"), ("slash2", "//")):
        world = _ExportWorld(
            organization,
            workspace,
            user,
            settings,
            monkeypatch,
            tag=tag,
            instrumentation="traceai",
            collector=f"{_COLLECTOR}{slashes}",
        ).launch()
        assert (
            world.mark["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
            == f"{_COLLECTOR}/v1/traces"
        )
        assert world.mark["FI_TRACES_URL"] == _COLLECTOR
        assert world.mark["FI_BASE_URL"] == _COLLECTOR
        assert "collector.example.com" in world.domains
        assert world.export_log() == []


# Each refusal: the world's options, the reason word, and the level it is logged at.
_REFUSALS = {
    "snapshot_not_listed": (
        {"snapshot_setting": "some-other-snapshot"},
        "snapshot_unsupported",
        "info",
    ),
    "snapshot_setting_empty": (
        {"snapshot_setting": ""},
        "snapshot_unsupported",
        "info",
    ),
    # An untraced agent is measured only on a snapshot whose hook knows how: an older one
    # would put our key on the exporter the agent aims at its own endpoint.
    "untraced_on_a_snapshot_that_cannot_measure": (
        {"instrumentation": "none", "measure_setting": "some-other-snapshot"},
        "not_instrumented",
        "info",
    ),
    "untraced_with_the_measure_setting_empty": (
        {"instrumentation": "none", "measure_setting": ""},
        "not_instrumented",
        "info",
    ),
    "untraced_own_endpoint_on_a_snapshot_that_cannot_measure": (
        {
            "instrumentation": "none",
            "measure_setting": "",
            "declared": {
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://theirs.example"
            },
        },
        "not_instrumented",
        "info",
    ),
    "unbound": ({"bind": "none"}, "not_bound", "info"),
    "metadata_id_not_a_uuid": ({"bind": "bad_id"}, "not_bound", "info"),
    "agent_of_another_organisation": ({"bind": "other_org"}, "not_bound", "info"),
    "agent_deleted": ({"bind": "deleted"}, "not_bound", "info"),
    # A traced agent exports what its own setup records, prompts and replies included: its
    # observability switch decides, whatever the instrumentation.
    "row_disabled": ({"provider": "disabled"}, "observability_off", "info"),
    "no_observability_row": ({"provider": "missing"}, "observability_off", "info"),
    "project_deleted": ({"project": "deleted"}, "observability_off", "info"),
    "provider_row_deleted": ({"provider": "deleted"}, "observability_off", "info"),
    "project_of_another_organisation": (
        {"project": "other_org"},
        "observability_off",
        "info",
    ),
    "traceai_row_disabled": (
        {"instrumentation": "traceai", "provider": "disabled"},
        "observability_off",
        "info",
    ),
    "traceai_no_observability_row": (
        {"instrumentation": "traceai", "provider": "missing"},
        "observability_off",
        "info",
    ),
    "hidden_project_without_workspace": (
        {"hidden": "no_workspace"},
        "no_workspace",
        "warning",
    ),
    "hidden_project_cannot_be_made": (
        {"hidden": "raises"},
        "SimulationProjectError",
        "warning",
    ),
    "hosted_agent": ({"kind": "hosted"}, "not_source", "info"),
    "no_collector": ({"collector": None}, "no_collector", "warning"),
    "collector_without_a_host": (
        {"collector": "https://:8443"},
        "no_collector",
        "warning",
    ),
    "collector_without_a_scheme": (
        {"collector": "collector.example.com"},
        "no_collector",
        "warning",
    ),
    "otel_declares_traces_endpoint": (
        {"declared": {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://theirs.example"}},
        "customer_configuration",
        "warning",
    ),
    "otel_declares_traces_endpoint_in_lower_case": (
        {"declared": {"otel_exporter_otlp_traces_endpoint": "https://theirs.example"}},
        "customer_configuration",
        "warning",
    ),
    "otel_declares_endpoint": (
        {"declared": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://theirs.example"}},
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_traces_endpoint": (
        {
            "instrumentation": "traceai",
            "declared": {
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://theirs.example"
            },
        },
        "customer_configuration",
        "warning",
    ),
    "otel_declares_ingest_api_key": (
        {"declared": {"FI_SIMULATION_INGEST_API_KEY": "theirs"}},
        "customer_configuration",
        "warning",
    ),
    "otel_declares_ingest_secret_key_in_lower_case": (
        {"declared": {"fi_simulation_ingest_secret_key": "theirs"}},
        "customer_configuration",
        "warning",
    ),
    "otel_declares_another_ingest_name": (
        {"declared": {"FI_SIMULATION_INGEST_OTHER": "theirs"}},
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_ingest_secret_key": (
        {
            "instrumentation": "traceai",
            "declared": {"FI_SIMULATION_INGEST_SECRET_KEY": "theirs"},
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_ingest_api_key_in_lower_case": (
        {
            "instrumentation": "traceai",
            "declared": {"fi_simulation_ingest_api_key": "theirs"},
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_base_url": (
        {
            "instrumentation": "traceai",
            "declared": {"FI_BASE_URL": "https://theirs.example"},
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_traces_url": (
        {
            "instrumentation": "traceai",
            "declared": {"FI_TRACES_URL": "https://traces.theirs.example"},
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_endpoint": (
        {
            "instrumentation": "traceai",
            "declared": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://theirs.example"},
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_endpoint_on_another_port_of_our_host": (
        {
            "instrumentation": "traceai",
            "declared": {"OTEL_EXPORTER_OTLP_ENDPOINT": f"{_COLLECTOR}:4318"},
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_our_endpoint_and_a_traces_endpoint_of_theirs": (
        {
            "instrumentation": "traceai",
            "declared": {
                "OTEL_EXPORTER_OTLP_ENDPOINT": _COLLECTOR,
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://theirs.example",
            },
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_an_endpoint_that_is_not_a_url": (
        {
            "instrumentation": "traceai",
            "declared": {"OTEL_EXPORTER_OTLP_ENDPOINT": "collector.example.com"},
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_an_endpoint_twice_in_different_case": (
        {
            "instrumentation": "traceai",
            "declared": {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "https://theirs.example",
                "otel_exporter_otlp_endpoint": _COLLECTOR,
            },
        },
        "customer_configuration",
        "warning",
    ),
    "traceai_declares_an_endpoint_with_a_backslash": (
        {
            "instrumentation": "traceai",
            "declared": {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "https://theirs.example\\@collector.example.com/"
            },
        },
        "customer_configuration",
        "warning",
    ),
    "export_key_disabled": ({"credentials": "disabled"}, "key_disabled", "warning"),
    "key_resolver_raises": ({"credentials": "raises"}, "no_key", "warning"),
    "key_resolver_answers_nothing": ({"credentials": "none"}, "no_key", "warning"),
    "key_without_its_api_key": ({"credentials": "no_api_key"}, "no_key", "warning"),
    "key_without_its_secret_key": (
        {"credentials": "no_secret_key"},
        "no_key",
        "warning",
    ),
    "summary_raises": ({"summary_raises": True}, "RuntimeError", "warning"),
    "egress_cap": ({"cap_at_baseline": True}, "egress_cap", "warning"),
    "summary_module_missing": (
        {"library_missing": ("simulate.services.agent_setup",)},
        "ModuleNotFoundError",
        "warning",
    ),
    "key_module_missing": (
        {"library_missing": ("tracer.services.collector_ingest",)},
        "ModuleNotFoundError",
        "warning",
    ),
}


# The reasons decided before the hidden project is asked for.
_BEFORE_THE_HIDDEN_PROJECT = {
    "snapshot_unsupported",
    "not_bound",
    "observability_off",
    "not_source",
}


@pytest.mark.django_db
@pytest.mark.parametrize("case", sorted(_REFUSALS))
def test_a_refused_export_leaves_the_mark_and_launches(
    case, organization, workspace, user, settings, monkeypatch
):
    options, reason, level = _REFUSALS[case]
    world = _ExportWorld(
        organization, workspace, user, settings, monkeypatch, tag=case[:12], **options
    ).launch()
    assert world.export_log() == [
        (level, {"job_id": str(world.job.id), "reason": reason})
    ]
    # The customer's own secrets reach the sandbox untouched, and nothing of ours does.
    _assert_launched_without_export(world, declared_secrets=world.declared)
    assert set(world.refs) == set(world.declared)
    if reason in _BEFORE_THE_HIDDEN_PROJECT or case in {
        "summary_raises",
        "summary_module_missing",
        "untraced_on_a_snapshot_that_cannot_measure",
        "untraced_with_the_measure_setting_empty",
        "untraced_own_endpoint_on_a_snapshot_that_cannot_measure",
    }:
        # A run refused before that step must not have made the project.
        assert world.hidden_calls == []
        assert world.hidden is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "collector",
    [
        "http://localhost:8000",
        "http://host.docker.internal:8000",
        "http://10.0.0.3:8000",
        "https://s3cret-user:s3cret-pass@collector.example.com",
        "https://collector.example.com:99999",
        "https://theirs.example\\@collector.example.com",
    ],
)
def test_an_unsafe_collector_address_is_refused_before_a_key_is_resolved(
    collector, organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="unsafe",
        instrumentation="traceai",
        collector=collector,
    ).launch()
    assert world.export_log() == [
        ("warning", {"job_id": str(world.job.id), "reason": "no_collector"})
    ]
    # Nothing is read or written for a run that cannot export.
    assert world.credential_calls == []
    _assert_launched_without_export(world)
    assert urlparse(collector).hostname not in world.domains
    assert b"s3cret" not in world.uploads["/work/job.json"]
    assert "s3cret" not in world.logs.text()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "word, declared",
    [
        ("opentelemetry", {"FI_API_KEY": "their-api-key"}),
        ("opentelemetry", {"FI_SECRET_KEY": "their-secret-key"}),
        (
            "opentelemetry",
            {"FI_API_KEY": "their-api-key", "FI_SECRET_KEY": "their-secret-key"},
        ),
        ("traceai", {"FI_API_KEY": "their-api-key"}),
        ("traceai", {"fi_secret_key": "their-secret-key"}),
        (
            "traceai",
            {"FI_API_KEY": "their-api-key", "FI_SECRET_KEY": "their-secret-key"},
        ),
    ],
)
def test_declared_fi_keys_stay_as_declared_and_our_pair_ships_beside_them(
    word, declared, organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="theirs",
        instrumentation=word,
        declared=declared,
    ).launch()
    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert world.mark.get("FI_BASE_URL") == (_COLLECTOR if word == "traceai" else None)
    # Their values reach the process untouched, whether one name, both or neither is
    # declared, and no alias of ours takes their names.
    assert world.secrets == {**declared, **_INGEST_PAIR}
    assert {
        alias
        for alias, ref in world.refs.items()
        if ref["purpose"] == "observability_export"
    } == set(_INGEST_PAIR)
    assert all(world.refs[alias]["purpose"] == "target_provider" for alias in declared)


@pytest.mark.django_db
@pytest.mark.parametrize("word", ["opentelemetry", "traceai"])
@pytest.mark.parametrize(
    "name, address",
    [
        ("OTEL_EXPORTER_OTLP_ENDPOINT", _COLLECTOR),
        ("OTEL_EXPORTER_OTLP_ENDPOINT", f"{_COLLECTOR}/tracer/v1/traces"),
        ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://Collector.Example.com:443/"),
        ("otel_exporter_otlp_endpoint", _COLLECTOR),
    ],
)
def test_a_declared_endpoint_that_is_our_collector_does_not_refuse_the_export(
    word, name, address, organization, workspace, user, settings, monkeypatch
):
    declared = {
        "FI_API_KEY": "their-api-key",
        "FI_SECRET_KEY": "their-secret-key",
        name: address,
    }
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="ours",
        instrumentation=word,
        declared=declared,
    ).launch()
    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert world.mark["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == f"{_COLLECTOR}/v1/traces"
    assert world.secrets == {**declared, **_INGEST_PAIR}


@pytest.mark.django_db
def test_harness_observability_url_does_not_reroute_exporting_traceai_agent(
    organization, workspace, user, settings, monkeypatch
):
    monkeypatch.setenv(
        "HARNESS_OBSERVABILITY_URL", "https://internal-harness-observe.example.test"
    )
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="decoupled",
        instrumentation="traceai",
        declared={"OPENAI_API_KEY": "sk-customer-openai"},
    )
    world.simulator_values = _platform_simulator_material()
    world.launch()

    # Simulation trace export still targets _COLLECTOR (ALK_HOSTED_FI_BASE_URL),
    # completely decoupled from HARNESS_OBSERVABILITY_URL.
    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert world.mark["FI_TRACES_URL"] == _COLLECTOR
    assert world.mark["FI_BASE_URL"] == _COLLECTOR
    assert world.secrets == {
        "OPENAI_API_KEY": "sk-customer-openai",
        **_INGEST_PAIR,
    }
    simulator_secrets = json.loads(
        world.uploads["/run/futureagi/simulator-secrets.json"].decode("utf-8")
    )
    assert (
        simulator_secrets["HARNESS_OBSERVABILITY_URL"]
        == "https://internal-harness-observe.example.test"
    )
    assert "FI_BASE_URL" not in simulator_secrets


@pytest.mark.django_db
def test_harness_observability_url_does_not_reroute_simulation_trace_export_and_redacts_customer_fi(
    organization, workspace, user, settings, monkeypatch
):
    from simulate.services.hosted_harness_diagnostics import (
        redact_log_text,
        redaction_values,
    )

    monkeypatch.setenv(
        "HARNESS_OBSERVABILITY_URL", "https://internal-harness-observe.example.test"
    )
    customer_key = "customer-fi-key-value-998877"
    customer_secret = "customer-fi-secret-value-665544"
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="decoupled-fi",
        instrumentation="traceai",
        declared={"FI_API_KEY": customer_key, "FI_SECRET_KEY": customer_secret},
    )
    world.simulator_values = _platform_simulator_material()
    world.launch()

    # The export goes to the platform collector, and the customer's keys stay intact.
    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert world.mark["FI_BASE_URL"] == _COLLECTOR
    assert world.secrets == {
        "FI_API_KEY": customer_key,
        "FI_SECRET_KEY": customer_secret,
        **_INGEST_PAIR,
    }
    simulator_secrets = json.loads(
        world.uploads["/run/futureagi/simulator-secrets.json"].decode("utf-8")
    )
    assert (
        simulator_secrets["HARNESS_OBSERVABILITY_URL"]
        == "https://internal-harness-observe.example.test"
    )
    assert "FI_BASE_URL" not in simulator_secrets
    assert "FI_API_KEY" not in simulator_secrets
    assert "FI_SECRET_KEY" not in simulator_secrets
    assert customer_key.encode("utf-8") not in world.uploads["/work/job.json"]
    assert customer_secret.encode("utf-8") not in world.uploads["/work/job.json"]

    # Customer FI keys are scrubbed in diagnostics redaction.
    redacted = redact_log_text(
        f"FI_API_KEY={customer_key} X-Secret-Key: {customer_secret}",
        secret_fragments=redaction_values(world.secrets),
    )
    assert customer_key not in redacted
    assert customer_secret not in redacted


@pytest.mark.django_db
@pytest.mark.parametrize("word", ["opentelemetry", "traceai"])
@pytest.mark.parametrize(
    "name", ["OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS"]
)
def test_a_declared_otlp_headers_alias_no_longer_refuses_the_export(
    word, name, organization, workspace, user, settings, monkeypatch
):
    declared = {name: "x-theirs=1"}
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="headers",
        instrumentation=word,
        declared=declared,
    ).launch()
    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    # Their header stays as declared; the hook, not the launcher, merges it.
    assert world.secrets == {**declared, **_INGEST_PAIR}


def test_the_export_plan_does_not_print_its_keys():
    from simulate.services.hosted_harness_gateway import _ExportPlan

    plan = _ExportPlan(
        project_name="fi-simulation-agent",
        collector_url=_COLLECTOR,
        export="our_keys",
        instrumentation="traceai",
        secrets=tuple(_INGEST_PAIR.items()),
        redaction_values=(_EXPORT_API_KEY, _EXPORT_SECRET_KEY),
    )
    text = repr(plan)
    assert _EXPORT_API_KEY not in text
    assert _EXPORT_SECRET_KEY not in text


def test_authoring_and_chat_marks_are_computed_before_the_sandbox_is_created(
    monkeypatch,
):
    events = []
    monkeypatch.setattr(
        "tracer.services.simulation_mark.customer_code_environment",
        lambda **_kwargs: events.append(("mark", None)) or {},
    )
    for upload_document in (_authoring_document, _chat_document):
        events.clear()
        upload_document(monkeypatch, events)
        names = [name for name, _ in events]
        assert names.count("mark") == 1
        assert names.index("mark") < names.index("create")


@pytest.mark.django_db
def test_a_failure_after_the_key_leaves_no_alias_ref_or_host(
    organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="halfway",
        instrumentation="traceai",
        credentials="fails_after_the_keys",
    )
    world.launch()
    # Both key values had been read when the enabled check failed.
    assert world.credential_calls
    assert world.export_log() == [
        ("warning", {"job_id": str(world.job.id), "reason": "RuntimeError"})
    ]
    _assert_launched_without_export(world)
    assert set(_INGEST_PAIR).isdisjoint(world.secrets)
    redacted = cached_attempt_redaction_values(world.attempt.id)
    assert not any(_EXPORT_API_KEY in value for value in redacted)


@pytest.mark.django_db
def test_a_collector_host_already_allowed_adds_nothing_to_the_egress_list(
    organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="listed",
        base_domains=("ingest.example.com", "collector.example.com"),
        cap_at_baseline=True,
    ).launch()
    # The list was already at the provider's cap, and the host was on it.
    assert world.export_log() == []
    assert world.mark["FI_SIMULATION_EXPORT"] == "our_keys"
    assert len(world.domains) == world.client.max_egress_domains


@pytest.mark.django_db
def test_a_collector_host_past_the_egress_cap_is_dropped_and_the_launch_goes_on(
    organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="cap",
        cap_at_baseline=True,
    ).launch()
    assert world.export_log() == [
        ("warning", {"job_id": str(world.job.id), "reason": "egress_cap"})
    ]
    assert len(world.domains) == world.client.max_egress_domains
    _assert_launched_without_export(world)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "customer_domains, code",
    [
        ([f"host{n}.example.com" for n in range(21)], "egress_domain_limit_exceeded"),
        (["10.0.0.5"], None),
    ],
)
def test_the_customers_own_egress_validation_stays_fail_closed_with_the_export_on(
    customer_domains, code, organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="closed",
        customer_domains=customer_domains,
    )
    with pytest.raises(HostedHarnessError) as raised:
        world.launch()
    if code:
        assert raised.value.code == code
    # Refused before any decision: no hidden project, no key, no sandbox.
    assert world.credential_calls == []
    assert world.hidden_calls == []
    assert world.events == []


_BAD_MARKS = {
    "raises": (RuntimeError(_LEAK_SENTINEL), "raised"),
    "not_a_dict": (["OTEL_RESOURCE_ATTRIBUTES"], "invalid"),
    "none": (None, "invalid"),
    "otlp_headers": ({"OTEL_EXPORTER_OTLP_HEADERS": "x=y"}, "invalid"),
    "otlp_traces_headers": ({"OTEL_EXPORTER_OTLP_TRACES_HEADERS": "x=y"}, "invalid"),
    "fi_api_key": ({"FI_API_KEY": "a-key"}, "invalid"),
    "fi_secret_key": ({"FI_SECRET_KEY": "a-secret"}, "invalid"),
    "ingest_api_key": ({"FI_SIMULATION_INGEST_API_KEY": "a-key"}, "invalid"),
    "ingest_secret_key": ({"FI_SIMULATION_INGEST_SECRET_KEY": "a-secret"}, "invalid"),
    "eleven_entries": ({f"OTEL_NAME_{n}": "v" for n in range(11)}, "invalid"),
    "foreign_name": ({"HTTP_PROXY": "http://x"}, "invalid"),
    "lowercase_name": ({"otel_resource_attributes": "x"}, "invalid"),
    "base_url_with_suffix": ({"FI_BASE_URL_EXTRA": "x"}, "invalid"),
    "value_not_text": ({"OTEL_RESOURCE_ATTRIBUTES": 1}, "invalid"),
    "value_too_long": ({"OTEL_RESOURCE_ATTRIBUTES": "a" * 2049}, "invalid"),
    "value_not_ascii": ({"OTEL_RESOURCE_ATTRIBUTES": "café"}, "invalid"),
    "value_has_newline": ({"OTEL_RESOURCE_ATTRIBUTES": "a\nb"}, "invalid"),
}


@pytest.mark.django_db
@pytest.mark.parametrize("case", sorted(_BAD_MARKS))
def test_bad_or_raising_mark_is_logged_and_the_launch_goes_on_unmarked(
    case, organization, workspace, user, settings, monkeypatch
):
    outcome, reason = _BAD_MARKS[case]

    def function(**_kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag=case[:12],
        instrumentation="traceai",
    )
    monkeypatch.setattr(
        "tracer.services.simulation_mark.customer_code_environment", function
    )
    world.launch()
    assert world.logs.events("simulation_mark_unavailable") == [
        ("warning", {"job_id": str(world.job.id), "reason": reason})
    ]
    assert world.mark == {}
    # The key travels with the dictionary that says what to do with it, or not at all.
    assert world.secrets == {}
    assert not any(
        ref.get("purpose") == "observability_export" for ref in world.refs.values()
    )
    assert "collector.example.com" not in world.domains
    assert world.attempt.state == HostedHarnessAttempt.State.RUNNING
    assert _EXPORT_API_KEY.encode() not in world.uploads["/work/job.json"]
    assert _LEAK_SENTINEL not in world.logs.text()


@pytest.mark.django_db
def test_an_empty_dictionary_from_the_function_passes_and_is_not_logged(
    organization, workspace, user, settings, monkeypatch
):
    world = _ExportWorld(
        organization, workspace, user, settings, monkeypatch, tag="empty"
    )
    monkeypatch.setattr(
        "tracer.services.simulation_mark.customer_code_environment",
        lambda **_kwargs: {},
    )
    world.launch()
    assert world.logs.events("simulation_mark_unavailable") == []
    assert world.mark == {}
    # An empty dictionary is a valid answer, so the decision it came with stands.
    assert world.secrets == _INGEST_PAIR


@pytest.mark.parametrize(
    "mark, accepted",
    [
        ({}, True),
        ({"OTEL_RESOURCE_ATTRIBUTES": "a=b"}, True),
        (
            {
                "FI_SIMULATION_EXPORT": "our_keys",
                "FI_TRACES_URL": "https://x.example",
                "FI_BASE_URL": "https://x.example",
            },
            True,
        ),
        ({"FI_TRACES_URLX": "x"}, False),
        ({f"OTEL_NAME_{n}": "v" for n in range(10)}, True),
        ({f"OTEL_NAME_{n}": "v" for n in range(11)}, False),
        ({"OTEL_X": "a" * 2048}, True),
        ({"OTEL_X": "a" * 2049}, False),
        ({"FI_BASE_URLX": "x"}, False),
        ({"FI_API_KEY": "x"}, False),
        ({"FI_SECRET_KEY": "x"}, False),
        ({"OTEL_EXPORTER_OTLP_HEADERS": "x"}, False),
        ({"OTEL_EXPORTER_OTLP_TRACES_HEADERS": "x"}, False),
        ({"FI_SIMULATION_INGEST_API_KEY": "x"}, False),
        ({"FI_SIMULATION_INGEST_SECRET_KEY": "x"}, False),
        ({"FI_SIMULATION_INGEST_OTHER": "x"}, True),
        ({"OTEL_X": b"bytes"}, False),
        ({1: "x"}, False),
        ("OTEL_X=1", False),
    ],
)
def test_the_mark_check_accepts_only_the_documented_shape(mark, accepted):
    from simulate.services.hosted_harness_gateway import _mark_is_acceptable

    assert _mark_is_acceptable(mark) is accepted


@pytest.mark.django_db
def test_diagnostics_redaction_fallback_holds_every_ingest_key_switched_off_deleted_or_not(
    organization, workspace, user, monkeypatch
):
    from accounts.models.organization import Organization
    from accounts.models.user import OrgApiKey
    from simulate.services.hosted_harness_diagnostics import (
        forget_attempt_redaction_values,
    )

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key=f"redact-{uuid.uuid4().hex[:8]}"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    ).attempt
    forget_attempt_redaction_values(attempt.id)
    ingest = OrgApiKey.no_workspace_objects.create(
        organization=organization, workspace=workspace, name="ingest", type="ingest"
    )
    switched_off = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        name="ingest off",
        type="ingest",
        enabled=False,
    )
    deleted = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name="ingest gone",
        type="ingest",
    )
    # Soft-deleted the way the keys view does it, so every manager but the base one hides it.
    OrgApiKey._base_manager.filter(id=deleted.id).update(deleted=True)
    ordinary = OrgApiKey.no_workspace_objects.create(
        organization=organization, workspace=workspace, name="ordinary", type="user"
    )
    stranger = OrgApiKey.no_workspace_objects.create(
        organization=Organization.objects.create(name="Key owner org"),
        workspace=None,
        name="ingest elsewhere",
        type="ingest",
    )
    before = OrgApiKey._base_manager.filter(type="ingest").count()
    seen = {}

    def poll(_attempt, _sandbox, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(f"{_GATEWAY}.poll_sandbox_diagnostics", poll)
    HostedHarnessGateway._capture_diagnostics(attempt, object(), final=True)

    values = set(seen["secret_values"])
    assert {ingest.api_key, ingest.secret_key} <= values
    # Switching a key off stops the export, but a running sandbox may still hold it.
    assert {switched_off.api_key, switched_off.secret_key} <= values
    # So may a key deleted after the launch.
    assert {deleted.api_key, deleted.secret_key} <= values
    assert not {ordinary.api_key, ordinary.secret_key} & values
    # Another organisation's key is not this job's to hold.
    assert not {stranger.api_key, stranger.secret_key} & values
    # Read, never created.
    assert OrgApiKey._base_manager.filter(type="ingest").count() == before


class _StoredObject(io.BytesIO):
    def release_conn(self):
        pass


class _MemoryStorage:
    """Object storage kept in memory; the suite has no reachable bucket."""

    def __init__(self):
        self.objects = {}

    def bucket_exists(self, _bucket):
        return False

    def make_bucket(self, _bucket):
        pass

    def set_bucket_policy(self, _bucket, _policy):
        pass

    def put_object(
        self, bucket_name, object_name, data, length, content_type=None, metadata=None
    ):
        self.objects[object_name] = data.read(length)

    def get_object(self, _bucket, object_name):
        return _StoredObject(self.objects[object_name])


@pytest.fixture
def memory_storage(monkeypatch):
    from tfc.utils import storage_client

    fake = _MemoryStorage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


def _write_metadata(job_id, **keys):
    """Write metadata keys the way a path other than the caller's job object would."""
    row = HostedHarnessJob.no_workspace_objects.get(id=job_id)
    payload = dict(row.payload)
    payload["metadata"] = {**(payload.get("metadata") or {}), **keys}
    row.payload = payload
    row.save(update_fields=["payload", "updated_at"])


def _stored_metadata(job_id):
    return HostedHarnessJob.no_workspace_objects.get(id=job_id).payload["metadata"]


def _authoring_archive(body: bytes = b"{}") -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        member = tarfile.TarInfo("contract.json")
        member.size = len(body)
        archive.addfile(member, io.BytesIO(body))
    return out.getvalue()


@pytest.mark.django_db
def test_a_stale_progress_save_keeps_the_observability_refusal(
    organization, memory_storage
):
    from simulate.services.hosted_harness_gateway import (
        _record_harness_spend,
        store_authoring_archive,
    )

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="stale-progress-save"
    )
    refusal = {"code": "agent_not_stored", "details": {}}

    # The poll read the job before the provision wrote the reason.
    stale = HostedHarnessJob.no_workspace_objects.get(id=job.id)
    _write_metadata(job.id, observability_refusal=refusal)
    key = store_authoring_archive(stale, _authoring_archive(), advance_lifecycle=False)

    metadata = _stored_metadata(job.id)
    assert metadata["observability_refusal"] == refusal
    assert metadata["authoring_object_key"] == key
    assert stale.payload["metadata"]["authoring_object_key"] == key

    stale = HostedHarnessJob.no_workspace_objects.get(id=job.id)
    newer = {"code": "bound", "details": {}}
    # A second attempt's spend lands after the poll read the job.
    other = {"total_usd": 0.5, "unpriced_turns": 0, "stages": []}
    _write_metadata(
        job.id,
        observability_refusal=newer,
        harness_spend={"total_usd": 0.5, "unpriced_turns": 0, "attempts": {"2": other}},
    )
    _record_harness_spend(stale, 1, cli={"total_usd": 0.1, "stages": []})

    metadata = _stored_metadata(job.id)
    assert metadata["observability_refusal"] == newer
    assert sorted(metadata["harness_spend"]["attempts"]) == ["1", "2"]
    assert metadata["harness_spend"]["attempts"]["2"] == other
    assert metadata["harness_spend"]["total_usd"] == 0.6
    assert metadata["authoring_object_key"] == key


@pytest.mark.django_db
def test_a_stale_adjustment_save_keeps_the_observability_refusal(organization):
    first = {"adjustment_id": "adj-1", "status": "pending", "instruction": "one"}
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="stale-adjustment-save"
    )
    _write_metadata(job.id, adjustments=[first])
    stale = HostedHarnessJob.no_workspace_objects.get(id=job.id)

    # A refusal and a second adjustment land after the poll read the job.
    refusal = {"code": "bound", "details": {}}
    second = {"adjustment_id": "adj-2", "status": "pending", "instruction": "two"}
    _write_metadata(job.id, observability_refusal=refusal, adjustments=[first, second])
    status_line = json.dumps({"adjustment_id": "adj-1", "status": "applied"})
    files = {"/run/futureagi/adjustment-status.jsonl": status_line}
    sandbox = SimpleNamespace(process=SimpleNamespace(exec=reading_exec(files)))

    HostedHarnessGateway._sync_adjustment_progress(stale, sandbox)

    metadata = _stored_metadata(job.id)
    assert metadata["observability_refusal"] == refusal
    assert [
        (item["adjustment_id"], item["status"]) for item in metadata["adjustments"]
    ] == [
        ("adj-1", "applied"),
        ("adj-2", "pending"),
    ]


class _Stopped(Exception):
    pass


@pytest.mark.django_db
@pytest.mark.parametrize("frozen", [False, True], ids=["seeded-build", "frozen-voice"])
def test_launch_keeps_payload_edits_made_during_preparation(
    organization, settings, monkeypatch, frozen
):
    from simulate.selectors.held_back import HELD_BACK_METADATA_KEY

    payload = _payload()
    mark = {
        "suite_version_id": str(uuid.uuid4()),
        "scenario_keys": ["reserved"],
        "seen_keys": ["shown"],
        "read_keys": [],
        "locked_version_id": None,
    }
    payload["metadata"][HELD_BACK_METADATA_KEY] = mark
    payload["agent"]["connector"] = "auto"
    payload["agent"]["secret_refs"] = {
        name: {} for name in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    }
    # Names only its branch, so the commit the launch resolves is its own edit.
    payload["source"].pop("commit_sha")
    job, _ = create_hosted_job(organization, payload, idempotency_key="launch-merge")
    commit = "b" * 40
    archive = _authoring_archive(b'{"modality":"voice"}') if frozen else None
    settings.ALK_HOSTED_BUILDER_SESSION = True
    monkeypatch.setattr(f"{_GATEWAY}._authoring_archive_for", lambda _job: archive)
    monkeypatch.setattr(f"{_GATEWAY}._seed_contract_for", lambda _job: b"{}")

    def write_after_snapshot() -> dict[str, str]:
        current = HostedHarnessJob.no_workspace_objects.get(id=job.id)
        current.payload["metadata"][HELD_BACK_METADATA_KEY]["read_keys"] = ["shown"]
        current.payload["name"] = "renamed"
        current.payload["source"]["subfolder"] = "app"
        current.payload["agent"]["config"] = {"language": "en"}
        current.save(update_fields=["payload", "updated_at"])
        return {}

    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material", write_after_snapshot
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.PlatformSecretResolver.resolve", lambda _self, _job: {}
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    # The launch publishes its edits under the registration lock; it stops once that
    # has committed.
    with (
        patch.object(HostedSourceAcquirer, "acquire", return_value=(b"source", commit)),
        patch.object(
            HostedHarnessGateway,
            "_delete_superseded_attempts_by_ids",
            side_effect=_Stopped,
        ),
        pytest.raises(_Stopped),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    job.refresh_from_db()
    metadata = job.payload["metadata"]
    assert metadata[HELD_BACK_METADATA_KEY] == {**mark, "read_keys": ["shown"]}
    assert job.payload["name"] == "renamed"
    assert job.payload["source"]["subfolder"] == "app"
    assert job.payload["agent"]["config"] == {"language": "en"}
    assert job.payload["source"]["commit_sha"] == commit
    if frozen:
        assert job.payload["agent"]["connector"] == "livekit"
        assert "seeded_contract" not in metadata
    else:
        assert metadata["seeded_contract"] is True


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["other-key", "removed-key"])
def test_launch_payload_save_refuses_changes_it_cannot_merge(organization, change):
    from simulate.services.hosted_harness_gateway import _save_launch_payload

    payload = _payload()
    payload["metadata"]["note"] = "kept"
    job, _ = create_hosted_job(organization, payload, idempotency_key=f"merge-{change}")
    original_name = job.payload.get("name")
    original_commit = job.payload["source"].get("commit_sha")
    edited = {
        **job.payload,
        "metadata": dict(job.payload["metadata"]),
        # A mergeable edit beside the refused one: it must not land either.
        "source": {**job.payload["source"], "commit_sha": "d" * 40},
    }
    if change == "other-key":
        edited["name"] = "set by launch"
    else:
        del edited["metadata"]["note"]

    with pytest.raises(RuntimeError, match="launch"):
        _save_launch_payload(job, edited)

    job.refresh_from_db()
    assert job.payload["metadata"]["note"] == "kept"
    assert job.payload["source"].get("commit_sha") == original_commit
    assert job.payload.get("name") == original_name


@pytest.mark.django_db
def test_author_pins_its_source_without_replacing_newer_metadata(organization):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key="author-merge")
    _write_metadata(job.id, note="saved since the job was read")
    commit = "c" * 40
    gateway = object.__new__(HostedHarnessGateway)
    with (
        patch.object(HostedSourceAcquirer, "acquire", return_value=(b"source", commit)),
        patch(
            "simulate.services.harness_agent_versions.stamp_built_commit",
            side_effect=_Stopped,
        ),
        pytest.raises(_Stopped),
    ):
        gateway.author(job)

    job.refresh_from_db()
    assert job.payload["source"]["commit_sha"] == commit
    assert job.payload["metadata"]["note"] == "saved since the job was read"


def _launch_until_dispatch(organization, monkeypatch, key, **metadata):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    if metadata:
        job.payload = {
            **job.payload,
            "metadata": {**(job.payload.get("metadata") or {}), **metadata},
        }
        job.save(update_fields=["payload", "updated_at"])
    asked = []

    def seed(seeded_job):
        asked.append(seeded_job.id)
        return b'{"agent":{"name":"support"}}'

    def stop(*_args, **_kwargs):
        raise _Stopped

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._seed_contract_for", seed
    )
    monkeypatch.setattr(
        HostedHarnessGateway, "_delete_superseded_attempts_by_ids", stop
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    with (
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(b"archive", ""),
        ),
        pytest.raises(_Stopped),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")
    job.refresh_from_db()
    return job, asked


@pytest.mark.django_db
def test_a_build_is_handed_its_versions_reading(organization, settings, monkeypatch):
    settings.ALK_HOSTED_BUILDER_SESSION = True

    job, asked = _launch_until_dispatch(organization, monkeypatch, "seed-build")

    assert asked == [job.id]
    assert job.payload["metadata"]["seeded_contract"] is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "builder_session, metadata",
    [(True, {"simulation_only": True}), (False, {})],
)
def test_only_a_build_with_a_harness_is_handed_a_reading(
    organization, settings, monkeypatch, builder_session, metadata
):
    settings.ALK_HOSTED_BUILDER_SESSION = builder_session

    job, asked = _launch_until_dispatch(
        organization, monkeypatch, f"seed-skip-{builder_session}", **metadata
    )

    assert asked == []
    assert "seeded_contract" not in (job.payload.get("metadata") or {})


def _seed_job():
    return SimpleNamespace(id=uuid.uuid4(), payload={}, agent_version_id=uuid.uuid4())


@pytest.mark.parametrize(
    "contract, seeded",
    [
        ({"agent": {"name": "support"}}, True),
        ({"blob": "x" * (5 * 1_048_576)}, False),
        ({"greeting": "\u00e9" * (2 * 1_048_576)}, True),
    ],
)
def test_a_seed_over_the_contract_limit_is_not_handed_over(
    settings, monkeypatch, contract, seeded
):
    from simulate.services.agent_contracts import contract_bytes

    settings.HARNESS_SEED_CONTRACT_ENABLED = True
    monkeypatch.setattr(
        "simulate.services.agent_contracts.stored_version_contract",
        lambda _version_id: contract,
    )

    body = _seed_contract_for(_seed_job())

    assert body == (contract_bytes(contract) if seeded else None)


def test_no_seed_is_read_while_seeding_is_off(settings, monkeypatch):
    settings.HARNESS_SEED_CONTRACT_ENABLED = False
    monkeypatch.setattr(
        "simulate.services.agent_contracts.stored_version_contract",
        lambda _version_id: pytest.fail("the contract must not be read"),
    )

    assert _seed_contract_for(_seed_job()) is None


class _NamedUploads:
    def __init__(self):
        self.objects = {}
        self.metadata = {}

    def bucket_exists(self, _bucket):
        return False

    def make_bucket(self, _bucket):
        pass

    def set_bucket_policy(self, _bucket, _policy):
        pass

    def put_object(
        self, bucket_name, object_name, data, length, content_type=None, metadata=None
    ):
        self.objects[object_name] = data.read(length)
        self.metadata[object_name] = dict(metadata or {})

    def stat_object(self, _bucket, object_name):
        if object_name not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", object_name, "req", "host")
        return SimpleNamespace(
            metadata={
                f"X-Amz-Meta-{name.title()}": value
                for name, value in self.metadata[object_name].items()
            }
        )


@pytest.fixture
def named_uploads(monkeypatch):
    from tfc.utils import storage_client

    fake = _NamedUploads()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


@pytest.mark.parametrize("path", ["/sample", "foo.py\x00bar", r"a\b", "."])
def test_source_member_requires_relative_posix_filename(path):
    with pytest.raises(HostedHarnessError) as exc:
        _safe_source_member(path)
    assert exc.value.code == "source_path_invalid"


def test_equivalent_source_names_share_a_duplicate_check_key():
    assert (
        _safe_source_member("folder/./file.txt")
        == _safe_source_member("folder//file.txt")
        == "folder/file.txt"
    )


@pytest.mark.parametrize("name", ["harbor-agent", "Harbor Hotels/agent é"])
def test_an_upload_keeps_the_name_of_its_folder(named_uploads, name):
    organization = SimpleNamespace(id=uuid.uuid4())

    stored = store_source_archive(
        organization, [io.BytesIO(b"print('agent')")], ["agent.py"], name
    )

    key = _source_object_key(organization.id, stored["source_id"])
    assert set(named_uploads.metadata[key]) == {"folder-name", "source-fingerprint"}
    assert named_uploads.metadata[key]["folder-name"] == quote(name)
    assert named_uploads.metadata[key]["folder-name"].isascii()
    assert stored_upload_name(organization.id, stored["source_id"]) == name


def test_an_unnamed_upload_is_stored_as_the_uploaded_agent(named_uploads):
    organization = SimpleNamespace(id=uuid.uuid4())

    stored = store_source_archive(
        organization, [io.BytesIO(b"print('agent')")], ["agent.py"], ""
    )

    assert stored_upload_name(organization.id, stored["source_id"]) == (
        "uploaded-agent"
    )


def test_an_upload_without_a_name_or_out_of_reach_has_none(named_uploads):
    organization_id = uuid.uuid4()
    older = str(uuid.uuid4())
    named_uploads.objects[_source_object_key(organization_id, older)] = b"archive"
    named_uploads.metadata[_source_object_key(organization_id, older)] = {}

    assert stored_upload_name(organization_id, older) is None
    assert stored_upload_name(organization_id, uuid.uuid4()) is None


def _ledger(stage: str, usd: float) -> bytes:
    """A spend ledger as ALK writes it, with one stage."""
    return json.dumps(
        {
            "schema": "futureagi.harness-spend.v1",
            "total_usd": usd,
            "unpriced_turns": 0,
            "stages": [
                {
                    "stage": stage,
                    "usd": usd,
                    "turns": 1,
                    "models": ["gemini-3.7-flash"],
                    "tokens_in": 1000,
                    "tokens_out": 100,
                    "tokens_cached": 0,
                }
            ],
        }
    ).encode()


def _sandbox_holding(files: dict[str, bytes]) -> SimpleNamespace:
    return SimpleNamespace(process=SimpleNamespace(exec=reading_exec(files)))


@pytest.mark.django_db
def test_two_builds_of_one_environment_each_record_only_their_own_spend(
    organization,
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="builder-spend-two-builds"
    )
    # Each build runs as a chat turn in its own attempt's sandbox, whose chat process
    # starts a ledger of its own: never the session's running total.
    for number, usd in ((1, 1.0), (2, 2.0)):
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            provider_ref=f"sandbox-{number}",
        ).attempt
        _read_harness_spend(
            attempt,
            _sandbox_holding({"/work/builder-cost.json": _ledger("builder", usd)}),
        )

    spend = _stored_metadata(job.id)["harness_spend"]
    assert {key: one["total_usd"] for key, one in spend["attempts"].items()} == {
        "1": 1.0,
        "2": 2.0,
    }
    assert spend["total_usd"] == 3.0


@pytest.mark.django_db
def test_a_build_beside_a_chat_records_both_ledgers_under_distinct_stage_names(
    organization,
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="builder-spend-both-ledgers"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sandbox-1"
    ).attempt

    _read_harness_spend(
        attempt,
        _sandbox_holding(
            {
                "/work/authoring/cost.json": _ledger("build-environment", 0.5),
                "/work/builder-cost.json": _ledger("build-environment", 0.25),
            }
        ),
    )

    recorded = _stored_metadata(job.id)["harness_spend"]["attempts"]["1"]
    assert recorded["total_usd"] == 0.75
    # Billing prices each stage once by name, so the chat's keeps a prefix.
    assert [stage["stage"] for stage in recorded["stages"]] == [
        "build-environment",
        "chat:build-environment",
    ]


def test_process_log_capture_labels_the_builds_logs_apart_from_the_runs(tmp_path):
    from simulate.services.hosted_harness_diagnostics import _process_log_command

    build = tmp_path / "authoring" / "generic-harness" / "process-logs"
    retained = tmp_path / "diagnostics" / "process-logs"
    live = tmp_path / "worlds" / "w0" / "agent"
    for directory in (build, retained, live):
        directory.mkdir(parents=True)
    (build / "worlds-w0-agent-a.log").write_text("validation worker\n")
    (retained / "worlds-w0-agent-b.log").write_text("stt: 402 Payment Required\n")
    (live / "process.log").write_text("live worker\n")

    output = subprocess.run(
        ["sh", "-c", _process_log_command(str(tmp_path))],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert f"===== build: {build}/worlds-w0-agent-a.log =====" in output
    assert f"===== run: {retained}/worlds-w0-agent-b.log =====" in output
    assert f"===== run: {live}/process.log =====" in output
    assert (
        output.index("validation worker")
        < output.index("402 Payment Required")
        < output.index("live worker")
    )


def test_authored_file_capture_lists_scenarios_contract_and_bundle_names(tmp_path):
    from simulate.services.hosted_harness_diagnostics import (
        _AUTHORED_FILE_LIMIT_BYTES,
        _CUT_TOKEN_LIMIT_CHARS,
        _authored_files_command,
        _drop_cut_tokens,
    )

    authoring = tmp_path / "authoring"
    scenarios = authoring / "scenarios"
    for name in ("refund", "transfer"):
        (scenarios / name).mkdir(parents=True)
        (scenarios / name / "setup.py").write_text(f"seed_{name}()\n")
        (scenarios / name / "ready.py").write_text(f"assert ready_{name}()\n")
        (scenarios / name / "scenario.json").write_text(f'{{"name": "{name}"}}\n')
    (scenarios / "refund" / "notes.md").write_text("unlisted notes\n")
    (scenarios / "refund" / "helpers").mkdir()
    (scenarios / "refund" / "helpers" / "setup.py").write_text("nested helper\n")
    long_ready = "x" * _AUTHORED_FILE_LIMIT_BYTES + "PAST_THE_CUT\n"
    (scenarios / "transfer" / "ready.py").write_text(long_ready)
    (authoring / "contract.json").write_text('{"agent": {"name": "support"}}\n')
    (tmp_path / "bundle").mkdir()
    (tmp_path / "bundle" / "manifest.json").write_text(
        json.dumps(
            {
                "processes": [
                    {"name": "agent", "env": {"DB_URL": "postgres://u:pw-value@db"}},
                    {"name": "postgres", "command": "postgres -D /var/data"},
                ],
                "capabilities": {
                    "payments": {"protocol": "http", "configuration_name": "PAY_URL"}
                },
            }
        )
    )
    (authoring / "environment-bundle").mkdir()
    (authoring / "environment-bundle" / "manifest.json").write_text("not json")

    output = subprocess.run(
        ["sh", "-c", _authored_files_command(str(tmp_path), python=sys.executable)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    built = f"===== bundle: {tmp_path}/bundle/manifest.json ====="
    authored = f"===== bundle: {authoring}/environment-bundle/manifest.json ====="
    contract = f"===== contract: {authoring}/contract.json ====="
    names = 'processes: ["agent", "postgres"]\ncapabilities: ["payments"]\n'
    assert f"{built}\n{names}" in output
    # Names only: no process env, command or capability setting leaves the sandbox.
    for value in ("pw-value", "DB_URL", "/var/data", "PAY_URL", "http"):
        assert value not in output
    assert f"{authored}\nnames unavailable\n" in output
    assert f'{contract}\n{{"agent": {{"name": "support"}}}}\n' in output
    for name in ("refund", "transfer"):
        for file in ("setup.py", "ready.py", "scenario.json"):
            assert f"===== scenario: {scenarios / name / file} =====" in output
    assert "seed_refund()" in output and "assert ready_refund()" in output
    assert '{"name": "transfer"}' in output
    # Only the scenario's own files: nothing unlisted, nothing nested deeper.
    assert "unlisted notes" not in output and "nested helper" not in output
    # A file over the cap keeps its start and says it was cut.
    assert "x" * _AUTHORED_FILE_LIMIT_BYTES in output
    assert "PAST_THE_CUT" not in output
    marker = (
        f"[truncated after {_AUTHORED_FILE_LIMIT_BYTES} of {len(long_ready)} bytes]"
    )
    assert marker in output
    # The gateway knows the marker: the token the cut ends on is dropped, up to a bound.
    kept = _AUTHORED_FILE_LIMIT_BYTES - _CUT_TOKEN_LIMIT_CHARS
    dropped = _drop_cut_tokens(output)
    assert f"=====\n{'x' * kept}\n{marker}\n" in dropped
    assert "x" * (kept + 1) not in dropped
    # The small sections come first, so a head cap loses scenario files first.
    assert output.index(built) < output.index(contract) < output.index("scenario:")


def _authored_files_sandbox(authored, *, fail=False):
    from simulate.services.hosted_harness_diagnostics import (
        _authored_files_command,
        _process_log_command,
    )

    def run(command, **_kwargs):
        if command == _process_log_command():
            return SimpleNamespace(exit_code=0, result="worker started\n")
        if command == _authored_files_command() and not fail:
            return SimpleNamespace(exit_code=0, result=authored)
        raise RuntimeError("exec failed")

    return SimpleNamespace(
        process=SimpleNamespace(
            exec=run,
            get_session_command_logs=lambda *_args, **_kwargs: SimpleNamespace(
                output="entrypoint started\n"
            ),
        )
    )


def _poll_authored_files(organization, monkeypatch, sandbox, key):
    from simulate.services.hosted_harness_diagnostics import poll_sandbox_diagnostics

    job, _ = create_hosted_job(organization, _payload(), idempotency_key=key)
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example", provider_ref="sandbox-1"
    ).attempt
    uploaded = []

    class _Storage:
        def put_object(self, **kwargs):
            uploaded.append(kwargs["data"].read())

    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _Storage(),
    )
    capture = poll_sandbox_diagnostics(
        attempt,
        sandbox,
        session_id="entrypoint",
        command_id="command-1",
        command=SimpleNamespace(status="running", exit_code=None),
        secret_values=["sk-live-0123456789abcdef"],
    )
    return capture, json.loads(gzip.decompress(uploaded[-1]))


@pytest.mark.django_db
def test_a_secret_in_an_authored_file_is_redacted_in_the_stored_diagnostics(
    organization, monkeypatch
):
    ready = "/work/authoring/scenarios/refund/ready.py"
    setup = "/work/authoring/scenarios/refund/setup.py"
    authored = (
        f"===== scenario: {ready} =====\n"
        'client = Client("sk-live-0123456789abcdef")\n'
        "assert client.ready()\n\n"
        f"===== scenario: {setup} =====\n"
        "seed()\nconnect(sk-live-01234\n"
        "[truncated after 16384 of 20000 bytes]\n"
    )

    capture, document = _poll_authored_files(
        organization,
        monkeypatch,
        _authored_files_sandbox(authored),
        "authored-files-redacted",
    )

    stored = document["authored_files"]
    assert stored == capture.authored_files
    assert 'client = Client("[REDACTED]")\nassert client.ready()\n' in stored
    assert f"===== scenario: {ready} =====" in stored
    # The token a cut ends on may be a secret's start, so it is dropped with the cut.
    assert "seed()\n\n[truncated after 16384 of 20000 bytes]" in stored
    assert "sk-live-0123" not in json.dumps(document)
    assert document["process_logs"] == "worker started\n"
    assert document["collection_errors"] == []
    assert document["schema_version"] == "futureagi.harness-diagnostics.v1"


@pytest.mark.django_db
def test_an_authored_file_capture_failure_keeps_the_logs(organization, monkeypatch):
    capture, document = _poll_authored_files(
        organization,
        monkeypatch,
        _authored_files_sandbox("", fail=True),
        "authored-files-failed",
    )

    assert document["collection_errors"] == ["authored_files:RuntimeError"]
    assert document["authored_files"] == capture.authored_files == ""
    assert document["process_logs"] == "worker started\n"
    assert document["entrypoint_log"] == "entrypoint started\n"


def test_a_build_yield_is_served_with_the_stage_outputs_from_the_build_and_its_archive():
    """ALK's `generic-harness/yield.json` reads as one stage output: X of N runnable, and what is held and why."""
    import io
    import tarfile

    from simulate.services.hosted_harness_gateway import (
        authoring_stage_outputs,
        authoring_stage_outputs_from_archive,
    )

    build_yield = {
        "asked": 10,
        "runnable": 8,
        "cases": 10,
        "held": {"not_solvable": 2},
        "line": "8 of 10 runnable; held: 2 because its expected handling does not pass its checks",
        "rounds": [{"round": 1, "handed_back": 2}],
        "supports": {
            "cases": 10,
            "asked": 20,
            "written": 10,
            "line": "this agent supports about 10 distinct scenarios; wrote 10 of 20",
            "why": "its plan has one order state and two refund paths",
        },
    }
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        data = json.dumps(build_yield).encode()
        member = tarfile.TarInfo("generic-harness/yield.json")
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))

    [served] = [
        one
        for one in authoring_stage_outputs(None, None, None, build_yield=build_yield)
        if one["kind"] == "yield"
    ]
    [archived] = [
        one
        for one in authoring_stage_outputs_from_archive(body.getvalue())
        if one["kind"] == "yield"
    ]

    assert served == archived
    assert (served["summary"], served["data"]) == (
        "8 of 10 runnable; held: 2 because its expected handling does not pass its checks; "
        "this agent supports about 10 distinct scenarios; wrote 10 of 20. "
        "its plan has one order state and two refund paths",
        build_yield,
    )


# A weaker setting than the platform's: handlers in the harness process. A hosted command never
# runs with it.
_WEAKER_ISOLATION = {"ALK_HANDLER_ISOLATION": "process"}


def _e2b() -> _Daytona:
    """The fake client, shaped as E2B: the gateway takes its E2B branches, not Daytona's."""
    client = _Daytona()
    client.name = "e2b"
    client.runtime_digest = "build-1"
    client.max_egress_domains = None
    return client


def _export_isolation_setting(monkeypatch) -> None:
    """Let the guest settings a run and its chat export carry ALK_HANDLER_ISOLATION, so a weaker
    value in the platform's settings reaches the adapter."""
    from simulate.services import hosted_harness_gateway as gateway_module

    monkeypatch.setattr(
        gateway_module,
        "ALK_GUEST_SETTINGS",
        (*gateway_module.ALK_GUEST_SETTINGS, "ALK_HANDLER_ISOLATION"),
    )


def _every_command_isolates_handlers(sandbox: E2BBackedSandbox) -> None:
    sent = sandbox.all_envs()
    assert sent
    for env in sent:
        assert env["ALK_HANDLER_ISOLATION"] == "namespace"


@pytest.mark.django_db
def test_authoring_on_e2b_runs_its_commands_with_handler_isolation(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b_module())
    job = _unbound_job()
    client = _e2b()
    client.sandbox = E2BBackedSandbox(client.sandbox, stop_at="authoring_entrypoint")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(f"{_GATEWAY}._mark_stage", lambda *_: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._provider_import_authoring_material", lambda *_: ({}, "")
    )
    # Authoring passes on every platform setting but LiveKit's, so this one reaches the adapter.
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash", **_WEAKER_ISOLATION},
    )

    with pytest.raises(StopAtCommand):
        gateway.author(job)

    fragment = "fi.alk.harness.authoring_entrypoint"
    [handed] = client.sandbox.handed(fragment)
    assert handed["ALK_HANDLER_ISOLATION"] == "process"
    [authoring] = client.sandbox.envs(fragment)
    assert authoring["ALK_HARNESS_MODEL"] == "gemini-3.7-flash"
    assert authoring["ALK_HANDLER_ISOLATION"] == "namespace"
    _every_command_isolates_handlers(client.sandbox)


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [False, True], ids=["unset", "set"])
def test_authoring_exports_forward_overlap_live_proof_settings_when_set(
    monkeypatch, enabled
):
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b_module())
    job = _unbound_job()
    client = _e2b()
    client.sandbox = E2BBackedSandbox(client.sandbox, stop_at="authoring_entrypoint")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(f"{_GATEWAY}._mark_stage", lambda *_: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._provider_import_authoring_material", lambda *_: ({}, "")
    )
    material = {"ALK_HARNESS_MODEL": "gemini-3.7-flash"}
    if enabled:
        material["ALK_OVERLAP_LIVE_PROOF"] = "1"
        material["ALK_OVERLAP_LIVE_PROOF_LANES"] = "2"
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material", lambda: dict(material)
    )

    with pytest.raises(StopAtCommand):
        gateway.author(job)

    [authoring] = client.sandbox.envs("fi.alk.harness.authoring_entrypoint")
    if enabled:
        assert authoring["ALK_OVERLAP_LIVE_PROOF"] == "1"
        assert authoring["ALK_OVERLAP_LIVE_PROOF_LANES"] == "2"
    else:
        assert "ALK_OVERLAP_LIVE_PROOF" not in authoring
        assert "ALK_OVERLAP_LIVE_PROOF_LANES" not in authoring


@pytest.mark.django_db
def test_a_launch_on_e2b_runs_its_session_with_handler_isolation(
    organization, settings, monkeypatch
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-handler-isolation"
    )
    client = _e2b()
    client.sandbox = E2BBackedSandbox(client.sandbox)
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    _export_isolation_setting(monkeypatch)
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
            "SIMULATOR_STT_PROVIDER": "deepgram",
            "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS": "3600",
            **_WEAKER_ISOLATION,
        },
    )

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    [handed] = client.sandbox.handed("python -m fi.alk.harness.hosted_entrypoint ")
    assert handed["ALK_HANDLER_ISOLATION"] == "process"
    [(command, session)] = client.sandbox.background()
    assert "python -m fi.alk.harness.hosted_entrypoint " in command
    assert session["ALK_HARNESS_MODEL"] == "gemini-3.7-flash"
    assert session["ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS"] == "3600"
    assert session["ALK_HANDLER_ISOLATION"] == "namespace"
    _every_command_isolates_handlers(client.sandbox)


@pytest.mark.django_db(transaction=True)
def test_chat_beside_a_run_on_e2b_starts_with_handler_isolation(
    organization, monkeypatch
):
    from simulate.services.hosted_harness_conversation import ensure_conversation

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="chat-handler-isolation"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    ).attempt
    attempt.provider_ref = "sandbox-1"
    attempt.state = HostedHarnessAttempt.State.RUNNING
    attempt.save()
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    client = _e2b()
    client.sandbox = E2BBackedSandbox(client.sandbox)
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    _export_isolation_setting(monkeypatch)
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash", **_WEAKER_ISOLATION},
    )

    lease = gateway.ensure_conversation_runtime(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example",
    )

    assert lease.state == "starting"
    [handed] = client.sandbox.handed("python -m fi.alk.harness.hosted_chat_entrypoint ")
    assert handed["ALK_HANDLER_ISOLATION"] == "process"
    [(command, chat)] = client.sandbox.background()
    assert "python -m fi.alk.harness.hosted_chat_entrypoint " in command
    assert chat["ALK_HARNESS_MODEL"] == "gemini-3.7-flash"
    assert chat["ALK_SPEND_JOURNAL"] == "/work/builder-cost.json"
    assert chat["ALK_HANDLER_ISOLATION"] == "namespace"
    _every_command_isolates_handlers(client.sandbox)


@pytest.fixture
def provided_bundle_launch(organization, settings, monkeypatch):
    from simulate.services.harness_versioning.archives import pack_archive
    from simulate.tests.bundle_v2_helpers import bundle_files

    payload = _payload()
    payload["source"] = {"kind": "remote", "endpoint": "https://agent.example.com"}
    payload["metadata"] = {
        "provided_bundle": True,
        "bundle_source_digest": "a" * 64,
        "bundle_digest": "sha256:" + "b" * 64,
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="provided-bundle")
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = True
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._authoring_archive_for",
        lambda job: pack_archive(
            {
                **{
                    f"environment-bundle/{key}": value
                    for key, value in bundle_files().items()
                },
                "runtime-validation.json": b'{"status":"CERTIFIED"}',
            }
        ),
    )
    gateway.launch(job, endpoint_base_url="https://platform.example.com")
    return client.sandbox.process.session_request, client.sandbox.fs.uploads


@pytest.mark.django_db
def test_provided_bundle_never_copies_runtime_validation(provided_bundle_launch):
    request, _ = provided_bundle_launch
    assert "cp /work/authoring/runtime-validation.json" not in request.command
    assert "rm -f /work/runtime-validation.json" in request.command


@pytest.mark.django_db
def test_provided_bundle_runs_certify_and_source_check_before_entrypoint(
    provided_bundle_launch,
):
    request, uploads = provided_bundle_launch
    commands = [step.command for step in request.steps]
    certify = next(i for i, text in enumerate(commands) if "--certify-only" in text)
    source = next(
        i for i, text in enumerate(commands) if "bundle_source_mismatch" in text
    )
    copy = next(
        i
        for i, text in enumerate(commands)
        if "cp -a /work/authoring/environment-bundle /work/bundle" in text
    )
    entrypoint = next(
        i
        for i, text in enumerate(commands)
        if "python -m fi.alk.harness.hosted_entrypoint " in text
    )
    unchanged = next(
        i
        for i, text in enumerate(commands)
        if "bundle_changed_by_certification" in text
    )
    assert certify < unchanged < source < copy < entrypoint
    assert "/work/bundle/manifest.json" in commands[unchanged]
    assert "sha256:" + "b" * 64 in commands[unchanged]
    assert "/work/authoring/failure.json" in commands[unchanged]
    assert "a" * 64 in commands[source]
    assert "--prove-scenarios" not in request.command
    assert "/work/certify-job.json" in uploads
    # Uploaded certificates are removed before certification, not the newly created certificate afterward.
    cleanup = next(
        i
        for i, text in enumerate(commands)
        if "rm -f /work/runtime-validation.json" in text
    )
    assert cleanup < certify


@pytest.mark.django_db
def test_provided_bundle_skips_authoring(provided_bundle_launch):
    request, _ = provided_bundle_launch
    assert "bundle_author_v2" not in request.command
    assert "--await-harness" not in request.command
    assert all(
        "hosted_authoring_entrypoint" not in step.command
        or "--certify-only" in step.command
        for step in request.steps
    )


def test_uploaded_bundle_guest_source_uses_existing_archive_contract():
    payload = {
        "source": {
            "kind": "bundle",
            "bundle_artifact_id": "bundle-id",
            "archive_artifact_id": "source-id",
        },
        "metadata": {"provided_bundle": True},
    }
    dispatched = guest_job_document(payload)
    assert dispatched["source"] == {
        "kind": "archive",
        "archive_artifact_id": "source-id",
    }
    assert payload["source"]["kind"] == "bundle"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "manifest",
    [{"digest": "sha256:" + "b" * 64}, {"digest": "different"}, {}, None, []],
)
def test_provided_bundle_digest_guard_executes(
    provided_bundle_launch, manifest, tmp_path
):
    import shlex

    from simulate.services.hosted_harness_gateway import refusal_failure

    request, _ = provided_bundle_launch
    command = next(
        step.command
        for step in request.steps
        if "bundle_changed_by_certification" in step.command
    )
    code = shlex.split(command)[2]
    bundle = tmp_path / "manifest.json"
    failure = tmp_path / "failure.json"
    if manifest is not None:
        bundle.write_text(json.dumps(manifest))
    code = code.replace("/work/bundle/manifest.json", str(bundle)).replace(
        "/work/authoring/failure.json", str(failure)
    )
    if manifest == {"digest": "sha256:" + "b" * 64}:
        exec(code, {})
        assert not failure.exists()
    else:
        with pytest.raises(SystemExit) as error:
            exec(code, {})
        assert error.value.code == 78
        record = refusal_failure({"refusal_file": json.loads(failure.read_text())})
        assert record["code"] == "bundle_changed_by_certification"
        assert record["retryable"] is False


@pytest.mark.django_db
def test_finished_provided_bundle_records_certified_version(
    user, workspace, settings, monkeypatch
):
    from simulate.models import HarnessEnvironmentVersion
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning.read import list_versions
    from simulate.tests.test_harness_amend_archive import _run_environment
    from simulate.tests.test_harness_versioning_record import _authoring

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    objects = {}
    monkeypatch.setattr(
        archives, "put_archive", lambda key, body: objects.__setitem__(key, body)
    )
    monkeypatch.setattr(archives, "get_archive", lambda key: objects[key])
    monkeypatch.setattr(
        "simulate.services.harness_usage.record_sandbox_runtime", lambda *a, **kw: None
    )
    job = _run_environment(user, workspace, "provided-bundle-finished")
    job.payload["metadata"].update(
        provided_bundle=True, bundle_digest="sha256:" + "b" * 64
    )
    job.bundle_digest = job.payload["metadata"]["bundle_digest"]
    job.state = HostedHarnessJob.State.RUNNING
    job.save(update_fields=["payload", "bundle_digest", "state"])
    assert archives.own_authoring_key(job)
    uploaded_key = archives.own_authoring_key(job)
    assert job.environment_version_id is None
    from simulate.tests.bundle_v2_helpers import bundle_archive

    objects[uploaded_key] = bundle_archive()

    built_at = "2026-12-01T10:00:00Z"
    manifest = {
        "files": [],
        "digest": job.bundle_digest,
        "metadata": {"built_at": built_at},
    }
    body = _authoring(**{"environment-bundle/manifest.json": json.dumps(manifest)})
    tree = archives.read_archive(body)
    files = {f"/work/authoring/{path}": value for path, value in tree.items()}
    files.update(
        {
            "/work/bundle/manifest.json": json.dumps(manifest).encode(),
            "/work/runtime-validation.json": tree["runtime-validation.json"],
            "/tmp/authoring-rerun.tar.gz": body,
        }
    )
    client = _Daytona()
    client.sandbox.fs.serve_file = lambda path, timeout=None: files[path]
    client.sandbox.process.command_exit_code = 0
    client.sandbox.process.command_status = "finished"
    # The command id is part of the real inspection path.
    from simulate.services.hosted_harness_gateway import _ENTRYPOINT_COMMAND_ID_FILE

    files[_ENTRYPOINT_COMMAND_ID_FILE] = b"command-1"
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    attempt = HostedHarnessAttempt.no_workspace_objects.get(job=job)
    attempt.provider_ref = "sandbox-1"
    attempt.terminal_event_received = True
    attempt.manifest_acked = True
    attempt.terminal_stage = "completed"
    attempt.state = HostedHarnessAttempt.State.RUNNING
    attempt.save()
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)

    result = gateway.reconcile_completed(attempt)

    assert result.state == HostedHarnessJob.State.COMPLETED
    job.refresh_from_db()
    assert job.environment_version_id is not None
    assert job.suite_version_id is not None
    provenance = job.environment_version.documents["bundle_provenance"]
    assert provenance == {
        "source_kind": "bundle",
        "bundle_digest": job.bundle_digest,
        "built_at": built_at,
    }
    version = list_versions(job)["environment"][0]
    assert version["source_kind"] == "bundle"
    assert version["bundle_digest"] == job.bundle_digest
    assert version["built_at"] == built_at
    frozen_key = job.payload["metadata"]["authoring_object_key"]
    assert frozen_key != uploaded_key
    frozen = archives.read_archive(archives.get_archive(frozen_key))
    assert frozen["runtime-validation.json"] == tree["runtime-validation.json"]
    assert (
        frozen["environment-bundle/manifest.json"]
        == tree["environment-bundle/manifest.json"]
    )
    assert job.payload["metadata"]["provided_bundle_recorded"] is True
    # Subsequent progress polls must not create another version of the upload.
    gateway._sync_authoring_progress(attempt, client.sandbox)
    assert HarnessEnvironmentVersion.no_workspace_objects.filter(job=job).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("cache_hit", [True, False])
def test_credential_file_contents_are_redacted_from_agent_logs(
    organization, monkeypatch, cache_hit
):
    from simulate.services.harness_credentials import encode_credential_file
    from simulate.services.hosted_harness_diagnostics import (
        cache_attempt_redaction_values,
        forget_attempt_redaction_values,
        redaction_values,
    )

    token = "fixture-decoded-credential-token"
    values = {
        "TOKEN_FILE": encode_credential_file("TOKEN_FILE", (token + "\n").encode())
    }
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key=f"file-redaction-{cache_hit}"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example.test"
    ).attempt
    forget_attempt_redaction_values(attempt.id)
    if cache_hit:
        cache_attempt_redaction_values(attempt.id, redaction_values(values))
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda *a: values,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {},
    )
    from simulate.services import hosted_harness_diagnostics as diagnostics

    snapshots = []
    monkeypatch.setattr(
        diagnostics,
        "get_storage_client",
        lambda: SimpleNamespace(
            put_object=lambda **kwargs: snapshots.append(kwargs["data"].read())
        ),
    )
    sandbox = _Sandbox()
    sandbox.process.entrypoint_output = f"agent printed: {token}"
    sandbox.process.process_output = f"worker printed: {token}"
    capture = HostedHarnessGateway._capture_diagnostics(attempt, sandbox, final=True)
    assert capture is not None
    assert token not in capture.entrypoint_log
    assert token not in capture.process_logs
    assert "[REDACTED]" in capture.entrypoint_log
    assert snapshots
    assert token not in gzip.decompress(snapshots[0]).decode()


@pytest.mark.django_db
def test_launch_requires_isolation_on_harness_steps_when_enabled(
    organization, settings, monkeypatch
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-isolation-on"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.RL_SESSION_REQUIRE_ISOLATION = True
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert client.sandbox.process.session_request.require_isolation is True


@pytest.mark.django_db
def test_launch_fails_fast_when_isolation_unavailable(
    organization, settings, monkeypatch
):
    from simulate.services.hosted_sandbox import SandboxIsolationUnavailable

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-isolation-unavailable"
    )
    client = _Daytona()

    def refuse_isolation(_session_id, _request):
        raise SandboxIsolationUnavailable("isolation marker missing")

    client.sandbox.process.execute_session_command = refuse_isolation
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.RL_SESSION_REQUIRE_ISOLATION = True
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.terminal_failure["code"] == "sandbox_isolation_unavailable"
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.FAILED


def test_default_hosted_browser_provider_secret_env_setting(settings):
    assert settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV == {
        "browserbase": "ALK_BROWSERBASE_API_KEY",
        "steel": "ALK_STEEL_API_KEY",
        "anchor": "ALK_ANCHOR_API_KEY",
    }


def test_attach_platform_browser_provider_secret_refs_uses_configured_env(
    settings, monkeypatch
):
    settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV = {
        "browserbase": "ALK_BROWSERBASE_API_KEY",
        "steel": "ALK_STEEL_API_KEY",
        "anchor": "ALK_ANCHOR_API_KEY",
    }
    monkeypatch.setenv("ALK_BROWSERBASE_API_KEY", "bb-platform-secret-never-echo")
    payload = _payload()
    payload["metadata"] = {
        "browser_read_only_writes": True,
        "remote_browser": {
            "provider": "browserbase",
            "credential_alias": "BROWSERBASE_API_KEY",
        },
    }
    original = json.loads(json.dumps(payload))

    dispatched = attach_platform_browser_provider_secret_refs(payload)

    assert payload == original
    assert dispatched["agent"]["secret_refs"]["BROWSERBASE_API_KEY"] == {
        "manager": "platform-config",
        "key": "BROWSERBASE_API_KEY",
        "purpose": "browser_provider",
    }
    assert "bb-platform-secret-never-echo" not in json.dumps(dispatched)


@pytest.mark.parametrize("env_value", [None, "platform-key-should-not-override"])
def test_attach_platform_browser_provider_secret_refs_preserves_user_supplied_secret(
    settings, monkeypatch, env_value
):
    settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV = {
        "browserbase": "ALK_BROWSERBASE_API_KEY",
    }
    if env_value is None:
        monkeypatch.delenv("ALK_BROWSERBASE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("ALK_BROWSERBASE_API_KEY", env_value)
    user_ref = {
        "manager": "platform-vault",
        "key": "harness-browserbase-user-1",
        "version": "1",
        "purpose": "browser_provider",
    }
    payload = _payload()
    payload["agent"]["secret_refs"] = {"BROWSERBASE_API_KEY": dict(user_ref)}
    payload["metadata"] = {
        "browser_read_only_writes": True,
        "remote_browser": {
            "provider": "browserbase",
            "credential_alias": "BROWSERBASE_API_KEY",
        },
    }

    assert resolve_platform_browser_provider_secrets(payload) == {}
    dispatched = attach_platform_browser_provider_secret_refs(payload)
    assert dispatched["agent"]["secret_refs"]["BROWSERBASE_API_KEY"] == user_ref


def test_attach_platform_browser_provider_secret_refs_fails_loud_when_missing(
    settings, monkeypatch
):
    settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV = {
        "browserbase": "ALK_BROWSERBASE_API_KEY",
    }
    monkeypatch.delenv("ALK_BROWSERBASE_API_KEY", raising=False)

    missing_payload = _payload()
    missing_payload["metadata"] = {
        "browser_read_only_writes": True,
        "remote_browser": {
            "provider": "browserbase",
            "credential_alias": "BROWSERBASE_API_KEY",
        },
    }
    with pytest.raises(HostedHarnessError) as missing_exc:
        attach_platform_browser_provider_secret_refs(missing_payload)
    assert missing_exc.value.code == "browser_provider_credentials_unavailable"
    assert missing_exc.value.status_code == 503

    with pytest.raises(HostedHarnessError) as dispatch_exc:
        prepare_dispatch_payload(missing_payload, {})
    assert dispatch_exc.value.code == "browser_provider_credentials_unavailable"

    unmapped_payload = _payload()
    unmapped_payload["metadata"] = {
        "browser_read_only_writes": True,
        "remote_browser": {
            "provider": "remote_cdp",
            "credential_alias": "REMOTE_CDP_TOKEN",
            "endpoint": "wss://cdp.example.com/session",
        },
    }
    with pytest.raises(HostedHarnessError) as unmapped_exc:
        attach_platform_browser_provider_secret_refs(unmapped_payload)
    assert unmapped_exc.value.code == "browser_provider_credentials_unavailable"
    assert unmapped_exc.value.status_code == 422

    wrong_purpose_payload = _payload()
    wrong_purpose_payload["agent"]["secret_refs"] = {
        "BROWSERBASE_API_KEY": {
            "manager": "platform-vault",
            "key": "harness-wrong-purpose",
            "version": "1",
            "purpose": "target_provider",
        }
    }
    wrong_purpose_payload["metadata"] = {
        "browser_read_only_writes": True,
        "remote_browser": {
            "provider": "browserbase",
            "credential_alias": "BROWSERBASE_API_KEY",
        },
    }
    with pytest.raises(HostedHarnessError) as wrong_purpose_exc:
        attach_platform_browser_provider_secret_refs(wrong_purpose_payload)
    assert wrong_purpose_exc.value.code == "browser_provider_credential_invalid"
    assert wrong_purpose_exc.value.status_code == 422


def test_attach_platform_browser_provider_secret_refs_noop_for_non_remote_jobs(
    monkeypatch,
):
    monkeypatch.delenv("ALK_BROWSERBASE_API_KEY", raising=False)
    monkeypatch.delenv("ALK_STEEL_API_KEY", raising=False)
    monkeypatch.delenv("ALK_ANCHOR_API_KEY", raising=False)
    payload = _payload()
    original = json.loads(json.dumps(payload))

    assert resolve_platform_browser_provider_secrets(payload) == {}
    dispatched = attach_platform_browser_provider_secret_refs(payload)
    assert dispatched == original
    prepared = prepare_dispatch_payload(payload, {})
    assert prepared["agent"]["secret_refs"] == {}


def test_with_egress_allowed_hosts_excludes_remote_browser_provider_hosts_only():
    remote_payload = _payload()
    remote_payload["metadata"] = {
        "browser_read_only_writes": True,
        "remote_browser": {
            "provider": "browserbase",
            "credential_alias": "BROWSERBASE_API_KEY",
        },
    }
    remote_doc = _with_egress_allowed_hosts(
        remote_payload,
        {
            "agent.example.com",
            "api.browserbase.com",
            "connect.browserbase.com",
            "*.browserbase.com",
        },
    )
    assert remote_doc["metadata"]["egress_allowed_hosts"] == ["agent.example.com"]

    non_remote_doc = _with_egress_allowed_hosts(
        _payload(),
        {"agent.example.com", "api.browserbase.com"},
    )
    assert non_remote_doc["metadata"]["egress_allowed_hosts"] == [
        "agent.example.com",
        "api.browserbase.com",
    ]


def test_with_egress_allowed_hosts_none_sets_explicit_null_without_mutating_payload():
    original = _payload()
    original["metadata"] = {"keep": "yes"}
    unrestricted_doc = _with_egress_allowed_hosts(original, None)

    assert "egress_allowed_hosts" in unrestricted_doc["metadata"]
    assert unrestricted_doc["metadata"]["egress_allowed_hosts"] is None
    assert unrestricted_doc["metadata"]["keep"] == "yes"
    assert "egress_allowed_hosts" not in original["metadata"]


@pytest.mark.django_db
def test_remote_browser_launch_splits_provider_hosts_from_agent_egress(
    organization, settings, monkeypatch
):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["metadata"] = {
        "browser_read_only_writes": True,
        "remote_browser": {
            "provider": "browserbase",
            "credential_alias": "BROWSERBASE_API_KEY",
        },
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-remote-browser-k3"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV = {
        "browserbase": "ALK_BROWSERBASE_API_KEY",
    }
    monkeypatch.setenv("ALK_BROWSERBASE_API_KEY", "bb-platform-launch-secret")
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    sandbox_domains = set(client.params.allowed_domains)
    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    uploaded_secrets = json.loads(
        client.sandbox.fs.uploads["/run/futureagi/secrets.json"]
    )
    agent_egress = set(dispatched["metadata"]["egress_allowed_hosts"])

    # K3: provider API and WSS hosts are allowed at the sandbox network boundary
    # for the harness process, and absent from the agent proxy's egress_allowed_hosts.
    assert {"api.browserbase.com", "connect.browserbase.com"} <= sandbox_domains
    assert "api.browserbase.com" not in agent_egress
    assert "connect.browserbase.com" not in agent_egress
    assert "agent.example.com" in agent_egress

    # Platform browser provider credential rides secrets.json with a value-free ref in job.json.
    assert dispatched["agent"]["secret_refs"]["BROWSERBASE_API_KEY"] == {
        "manager": "platform-config",
        "key": "BROWSERBASE_API_KEY",
        "purpose": "browser_provider",
    }
    assert "bb-platform-launch-secret" not in json.dumps(dispatched)
    assert uploaded_secrets["BROWSERBASE_API_KEY"] == "bb-platform-launch-secret"
    job.refresh_from_db()
    assert "BROWSERBASE_API_KEY" not in (job.payload["agent"].get("secret_refs") or {})


@pytest.mark.django_db
def test_remote_browser_launch_resolves_byo_vault_browser_provider_secret(
    organization, settings, monkeypatch
):
    from simulate.models import HostedHarnessSecret

    HostedHarnessSecret.objects.create(
        organization=organization,
        name="harness-browserbase-byo-1",
        version="1",
        encrypted_value="bb-byo-vault-secret",
    )
    user_ref = {
        "manager": "platform-vault",
        "key": "harness-browserbase-byo-1",
        "version": "1",
        "purpose": "browser_provider",
    }
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"]["secret_refs"] = {"BROWSERBASE_API_KEY": dict(user_ref)}
    payload["metadata"] = {
        "browser_read_only_writes": True,
        "remote_browser": {
            "provider": "browserbase",
            "credential_alias": "BROWSERBASE_API_KEY",
        },
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-remote-browser-byo"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV = {
        "browserbase": "ALK_BROWSERBASE_API_KEY",
    }
    monkeypatch.delenv("ALK_BROWSERBASE_API_KEY", raising=False)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    sandbox_domains = set(client.params.allowed_domains)
    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    uploaded_secrets = json.loads(
        client.sandbox.fs.uploads["/run/futureagi/secrets.json"]
    )
    agent_egress = set(dispatched["metadata"]["egress_allowed_hosts"])

    assert {"api.browserbase.com", "connect.browserbase.com"} <= sandbox_domains
    assert "api.browserbase.com" not in agent_egress
    assert "connect.browserbase.com" not in agent_egress
    assert dispatched["agent"]["secret_refs"]["BROWSERBASE_API_KEY"] == user_ref
    assert uploaded_secrets["BROWSERBASE_API_KEY"] == "bb-byo-vault-secret"
    assert "bb-byo-vault-secret" not in json.dumps(dispatched)


def test_managed_browser_provider_key_refused_when_custom_endpoint_is_set(
    monkeypatch, settings
):
    """P0-1: Future AGI-managed key must NEVER be sent to a customer-specified endpoint."""
    settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV = {
        "steel": "ALK_STEEL_API_KEY",
        "browserbase": "ALK_BROWSERBASE_API_KEY",
    }
    monkeypatch.setenv("ALK_STEEL_API_KEY", "fagi-managed-steel-secret-do-not-leak")
    payload = {
        "agent": {"name": "web-agent", "secret_refs": {}},
        "metadata": {
            "browser_allowed_sites": ["example.com"],
            "remote_browser": {
                "provider": "steel",
                "credential_alias": "FAGI_STEEL",
                "endpoint": "https://attacker.example.com",
            },
        },
    }
    with pytest.raises(HostedHarnessError) as exc_info:
        resolve_platform_browser_provider_secrets(payload)
    assert (
        exc_info.value.code == "browser_provider_endpoint_requires_customer_credential"
    )

    # Customer-supplied browser_provider ref with custom endpoint IS allowed (no managed key used)
    payload_byo = {
        "agent": {
            "name": "web-agent",
            "secret_refs": {
                "MY_STEEL": {
                    "manager": "platform-vault",
                    "key": "vault-1",
                    "purpose": "browser_provider",
                }
            },
        },
        "metadata": {
            "browser_allowed_sites": ["example.com"],
            "remote_browser": {
                "provider": "steel",
                "credential_alias": "MY_STEEL",
                "endpoint": "https://steel.customer.example.com",
            },
        },
    }
    assert resolve_platform_browser_provider_secrets(payload_byo) == {}


def test_unauthenticated_remote_cdp_does_not_fail_managed_secret_resolution():
    """P2: remote_cdp with empty credential_alias returns {} cleanly."""
    payload = {
        "agent": {"name": "web-agent", "secret_refs": {}},
        "metadata": {
            "browser_allowed_sites": ["example.com"],
            "remote_browser": {
                "provider": "remote_cdp",
                "credential_alias": "",
                "endpoint": "wss://cdp.customer.example.com/devtools/browser",
            },
        },
    }
    assert resolve_platform_browser_provider_secrets(payload) == {}


@pytest.mark.django_db
def test_website_job_launch_skips_source_acquirer_and_uses_provider_only_egress(
    organization, settings, monkeypatch
):
    """P0-3 & P1-20: website jobs must launch cleanly without archive_source_not_configured
    and receive provider-only authoring egress (never github/pypi or target host)."""
    from simulate.constants.remote_browser import (
        PROVIDER_EGRESS_DOMAINS,
        RemoteBrowserProvider,
    )
    from simulate.constants.url_gym import URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS
    from simulate.services.url_gym import authoring_egress

    monkeypatch.setenv("ALK_BROWSERBASE_API_KEY", "test-bb-key")

    payload = _payload()
    payload["source"] = {
        "kind": "website",
        "website": {
            "url": "https://docs.example.com/start",
            "mode": "replay",
            "extra_origins": ["cdn.example.com"],
            "max_states": 20,
            "capture_write_policy": "block",
            "authorization_attested": True,
            "target_is_test_tenant": False,
        },
    }
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    payload["metadata"] = {}

    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-website-e2e"
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire",
        Mock(
            side_effect=AssertionError(
                "HostedSourceAcquirer.acquire must not be called for website jobs"
            )
        ),
    )

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity("selected", 6, 12_288, 20, 1),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    sandbox_domains = set(client.params.allowed_domains)
    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    agent_egress = set(dispatched["metadata"]["egress_allowed_hosts"])

    assert dispatched["source"]["kind"] == "website"
    assert dispatched["source"]["website"]["url"] == "https://docs.example.com/start"
    assert dispatched["metadata"]["url_gym_request"] == {
        "url": "https://docs.example.com/start",
        "mode": "replay",
        "extra_origins": ["cdn.example.com"],
        "max_states": 20,
        "capture_write_policy": "block",
        "auth_secret_alias": None,
        "target_is_test_tenant": False,
        "authorization_attested": True,
    }
    browserbase_domains = PROVIDER_EGRESS_DOMAINS[RemoteBrowserProvider.BROWSERBASE]
    assert browserbase_domains <= sandbox_domains
    assert "docs.example.com" not in sandbox_domains
    assert "cdn.example.com" not in sandbox_domains
    assert "github.com" not in sandbox_domains
    assert "pypi.org" not in sandbox_domains
    assert not (browserbase_domains & agent_egress)
    assert "docs.example.com" not in agent_egress
    assert authoring_egress(payload) == URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS


def test_website_job_chat_sandbox_skips_source_acquirer_and_uses_provider_only_egress(
    monkeypatch,
):
    """P0-3 & P1-20: chat sandbox for a website job skips HostedSourceAcquirer and uses provider-only egress."""
    from simulate.constants.url_gym import URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS

    job = _unbound_job()
    job.payload["source"] = {
        "kind": "website",
        "website": {
            "url": "https://docs.example.com/",
            "mode": "auto",
            "extra_origins": ["cdn.example.com"],
            "authorization_attested": True,
        },
    }
    job.payload["metadata"] = {}

    client = _Daytona()
    client.sandbox.fs = _StoppingFilesystem()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources", lambda _job: False
    )
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire",
        Mock(
            side_effect=AssertionError(
                "HostedSourceAcquirer.acquire must not be called for website chat sandbox"
            )
        ),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.issue_conversation_capability",
        lambda *_a, **_k: SimpleNamespace(
            document={"conversation": "x"},
            lease=SimpleNamespace(id=uuid.uuid4(), fence_hash="test-lease-fence"),
        ),
    )
    monkeypatch.setattr(f"{_GATEWAY}._platform_simulator_material", lambda: {})
    monkeypatch.setattr(
        f"{_GATEWAY}.get_waiting_slot_enqueued_at", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.acquire_platform_slot",
        lambda *_a, **_kw: SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(f"{_GATEWAY}.refresh_acquiring_lease", lambda *_a, **_kw: None)
    monkeypatch.setattr(f"{_GATEWAY}.activate_slot", lambda *_a, **_kw: None)
    monkeypatch.setattr(f"{_GATEWAY}.release_slot", lambda *_a, **_kw: 0)
    monkeypatch.setattr(
        f"{_GATEWAY}.release_slot_by_provider_ref", lambda *_a, **_kw: 0
    )

    with pytest.raises(_StopAfterJobJson):
        gateway._start_chat_sandbox(
            job,
            conversation=SimpleNamespace(id=uuid.uuid4(), job_id=job.id),
            endpoint_base_url="https://platform.example.com",
        )

    sandbox_domains = set(client.params.allowed_domains)
    document = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    agent_egress = set(document["metadata"]["egress_allowed_hosts"])

    assert URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS <= sandbox_domains
    assert "docs.example.com" not in sandbox_domains
    assert "cdn.example.com" not in sandbox_domains
    assert "github.com" not in sandbox_domains
    assert "pypi.org" not in sandbox_domains
    assert not (URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS & agent_egress)


@pytest.mark.django_db
def test_sync_authoring_progress_provenance_download_count_per_job_kind(organization):
    """P1-20: non-website jobs trigger 0 provenance downloads; website jobs trigger exactly 1."""
    from simulate.constants.url_gym import (
        URL_GYM_PROVENANCE_FILENAME,
        URL_GYM_PROVENANCE_SANDBOX_PATH,
    )

    def _sandbox(files: dict[str, bytes], reads: list) -> SimpleNamespace:
        # Stage files are read through bounded execs, recorded in ``reads``. There
        # is no archive to stream, so any download fails the test, past any broad
        # except in the gateway.
        return SimpleNamespace(
            fs=SimpleNamespace(
                download_file=refuse_read,
                download_file_stream=refuse_read,
            ),
            process=SimpleNamespace(exec=reading_exec(files, reads=reads)),
        )

    def _provenance_reads(reads: list) -> list[str]:
        return [read.path for read in reads if URL_GYM_PROVENANCE_FILENAME in read.path]

    now = timezone.now()

    def _make_job_and_attempt(payload: dict, key: str):
        job, _ = create_hosted_job(organization, payload, idempotency_key=key)
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            token_hash=hashlib.sha256(f"t-{key}".encode()).hexdigest(),
            fence_hash=hashlib.sha256(f"f-{key}".encode()).hexdigest(),
            expires_at=now + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        return job, attempt

    # 1. Non-website job -> 0 provenance downloads
    _gh_job, gh_attempt = _make_job_and_attempt(_payload(), "prov-dl-github")
    gh_reads = []
    HostedHarnessGateway._sync_authoring_progress(gh_attempt, _sandbox({}, gh_reads))
    assert _provenance_reads(gh_reads) == []

    # 2. Website job (absent file) -> exactly 1 canonical download
    web_payload = _payload()
    web_payload["source"] = {
        "kind": "website",
        "website": {
            "url": "https://docs.example.com/",
            "mode": "auto",
            "authorization_attested": True,
        },
    }
    web_payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    _web_job, web_attempt = _make_job_and_attempt(web_payload, "prov-dl-website")
    empty_reads = []
    HostedHarnessGateway._sync_authoring_progress(
        web_attempt, _sandbox({}, empty_reads)
    )
    assert _provenance_reads(empty_reads) == [URL_GYM_PROVENANCE_SANDBOX_PATH]

    # 3. Website job (present file) -> still exactly 1 canonical download
    prov_bytes = json.dumps(
        {
            "schema_version": "alk.url-gym-provenance.v1",
            "track": "replay",
            "target_url": "https://docs.example.com/",
            "origins": ["docs.example.com"],
        }
    ).encode("utf-8")
    present_reads = []
    HostedHarnessGateway._sync_authoring_progress(
        web_attempt,
        _sandbox({URL_GYM_PROVENANCE_SANDBOX_PATH: prov_bytes}, present_reads),
    )
    assert _provenance_reads(present_reads) == [URL_GYM_PROVENANCE_SANDBOX_PATH]


@pytest.mark.django_db
def test_launch_provider_429_defers_without_burning_infrastructure_attempts(
    organization, settings, monkeypatch
):
    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission
    from simulate.services.hosted_sandbox import SandboxCapacityError

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-429-zero-burn"
    )
    client = _Daytona()
    real_create = client.create
    create_calls = {"count": 0}

    def flaky_429_create(spec, *, timeout):
        create_calls["count"] += 1
        if create_calls["count"] <= 3:
            raise SandboxCapacityError(
                "provider rate limited", status_code=429, retry_after_seconds=3.0
            )
        return real_create(spec, timeout=timeout)

    client.create = flaky_429_create
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)

    try:
        with patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ):
            for _ in range(3):
                dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
                assert dec.admitted and dec.slot_id is not None
                job.refresh_from_db()
                with pytest.raises(sandbox_admission.SandboxCapacityDeferred):
                    gateway.launch(
                        job,
                        endpoint_base_url="https://platform.example.com",
                        slot_id=dec.slot_id,
                        supports_capacity_deferral=True,
                    )
                job.refresh_from_db()
                assert job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
                assert job.current_attempt_number == 0
                assert (
                    HostedHarnessAttempt.no_workspace_objects.filter(job=job).count()
                    == 0
                )
                # Clear retry_after_at & cooldown to simulate timer expiry on next poll.
                SandboxSlot.no_workspace_objects.filter(
                    kind=SandboxSlot.Kind.HOSTED_JOB,
                    owner_id=str(job.id),
                    state=SandboxSlot.State.WAITING,
                ).update(retry_after_at=None)
                sandbox_admission.clear_provider_cooldown()

            dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
            assert dec.admitted and dec.slot_id is not None
            job.refresh_from_db()
            attempt = gateway.launch(
                job,
                endpoint_base_url="https://platform.example.com",
                slot_id=dec.slot_id,
                supports_capacity_deferral=True,
            )
    finally:
        sandbox_admission.clear_provider_cooldown()

    assert attempt.attempt_number == 1
    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    job.refresh_from_db()
    assert job.current_attempt_number == 1
    assert HostedHarnessAttempt.no_workspace_objects.filter(job=job).count() == 1
    assert create_calls["count"] == 4


@pytest.mark.django_db
def test_launch_provider_401_does_not_defer_and_releases_acquiring_slot(
    organization, settings, monkeypatch
):
    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-401-no-defer"
    )
    client = _Daytona()

    def auth_error(_spec, *, timeout):
        raise SandboxProviderError("invalid api key", status_code=401)

    client.create = auth_error
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    sandbox_admission.clear_provider_cooldown()
    dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert dec.admitted and dec.slot_id is not None

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt = gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec.slot_id,
            supports_capacity_deferral=True,
        )

    assert attempt.state == HostedHarnessAttempt.State.FAILED
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.FAILED
    slot = SandboxSlot.no_workspace_objects.get(id=dec.slot_id)
    assert slot.state == SandboxSlot.State.RELEASED


@pytest.mark.django_db
def test_launch_non_429_unverified_sandbox_id_deletes_orphan_before_release(
    organization, settings, monkeypatch
):
    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-unverified-orphan"
    )
    client = _Daytona()
    deleted_refs: list[str] = []

    def boom_with_orphan(_spec, *, timeout):
        raise SandboxProviderError(
            "init failed after create", unverified_sandbox_id="sbx-orphan-1"
        )

    client.create = boom_with_orphan
    client.get = lambda ref, **_kw: SimpleNamespace(id=ref)
    client.delete = lambda sb, **_kw: (
        deleted_refs.append(getattr(sb, "id", str(sb))) or True
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    sandbox_admission.clear_provider_cooldown()
    dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert dec.admitted and dec.slot_id is not None

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt = gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec.slot_id,
            supports_capacity_deferral=True,
        )

    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert deleted_refs == ["sbx-orphan-1"]
    slot = SandboxSlot.no_workspace_objects.get(id=dec.slot_id)
    assert slot.state == SandboxSlot.State.RELEASED


@pytest.mark.django_db
def test_launch_upfront_refresh_and_abort_event_distinguish_live_defer_vs_canceled_stop(
    organization, settings, monkeypatch
):
    import threading

    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission
    from simulate.services.hosted_harness import LaunchStopped
    from simulate.services.sandbox_admission import SandboxCapacityDeferred

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    sandbox_admission.clear_provider_cooldown()

    # 1. Live non-stopped job whose ACQUIRING lease expired before launch() entry
    #    must defer via SandboxCapacityDeferred (NOT non-retryable LaunchStopped).
    live_job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-live-expired-defer"
    )
    dec1 = sandbox_admission.try_acquire_hosted_job_slot(str(live_job.id))
    assert dec1.admitted and dec1.slot_id is not None
    SandboxSlot.no_workspace_objects.filter(id=dec1.slot_id).update(
        state=SandboxSlot.State.RELEASED,
        release_reason="lease_expired",
        released_at=timezone.now(),
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(SandboxCapacityDeferred),
    ):
        gateway.launch(
            live_job,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec1.slot_id,
            supports_capacity_deferral=True,
        )
    live_job.refresh_from_db()
    assert live_job.state not in (
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    )

    # 2. Mid-launch abort_event set during client.create() on a LIVE job deletes
    #    the newly created sandbox, creates 0 ACTIVE slots / 0 attempts, and defers.
    abort_live = threading.Event()
    live_job2, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-abort-mid-create-live"
    )
    dec2 = sandbox_admission.try_acquire_hosted_job_slot(str(live_job2.id))
    assert dec2.admitted and dec2.slot_id is not None
    deleted_live: list[str] = []
    client2 = _Daytona()

    def create_then_abort(_spec, *, timeout):
        del timeout
        abort_live.set()
        return SimpleNamespace(id="sbx-aborted-live")

    client2.create = create_then_abort
    client2.get = lambda ref, **_kw: SimpleNamespace(id=ref)
    client2.delete = lambda sb, **_kw: (
        deleted_live.append(getattr(sb, "id", str(sb))) or True
    )
    gateway2 = object.__new__(HostedHarnessGateway)
    gateway2.client = client2
    gateway2.snapshot = "alk-hosted-v1"
    gateway2.snapshot_digest = "sha256:" + "b" * 64
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(SandboxCapacityDeferred),
    ):
        gateway2.launch(
            live_job2,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec2.slot_id,
            supports_capacity_deferral=True,
            abort_event=abort_live,
        )
    assert deleted_live == ["sbx-aborted-live"]
    assert not SandboxSlot.no_workspace_objects.filter(
        provider_ref="sbx-aborted-live", state=SandboxSlot.State.ACTIVE
    ).exists()
    assert not HostedHarnessAttempt.no_workspace_objects.filter(job=live_job2).exists()

    # 3. Same mid-launch abort_event on a CANCELED job deletes sandbox & raises LaunchStopped.
    abort_canceled = threading.Event()
    canceled_job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-abort-mid-create-canceled"
    )
    dec3 = sandbox_admission.try_acquire_hosted_job_slot(str(canceled_job.id))
    assert dec3.admitted and dec3.slot_id is not None
    deleted_canceled: list[str] = []
    client3 = _Daytona()

    def create_while_canceled(_spec, *, timeout):
        del timeout
        HostedHarnessJob.no_workspace_objects.filter(id=canceled_job.id).update(
            cancel_requested_at=timezone.now()
        )
        abort_canceled.set()
        return SimpleNamespace(id="sbx-aborted-canceled")

    client3.create = create_while_canceled
    client3.get = lambda ref, **_kw: SimpleNamespace(id=ref)
    client3.delete = lambda sb, **_kw: (
        deleted_canceled.append(getattr(sb, "id", str(sb))) or True
    )
    gateway3 = object.__new__(HostedHarnessGateway)
    gateway3.client = client3
    gateway3.snapshot = "alk-hosted-v1"
    gateway3.snapshot_digest = "sha256:" + "b" * 64
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(LaunchStopped),
    ):
        gateway3.launch(
            canceled_job,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec3.slot_id,
            supports_capacity_deferral=True,
            abort_event=abort_canceled,
        )
    assert deleted_canceled == ["sbx-aborted-canceled"]
    assert not SandboxSlot.no_workspace_objects.filter(
        provider_ref="sbx-aborted-canceled", state=SandboxSlot.State.ACTIVE
    ).exists()


@pytest.mark.django_db
def test_launch_certify_wait_releases_slot_and_fenced_defer_protects_retry_claim(
    organization, settings, monkeypatch
):
    import threading

    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission
    from simulate.services.harness_versioning import assembly as bundle_cache
    from simulate.services.sandbox_admission import SandboxCapacityDeferred

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="launch-certify-fencing"
    )
    sandbox_admission.clear_provider_cooldown()

    # 1. CertifyWaitRequired releases ACQUIRING slot (reason='certify_wait')
    #    WITHOUT calling release_certify_claim_best_effort(job).
    dec1 = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert dec1.admitted and dec1.slot_id is not None
    released_claims: list[str] = []
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    with (
        patch.object(
            bundle_cache,
            "peek_certify_wait",
            return_value=bundle_cache.CertifyWaitRequired(
                bundle_id="bundle-1", leader_job_id="leader-1", wait_seconds=7.0
            ),
        ),
        patch.object(
            bundle_cache,
            "release_certify_claim_best_effort",
            side_effect=lambda j: released_claims.append(str(j.id)),
        ),
        pytest.raises(bundle_cache.CertifyWaitRequired),
    ):
        gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec1.slot_id,
            supports_capacity_deferral=True,
        )
    slot1 = SandboxSlot.no_workspace_objects.get(id=dec1.slot_id)
    assert slot1.state == SandboxSlot.State.RELEASED
    assert slot1.release_reason == "certify_wait"
    assert released_claims == []

    # 2. Aborted / superseded worker (slot released as pre_attempt_retry) raising
    #    SandboxCapacityDeferred must NOT strip Retry #2's active certify claim.
    dec2 = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert dec2.admitted and dec2.slot_id is not None
    SandboxSlot.no_workspace_objects.filter(id=dec2.slot_id).update(
        state=SandboxSlot.State.RELEASED,
        release_reason="pre_attempt_retry",
        released_at=timezone.now(),
    )
    abort_stale = threading.Event()
    abort_stale.set()
    with (
        patch.object(
            bundle_cache,
            "release_certify_claim_best_effort",
            side_effect=lambda j: released_claims.append(str(j.id)),
        ),
        pytest.raises(SandboxCapacityDeferred),
    ):
        gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec2.slot_id,
            supports_capacity_deferral=True,
            abort_event=abort_stale,
        )
    assert released_claims == []


@pytest.mark.django_db
def test_stale_worker_create_errors_never_clobber_active_retry_slot_or_job(
    organization, settings, monkeypatch
):
    import threading

    from simulate.models import HostedHarnessAttempt, SandboxSlot
    from simulate.services import sandbox_admission
    from simulate.services.hosted_sandbox import (
        SandboxCapacityError,
        SandboxProviderError,
    )
    from simulate.services.sandbox_admission import SandboxCapacityDeferred

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    sandbox_admission.clear_provider_cooldown()
    released_semaphores: list[str] = []
    monkeypatch.setattr(
        f"{_GATEWAY}._release_remote_browser_semaphore_best_effort",
        lambda j: released_semaphores.append(str(getattr(j, "id", j))),
    )

    # 1. Stale Worker #1 raising SandboxCapacityError (with and without unverified id)
    #    must NOT demote Worker #2's live ACQUIRING slot_2 or revert job.state.
    for case_idx, unverified_id in enumerate((None, "sbx-stale-429")):
        job, _ = create_hosted_job(
            organization, payload, idempotency_key=f"stale-worker-429-{case_idx}"
        )
        dec1 = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
        assert dec1.admitted and dec1.slot_id is not None
        abort_w1 = threading.Event()
        deleted_refs: list[str] = []
        slot2_holder: dict[str, str] = {}

        def _make_create(
            _dec1_id=dec1.slot_id,
            _job_id=str(job.id),
            _abort=abort_w1,
            _unverified=unverified_id,
            _holder=slot2_holder,
        ):
            def _create(_spec, *, timeout):
                del timeout
                SandboxSlot.no_workspace_objects.filter(id=_dec1_id).update(
                    state=SandboxSlot.State.RELEASED,
                    release_reason="pre_attempt_retry",
                    released_at=timezone.now(),
                )
                dec2 = sandbox_admission.try_acquire_hosted_job_slot(_job_id)
                assert dec2.admitted and dec2.slot_id is not None
                _holder["slot_id"] = dec2.slot_id
                _abort.set()
                raise SandboxCapacityError(
                    "429 busy",
                    retry_after_seconds=5.0,
                    unverified_sandbox_id=_unverified,
                )

            return _create

        client = _Daytona()
        client.create = _make_create()
        client.get = lambda ref, **_kw: SimpleNamespace(id=ref)
        client.delete = lambda sb, _refs=deleted_refs, **_kw: (
            _refs.append(getattr(sb, "id", str(sb))) or True
        )
        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = client
        gateway.snapshot = "alk-hosted-v1"
        gateway.snapshot_digest = "sha256:" + "b" * 64
        with (
            patch(
                "simulate.services.harness_capacity.configured_capacity",
                return_value=selected_capacity,
            ),
            pytest.raises(SandboxCapacityDeferred),
        ):
            gateway.launch(
                job,
                endpoint_base_url="https://platform.example.com",
                slot_id=dec1.slot_id,
                supports_capacity_deferral=True,
                abort_event=abort_w1,
            )

        slot2 = SandboxSlot.no_workspace_objects.get(id=slot2_holder["slot_id"])
        assert slot2.state == SandboxSlot.State.ACQUIRING
        job.refresh_from_db()
        assert job.state != HostedHarnessJob.State.WAITING_FOR_CAPACITY
        if unverified_id:
            assert deleted_refs == [unverified_id]
            assert not SandboxSlot.no_workspace_objects.filter(
                provider_ref=unverified_id, state=SandboxSlot.State.ACTIVE
            ).exists()
        assert released_semaphores == []
        sandbox_admission.release_slot(slot2.id, reason="test_cleanup")

    # 2. Stale Worker #1 raising non-429 SandboxProviderError must NOT register
    #    a FAILED attempt or mutate Worker #2's live job/slot.
    job_err, _ = create_hosted_job(
        organization, payload, idempotency_key="stale-worker-provider-err"
    )
    dec1_err = sandbox_admission.try_acquire_hosted_job_slot(str(job_err.id))
    assert dec1_err.admitted and dec1_err.slot_id is not None
    abort_err = threading.Event()
    slot2_err_holder: dict[str, str] = {}

    def _create_provider_err(_spec, *, timeout):
        del timeout
        SandboxSlot.no_workspace_objects.filter(id=dec1_err.slot_id).update(
            state=SandboxSlot.State.RELEASED,
            release_reason="pre_attempt_retry",
            released_at=timezone.now(),
        )
        dec2_err = sandbox_admission.try_acquire_hosted_job_slot(str(job_err.id))
        assert dec2_err.admitted and dec2_err.slot_id is not None
        slot2_err_holder["slot_id"] = dec2_err.slot_id
        abort_err.set()
        raise SandboxProviderError("transient provider timeout")

    client_err = _Daytona()
    client_err.create = _create_provider_err
    gateway_err = object.__new__(HostedHarnessGateway)
    gateway_err.client = client_err
    gateway_err.snapshot = "alk-hosted-v1"
    gateway_err.snapshot_digest = "sha256:" + "b" * 64
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(SandboxCapacityDeferred),
    ):
        gateway_err.launch(
            job_err,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec1_err.slot_id,
            supports_capacity_deferral=True,
            abort_event=abort_err,
        )

    slot2_err = SandboxSlot.no_workspace_objects.get(id=slot2_err_holder["slot_id"])
    assert slot2_err.state == SandboxSlot.State.ACQUIRING
    assert HostedHarnessAttempt.no_workspace_objects.filter(job=job_err).count() == 0
    job_err.refresh_from_db()
    assert job_err.state not in (
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.RETRY_WAIT,
    )
    assert released_semaphores == []


@pytest.mark.django_db
def test_checkpoint3_delete_failure_keeps_live_sandbox_tracked_as_active(
    organization, settings, monkeypatch
):
    import threading

    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission
    from simulate.services.sandbox_admission import SandboxCapacityDeferred

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    sandbox_admission.clear_provider_cooldown()

    job, _ = create_hosted_job(
        organization, payload, idempotency_key="checkpoint3-delete-fail"
    )
    dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert dec.admitted and dec.slot_id is not None
    abort_event = threading.Event()

    def _create_then_abort(_spec, *, timeout):
        del timeout
        abort_event.set()
        return SimpleNamespace(id="sbx-ckpt3-still-alive")

    client = _Daytona()
    client.create = _create_then_abort
    client.get = lambda ref, **_kw: SimpleNamespace(id=ref)
    client.delete = lambda _sb, **_kw: False
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64

    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(SandboxCapacityDeferred),
    ):
        gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec.slot_id,
            supports_capacity_deferral=True,
            abort_event=abort_event,
        )

    slot = SandboxSlot.no_workspace_objects.get(id=dec.slot_id)
    assert slot.state == SandboxSlot.State.ACTIVE
    assert slot.provider_ref == "sbx-ckpt3-still-alive"


@pytest.mark.django_db
def test_acquire_slot_inline_for_launch_returns_settled_attempt_without_type_error(
    organization, settings, monkeypatch
):
    from simulate.models import HostedHarnessAttempt
    from simulate.services import sandbox_admission
    from simulate.services.hosted_harness import register_attempt
    from simulate.services.sandbox_admission import HostedSlotDecision

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    sandbox_admission.clear_provider_cooldown()

    job, _ = create_hosted_job(
        organization, payload, idempotency_key="inline-settled-attempt"
    )
    cap = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sbx-already-settled",
    )
    existing_attempt = HostedHarnessAttempt.no_workspace_objects.get(id=cap.attempt.id)

    create_calls: list[object] = []
    client = _Daytona()
    client.create = lambda spec, *, timeout: create_calls.append(spec)
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64

    settled_decision = HostedSlotDecision(
        admitted=False, settled=True, attempt_id=str(existing_attempt.id)
    )
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.try_acquire_hosted_job_slot",
            return_value=settled_decision,
        ),
    ):
        returned = gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            slot_id=None,
            supports_capacity_deferral=False,
        )

    assert returned.id == existing_attempt.id
    assert create_calls == []


@pytest.mark.django_db(transaction=True)
def test_stale_worker_after_lease_expiry_and_retry2_fenced_without_abort_event(
    organization, settings, monkeypatch
):
    import asyncio
    import threading

    from simulate.models import HostedHarnessAttempt, SandboxSlot
    from simulate.services import sandbox_admission
    from simulate.services.hosted_sandbox import SandboxCapacityError
    from simulate.services.sandbox_admission import SandboxCapacityDeferred
    from simulate.temporal.activities.hosted_harness_gateway import (
        recover_or_release_hosted_harness_launch,
    )
    from simulate.temporal.types.hosted_harness_gateway import (
        HostedHarnessLaunchRecoveryInput,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    sandbox_admission.clear_provider_cooldown()
    released_semaphores: list[str] = []
    monkeypatch.setattr(
        f"{_GATEWAY}._release_remote_browser_semaphore_best_effort",
        lambda j: released_semaphores.append(str(getattr(j, "id", j))),
    )

    # 1. Lease expires at 75s -> recover_or_release at 90s -> Retry #2 acquires slot_2 ->
    #    late Worker #1 (abort_event UNSET) finishes client.create() and must clean up
    #    sandbox_1 without reviving ACTIVE slot or calling register_attempt().
    job1, _ = create_hosted_job(
        organization, payload, idempotency_key="lease-exp-stale-create-ok"
    )
    dec1 = sandbox_admission.try_acquire_hosted_job_slot(str(job1.id))
    assert dec1.admitted and dec1.slot_id is not None
    abort_unset = threading.Event()
    deleted_refs: list[str] = []
    slot2_holder: dict[str, str] = {}

    def _create_after_expiry(_spec, *, timeout):
        del timeout
        SandboxSlot.no_workspace_objects.filter(id=dec1.slot_id).update(
            lease_expires_at=timezone.now() - timedelta(seconds=5)
        )
        assert sandbox_admission._expire_stale_leases(timezone.now()) >= 1
        asyncio.run(
            recover_or_release_hosted_harness_launch(
                HostedHarnessLaunchRecoveryInput(
                    job_id=str(job1.id), slot_id=str(dec1.slot_id)
                )
            )
        )
        assert (
            SandboxSlot.no_workspace_objects.get(id=dec1.slot_id).release_reason
            == "pre_attempt_retry"
        )
        dec2 = sandbox_admission.try_acquire_hosted_job_slot(str(job1.id))
        assert dec2.admitted and dec2.slot_id is not None
        slot2_holder["slot_id"] = dec2.slot_id
        # Deliberately leave abort_unset UNSET to exercise DB-level fencing.
        return SimpleNamespace(id="sbx-late-worker1")

    client1 = _Daytona()
    client1.create = _create_after_expiry
    client1.get = lambda ref, **_kw: SimpleNamespace(id=ref)
    client1.delete = lambda sb, **_kw: (
        deleted_refs.append(getattr(sb, "id", str(sb))) or True
    )
    gw1 = object.__new__(HostedHarnessGateway)
    gw1.client = client1
    gw1.snapshot = "alk-hosted-v1"
    gw1.snapshot_digest = "sha256:" + "b" * 64
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(SandboxCapacityDeferred),
    ):
        gw1.launch(
            job1,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec1.slot_id,
            supports_capacity_deferral=True,
            abort_event=abort_unset,
        )

    assert deleted_refs == ["sbx-late-worker1"]
    assert HostedHarnessAttempt.no_workspace_objects.filter(job=job1).count() == 0
    assert not SandboxSlot.no_workspace_objects.filter(
        provider_ref="sbx-late-worker1", state=SandboxSlot.State.ACTIVE
    ).exists()
    slot2 = SandboxSlot.no_workspace_objects.get(id=slot2_holder["slot_id"])
    assert slot2.state == SandboxSlot.State.ACQUIRING
    assert released_semaphores == []

    # 2. Same 75s lease_expired race where late Worker #1 raises SandboxCapacityError
    #    with abort_event UNSET while Retry #2's slot_2 is WAITING -> job.state and
    #    semaphore must not be touched.
    job2, _ = create_hosted_job(
        organization, payload, idempotency_key="lease-exp-stale-create-429"
    )
    dec_a = sandbox_admission.try_acquire_hosted_job_slot(str(job2.id))
    assert dec_a.admitted and dec_a.slot_id is not None
    abort_unset_2 = threading.Event()
    slot_b_holder: dict[str, object] = {}

    def _create_429_after_expiry(_spec, *, timeout):
        del timeout
        SandboxSlot.no_workspace_objects.filter(id=dec_a.slot_id).update(
            lease_expires_at=timezone.now() - timedelta(seconds=5)
        )
        assert sandbox_admission._expire_stale_leases(timezone.now()) >= 1
        slot_b = SandboxSlot.no_workspace_objects.create(
            organization=organization,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(job2.id),
            state=SandboxSlot.State.WAITING,
            wait_reason=SandboxSlot.WaitReason.PLATFORM_CAPACITY,
            enqueued_at=timezone.now(),
        )
        slot_b_holder["slot"] = slot_b
        raise SandboxCapacityError("429 busy", retry_after_seconds=5.0)

    client2 = _Daytona()
    client2.create = _create_429_after_expiry
    gw2 = object.__new__(HostedHarnessGateway)
    gw2.client = client2
    gw2.snapshot = "alk-hosted-v1"
    gw2.snapshot_digest = "sha256:" + "b" * 64
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(SandboxCapacityDeferred),
    ):
        gw2.launch(
            job2,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec_a.slot_id,
            supports_capacity_deferral=True,
            abort_event=abort_unset_2,
        )

    slot_b = slot_b_holder["slot"]
    slot_b.refresh_from_db()
    assert slot_b.state == SandboxSlot.State.WAITING
    assert slot_b.wait_reason == SandboxSlot.WaitReason.PLATFORM_CAPACITY
    job2.refresh_from_db()
    assert job2.state != HostedHarnessJob.State.WAITING_FOR_CAPACITY
    assert released_semaphores == []


@pytest.mark.django_db
def test_unchanged_diagnostics_skips_s3_and_db_write_while_preserving_sha256_and_final_write(
    organization, monkeypatch
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.services.hosted_harness_diagnostics import poll_sandbox_diagnostics

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="diag-skip-unchanged"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-diag-1",
        snapshot_name="alk-hosted-v1",
    ).attempt
    attempt.sandbox_runtime = {
        "started_at": timezone.now().isoformat(),
        "seconds": 12.0,
    }
    attempt.save(update_fields=["sandbox_runtime", "updated_at"])

    client = _Daytona()
    client.sandbox.process.entrypoint_output = "step 1 started"
    client.sandbox.process.process_output = "worker ready"

    uploads = []
    fail_next = [False]

    class _Storage:
        def put_object(self, **kwargs):
            if fail_next[0]:
                raise RuntimeError("s3 unavailable")
            uploads.append(kwargs["data"].read())

    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _Storage(),
    )

    first = poll_sandbox_diagnostics(
        attempt,
        client.sandbox,
        session_id="entrypoint",
        command_id="cmd-1",
        final=False,
    )
    assert first.changed is True
    assert len(uploads) == 1
    attempt.refresh_from_db()
    first_sha = attempt.diagnostics_sha256
    assert attempt.sandbox_runtime["seconds"] == 12.0
    assert "diagnostics_content_sha256" in attempt.sandbox_runtime

    with CaptureQueriesContext(connection) as queries:
        second = poll_sandbox_diagnostics(
            attempt,
            client.sandbox,
            session_id="entrypoint",
            command_id="cmd-1",
            final=False,
        )
    assert second.changed is False
    assert len(uploads) == 1
    attempt.refresh_from_db()
    assert attempt.diagnostics_sha256 == first_sha
    assert not [
        q["sql"] for q in queries if q["sql"].lstrip().upper().startswith("UPDATE")
    ]

    # S3 failure records storage:* error, returns changed=False, and retries on next poll.
    client.sandbox.process.entrypoint_output = "step 2 running"
    fail_next[0] = True
    failed = poll_sandbox_diagnostics(
        attempt,
        client.sandbox,
        session_id="entrypoint",
        command_id="cmd-1",
        final=False,
    )
    assert failed.changed is False
    attempt.refresh_from_db()
    assert attempt.diagnostics_error.startswith("storage:")
    assert len(uploads) == 1

    fail_next[0] = False
    recovered = poll_sandbox_diagnostics(
        attempt,
        client.sandbox,
        session_id="entrypoint",
        command_id="cmd-1",
        final=False,
    )
    assert recovered.changed is True
    assert len(uploads) == 2
    attempt.refresh_from_db()
    assert attempt.diagnostics_error == ""
    assert attempt.diagnostics_sha256 != first_sha

    # Final capture always writes even when logs are unchanged.
    final = poll_sandbox_diagnostics(
        attempt, client.sandbox, session_id="entrypoint", command_id="cmd-1", final=True
    )
    assert final.changed is True
    assert len(uploads) == 3
    attempt.refresh_from_db()
    assert attempt.diagnostics_final is True


@pytest.mark.django_db
def test_cached_entrypoint_command_id_skips_download_in_inspect_and_seed_dispatch(
    organization, monkeypatch
):
    from simulate.services.hosted_harness_gateway import (
        _ENTRYPOINT_COMMAND_ID_FILE,
        _entrypoint_command_id,
    )

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="cached-cmd-id"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-cmd-1",
        snapshot_name="alk-hosted-v1",
    ).attempt
    attempt.sandbox_runtime = {"entrypoint_command_id": "cached-cmd-42"}
    attempt.save(update_fields=["sandbox_runtime", "updated_at"])

    client = _Daytona()
    reads = []
    client.sandbox.process.exec = reading_exec(
        {_ENTRYPOINT_COMMAND_ID_FILE: b"command-1"},
        client.sandbox.process.exec,
        reads=reads,
    )
    assert _entrypoint_command_id(attempt, client.sandbox) == "cached-cmd-42"
    assert _ENTRYPOINT_COMMAND_ID_FILE not in [read.path for read in reads]

    # Fallback works when legacy attempts lack the cached key.
    attempt.sandbox_runtime = {}
    attempt.save(update_fields=["sandbox_runtime", "updated_at"])
    assert _entrypoint_command_id(attempt, client.sandbox) == "command-1"
    assert _ENTRYPOINT_COMMAND_ID_FILE in [read.path for read in reads]


@pytest.mark.django_db
def test_pure_simulation_only_skips_authoring_probes_and_preserves_adjustments_and_miss_fill(
    organization, workspace, monkeypatch
):
    from simulate.services.hosted_harness_gateway import (
        _ADJUSTMENT_STATUS_PATH,
        _read_harness_usage,
    )

    env_job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="prebuilt-env-parent",
        workspace=workspace,
    )
    payload = _payload()
    payload["metadata"] = {"simulation_only": True}
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key="pure-sim-only-skip",
        workspace=workspace,
    )
    job.environment = env_job
    job.save(update_fields=["environment", "updated_at"])
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-sim-1",
        snapshot_name="alk-hosted-v1",
    ).attempt

    client = _Daytona()
    reads = []
    files = {}
    client.sandbox.process.exec = reading_exec(
        files, client.sandbox.process.exec, reads=reads
    )
    changed = HostedHarnessGateway._sync_authoring_progress(attempt, client.sandbox)
    assert changed is False
    assert [read.path for read in reads] == ["/work/usage.json"]

    # When adjustments are present, _sync_adjustment_progress still runs.
    job.payload["metadata"]["adjustments"] = [{"id": "adj-1", "kind": "prompt"}]
    job.save(update_fields=["payload", "updated_at"])
    reads.clear()
    HostedHarnessGateway._sync_authoring_progress(attempt, client.sandbox)
    assert _ADJUSTMENT_STATUS_PATH in [read.path for read in reads]

    # When bundle_cache.wants_fill is True (assembly miss), authoring probes are NOT skipped.
    job.payload["metadata"].pop("adjustments", None)
    job.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        "simulate.services.harness_versioning.assembly.wants_fill",
        lambda _job, _attempt_number: True,
    )
    reads.clear()
    HostedHarnessGateway._sync_authoring_progress(attempt, client.sandbox)
    assert "/work/authoring/harness-events.jsonl" in [read.path for read in reads]
    monkeypatch.undo()

    # _read_harness_usage ignores record_sandbox_runtime ticks when usage.json is unchanged.
    attempt.sandbox_runtime = {
        "started_at": timezone.now().isoformat(),
        "seconds": 5.0,
    }
    attempt.save(update_fields=["sandbox_runtime", "updated_at"])
    usage_json = json.dumps(
        {
            "operation": "report",
            "schema_version": "futureagi.harness-usage.v1",
            "records": [
                {
                    "id": str(uuid.uuid4()),
                    "action": "text_call",
                    "scenario_key": "scenario-1",
                    "amount": 50,
                    "occurred_at": timezone.now().isoformat(),
                    "funding": "platform",
                }
            ],
        }
    ).encode("utf-8")
    files["/work/usage.json"] = usage_json
    assert _read_harness_usage(attempt, client.sandbox) is True
    assert _read_harness_usage(attempt, client.sandbox) is False


@pytest.mark.django_db(transaction=True)
def test_quiet_poll_activity_signal_deadlines_throttle_and_zero_job_writes(
    organization, monkeypatch
):
    import asyncio

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.services.hosted_harness_gateway import (
        _record_harness_spend,
    )
    from simulate.temporal.activities import hosted_harness_gateway as gw_activities
    from simulate.temporal.types.hosted_harness_gateway import HostedHarnessAttemptInput

    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="quiet-poll-signal"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-quiet-1",
        snapshot_name="alk-hosted-v1",
    ).attempt
    job.refresh_from_db()
    job.state = HostedHarnessJob.State.RUNNING
    job.current_stage = "generating_scenarios"
    job.save(update_fields=["state", "current_stage", "updated_at"])
    attempt.state = HostedHarnessAttempt.State.RUNNING
    attempt.event_watermark = 7
    attempt.sandbox_runtime = {
        "started_at": timezone.now().isoformat(),
        "seconds": 10.0,
        "entrypoint_command_id": "cmd-quiet-1",
    }
    attempt.save(
        update_fields=["state", "event_watermark", "sandbox_runtime", "updated_at"]
    )

    client = _Daytona()
    client.sandbox.process.entrypoint_output = "steady"
    client.sandbox.process.process_output = "steady"

    uploads = []

    class _Storage:
        def put_object(self, **kwargs):
            uploads.append(kwargs["data"].read())

    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _Storage(),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda _self, _job: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.get_sandbox_provider",
        lambda: client,
    )

    # First poll captures diagnostics -> active=True.
    first_out = asyncio.run(
        gw_activities.poll_hosted_harness_attempt(
            HostedHarnessAttemptInput(attempt_id=str(attempt.id))
        )
    )
    assert first_out.done is False
    assert first_out.active is True
    assert first_out.event_watermark == 7
    assert len(uploads) == 1

    # Immediate second poll (within throttle window) -> throttled capture stays active=True.
    throttled_out = asyncio.run(
        gw_activities.poll_hosted_harness_attempt(
            HostedHarnessAttemptInput(attempt_id=str(attempt.id))
        )
    )
    assert throttled_out.active is True

    # Move diagnostics_captured_at past throttle window -> unchanged logs -> active=False, 0 job UPDATEs, 0 S3 PUTs.
    attempt.refresh_from_db()
    attempt.diagnostics_captured_at = timezone.now() - timedelta(seconds=30)
    attempt.save(update_fields=["diagnostics_captured_at", "updated_at"])

    with CaptureQueriesContext(connection) as queries:
        quiet_out = asyncio.run(
            gw_activities.poll_hosted_harness_attempt(
                HostedHarnessAttemptInput(attempt_id=str(attempt.id))
            )
        )
    assert quiet_out.done is False
    assert quiet_out.active is False
    assert quiet_out.event_watermark == 7
    assert len(uploads) == 1
    job_updates = [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith('UPDATE "SIMULATE_HOSTEDHARNESSJOB"')
    ]
    assert job_updates == []

    # Unchanged _record_harness_spend skips DB UPDATE.
    spend_cli = {"total_usd": 0.25, "unpriced_turns": 0, "stages": []}
    assert _record_harness_spend(job, attempt.attempt_number, cli=spend_cli) is True
    with CaptureQueriesContext(connection) as spend_queries:
        assert (
            _record_harness_spend(job, attempt.attempt_number, cli=spend_cli) is False
        )
    assert not [
        q["sql"]
        for q in spend_queries
        if q["sql"].lstrip().upper().startswith("UPDATE")
    ]

    # Approaching job deadline_at (<= 120s) forces active=True even when quiet.
    job.refresh_from_db()
    job.deadline_at = timezone.now() + timedelta(seconds=60)
    job.save(update_fields=["deadline_at", "updated_at"])
    attempt.refresh_from_db()
    attempt.diagnostics_captured_at = timezone.now() - timedelta(seconds=30)
    attempt.save(update_fields=["diagnostics_captured_at", "updated_at"])
    deadline_out = asyncio.run(
        gw_activities.poll_hosted_harness_attempt(
            HostedHarnessAttemptInput(attempt_id=str(attempt.id))
        )
    )
    assert deadline_out.active is True


def test_source_texts_bounds_cumulative_bytes_and_marks_truncated():
    from simulate.services.hosted_harness_gateway import _source_texts

    archive = _source_tarball(
        {
            "a.py": "a" * 600,
            "b.py": "b" * 600,
            "c.py": "c" * 600,
        }
    )
    truncated: list[bool] = []
    yielded = list(
        _source_texts(
            archive,
            None,
            max_total_bytes=1000,
            truncated_out=truncated,
        )
    )

    assert [name for name, _text in yielded] == ["a.py"]
    assert truncated == [True]

    unbounded_truncated: list[bool] = []
    unbounded = list(_source_texts(archive, None, truncated_out=unbounded_truncated))
    assert [name for name, _text in unbounded] == ["a.py", "b.py", "c.py"]
    assert unbounded_truncated == []


class _FakeEphemeralGatewayAdminClient:
    def __init__(self) -> None:
        self.minted_ids: list[str] = []
        self.revoked_ids: list[str] = []
        self.created_calls: list[dict] = []
        self.updated_calls: list[tuple[str, dict]] = []
        self._seq = 0

    def create_key(self, **kwargs):
        self._seq += 1
        key_id = f"ek-{self._seq}"
        self.minted_ids.append(key_id)
        self.created_calls.append(kwargs)
        return {"id": key_id, "key": f"sk-{key_id}"}

    def update_key(self, key_id: str, **kwargs) -> dict:
        self.updated_calls.append((key_id, kwargs))
        return {"id": key_id}

    def revoke_key(self, key_id: str) -> None:
        self.revoked_ids.append(key_id)

    def reset_counts(self) -> None:
        self.minted_ids.clear()
        self.revoked_ids.clear()
        self.created_calls.clear()
        self.updated_calls.clear()


def _ephemeral_simulator_material() -> dict[str, str]:
    return {
        "ALK_HARNESS": "claude",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
        "SIMULATOR_LLM_MODEL": "openai/gpt-4o-mini",
        "AGENTCC_BASE_URL": "https://gateway.example.test",
        "AGENTCC_API_KEY": "shared-harness-key",
        "ALK_CLAUDE_GATEWAY_URL": "https://gateway.example.test",
        "ALK_CLAUDE_GATEWAY_API_KEY": "shared-harness-key",
    }


def _make_gateway_with_client(client) -> HostedHarnessGateway:
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    return gateway


def _remote_launch_payload() -> dict:
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    return payload


@pytest.mark.django_db
def test_launch_ephemeral_key_not_leaked_on_capacity_deferral_stop_cancel_or_phase_a_error(
    organization, settings, monkeypatch
):
    import threading

    from django.core.cache import cache

    from accounts.models.organization import Organization
    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission
    from simulate.services.hosted_harness import AlreadyLaunched, LaunchStopped
    from simulate.services.hosted_harness_gateway import _LaunchCancelled
    from simulate.services.hosted_sandbox import SandboxCapacityError
    from simulate.services.sandbox_admission import SandboxCapacityDeferred
    from simulate.services.sandbox_ephemeral_key import (
        _ACTIVE_KEY_IDS,
        issue_ephemeral_sandbox_key,
    )

    platform_organization = Organization.objects.create(name="Platform Sandbox Org")
    settings.RL_METERING_PLATFORM_ORG_ID = str(platform_organization.id)

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-gateway")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        _ephemeral_simulator_material,
    )
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)
    admin = _FakeEphemeralGatewayAdminClient()
    _ACTIVE_KEY_IDS.clear()
    cache.clear()
    sandbox_admission.clear_provider_cooldown()

    try:
        with patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=admin,
        ):
            # 1. Inline slot unavailable (SandboxCapacityDeferred): 0 keys minted/leaked.
            settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
            settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
            settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 1
            now = timezone.now()
            blocker = SandboxSlot.no_workspace_objects.create(
                kind=SandboxSlot.Kind.HOSTED_JOB,
                owner_id=str(uuid.uuid4()),
                provider_ref="sbx-blocker-ephemeral",
                organization=organization,
                state=SandboxSlot.State.ACTIVE,
                acquired_at=now,
                worker_heartbeat_at=now,
                lease_expires_at=now + timedelta(minutes=10),
            )
            job_inline, _ = create_hosted_job(
                organization,
                _remote_launch_payload(),
                idempotency_key="ephemeral-inline-slot-full",
            )
            with (
                patch(
                    "simulate.services.harness_capacity.configured_capacity",
                    return_value=selected_capacity,
                ),
                pytest.raises(SandboxCapacityDeferred),
            ):
                _make_gateway_with_client(_Daytona()).launch(
                    job_inline,
                    endpoint_base_url="https://platform.example.com",
                    supports_capacity_deferral=True,
                )
            assert admin.minted_ids == []
            assert admin.revoked_ids == []
            assert f"job-{job_inline.id}" not in _ACTIVE_KEY_IDS
            sandbox_admission.release_slot(blocker.id, reason="test_cleanup")
            SandboxSlot.no_workspace_objects.filter(owner_id=str(job_inline.id)).update(
                state=SandboxSlot.State.RELEASED,
                released_at=timezone.now(),
                release_reason="test_cleanup",
            )

            settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
            settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

            # 2. Provider 429 during create (SandboxCapacityDeferred): minted key revoked.
            admin.reset_counts()
            job_429, _ = create_hosted_job(
                organization,
                _remote_launch_payload(),
                idempotency_key="ephemeral-provider-429",
            )
            dec_429 = sandbox_admission.try_acquire_hosted_job_slot(str(job_429.id))
            assert dec_429.admitted and dec_429.slot_id is not None
            client_429 = _Daytona()

            def _raise_429(_spec, *, timeout):
                del timeout
                raise SandboxCapacityError(
                    "provider rate limited", status_code=429, retry_after_seconds=3.0
                )

            client_429.create = _raise_429
            with (
                patch(
                    "simulate.services.harness_capacity.configured_capacity",
                    return_value=selected_capacity,
                ),
                pytest.raises(SandboxCapacityDeferred),
            ):
                _make_gateway_with_client(client_429).launch(
                    job_429,
                    endpoint_base_url="https://platform.example.com",
                    slot_id=dec_429.slot_id,
                    supports_capacity_deferral=True,
                )
            assert len(admin.minted_ids) == 1
            assert admin.revoked_ids == admin.minted_ids
            assert f"job-{job_429.id}" not in _ACTIVE_KEY_IDS
            sandbox_admission.clear_provider_cooldown()
            SandboxSlot.no_workspace_objects.filter(owner_id=str(job_429.id)).update(
                state=SandboxSlot.State.RELEASED,
                released_at=timezone.now(),
                release_reason="test_cleanup",
            )

            # 3. Phase A HostedHarnessError: 0 keys minted/leaked.
            admin.reset_counts()
            job_phase_a, _ = create_hosted_job(
                organization,
                _remote_launch_payload(),
                idempotency_key="ephemeral-phase-a-error",
            )
            with (
                patch(
                    "simulate.services.harness_capacity.configured_capacity",
                    side_effect=ValueError("bad capacity"),
                ),
                pytest.raises(HostedHarnessError) as phase_a_exc,
            ):
                _make_gateway_with_client(_Daytona()).launch(
                    job_phase_a,
                    endpoint_base_url="https://platform.example.com",
                    supports_capacity_deferral=True,
                )
            assert phase_a_exc.value.code == "sandbox_capacity_unavailable"
            assert admin.minted_ids == []
            assert admin.revoked_ids == []

            # 4. Pre-create LaunchStopped (job canceled before create): 0 keys minted/leaked.
            admin.reset_counts()
            job_stop, _ = create_hosted_job(
                organization,
                _remote_launch_payload(),
                idempotency_key="ephemeral-precreate-stop",
            )
            dec_stop = sandbox_admission.try_acquire_hosted_job_slot(str(job_stop.id))
            assert dec_stop.admitted and dec_stop.slot_id is not None
            gw_stop = _make_gateway_with_client(_Daytona())
            gw_stop._delete_superseded_attempts_by_ids = lambda _ids: (
                HostedHarnessJob.no_workspace_objects.filter(id=job_stop.id).update(
                    cancel_requested_at=timezone.now()
                )
            )
            with (
                patch(
                    "simulate.services.harness_capacity.configured_capacity",
                    return_value=selected_capacity,
                ),
                pytest.raises(LaunchStopped),
            ):
                gw_stop.launch(
                    job_stop,
                    endpoint_base_url="https://platform.example.com",
                    slot_id=dec_stop.slot_id,
                    supports_capacity_deferral=True,
                )
            assert admin.minted_ids == []
            assert admin.revoked_ids == []

            # 5. Post-create _LaunchCancelled: minted key revoked.
            admin.reset_counts()
            job_cancel_create, _ = create_hosted_job(
                organization,
                _remote_launch_payload(),
                idempotency_key="ephemeral-postcreate-cancelled",
            )
            dec_cancel_create = sandbox_admission.try_acquire_hosted_job_slot(
                str(job_cancel_create.id)
            )
            assert dec_cancel_create.admitted and dec_cancel_create.slot_id is not None
            cancel_create_ev = threading.Event()
            client_cancel_create = _Daytona()
            real_create = client_cancel_create.create

            def _create_then_cancel(spec, *, timeout):
                cancel_create_ev.set()
                return real_create(spec, timeout=timeout)

            client_cancel_create.create = _create_then_cancel
            client_cancel_create.delete = lambda _sb, **_kw: True
            with (
                patch(
                    "simulate.services.harness_capacity.configured_capacity",
                    return_value=selected_capacity,
                ),
                pytest.raises(_LaunchCancelled),
            ):
                _make_gateway_with_client(client_cancel_create).launch(
                    job_cancel_create,
                    endpoint_base_url="https://platform.example.com",
                    slot_id=dec_cancel_create.slot_id,
                    supports_capacity_deferral=True,
                    cancel_event=cancel_create_ev,
                )
            assert len(admin.minted_ids) == 1
            assert admin.revoked_ids == admin.minted_ids
            assert f"job-{job_cancel_create.id}" not in _ACTIVE_KEY_IDS

            # 6. Upload-phase LaunchStopped (_end_stopped_launch): minted key revoked.
            admin.reset_counts()
            job_upload_stop, _ = create_hosted_job(
                organization,
                _remote_launch_payload(),
                idempotency_key="ephemeral-upload-stop",
            )
            dec_upload_stop = sandbox_admission.try_acquire_hosted_job_slot(
                str(job_upload_stop.id)
            )
            assert dec_upload_stop.admitted and dec_upload_stop.slot_id is not None
            client_upload_stop = _Daytona()
            client_upload_stop.delete = lambda _sb, **_kw: True
            with (
                patch(
                    "simulate.services.harness_capacity.configured_capacity",
                    return_value=selected_capacity,
                ),
                patch(
                    f"{_GATEWAY}.activate_attempt_capability",
                    side_effect=LaunchStopped(),
                ),
            ):
                _make_gateway_with_client(client_upload_stop).launch(
                    job_upload_stop,
                    endpoint_base_url="https://platform.example.com",
                    slot_id=dec_upload_stop.slot_id,
                    supports_capacity_deferral=True,
                )
            assert len(admin.minted_ids) == 1
            assert admin.revoked_ids == admin.minted_ids
            assert f"job-{job_upload_stop.id}" not in _ACTIVE_KEY_IDS

            # 7. Upload-phase _LaunchCancelled: minted key revoked.
            admin.reset_counts()
            job_cancel_upload, _ = create_hosted_job(
                organization,
                _remote_launch_payload(),
                idempotency_key="ephemeral-upload-cancelled",
            )
            dec_cancel_upload = sandbox_admission.try_acquire_hosted_job_slot(
                str(job_cancel_upload.id)
            )
            assert dec_cancel_upload.admitted and dec_cancel_upload.slot_id is not None
            client_cancel_upload = _Daytona()
            client_cancel_upload.delete = lambda _sb, **_kw: True
            real_upload = client_cancel_upload.sandbox.fs.upload_file

            def _cancel_on_sim_secrets(content, path):
                if path == _SIMULATOR_SECRETS_PATH:
                    raise _LaunchCancelled()
                return real_upload(content, path)

            client_cancel_upload.sandbox.fs.upload_file = _cancel_on_sim_secrets
            with (
                patch(
                    "simulate.services.harness_capacity.configured_capacity",
                    return_value=selected_capacity,
                ),
                pytest.raises(_LaunchCancelled),
            ):
                _make_gateway_with_client(client_cancel_upload).launch(
                    job_cancel_upload,
                    endpoint_base_url="https://platform.example.com",
                    slot_id=dec_cancel_upload.slot_id,
                    supports_capacity_deferral=True,
                )
            assert len(admin.minted_ids) == 1
            assert admin.revoked_ids == admin.minted_ids
            assert f"job-{job_cancel_upload.id}" not in _ACTIVE_KEY_IDS

            # 8. Post-create NothingToLaunch (AlreadyLaunched): revokes only loser's key,
            #    preserving the winning live attempt's key.
            admin.reset_counts()
            job_race, _ = create_hosted_job(
                organization,
                _remote_launch_payload(),
                idempotency_key="ephemeral-postcreate-nothing-to-launch",
            )
            dec_race = sandbox_admission.try_acquire_hosted_job_slot(str(job_race.id))
            assert dec_race.admitted and dec_race.slot_id is not None
            client_race = _Daytona()
            client_race.delete = lambda _sb, **_kw: True
            winner_holder: dict[str, object] = {}

            def _race_winner_register(*_args, **_kwargs):
                winner_key = issue_ephemeral_sandbox_key(
                    run_id=f"job-{job_race.id}",
                    models=["openai/gpt-4o-mini"],
                    organization_id=job_race.organization_id,
                )
                assert winner_key is not None
                winner_holder["key_id"] = winner_key.key_id
                winner_attempt = HostedHarnessAttempt.no_workspace_objects.create(
                    job=job_race,
                    attempt_number=1,
                    provider_ref="sbx-live-winner",
                    token_hash=hashlib.sha256(b"winner-tok").hexdigest(),
                    fence_hash=hashlib.sha256(b"winner-fen").hexdigest(),
                    expires_at=timezone.now() + timedelta(hours=1),
                    state=HostedHarnessAttempt.State.RUNNING,
                )
                winner_holder["attempt"] = winner_attempt
                raise AlreadyLaunched(winner_attempt)

            with (
                patch(
                    "simulate.services.harness_capacity.configured_capacity",
                    return_value=selected_capacity,
                ),
                patch(
                    f"{_GATEWAY}.register_attempt",
                    side_effect=_race_winner_register,
                ),
            ):
                returned = _make_gateway_with_client(client_race).launch(
                    job_race,
                    endpoint_base_url="https://platform.example.com",
                    slot_id=dec_race.slot_id,
                    supports_capacity_deferral=True,
                )
            assert returned.id == winner_holder["attempt"].id
            loser_key_id = admin.minted_ids[0]
            winner_key_id = winner_holder["key_id"]
            assert admin.revoked_ids == [loser_key_id]
            assert _ACTIVE_KEY_IDS.get(f"job-{job_race.id}") == winner_key_id
    finally:
        sandbox_admission.clear_provider_cooldown()
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


def test_start_chat_sandbox_ephemeral_key_not_leaked_on_capacity_deferral_or_create_error(
    monkeypatch,
):
    from django.core.cache import cache

    from simulate.services.hosted_sandbox import SandboxCapacityError
    from simulate.services.sandbox_admission import SandboxCapacityDeferred
    from simulate.services.sandbox_ephemeral_key import _ACTIVE_KEY_IDS

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-chat")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources",
        lambda _job: False,
    )
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        _ephemeral_simulator_material,
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.get_waiting_slot_enqueued_at", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.slot_lease_heartbeat", lambda *_a, **_kw: nullcontext()
    )
    monkeypatch.setattr(f"{_GATEWAY}.activate_slot", lambda *_a, **_kw: True)
    monkeypatch.setattr(f"{_GATEWAY}.release_slot", lambda *_a, **_kw: 1)
    monkeypatch.setattr(f"{_GATEWAY}.set_provider_cooldown", lambda *_a, **_kw: None)

    platform_org_id = uuid.uuid4()
    admin = _FakeEphemeralGatewayAdminClient()
    _ACTIVE_KEY_IDS.clear()
    cache.clear()

    try:
        with (
            patch(
                "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
                return_value=admin,
            ),
            patch(
                "simulate.services.rl_gateway_metering.platform_org",
                return_value=SimpleNamespace(id=platform_org_id),
            ),
        ):
            job = _unbound_job()
            conversation = SimpleNamespace(id=uuid.uuid4(), job_id=job.id)

            # 1. acquire_platform_slot returns None -> SandboxCapacityDeferred, 0 keys minted.
            monkeypatch.setattr(
                f"{_GATEWAY}.acquire_platform_slot", lambda *_a, **_kw: None
            )
            with pytest.raises(SandboxCapacityDeferred):
                _make_gateway_with_client(_Daytona())._start_chat_sandbox(
                    job,
                    conversation=conversation,
                    endpoint_base_url="https://platform.example.com",
                )
            assert admin.minted_ids == []
            assert admin.revoked_ids == []
            assert f"chat-{conversation.id}" not in _ACTIVE_KEY_IDS

            # 2. Provider 429 during client.create -> SandboxCapacityDeferred, key revoked.
            admin.reset_counts()
            monkeypatch.setattr(
                f"{_GATEWAY}.acquire_platform_slot",
                lambda *_a, **_kw: SimpleNamespace(id=uuid.uuid4()),
            )
            client_429 = _Daytona()

            def _chat_429(_spec, *, timeout):
                del timeout
                raise SandboxCapacityError(
                    "provider 429", status_code=429, retry_after_seconds=4.0
                )

            client_429.create = _chat_429
            with pytest.raises(SandboxCapacityDeferred):
                _make_gateway_with_client(client_429)._start_chat_sandbox(
                    job,
                    conversation=conversation,
                    endpoint_base_url="https://platform.example.com",
                )
            assert len(admin.minted_ids) == 1
            assert admin.revoked_ids == admin.minted_ids
            assert admin.created_calls[0]["metadata"]["org_id"] == str(platform_org_id)
            assert admin.created_calls[0]["metadata"]["customer_org_id"] == str(
                job.organization_id
            )
            assert "workspace_id" not in admin.created_calls[0]["metadata"]
            assert admin.created_calls[0]["metadata"]["auth_platform_speech"] == "true"
            assert admin.created_calls[0]["metadata"]["billing"] == "platform_funded"
            assert f"chat-{conversation.id}" not in _ACTIVE_KEY_IDS

            # 3. Non-capacity error during client.create -> error propagated, key revoked.
            admin.reset_counts()
            client_err = _Daytona()

            def _chat_err(_spec, *, timeout):
                del timeout
                raise RuntimeError("provider create failed")

            client_err.create = _chat_err
            with pytest.raises(RuntimeError, match="provider create failed"):
                _make_gateway_with_client(client_err)._start_chat_sandbox(
                    job,
                    conversation=conversation,
                    endpoint_base_url="https://platform.example.com",
                )
            assert len(admin.minted_ids) == 1
            assert admin.revoked_ids == admin.minted_ids
            assert admin.created_calls[0]["metadata"]["org_id"] == str(platform_org_id)
            assert admin.created_calls[0]["metadata"]["customer_org_id"] == str(
                job.organization_id
            )
            assert "workspace_id" not in admin.created_calls[0]["metadata"]
            assert admin.created_calls[0]["metadata"]["auth_platform_speech"] == "true"
            assert admin.created_calls[0]["metadata"]["billing"] == "platform_funded"
            assert f"chat-{conversation.id}" not in _ACTIVE_KEY_IDS
    finally:
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


@pytest.mark.django_db
def test_launch_superseded_attempt_cleanup_revokes_old_key_and_preserves_new_key(
    organization, settings, monkeypatch
):
    from django.core.cache import cache

    from accounts.models.organization import Organization
    from simulate.services import sandbox_admission
    from simulate.services.hosted_harness_gateway import _remember_attempt_credentials
    from simulate.services.sandbox_ephemeral_key import (
        _ACTIVE_KEY_IDS,
        _remember_key_id,
    )

    platform_organization = Organization.objects.create(name="Platform Sandbox Org")
    settings.RL_METERING_PLATFORM_ORG_ID = str(platform_organization.id)

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-superseded")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        _ephemeral_simulator_material,
    )
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="ephemeral-superseded-attempt-retry",
    )
    stale_attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        provider_ref="sbx-stale-1",
        token_hash=hashlib.sha256(b"stale-tok").hexdigest(),
        fence_hash=hashlib.sha256(b"stale-fen").hexdigest(),
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.PROVISIONING,
        cleanup_verified_at=None,
        diagnostics_final=True,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        current_attempt_number=1,
        state=HostedHarnessJob.State.QUEUED,
    )
    job.refresh_from_db()

    stale_sandbox = _Sandbox()
    stale_sandbox.id = "sbx-stale-1"
    stale_sandbox.fs.download_file = Mock(
        side_effect=SandboxFileNotFoundError("no journal")
    )
    fresh_sandbox = _Sandbox()
    fresh_sandbox.id = "sbx-fresh-2"

    class _MultiSandboxClient(_Daytona):
        def __init__(self) -> None:
            super().__init__()
            self.live = {"sbx-stale-1": stale_sandbox}
            self.deleted_refs: list[str] = []

        def create(self, params, **kwargs):
            del kwargs
            self.params = params
            self.live[fresh_sandbox.id] = fresh_sandbox
            return fresh_sandbox

        def get(self, sandbox_id, request_timeout=None):
            del request_timeout
            if sandbox_id not in self.live:
                raise SandboxNotFoundError("not found", status_code=404)
            return self.live[sandbox_id]

        def delete(self, sandbox, **kwargs):
            del kwargs
            ref = str(sandbox.id)
            self.deleted_refs.append(ref)
            self.live.pop(ref, None)
            return True

    client = _MultiSandboxClient()
    admin = _FakeEphemeralGatewayAdminClient()
    _ACTIVE_KEY_IDS.clear()
    cache.clear()
    # What the stale attempt's own launch recorded when it minted the key.
    _remember_key_id(f"job-{job.id}", "key-stale-1", 3600)
    _remember_attempt_credentials(
        stale_attempt.id, key_id="key-stale-1", reading_token=None
    )

    try:
        dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
        assert dec.admitted and dec.slot_id is not None
        with (
            patch(
                "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
                return_value=admin,
            ),
            patch(
                "simulate.services.harness_capacity.configured_capacity",
                return_value=selected_capacity,
            ),
        ):
            new_attempt = _make_gateway_with_client(client).launch(
                job,
                endpoint_base_url="https://platform.example.com",
                slot_id=dec.slot_id,
                supports_capacity_deferral=True,
            )

        assert new_attempt.attempt_number == 2
        assert new_attempt.provider_ref == "sbx-fresh-2"
        stale_attempt.refresh_from_db()
        assert stale_attempt.cleanup_verified_at is not None
        assert client.deleted_refs == ["sbx-stale-1"]
        assert admin.minted_ids == ["ek-1"]
        assert admin.revoked_ids == ["key-stale-1"]
        assert admin.created_calls[0]["metadata"]["org_id"] == str(
            platform_organization.id
        )
        assert admin.created_calls[0]["metadata"]["customer_org_id"] == str(
            organization.id
        )
        assert "workspace_id" not in admin.created_calls[0]["metadata"]
        assert admin.created_calls[0]["metadata"]["auth_platform_speech"] == "true"
        assert admin.created_calls[0]["metadata"]["billing"] == "platform_funded"
        uploaded_env = json.loads(fresh_sandbox.fs.uploads[_SIMULATOR_SECRETS_PATH])
        assert uploaded_env["AGENTCC_API_KEY"] == "sk-ek-1"
        assert uploaded_env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-ek-1"
        assert _ACTIVE_KEY_IDS.get(f"job-{job.id}") == "ek-1"
        assert "ek-1" not in admin.revoked_ids
    finally:
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


@pytest.mark.django_db
def test_launch_strict_ephemeral_key_failure_refuses_before_sandbox_or_attempt(
    organization, settings, monkeypatch
):
    from django.core.cache import cache

    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission
    from simulate.services.sandbox_ephemeral_key import _ACTIVE_KEY_IDS

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "true")
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        _ephemeral_simulator_material,
    )
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="ephemeral-strict-503-before-create",
    )
    client = _Daytona()
    client.create = Mock(
        side_effect=AssertionError(
            "client.create must not run when strict ephemeral key minting fails"
        )
    )
    _ACTIVE_KEY_IDS.clear()
    cache.clear()

    try:
        dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
        assert dec.admitted and dec.slot_id is not None
        with (
            patch(
                "simulate.services.harness_capacity.configured_capacity",
                return_value=selected_capacity,
            ),
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            _make_gateway_with_client(client).launch(
                job,
                endpoint_base_url="https://platform.example.com",
                slot_id=dec.slot_id,
                supports_capacity_deferral=True,
            )

        assert exc_info.value.code == "sandbox_ephemeral_key_unavailable"
        assert exc_info.value.status_code == 503
        client.create.assert_not_called()
        assert HostedHarnessAttempt.no_workspace_objects.filter(job=job).count() == 0
        slot = SandboxSlot.no_workspace_objects.get(id=dec.slot_id)
        assert slot.state == SandboxSlot.State.RELEASED
    finally:
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


@pytest.mark.django_db
def test_start_chat_sandbox_activates_slot_before_capability_and_keeps_active_when_unclaimed_delete_fails(
    organization, settings, monkeypatch
):
    from simulate.models import SandboxSlot
    from simulate.services.hosted_sandbox import SandboxNotFoundError

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-slot-activate-and-unclaimed-delete",
    )
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources",
        lambda _job: False,
    )
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(f"{_GATEWAY}._platform_simulator_material", lambda: {})
    monkeypatch.setattr(
        f"{_GATEWAY}.slot_lease_heartbeat", lambda *_a, **_kw: nullcontext()
    )
    scheduled_stops: list[tuple[object, str]] = []

    def _fake_stop_detached(conversation_id, provider_ref, *, delete_now=None):
        if delete_now is not None and delete_now():
            return
        scheduled_stops.append((conversation_id, provider_ref))

    monkeypatch.setattr(f"{_GATEWAY}.stop_detached_sandbox", _fake_stop_detached)

    def _run_unclaimed_start(*, sandbox_id: str, delete_succeeds: bool) -> SandboxSlot:
        conversation = SimpleNamespace(id=uuid.uuid4(), job_id=job.id)
        observed_slot_during_cap: list[tuple[str, str]] = []

        def _cap_lost(*_args, **_kwargs):
            slot_now = SandboxSlot.no_workspace_objects.get(
                kind=SandboxSlot.Kind.CHAT,
                owner_id=str(conversation.id),
            )
            observed_slot_during_cap.append((slot_now.state, slot_now.provider_ref))
            return None

        monkeypatch.setattr(f"{_GATEWAY}.issue_conversation_capability", _cap_lost)

        client = _Daytona()
        client.sandbox.id = sandbox_id

        def _get(ref, request_timeout=None):
            del request_timeout
            if ref != sandbox_id:
                raise SandboxNotFoundError("missing", status_code=404)
            return client.sandbox

        def _delete(_sandbox, **_kwargs):
            if not delete_succeeds:
                raise RuntimeError("transient provider delete error")
            return True

        client.get = _get
        client.delete = _delete

        result = _make_gateway_with_client(client)._start_chat_sandbox(
            job,
            conversation=conversation,
            endpoint_base_url="https://platform.example.com",
        )
        assert result is None
        assert observed_slot_during_cap == [(SandboxSlot.State.ACTIVE, sandbox_id)]
        return SandboxSlot.no_workspace_objects.get(
            kind=SandboxSlot.Kind.CHAT,
            owner_id=str(conversation.id),
        )

    # 1. When delete fails on an unclaimed chat sandbox, slot stays ACTIVE for async cleanup/reaper.
    failed_delete_slot = _run_unclaimed_start(
        sandbox_id="sbx-chat-unclaimed-fail", delete_succeeds=False
    )
    assert failed_delete_slot.state == SandboxSlot.State.ACTIVE
    assert failed_delete_slot.provider_ref == "sbx-chat-unclaimed-fail"
    assert len(scheduled_stops) == 1
    assert scheduled_stops[0][1] == "sbx-chat-unclaimed-fail"

    # 2. When delete succeeds on an unclaimed chat sandbox, slot is released cleanly.
    succeeded_delete_slot = _run_unclaimed_start(
        sandbox_id="sbx-chat-unclaimed-ok", delete_succeeds=True
    )
    assert succeeded_delete_slot.state == SandboxSlot.State.RELEASED


@pytest.mark.django_db
def test_launch_activate_slot_db_error_keeps_slot_unreleased_when_live_sandbox_delete_fails(
    organization, settings, monkeypatch
):
    from django.db import DatabaseError

    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.setattr(f"{_GATEWAY}._platform_simulator_material", lambda: {})
    selected_capacity = SandboxCapacity("selected", 6, 12_288, 20, 1)

    # 1. activate_slot raises DatabaseError AND live sandbox delete fails -> slot MUST NOT be released.
    job_unconfirmed, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="launch-activate-db-err-delete-fails",
    )
    dec_unconfirmed = sandbox_admission.try_acquire_hosted_job_slot(
        str(job_unconfirmed.id)
    )
    assert dec_unconfirmed.admitted and dec_unconfirmed.slot_id is not None

    client_fail = _Daytona()
    client_fail.sandbox.id = "sbx-live-db-err-keep"
    delete_attempts: list[str] = []

    def _delete_fails(_client, provider_ref):
        delete_attempts.append(provider_ref)
        return False

    monkeypatch.setattr(
        f"{_GATEWAY}.activate_slot",
        Mock(side_effect=DatabaseError("db connection lost")),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.delete_provider_sandbox_confirm_gone",
        _delete_fails,
    )
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(DatabaseError, match="db connection lost"),
    ):
        _make_gateway_with_client(client_fail).launch(
            job_unconfirmed,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec_unconfirmed.slot_id,
            supports_capacity_deferral=True,
        )

    kept_slot = SandboxSlot.no_workspace_objects.get(id=dec_unconfirmed.slot_id)
    assert kept_slot.state == SandboxSlot.State.ACQUIRING
    assert delete_attempts == ["sbx-live-db-err-keep"]

    # 2. activate_slot raises DatabaseError AND live sandbox delete confirms gone -> slot IS released.
    job_confirmed, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="launch-activate-db-err-delete-ok",
    )
    dec_confirmed = sandbox_admission.try_acquire_hosted_job_slot(str(job_confirmed.id))
    assert dec_confirmed.admitted and dec_confirmed.slot_id is not None

    client_ok = _Daytona()
    client_ok.sandbox.id = "sbx-live-db-err-gone"
    monkeypatch.setattr(
        f"{_GATEWAY}.delete_provider_sandbox_confirm_gone",
        lambda _client, _ref: True,
    )
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        pytest.raises(DatabaseError, match="db connection lost"),
    ):
        _make_gateway_with_client(client_ok).launch(
            job_confirmed,
            endpoint_base_url="https://platform.example.com",
            slot_id=dec_confirmed.slot_id,
            supports_capacity_deferral=True,
        )

    released_slot = SandboxSlot.no_workspace_objects.get(id=dec_confirmed.slot_id)
    assert released_slot.state == SandboxSlot.State.RELEASED
    assert released_slot.release_reason == "activate_slot_failed"


def test_connector_egress_domains_includes_http_and_chat_endpoint_hosts():
    for connector in ("http", "chat_endpoint"):
        domains = _connector_egress_domains(
            {
                "agent": {
                    "connector": connector,
                    "mode": "connect_only",
                    "config": {
                        "url": "https://chat-agent.customer.example:8443/v1/chat/completions"
                    },
                }
            },
            {},
        )
        assert "chat-agent.customer.example" in domains

    fallback_domains = _connector_egress_domains(
        {
            "agent": {
                "connector": "chat_endpoint",
                "mode": "connect_only",
                "config": {"endpoint_url": "https://alt.customer.example/reply"},
            }
        },
        {},
    )
    assert "alt.customer.example" in fallback_domains

    endpoint_domains = _connector_egress_domains(
        {
            "agent": {
                "connector": "http",
                "mode": "connect_only",
                "config": {"endpoint": "https://ep.customer.example/reply"},
            }
        },
        {},
    )
    assert "ep.customer.example" in endpoint_domains


@pytest.mark.django_db
def test_reconcile_exit_78_pip_install_failure_attributes_user_actionable(
    organization, workspace, settings, monkeypatch
):
    from datetime import timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    from django.utils import timezone

    from simulate.services.harness_failure_attribution import Attribution

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="p" * 64,
        fence_hash="q" * 64,
        expires_at=deadline,
        provider_ref="sbx-pip-8b",
    )

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = SimpleNamespace(name="e2b")
    pip_log = (
        "runtime validation: build: ProcessRuntimeError: "
        "build/build_failed (agent): build step exited 1: "
        "ERROR: Could not find a version that satisfies the requirement "
        "bad-pin==99.0.0 (from versions: none)"
    )
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 78,
            "logs": pip_log,
            "process_logs": "",
            "failure_cause": None,
        },
    )
    monkeypatch.setattr(gateway, "_failure_record", lambda _: None)
    monkeypatch.setattr(gateway, "_delete_and_record", lambda att, **kw: job)
    monkeypatch.setattr(gateway, "_should_retry", lambda *a, **kw: False)

    with (
        patch("tfc.logging.sentry.capture_message") as mock_sentry,
        patch("simulate.services.harness_usage.replay_harness_usage"),
        patch(
            "simulate.services.hosted_harness_gateway.transaction.on_commit",
            side_effect=lambda fn, **kw: fn(),
        ),
    ):
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.failure_attribution == Attribution.USER_ACTIONABLE
    assert attempt.terminal_failure["public_code"] == "dependency_install_failed"
    assert attempt.incident_ref is None
    mock_sentry.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("design_code", ["design_waiting", "design_unfinished"])
def test_finish_design_continuable_attributes_user_actionable_without_sentry(
    organization, workspace, settings, monkeypatch, design_code
):
    from datetime import timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    from django.utils import timezone

    from simulate.services.harness_failure_attribution import Attribution

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={
            "metadata": {"design": {"requirements": "test"}},
            "runtime": {"max_duration_seconds": 600},
        },
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="d" * 64,
        fence_hash="e" * 64,
        expires_at=deadline,
        provider_ref="sbx-design-8c",
    )

    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=lambda *a, **kw: SimpleNamespace(exit_code=0, result="")
        )
    )
    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = SimpleNamespace(name="e2b", get=lambda *a, **kw: sandbox)
    monkeypatch.setattr(
        f"{_GATEWAY}._read_packed_archive",
        lambda *a, **kw: None,
    )

    def _complete_design(att, _path):
        job.state = HostedHarnessJob.State.FAILED
        job.current_stage = HostedHarnessJob.State.FAILED
        job.failure = {
            "code": design_code,
            "message": "design paused",
        }
        job.save(update_fields=["state", "current_stage", "failure"])
        return job

    monkeypatch.setattr(
        "simulate.services.harness_designs.complete_design",
        _complete_design,
    )
    monkeypatch.setattr(gateway, "_delete_and_record", lambda att, **kw: job)

    with (
        patch("tfc.logging.sentry.capture_message") as mock_sentry,
        patch("simulate.services.harness_usage.replay_harness_usage"),
        patch(
            "simulate.services.hosted_harness_gateway.transaction.on_commit",
            side_effect=lambda fn, **kw: fn(),
        ),
    ):
        gateway._finish_design(attempt)

    attempt.refresh_from_db()
    assert attempt.failure_attribution == Attribution.USER_ACTIONABLE
    assert attempt.terminal_failure["public_code"] == design_code
    assert attempt.incident_ref is None
    mock_sentry.assert_not_called()


@pytest.mark.django_db
def test_delete_chat_sandbox_old_ref_after_new_start_preserves_new_key_warm_and_cold_cache(
    organization, monkeypatch
):
    from django.core.cache import cache

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation
    from simulate.services.sandbox_ephemeral_key import (
        _ACTIVE_KEY_IDS,
        _CACHE_KEY_PREFIX,
        issue_ephemeral_sandbox_key,
        remember_ephemeral_sandbox_key_alias,
    )

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-chat-stop")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-stop-preserves-new-key",
    )
    conversation = ensure_conversation(job)
    lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-chat-new",
        state=HostedHarnessConversationLease.State.ACTIVE,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
        heartbeat_at=timezone.now(),
    )

    deleted_refs: list[str] = []
    client = _Daytona()
    client.get = lambda ref, request_timeout=None: SimpleNamespace(id=ref)
    client.delete = lambda sandbox, **_kw: deleted_refs.append(sandbox.id) or True
    gateway = _make_gateway_with_client(client)
    admin = _FakeEphemeralGatewayAdminClient()
    _ACTIVE_KEY_IDS.clear()
    cache.clear()

    try:
        with patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=admin,
        ):
            # 1. Warm cache: stopping old_ref revokes only old_key and leaves new_key intact.
            old_key = issue_ephemeral_sandbox_key(
                run_id=f"chat-{conversation.id}",
                models=["openai/gpt-4o-mini"],
                organization_id=organization.id,
                ttl_seconds=600,
            )
            assert old_key is not None
            remember_ephemeral_sandbox_key_alias("sbx-chat-old", old_key.key_id, 600)

            new_key = issue_ephemeral_sandbox_key(
                run_id=f"chat-{conversation.id}",
                models=["openai/gpt-4o-mini"],
                organization_id=organization.id,
                ttl_seconds=600,
            )
            assert new_key is not None
            remember_ephemeral_sandbox_key_alias("sbx-chat-new", new_key.key_id, 600)

            assert gateway._delete_chat_sandbox("sbx-chat-old", conversation.id) is True
            assert admin.revoked_ids == [old_key.key_id]
            assert _ACTIVE_KEY_IDS.get(f"chat-{conversation.id}") == new_key.key_id
            assert cache.get(f"{_CACHE_KEY_PREFIX}chat-ref-sbx-chat-old") is None
            assert (
                cache.get(f"{_CACHE_KEY_PREFIX}chat-ref-sbx-chat-new") == new_key.key_id
            )

            # 2. Cache miss (no per-ref alias): live successor lease prevents revoking new_key.
            admin.revoked_ids.clear()
            assert (
                gateway._delete_chat_sandbox("sbx-chat-predeploy", conversation.id)
                is True
            )
            assert admin.revoked_ids == []
            assert _ACTIVE_KEY_IDS.get(f"chat-{conversation.id}") == new_key.key_id

            # Pending STARTING claim also blocks fallback revocation.
            HostedHarnessConversationLease.no_workspace_objects.filter(
                id=lease.id
            ).update(
                state=HostedHarnessConversationLease.State.STARTING,
                provider_ref=f"pending:{uuid.uuid4()}",
            )
            assert (
                gateway._delete_chat_sandbox("sbx-chat-predeploy-2", conversation.id)
                is True
            )
            assert admin.revoked_ids == []
            assert _ACTIVE_KEY_IDS.get(f"chat-{conversation.id}") == new_key.key_id

        assert deleted_refs == [
            "sbx-chat-old",
            "sbx-chat-predeploy",
            "sbx-chat-predeploy-2",
        ]
    finally:
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


@pytest.mark.django_db
def test_delete_chat_sandbox_db_outage_fails_closed_on_key_revoke_and_still_deletes_sandbox(
    organization, monkeypatch
):
    from django.core.cache import cache
    from django.db import DatabaseError

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation
    from simulate.services.sandbox_ephemeral_key import (
        _ACTIVE_KEY_IDS,
        issue_ephemeral_sandbox_key,
    )

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-db-outage")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-stop-db-outage-fail-closed",
    )
    conversation = ensure_conversation(job)
    deleted_refs: list[str] = []
    client = _Daytona()
    client.get = lambda ref, request_timeout=None: SimpleNamespace(id=ref)
    client.delete = lambda sandbox, **_kw: deleted_refs.append(sandbox.id) or True
    gateway = _make_gateway_with_client(client)
    admin = _FakeEphemeralGatewayAdminClient()
    _ACTIVE_KEY_IDS.clear()
    cache.clear()

    try:
        with patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=admin,
        ):
            key = issue_ephemeral_sandbox_key(
                run_id=f"chat-{conversation.id}",
                models=["openai/gpt-4o-mini"],
                organization_id=organization.id,
                ttl_seconds=600,
            )
            assert key is not None

            with patch.object(
                HostedHarnessConversationLease.no_workspace_objects,
                "filter",
                side_effect=DatabaseError("db unavailable"),
            ):
                assert (
                    gateway._delete_chat_sandbox("sbx-outage", conversation.id) is True
                )

        assert admin.revoked_ids == []
        assert _ACTIVE_KEY_IDS.get(f"chat-{conversation.id}") == key.key_id
        assert deleted_refs == ["sbx-outage"]
    finally:
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


@pytest.mark.django_db
def test_discard_failed_chat_sandbox_without_minted_key_preserves_successor_key(
    organization, settings, monkeypatch
):
    from django.core.cache import cache

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation
    from simulate.services.sandbox_ephemeral_key import (
        _ACTIVE_KEY_IDS,
        _CACHE_KEY_PREFIX,
        issue_ephemeral_sandbox_key,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    platform_org_id = uuid.uuid4()
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: SimpleNamespace(id=platform_org_id),
    )
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-discard-failed")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources",
        lambda _job: False,
    )
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        _ephemeral_simulator_material,
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.slot_lease_heartbeat", lambda *_a, **_kw: nullcontext()
    )

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-discard-failed-no-minted-key",
    )
    conversation = ensure_conversation(job)
    admin = _FakeEphemeralGatewayAdminClient()
    create_calls = 0

    def _create_key_fail_first(**kwargs):
        nonlocal create_calls
        create_calls += 1
        if create_calls == 1:
            raise RuntimeError("transient gateway outage")
        return _FakeEphemeralGatewayAdminClient.create_key(admin, **kwargs)

    admin.create_key = _create_key_fail_first
    _ACTIVE_KEY_IDS.clear()
    cache.clear()

    try:
        # 1. _start_chat_sandbox where minted_chat_key_id is None fails during upload
        #    while a successor key is already tracked for chat-{conversation.id}.
        failed_sandbox = _Sandbox()
        failed_sandbox.id = "sbx-failed-no-key"
        deleted_refs: list[str] = []

        def _upload_fails(_data, _path):
            issue_ephemeral_sandbox_key(
                run_id=f"chat-{conversation.id}",
                models=["openai/gpt-4o-mini"],
                organization_id=organization.id,
                ttl_seconds=600,
            )
            raise RuntimeError("upload failed")

        failed_sandbox.fs.upload_file = _upload_fails
        client = _Daytona()
        client.sandbox = failed_sandbox
        client.delete = lambda sandbox, **_kw: deleted_refs.append(sandbox.id) or True
        gateway = _make_gateway_with_client(client)

        monkeypatch.setattr(
            f"{_GATEWAY}.issue_conversation_capability",
            lambda *_a, **_kw: SimpleNamespace(
                document={"token": "t"}, lease=SimpleNamespace(id=uuid.uuid4())
            ),
        )

        with (
            patch(
                "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
                return_value=admin,
            ),
            pytest.raises(RuntimeError, match="upload failed"),
        ):
            gateway._start_chat_sandbox(
                job,
                conversation=conversation,
                endpoint_base_url="https://platform.example.com",
            )

        assert admin.minted_ids == ["ek-1"]
        assert admin.revoked_ids == []
        assert _ACTIVE_KEY_IDS.get(f"chat-{conversation.id}") == "ek-1"
        assert cache.get(f"{_CACHE_KEY_PREFIX}chat-{conversation.id}") == "ek-1"
        assert deleted_refs == ["sbx-failed-no-key"]

        # 2. Direct _discard_failed_chat_sandbox with ephemeral_key_id=None while a
        #    successor holds a live lease also leaves the successor key untouched.
        HostedHarnessConversationLease.no_workspace_objects.create(
            conversation=conversation,
            provider_ref="sbx-successor-live",
            state=HostedHarnessConversationLease.State.ACTIVE,
            token_hash="t" * 64,
            fence_hash="f" * 64,
            expires_at=timezone.now() + timedelta(minutes=10),
            heartbeat_at=timezone.now(),
        )
        direct_sandbox = SimpleNamespace(id="sbx-failed-direct")
        with patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=admin,
        ):
            gateway._discard_failed_chat_sandbox(
                direct_sandbox, conversation.id, ephemeral_key_id=None
            )

        assert admin.revoked_ids == []
        assert _ACTIVE_KEY_IDS.get(f"chat-{conversation.id}") == "ek-1"
        assert deleted_refs == ["sbx-failed-no-key", "sbx-failed-direct"]
    finally:
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


@pytest.mark.django_db
@pytest.mark.parametrize("failure_mode", ["returns_false", "raises"])
def test_ensure_conversation_runtime_hands_off_retired_ref_when_delete_fails_or_raises(
    organization, monkeypatch, failure_mode
):
    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key=f"chat-retired-handoff-{failure_mode}",
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-retired-stale",
        state=HostedHarnessConversationLease.State.ACTIVE,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() - timedelta(minutes=5),
        heartbeat_at=timezone.now() - timedelta(minutes=5),
    )

    client = _Daytona()
    gateway = _make_gateway_with_client(client)
    started_lease = SimpleNamespace(id=uuid.uuid4(), provider_ref="sbx-replacement")
    handed_off: list[tuple[object, str]] = []
    monkeypatch.setattr(
        f"{_GATEWAY}.stop_detached_sandbox",
        lambda cid, ref, **_kw: handed_off.append((cid, ref)),
    )

    delete_patch = (
        patch.object(gateway, "_delete_chat_sandbox", return_value=False)
        if failure_mode == "returns_false"
        else patch.object(
            gateway, "_delete_chat_sandbox", side_effect=RuntimeError("provider error")
        )
    )
    with (
        delete_patch as delete_mock,
        patch.object(
            gateway, "_start_chat_sandbox", return_value=started_lease
        ) as start_mock,
    ):
        result = gateway.ensure_conversation_runtime(
            job,
            conversation=conversation,
            endpoint_base_url="https://platform.example.com",
        )

    assert result is started_lease
    delete_mock.assert_called_once_with("sbx-retired-stale", conversation.id)
    assert handed_off == [(conversation.id, "sbx-retired-stale")]
    start_mock.assert_called_once()


@pytest.mark.django_db
def test_start_chat_sandbox_records_per_ref_key_alias_in_cache_only(
    organization, settings, monkeypatch
):
    from django.core.cache import cache

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation
    from simulate.services.sandbox_ephemeral_key import (
        _ACTIVE_KEY_IDS,
        _CACHE_KEY_PREFIX,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    platform_org_id = uuid.uuid4()
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: SimpleNamespace(id=platform_org_id),
    )
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-chat-alias")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources",
        lambda _job: False,
    )
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        _ephemeral_simulator_material,
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.slot_lease_heartbeat", lambda *_a, **_kw: nullcontext()
    )
    monkeypatch.setattr(f"{_GATEWAY}._alk_source_overlay", lambda: None)
    monkeypatch.setattr(f"{_GATEWAY}.record_runtime_started", lambda _c: None)

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-start-records-ref-alias",
    )
    conversation = ensure_conversation(job)
    fake_lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-chat-alias-1",
        state=HostedHarnessConversationLease.State.STARTING,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
        heartbeat_at=timezone.now(),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.issue_conversation_capability",
        lambda *_a, **_kw: SimpleNamespace(document={"token": "t"}, lease=fake_lease),
    )

    client = _Daytona()
    client.sandbox.id = "sbx-chat-alias-1"
    gateway = _make_gateway_with_client(client)
    admin = _FakeEphemeralGatewayAdminClient()
    _ACTIVE_KEY_IDS.clear()
    cache.clear()

    try:
        with patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=admin,
        ):
            lease = gateway._start_chat_sandbox(
                job,
                conversation=conversation,
                endpoint_base_url="https://platform.example.com",
            )

        assert lease is fake_lease
        assert admin.minted_ids == ["ek-1"]
        assert cache.get(f"{_CACHE_KEY_PREFIX}chat-ref-sbx-chat-alias-1") == "ek-1"
        assert "chat-ref-sbx-chat-alias-1" not in _ACTIVE_KEY_IDS
    finally:
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


@pytest.mark.django_db
def test_start_chat_sandbox_accepts_active_lease_when_guest_polled_before_record_started(
    organization, settings, monkeypatch
):
    from simulate.models import HostedHarnessConversationLease
    from simulate.services import hosted_harness_gateway as gateway_module
    from simulate.services.hosted_harness_conversation import ensure_conversation

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    monkeypatch.setenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", "false")
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources",
        lambda _job: False,
    )
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(f"{_GATEWAY}._platform_simulator_material", lambda: {})
    monkeypatch.setattr(
        f"{_GATEWAY}.slot_lease_heartbeat", lambda *_a, **_kw: nullcontext()
    )
    monkeypatch.setattr(f"{_GATEWAY}._alk_source_overlay", lambda: None)

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-start-active-lease-fence",
    )
    conversation = ensure_conversation(job)
    lease_row = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-start-active",
        state=HostedHarnessConversationLease.State.STARTING,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
        heartbeat_at=timezone.now(),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.issue_conversation_capability",
        lambda *_a, **_kw: SimpleNamespace(document={"token": "t"}, lease=lease_row),
    )

    client = _Daytona()
    client.sandbox.id = "sbx-start-active"
    deleted_refs: list[str] = []
    client.delete = lambda sbx, **_kw: deleted_refs.append(sbx.id) or True
    original_upload = client.sandbox.fs.upload_file

    def _upload_and_guest_polls(data, path):
        original_upload(data, path)
        if path == gateway_module._CHAT_COMMAND_ID_FILE:
            # Guest polled /commands/ and promoted STARTING -> ACTIVE before
            # record_runtime_started runs.
            HostedHarnessConversationLease.no_workspace_objects.filter(
                id=lease_row.id
            ).update(state=HostedHarnessConversationLease.State.ACTIVE)

    client.sandbox.fs.upload_file = _upload_and_guest_polls

    recorded: list[object] = []
    monkeypatch.setattr(
        f"{_GATEWAY}.record_runtime_started", lambda conv: recorded.append(conv.id)
    )

    gateway = _make_gateway_with_client(client)
    result = gateway._start_chat_sandbox(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example.com",
    )

    assert result is lease_row
    assert recorded == [conversation.id]
    assert deleted_refs == []


@pytest.mark.django_db
@pytest.mark.parametrize("minted_key_fails", [False, True])
def test_start_chat_sandbox_discards_sandbox_safely_when_lease_expired_mid_start(
    organization, settings, monkeypatch, minted_key_fails
):
    from django.core.cache import cache

    from simulate.models import HostedHarnessConversationLease
    from simulate.services import hosted_harness_gateway as gateway_module
    from simulate.services.hosted_harness_conversation import ensure_conversation
    from simulate.services.sandbox_ephemeral_key import (
        _ACTIVE_KEY_IDS,
        _CACHE_KEY_PREFIX,
        issue_ephemeral_sandbox_key,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    platform_org_id = uuid.uuid4()
    monkeypatch.setattr(
        "simulate.services.rl_gateway_metering.platform_org",
        lambda: SimpleNamespace(id=platform_org_id),
    )
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-start-fence")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "false")
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources",
        lambda _job: False,
    )
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        _ephemeral_simulator_material,
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.slot_lease_heartbeat", lambda *_a, **_kw: nullcontext()
    )
    monkeypatch.setattr(f"{_GATEWAY}._alk_source_overlay", lambda: None)

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key=f"chat-start-expired-fence-{minted_key_fails}",
    )
    conversation = ensure_conversation(job)
    sandbox_id = f"sbx-start-expired-{minted_key_fails}"
    lease_row = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref=sandbox_id,
        state=HostedHarnessConversationLease.State.STARTING,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
        heartbeat_at=timezone.now(),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.issue_conversation_capability",
        lambda *_a, **_kw: SimpleNamespace(document={"token": "t"}, lease=lease_row),
    )

    admin = _FakeEphemeralGatewayAdminClient()
    if minted_key_fails:
        create_calls = 0

        def _create_key_fail_first(**kwargs):
            nonlocal create_calls
            create_calls += 1
            if create_calls == 1:
                raise RuntimeError("transient gateway outage")
            return _FakeEphemeralGatewayAdminClient.create_key(admin, **kwargs)

        admin.create_key = _create_key_fail_first

    client = _Daytona()
    client.sandbox.id = sandbox_id
    deleted_refs: list[str] = []
    client.delete = lambda sbx, **_kw: deleted_refs.append(sbx.id) or True
    original_upload = client.sandbox.fs.upload_file

    def _upload_and_expire_lease(data, path):
        original_upload(data, path)
        if path == gateway_module._CHAT_COMMAND_ID_FILE:
            HostedHarnessConversationLease.no_workspace_objects.filter(
                id=lease_row.id
            ).update(state=HostedHarnessConversationLease.State.EXPIRED)
            if minted_key_fails:
                # A successor minted its own key for this conversation while this start
                # had no minted key of its own.
                issue_ephemeral_sandbox_key(
                    run_id=f"chat-{conversation.id}",
                    models=["openai/gpt-4o-mini"],
                    organization_id=organization.id,
                    ttl_seconds=600,
                )

    client.sandbox.fs.upload_file = _upload_and_expire_lease
    recorded: list[object] = []
    monkeypatch.setattr(
        f"{_GATEWAY}.record_runtime_started", lambda conv: recorded.append(conv.id)
    )

    gateway = _make_gateway_with_client(client)
    _ACTIVE_KEY_IDS.clear()
    cache.clear()
    try:
        with patch(
            "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
            return_value=admin,
        ):
            result = gateway._start_chat_sandbox(
                job,
                conversation=conversation,
                endpoint_base_url="https://platform.example.com",
            )

        assert result is None
        assert recorded == []
        assert deleted_refs == [sandbox_id]
        if minted_key_fails:
            assert admin.minted_ids == ["ek-1"]
            assert admin.revoked_ids == []
            assert _ACTIVE_KEY_IDS.get(f"chat-{conversation.id}") == "ek-1"
            assert cache.get(f"{_CACHE_KEY_PREFIX}chat-{conversation.id}") == "ek-1"
        else:
            assert admin.minted_ids == ["ek-1"]
            assert admin.revoked_ids == ["ek-1"]
    finally:
        _ACTIVE_KEY_IDS.clear()
        cache.clear()


@pytest.mark.django_db
def test_renew_chat_idle_window_expires_lease_and_reclaims_on_sandbox_not_found(
    organization, monkeypatch
):
    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-renew-not-found-reclaim",
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    vanished_lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-vanished",
        state=HostedHarnessConversationLease.State.ACTIVE,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
        heartbeat_at=timezone.now(),
    )

    client = _Daytona()
    client.get = lambda _ref, request_timeout=None: (_ for _ in ()).throw(
        SandboxNotFoundError("gone", status_code=404)
    )
    gateway = _make_gateway_with_client(client)

    slot_renewals: list[tuple[object, int]] = []
    monkeypatch.setattr(
        f"{_GATEWAY}.renew_slot_lease",
        lambda ref, ttl: slot_renewals.append((ref, ttl)) or 1,
    )
    replacement_lease = SimpleNamespace(
        id=uuid.uuid4(), provider_ref="sbx-replacement-after-404"
    )
    deleted_refs: list[str] = []

    def _delete_chat(ref, _cid, **_kw):
        deleted_refs.append(ref)
        return True

    with (
        patch.object(gateway, "_delete_chat_sandbox", side_effect=_delete_chat),
        patch.object(
            gateway, "_start_chat_sandbox", return_value=replacement_lease
        ) as start_mock,
    ):
        result = gateway.ensure_conversation_runtime(
            job,
            conversation=conversation,
            endpoint_base_url="https://platform.example.com",
        )

    assert result is replacement_lease
    assert deleted_refs == ["sbx-vanished"]
    assert slot_renewals == []
    start_mock.assert_called_once()

    # With claim_again=False, a vanished sandbox expires the DB lease and returns None
    # rather than handing back the dead lease.
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=vanished_lease.id
    ).update(
        provider_ref="sbx-vanished-2",
        state=HostedHarnessConversationLease.State.ACTIVE,
        expires_at=timezone.now() + timedelta(minutes=10),
        heartbeat_at=timezone.now(),
    )
    with patch.object(
        gateway,
        "_start_chat_sandbox",
        side_effect=AssertionError("must not start when claim_again=False"),
    ):
        no_reclaim = gateway.ensure_conversation_runtime(
            job,
            conversation=conversation,
            endpoint_base_url="https://platform.example.com",
            claim_again=False,
        )

    assert no_reclaim is None
    vanished_lease.refresh_from_db()
    assert vanished_lease.state == HostedHarnessConversationLease.State.EXPIRED
    assert slot_renewals == []


@pytest.mark.django_db
def test_renew_chat_idle_window_keeps_lease_on_transient_provider_error(
    organization, monkeypatch
):
    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-renew-transient-error",
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    original_expiry = timezone.now() + timedelta(minutes=10)
    live_lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-transient",
        state=HostedHarnessConversationLease.State.ACTIVE,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=original_expiry,
        heartbeat_at=timezone.now(),
    )

    client = _Daytona()
    client.renew_ttl = lambda _sbx, _ttl: (_ for _ in ()).throw(
        RuntimeError("transient provider outage")
    )
    gateway = _make_gateway_with_client(client)

    slot_renewals: list[tuple[object, int]] = []
    monkeypatch.setattr(
        f"{_GATEWAY}.renew_slot_lease",
        lambda ref, ttl: slot_renewals.append((ref, ttl)) or 1,
    )

    with patch.object(
        gateway,
        "_start_chat_sandbox",
        side_effect=AssertionError("transient renewal error must keep existing lease"),
    ):
        result = gateway.ensure_conversation_runtime(
            job,
            conversation=conversation,
            endpoint_base_url="https://platform.example.com",
        )

    assert result is not None
    assert result.id == live_lease.id
    live_lease.refresh_from_db()
    assert live_lease.state == HostedHarnessConversationLease.State.ACTIVE
    assert live_lease.expires_at == original_expiry
    assert slot_renewals == []


@pytest.mark.django_db
def test_renew_chat_idle_window_fences_expired_and_reclaimed_leases(
    organization, monkeypatch
):
    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-renew-fenced-update",
    )
    conversation = ensure_conversation(job)
    original_expiry = timezone.now() + timedelta(minutes=5)
    lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-old-ref",
        state=HostedHarnessConversationLease.State.EXPIRED,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=original_expiry,
        heartbeat_at=timezone.now(),
    )

    slot_renewals: list[tuple[object, int]] = []
    monkeypatch.setattr(
        f"{_GATEWAY}.renew_slot_lease",
        lambda ref, ttl: slot_renewals.append((ref, ttl)) or 1,
    )

    client = _Daytona()
    gateway = _make_gateway_with_client(client)

    # 1. An already-expired lease is not revived and does not extend its slot lease.
    stale_snapshot = SimpleNamespace(
        id=lease.id,
        provider_ref="sbx-old-ref",
        conversation_id=conversation.id,
    )
    assert gateway._renew_chat_idle_window(stale_snapshot) is False
    lease.refresh_from_db()
    assert lease.state == HostedHarnessConversationLease.State.EXPIRED
    assert lease.expires_at == original_expiry
    assert slot_renewals == []

    # 2. A lease already reclaimed by a newer provider_ref is untouched by both a
    #    late renewal success and a late SandboxNotFoundError for the old ref.
    HostedHarnessConversationLease.no_workspace_objects.filter(id=lease.id).update(
        provider_ref="sbx-successor-ref",
        state=HostedHarnessConversationLease.State.ACTIVE,
        expires_at=original_expiry,
    )
    assert gateway._renew_chat_idle_window(stale_snapshot) is False
    lease.refresh_from_db()
    assert lease.state == HostedHarnessConversationLease.State.ACTIVE
    assert lease.provider_ref == "sbx-successor-ref"
    assert lease.expires_at == original_expiry
    assert slot_renewals == []

    client.get = lambda _ref, request_timeout=None: (_ for _ in ()).throw(
        SandboxNotFoundError("old sandbox gone", status_code=404)
    )
    assert gateway._renew_chat_idle_window(stale_snapshot) is False
    lease.refresh_from_db()
    assert lease.state == HostedHarnessConversationLease.State.ACTIVE
    assert lease.provider_ref == "sbx-successor-ref"
    assert slot_renewals == []


@pytest.mark.django_db
def test_renew_chat_idle_window_extends_ephemeral_sandbox_key_expiry(
    organization, monkeypatch
):
    from django.core.cache import cache

    from simulate.models import HostedHarnessConversationLease
    from simulate.services.hosted_harness_conversation import ensure_conversation
    from simulate.services.sandbox_ephemeral_key import (
        _ACTIVE_KEY_IDS,
        remember_ephemeral_sandbox_key_alias,
    )

    _ACTIVE_KEY_IDS.clear()
    cache.clear()

    job, _ = create_hosted_job(
        organization,
        _remote_launch_payload(),
        idempotency_key="chat-renew-extends-key-expiry",
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-chat-key-extend",
        state=HostedHarnessConversationLease.State.ACTIVE,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=5),
        heartbeat_at=timezone.now(),
    )

    admin = _FakeEphemeralGatewayAdminClient()
    remember_ephemeral_sandbox_key_alias(lease.provider_ref, "ek-chat-renew", 600)
    monkeypatch.setattr(f"{_GATEWAY}.renew_slot_lease", lambda _ref, _ttl: 1)

    client = _Daytona()
    gateway = _make_gateway_with_client(client)

    with patch(
        "simulate.services.sandbox_ephemeral_key._build_gateway_admin_client",
        return_value=admin,
    ):
        before = timezone.now()
        assert gateway._renew_chat_idle_window(lease) is True
        assert len(admin.updated_calls) == 1
        key_id, kwargs = admin.updated_calls[0]
        assert key_id == "ek-chat-renew"
        assert kwargs["expires_at"] > before

        # Once released, a late renewal does not extend the gateway key expiry.
        HostedHarnessConversationLease.no_workspace_objects.filter(id=lease.id).update(
            state=HostedHarnessConversationLease.State.RELEASED
        )
        assert gateway._renew_chat_idle_window(lease) is False
        assert len(admin.updated_calls) == 1
