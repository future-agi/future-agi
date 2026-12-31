"""Each hosted sandbox gets only the platform credentials its job needs.

Every platform credential is configured with an obvious sentinel value. Each sandbox
builder is driven against a sandbox that keeps everything handed to it: uploaded
files, command environments, command strings and the launch spec. Those are searched
for the sentinel values, not for names, because a sandbox receives values under names
of its own.

Archives the builders upload (the source, a suite) are searched as bytes, not
unpacked; in these tests they hold only test content.

The Observe keys and the internal API secret never reach a sandbox, on any
deployment. The internal gateway key and the interim harness-key check apply on a
hosted deployment (``CLOUD_DEPLOYMENT`` set), which the sweep is parametrised over.
With it unset a sandbox may still fall back to the internal key; one test pins that.

The in-attempt chat, the agent reading and the reviewed scenario writer already
copied only named AgentCC and ALK values from the shared material; their sweeps are
regression guards for that. The agent reading and the scenario writer get no harness
key at all: their model calls go through the platform's endpoint on a token of their
run's own (test_reading_model_credentials).

Platform telephony goes only to a launch whose steps may place a call. Validation
launches are driven in their reading-only variant (``certify_only`` with
``agent_reading="only"``), which places none; nor does a reviewed build, whose steps
stop before the entrypoint. A validation that certifies or proves, and an adaptation,
are not driven here: a unit test of the decision covers them.

Telephony follows the stored connector only. Admission stores Vapi or Retell for an
``auto`` job only when its source scan found that provider, the job carries its key
and no LiveKit URL; a job still stored on ``auto`` with such a key is refused at
launch.

A hosted launch also binds the execution's scoped authoring key (the authoring usage
meter, whose gateway is stubbed here). It travels only as ALK_AUTHORING_GATEWAY_API_KEY
in a command environment: never in an uploaded file, where the run phase would read it
for the simulated customer and the judge, and never under another name.

The Daytona command-string check covers execution and both chat paths. Authoring, the
agent reading and the scenario writer hand their environment over as ``env=``, not
in a command string.
"""

from __future__ import annotations

import copy
import json
import re
import sys
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import (
    agent_reading_sandbox,
    harness_source_writer,
    hosted_harness_gateway,
)
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.harness_reviewed_builds import ReviewedLaunch
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    _SIMULATOR_SECRETS_PATH,
    HostedHarnessGateway,
    _explicit_connector_refusal,
    _launch_may_place_calls,
    _platform_simulator_material,
    _resolved_egress_domains,
    _runs_hosted_entrypoint,
    _webrtc_egress_cidrs,
    resolve_detected_connector,
)
from simulate.services.hosted_sandbox.daytona import DaytonaSandbox
from simulate.services.phone_telephony import sandbox_phone_telephony
from simulate.tests.e2b_commands import E2BBackedSandbox, fake_e2b_module
from simulate.tests.hosted_job_payloads import hosted_job_payload

_GATEWAY = "simulate.services.hosted_harness_gateway"

LIVEKIT_HOST = "sentinel-livekit-url.example.test"
SENTINELS = {
    # Never in any sandbox, on any deployment.
    "FI_API_KEY": "sentinel-fi-api-key",
    "FI_SECRET_KEY": "sentinel-fi-secret-key",
    "HARNESS_OBSERVABILITY_API_KEY": "sentinel-harness-obs-api-key",
    "HARNESS_OBSERVABILITY_SECRET_KEY": "sentinel-harness-obs-secret-key",
    "HARNESS_PLATFORM_API_KEY": "sentinel-harness-platform-api-key",
    "HARNESS_PLATFORM_SECRET_KEY": "sentinel-harness-platform-secret-key",
    "INTERNAL_API_SECRET": "sentinel-internal-api-secret",
    # Never in a sandbox on a hosted deployment; see NEVER_HOSTED.
    "AGENTCC_INTERNAL_API_KEY": "sentinel-agentcc-internal-api-key",
    # Platform telephony: only for a job whose simulated caller uses it.
    "LIVEKIT_URL": f"wss://{LIVEKIT_HOST}",
    "LIVEKIT_API_KEY": "sentinel-livekit-api-key",
    "LIVEKIT_API_SECRET": "sentinel-livekit-api-secret",
    "LIVEKIT_OUTBOUND_TRUNK_ID": "sentinel-livekit-outbound-trunk-id",
    "SIP_OUTBOUND_TRUNK_ID": "sentinel-sip-outbound-trunk-id",
    "PSTN_CALLER_NUMBER": "sentinel-pstn-caller-number",
    "SIP_OUTBOUND_FROM_NUMBER": "sentinel-sip-outbound-from-number",
    # The harness's gateway key; see _assert_harness_key_interim.
    "AGENTCC_HARNESS_API_KEY": "sentinel-agentcc-harness-api-key",
}
# Never in any sandbox, on any deployment.
NEVER = (
    "FI_API_KEY",
    "FI_SECRET_KEY",
    "HARNESS_OBSERVABILITY_API_KEY",
    "HARNESS_OBSERVABILITY_SECRET_KEY",
    "HARNESS_PLATFORM_API_KEY",
    "HARNESS_PLATFORM_SECRET_KEY",
    "INTERNAL_API_SECRET",
)
# Never in a sandbox on a hosted deployment (CLOUD_DEPLOYMENT set). With it unset a
# sandbox may still fall back to the internal key; see
# test_a_self_hosted_sandbox_still_falls_back_to_the_internal_key.
NEVER_HOSTED = (*NEVER, "AGENTCC_INTERNAL_API_KEY")
# The hosted deployments the sweep runs on.
HOSTED_DEPLOYMENTS = ("US",)
LIVEKIT = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
# Each configured dialer name, with the name the sandbox receives its value under.
DIALER = {
    "LIVEKIT_OUTBOUND_TRUNK_ID": "SIP_OUTBOUND_TRUNK_ID",
    "SIP_OUTBOUND_TRUNK_ID": "SIP_OUTBOUND_TRUNK_ID",
    "PSTN_CALLER_NUMBER": "SIP_OUTBOUND_FROM_NUMBER",
    "SIP_OUTBOUND_FROM_NUMBER": "SIP_OUTBOUND_FROM_NUMBER",
}
TELEPHONY = (*LIVEKIT, *DIALER)
# The fallback dialer names, read only when the first name of their pair is unset.
FALLBACKS = {
    "SIP_OUTBOUND_TRUNK_ID": "LIVEKIT_OUTBOUND_TRUNK_ID",
    "SIP_OUTBOUND_FROM_NUMBER": "PSTN_CALLER_NUMBER",
}

_PHONE_NUMBER = "+15555550100"
_AGENTS: dict[str, dict[str, Any]] = {
    # Dials a number on the platform trunk.
    "phone": {
        "connector": "phone",
        "mode": "connect_only",
        "config": {
            "phone_number": _PHONE_NUMBER,
            "target_system_prompt": "Answer billing questions.",
        },
    },
    "vapi_phone": {
        "connector": "vapi",
        "mode": "connect_only",
        "config": {"assistant_id": "assistant-1", "phone_number": _PHONE_NUMBER},
    },
    # The simulated caller joins the platform LiveKit project and dials nothing.
    "vapi_web": {"connector": "vapi", "config": {}},
    "retell_web": {"connector": "retell", "config": {}},
    # No platform telephony: the customer's own LiveKit project, or text.
    "livekit": {
        "connector": "livekit",
        "mode": "connect_only",
        "config": {"agent_name": "support"},
    },
    "retell_chat": {"connector": "retell_chat", "config": {}},
    "hosted_agent": {"connector": "hosted_agent", "config": {}},
    "auto": {"connector": "auto", "config": {}},
}
_LIVEKIT_JOBS = frozenset({"phone", "vapi_phone", "vapi_web", "retell_web"})
_DIALING_JOBS = frozenset({"phone", "vapi_phone"})

_HARNESS_KEY_NAMES = frozenset({"AGENTCC_API_KEY", "ALK_CLAUDE_GATEWAY_API_KEY"})
_HARNESS_KEY_EXPORT = re.compile(
    r"(?<![A-Za-z0-9_])(?:AGENTCC_API_KEY|ALK_CLAUDE_GATEWAY_API_KEY)="
    + re.escape(SENTINELS["AGENTCC_HARNESS_API_KEY"])
)
# The scoped authoring key every hosted launch binds; see _authoring_meter.
AUTHORING_KEY = "sk-harness-sentinel-authoring-key"
_AUTHORING_KEY_NAME = "ALK_AUTHORING_GATEWAY_API_KEY"
_AUTHORING_KEY_EXPORT = re.compile(
    rf"(?<![A-Za-z0-9_]){_AUTHORING_KEY_NAME}=" + re.escape(AUTHORING_KEY)
)
_CAPACITY = SandboxCapacity("selected", 6, 12_288, 20, 1)


@pytest.fixture(params=HOSTED_DEPLOYMENTS)
def deployment(request) -> str:
    """The deployment a test runs on: a hosted one (``CLOUD_DEPLOYMENT`` set) unless
    the test parametrizes ``deployment`` itself."""
    return request.param


@pytest.fixture(autouse=True)
def platform(settings, monkeypatch, deployment):
    """Every platform credential is configured with a sentinel value, as a setting and
    in the environment, on the test's deployment. Per-run gateway keys are configured,
    so the sweeps cover a Cloud region that uses them."""
    settings.CLOUD_DEPLOYMENT = deployment
    settings.RL_METERING_PLATFORM_ORG_ID = str(uuid.uuid4())
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    for name in (
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "ALK_HOSTED_AGENTCC_MODEL",
        "ALK_HARNESS",
        "ALK_HARNESS_MODEL",
        "SIMULATOR_STT_PROVIDER",
        "SIMULATOR_TTS_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("ALK_HOSTED_FI_BASE_URL", "https://collector.example.test")
    # The deployment asks for self-tracing; a hosted sandbox still never traces.
    monkeypatch.setenv("HARNESS_OBSERVABILITY", "on")
    for name, value in SENTINELS.items():
        monkeypatch.setenv(name, value)
        setattr(settings, name, value)


@pytest.fixture(autouse=True)
def _authoring_meter(monkeypatch):
    """A hosted launch installs its scoped authoring key on the gateway before the guest
    starts. The gateway admin client is stubbed as installing it, and the key is a
    sentinel so the sweeps can follow it."""
    from unittest.mock import Mock

    from simulate.services import harness_authoring_meter as meter

    client = Mock()
    client.get_key.return_value = {"key_type": "internal", "status": "active"}
    monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
    monkeypatch.setattr(
        meter,
        "secrets",
        SimpleNamespace(
            token_urlsafe=lambda _n: AUTHORING_KEY.removeprefix("sk-harness-")
        ),
    )


@pytest.fixture
def fallback_dialer(settings, monkeypatch):
    """Only the fallback trunk and caller ID names are configured."""
    for name in FALLBACKS.values():
        monkeypatch.delenv(name, raising=False)
        setattr(settings, name, "")


@pytest.fixture(autouse=True)
def _no_conversation_runtime(monkeypatch):
    """A launch asks for the conversation's harness; these tests never start one."""
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, _base_url: None,
    )


def _expected(kind: str, *, fallback: bool = False) -> set[str]:
    """The configured names whose values a sandbox of this job receives."""
    names: set[str] = set()
    if kind in _LIVEKIT_JOBS:
        names.update(LIVEKIT)
    if kind in _DIALING_JOBS:
        names.update(FALLBACKS if fallback else FALLBACKS.values())
    return names


def _token(name: str) -> str:
    """What is searched for: a URL is re-derived as its host, so the host is."""
    return LIVEKIT_HOST if name == "LIVEKIT_URL" else SENTINELS[name]


def _deployment_id(deployment: str) -> str:
    return deployment or "unset"


# ---------------------------------------------------------------------------
# A sandbox that keeps everything handed to it
# ---------------------------------------------------------------------------


class _Handed:
    """Everything one builder handed its sandbox."""

    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes]] = []
        self.envs: list[dict[str, Any]] = []
        self.commands: list[str] = []
        self.specs: list[Any] = []
        # Daytona runs a session command as one string, its environment written in.
        self.daytona_commands: list[str] = []

    def everything(self) -> list[tuple[str, str]]:
        return [
            *(
                (f"upload {path}", body.decode("utf-8", "replace"))
                for path, body in self.uploads
            ),
            *(
                ("environment", json.dumps(env, sort_keys=True, default=str))
                for env in self.envs
            ),
            *(("command", command) for command in self.commands),
            *(("launch spec", repr(spec)) for spec in self.specs),
        ]


class _Stop(Exception):
    """Raised once the command a test waits for has been handed over."""


class _SessionExecuteRequest:
    """Daytona's session request: one command string, all the provider runs."""

    def __init__(self, *, command, run_async=False, suppress_input_echo=False):
        self.command = command
        self.run_async = run_async
        self.suppress_input_echo = suppress_input_echo


def _fake_daytona_module() -> SimpleNamespace:
    error = type("DaytonaError", (Exception,), {})
    return SimpleNamespace(
        DaytonaError=error,
        DaytonaConflictError=type("DaytonaConflictError", (error,), {}),
        DaytonaNotFoundError=type("DaytonaNotFoundError", (error,), {}),
        SessionExecuteRequest=_SessionExecuteRequest,
    )


class _Files:
    def __init__(self, handed: _Handed, download: bytes) -> None:
        self.handed = handed
        self.download = download

    def upload_file(self, content, path):
        body = content if isinstance(content, bytes) else str(content).encode()
        self.handed.uploads.append((str(path), body))

    def download_file(self, path, timeout=None):
        del path, timeout
        return self.download

    def download_file_stream(self, path, timeout=None):
        del path, timeout
        yield self.download


class _Process:
    def __init__(self, handed: _Handed, stop_at: str | None) -> None:
        self.handed = handed
        self.stop_at = stop_at

    def exec(self, command, **kwargs):
        self.handed.commands.append(command)
        if kwargs.get("env") is not None:
            self.handed.envs.append(dict(kwargs["env"]))
        if self.stop_at is not None and self.stop_at in command:
            raise _Stop(self.stop_at)
        return SimpleNamespace(exit_code=0, result="")

    def create_session(self, session_id):
        del session_id

    def execute_session_command(self, session_id, request):
        del session_id
        self.handed.commands.append(request.command)
        self.handed.commands.extend(
            step.command for step in getattr(request, "steps", None) or ()
        )
        if getattr(request, "env", None) is not None:
            self.handed.envs.append(dict(request.env))
        if isinstance(request, _SessionExecuteRequest):
            self.handed.daytona_commands.append(request.command)
        return SimpleNamespace(cmd_id="command-1")


class _Sandbox:
    def __init__(
        self,
        handed: _Handed,
        *,
        stop_at: str | None = None,
        download: bytes = b"command-1",
    ) -> None:
        self.id = "sandbox-sweep"
        self.fs = _Files(handed, download)
        self.process = _Process(handed, stop_at)

    def delete(self):
        return None


class _Client:
    """The sandbox provider: hands out one sandbox and keeps each launch spec."""

    runtime_name = "alk-hosted-v1"
    create_timeout_seconds = 300
    supports_adjustments = True

    def __init__(self, handed: _Handed, sandbox: Any, *, name: str = "daytona"):
        self.handed = handed
        self.sandbox = sandbox
        self.name = name
        self.runtime_digest = "build-1" if name == "e2b" else ""
        self.max_egress_domains = None if name == "e2b" else 20

    def create(self, spec, **_kwargs):
        self.handed.specs.append(spec)
        return self.sandbox

    def get(self, _sandbox_id, **_kwargs):
        return self.sandbox

    def renew_ttl(self, _sandbox, _ttl_seconds):
        return None

    def delete(self, _sandbox, **_kwargs):
        return True


def _client(provider: str, handed: _Handed, monkeypatch) -> _Client:
    """``recording`` keeps what the gateway hands its provider. ``e2b`` and
    ``daytona`` run the real adapter and keep what it hands the provider's SDK."""
    box = _Sandbox(handed)
    if provider == "e2b":
        monkeypatch.setitem(sys.modules, "e2b", fake_e2b_module())
        return _Client(handed, E2BBackedSandbox(box), name="e2b")
    if provider == "daytona":
        monkeypatch.setitem(sys.modules, "daytona", _fake_daytona_module())
        return _Client(handed, DaytonaSandbox(box))
    return _Client(handed, box)


def _collect_sdk_calls(client: _Client, handed: _Handed) -> None:
    """Add what the E2B adapter handed the SDK, environments included."""
    if isinstance(client.sandbox, E2BBackedSandbox):
        handed.commands.extend(command for command, _ in client.sandbox.commands.calls)
        handed.envs.extend(env for env in client.sandbox.all_envs() if env is not None)


def _gateway(client: _Client) -> HostedHarnessGateway:
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    return gateway


def _payload(kind: str, **metadata: Any) -> dict[str, Any]:
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {**copy.deepcopy(_AGENTS[kind]), "secret_refs": {}}
    payload["metadata"] = dict(metadata)
    return payload


# ---------------------------------------------------------------------------
# Assertions
# ---------------------------------------------------------------------------


def _assert_absent(handed: _Handed, names) -> None:
    for name in names:
        hits = [where for where, text in handed.everything() if _token(name) in text]
        assert not hits, f"{name} was handed to the sandbox in {hits}"


def _assert_simulator_file_holds(handed: _Handed, names) -> None:
    """The job's simulator file holds each value under the name the sandbox reads."""
    [body] = [body for path, body in handed.uploads if path == _SIMULATOR_SECRETS_PATH]
    sent = json.loads(body)
    for name in names:
        assert sent.get(DIALER.get(name, name)) == SENTINELS[name], name


def _json_object(body: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(body)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _assert_harness_key_only_named(where: str, mapping, text: str) -> None:
    key = SENTINELS["AGENTCC_HARNESS_API_KEY"]
    if mapping is None:
        assert key not in text, where
        return
    named = {name for name, value in mapping.items() if value == key}
    assert named <= _HARNESS_KEY_NAMES, (where, named)
    rest = {name: value for name, value in mapping.items() if name not in named}
    assert key not in json.dumps(rest, sort_keys=True, default=str), where


def _assert_harness_key_interim(handed: _Handed) -> None:
    """INTERIM, not the goal: on a hosted deployment (``CLOUD_DEPLOYMENT`` set) the
    platform harness key still reaches a sandbox, only under the two names its
    gateway clients read. The internal key never does: without a harness key a
    hosted sandbox refuses to start.

    A later change gives each attempt its own short-lived gateway key; this assertion
    then flips to the harness key never reaching any sandbox.
    """
    key = SENTINELS["AGENTCC_HARNESS_API_KEY"]
    for path, body in handed.uploads:
        _assert_harness_key_only_named(
            f"upload {path}", _json_object(body), body.decode("utf-8", "replace")
        )
    for env in handed.envs:
        _assert_harness_key_only_named("environment", env, "")
    for command in handed.commands:
        assert key not in _HARNESS_KEY_EXPORT.sub("", command), command
    for spec in handed.specs:
        assert key not in repr(spec)


def _assert_authoring_key_scoped(handed: _Handed) -> None:
    """The scoped authoring key is only ever a command environment's
    ALK_AUTHORING_GATEWAY_API_KEY: never in an uploaded file (simulator-secrets.json is
    the run phase's), never under another name, never in a launch spec."""
    for path, body in handed.uploads:
        assert AUTHORING_KEY.encode() not in body, path
    for env in handed.envs:
        named = {name for name, value in env.items() if value == AUTHORING_KEY}
        assert named <= {_AUTHORING_KEY_NAME}, named
        rest = {name: value for name, value in env.items() if name not in named}
        assert AUTHORING_KEY not in json.dumps(rest, sort_keys=True, default=str)
    for command in handed.commands:
        assert AUTHORING_KEY not in _AUTHORING_KEY_EXPORT.sub("", command), command
    for spec in handed.specs:
        assert AUTHORING_KEY not in repr(spec)


def _assert_daytona_command_strings(handed: _Handed) -> None:
    """No credential sentinel is written into a Daytona session command string."""
    key = SENTINELS["AGENTCC_HARNESS_API_KEY"]
    assert handed.daytona_commands
    for command in handed.daytona_commands:
        for name in (*NEVER_HOSTED, *TELEPHONY):
            assert _token(name) not in command, name
        # INTERIM: the harness key is still written in as an export, until Daytona
        # receives its environment through a file; that change flips this to never.
        assert key not in _HARNESS_KEY_EXPORT.sub("", command), command


# ---------------------------------------------------------------------------
# What every sandbox may receive, and what each job adds
# ---------------------------------------------------------------------------


def test_the_shared_material_holds_only_what_every_sandbox_may_receive():
    values = _platform_simulator_material()
    handed = _Handed()
    handed.uploads.append((_SIMULATOR_SECRETS_PATH, json.dumps(values).encode()))

    _assert_absent(handed, (*NEVER_HOSTED, *TELEPHONY))
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)
    assert values["AGENTCC_API_KEY"] == SENTINELS["AGENTCC_HARNESS_API_KEY"]
    # Self-tracing would need the Observe keys, so it stays off.
    assert values["HARNESS_OBSERVABILITY"] == "off"


@pytest.mark.parametrize("deployment", ["", *HOSTED_DEPLOYMENTS], ids=_deployment_id)
def test_the_shared_material_never_holds_the_observe_keys_on_any_deployment(
    settings, deployment
):
    settings.CLOUD_DEPLOYMENT = deployment

    values = _platform_simulator_material()
    handed = _Handed()
    handed.uploads.append((_SIMULATOR_SECRETS_PATH, json.dumps(values).encode()))

    _assert_absent(handed, (*NEVER, *TELEPHONY))
    assert values["HARNESS_OBSERVABILITY"] == "off"


def test_a_hosted_sandbox_never_gets_the_internal_gateway_key(monkeypatch):
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY")

    with pytest.raises(HostedHarnessError) as refused:
        _platform_simulator_material()

    assert refused.value.code == "agentcc_not_configured"
    assert SENTINELS["AGENTCC_INTERNAL_API_KEY"] not in str(refused.value)


@pytest.mark.parametrize("deployment", [""], ids=_deployment_id)
def test_a_self_hosted_sandbox_refuses_to_fall_back_to_the_internal_key(
    settings, monkeypatch, deployment
):
    # Even when CLOUD_DEPLOYMENT is unset, a sandbox must never receive
    # AGENTCC_INTERNAL_API_KEY; without AGENTCC_HARNESS_API_KEY it refuses.
    settings.CLOUD_DEPLOYMENT = deployment
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY")

    with pytest.raises(HostedHarnessError) as refused:
        _platform_simulator_material()

    assert refused.value.code == "agentcc_not_configured"
    assert SENTINELS["AGENTCC_INTERNAL_API_KEY"] not in str(refused.value)


@pytest.mark.parametrize("kind", sorted(_AGENTS))
def test_each_job_gets_only_its_own_telephony(kind):
    sent = sandbox_phone_telephony({"agent": _AGENTS[kind]})

    assert sent == {DIALER.get(name, name): SENTINELS[name] for name in _expected(kind)}


@pytest.mark.parametrize("kind", sorted(_DIALING_JOBS))
def test_a_dialing_job_gets_the_fallback_dialer_names(kind, fallback_dialer):
    sent = sandbox_phone_telephony({"agent": _AGENTS[kind]})

    assert sent == {
        DIALER.get(name, name): SENTINELS[name]
        for name in _expected(kind, fallback=True)
    }


def test_an_auto_job_gets_no_platform_telephony():
    # Only a declared connector counts, never one inferred from credential names.
    assert sandbox_phone_telephony({"agent": _AGENTS["auto"]}) == {}


# ---------------------------------------------------------------------------
# Execution: normal, validation and reviewed launches
# ---------------------------------------------------------------------------


def _launch(
    organization,
    settings,
    monkeypatch,
    kind: str,
    *,
    mode: str = "normal",
    provider: str = "recording",
    secrets: dict[str, str] | None = None,
    agent: dict[str, Any] | None = None,
) -> _Handed:
    attempt, handed = _launch_attempt(
        organization,
        settings,
        monkeypatch,
        kind,
        mode=mode,
        provider=provider,
        secrets=secrets,
        agent=agent,
    )
    assert attempt.state == HostedHarnessAttempt.State.RUNNING, attempt.terminal_failure
    return handed


def _launch_attempt(
    organization,
    settings,
    monkeypatch,
    kind: str,
    *,
    mode: str = "normal",
    provider: str = "recording",
    secrets: dict[str, str] | None = None,
    agent: dict[str, Any] | None = None,
) -> tuple[HostedHarnessAttempt, _Handed]:
    """Launch one job and return its attempt, whatever its state, and what the
    sandbox was handed. ``agent`` replaces the job's agent as stored."""
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    metadata: dict[str, Any] = {}
    if mode == "validation":
        # A validation of a pairing certified already: it only reads its agent.
        metadata = {"certify_only": True, "agent_reading": "only"}
    elif mode == "reviewed":
        monkeypatch.setattr(
            "simulate.services.harness_reviewed_builds.launch_material",
            lambda _job: ReviewedLaunch(
                b"reviewed-snapshot", {"snapshot_id": "snapshot-1"}, []
            ),
        )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_args, **_kwargs: _CAPACITY,
    )
    if secrets is not None:
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
            lambda _self, _job: dict(secrets),
        )
    payload = _payload(kind, **metadata)
    if agent is not None:
        payload["agent"] = copy.deepcopy(agent)
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"sweep-{kind}-{mode}-{provider}",
    )
    handed = _Handed()
    client = _client(provider, handed, monkeypatch)

    attempt = _gateway(client).launch(
        job, endpoint_base_url="https://platform.example.com"
    )

    _collect_sdk_calls(client, handed)
    return attempt, handed


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["normal", "validation", "reviewed"])
@pytest.mark.parametrize("kind", sorted(_AGENTS))
def test_a_launch_sends_only_the_credentials_its_job_needs(
    organization, settings, monkeypatch, kind, mode
):
    handed = _launch(organization, settings, monkeypatch, kind, mode=mode)

    # A reading-only validation and a reviewed build place no call, so they get no
    # platform telephony whatever the job's caller would use.
    expected = _expected(kind) if mode == "normal" else set()
    _assert_absent(handed, NEVER_HOSTED)
    _assert_absent(handed, set(TELEPHONY) - expected)
    # A run whose simulated caller uses platform telephony still gets it.
    _assert_simulator_file_holds(handed, expected)
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)
    # The authoring steps do receive it, in the command's environment.
    assert any(env.get(_AUTHORING_KEY_NAME) == AUTHORING_KEY for env in handed.envs)
    _assert_absent(handed, ("AGENTCC_HARNESS_API_KEY",))


_STAGED = object()


@pytest.mark.parametrize(
    "own_command, release, validation, reviewed, reads_only, sends",
    [
        pytest.param(None, None, False, False, False, True, id="build"),
        pytest.param(None, _STAGED, False, False, False, True, id="release"),
        pytest.param(None, None, False, True, False, False, id="reviewed-build"),
        # An adaptation, a design and a copy run only their own command.
        pytest.param(_STAGED, None, False, False, False, False, id="adaptation"),
        # Whether a certify or prove step places a call is not known here.
        pytest.param(None, None, True, False, False, True, id="certify-or-prove"),
        pytest.param(None, None, True, False, True, False, id="reading-only"),
    ],
)
def test_a_launch_sends_telephony_only_when_its_steps_may_place_a_call(
    own_command, release, validation, reviewed, reads_only, sends
):
    runs_entrypoint = _runs_hosted_entrypoint(
        own_command=own_command,
        release=release,
        validation=validation,
        reviewed=reviewed,
    )

    may_call = _launch_may_place_calls(
        runs_entrypoint=runs_entrypoint,
        own_command=own_command,
        validation=validation,
        reads_only=reads_only,
    )

    assert may_call is sends


_REF = {
    "manager": "platform-vault",
    "key": "customer-provider-key",
    "version": "1",
    "purpose": "target_provider",
}
_WEBRTC_CIDRS = ["143.223.88.0/21", "216.39.248.0/21"]
# Each voice provider: its key's name, and a host only its connector opens.
_PROVIDERS = {
    "vapi": ("VAPI_API_KEY", "*.vapi.ai"),
    "retell": ("RETELL_API_KEY", "api.retellai.com"),
}


def _auto_agent(name: str) -> dict[str, Any]:
    return {"connector": "auto", "config": {}, "secret_refs": {name: _REF}}


@pytest.mark.parametrize(
    "detected, refs, config, settled",
    [
        pytest.param(["vapi"], ["VAPI_API_KEY"], {}, "vapi", id="vapi"),
        pytest.param(["retell"], ["RETELL_API_KEY"], {}, "retell", id="retell"),
        # Credential names alone never settle it.
        pytest.param([], ["VAPI_API_KEY"], {}, "auto", id="names-only"),
        # The detected provider's own family must be complete.
        pytest.param(["vapi"], ["RETELL_API_KEY"], {}, "auto", id="other-family"),
        pytest.param(["livekit"], ["VAPI_API_KEY"], {}, "auto", id="livekit-scan"),
        # Two detected providers with complete families: nothing to choose by.
        pytest.param(
            ["retell", "vapi"],
            ["RETELL_API_KEY", "VAPI_API_KEY"],
            {},
            "auto",
            id="ambiguous",
        ),
        # A LiveKit URL decides first at launch, by secret ref or by config.
        pytest.param(
            ["vapi"], ["VAPI_API_KEY", "LIVEKIT_URL"], {}, "auto", id="livekit-url-ref"
        ),
        pytest.param(
            ["vapi"],
            ["VAPI_API_KEY"],
            {"livekit_url": "wss://agent.example.test"},
            "auto",
            id="livekit-url-config",
        ),
    ],
)
def test_admission_settles_auto_only_from_a_detected_provider_with_its_family(
    detected, refs, config, settled
):
    payload = _payload("auto")
    payload["agent"]["secret_refs"] = dict.fromkeys(refs, _REF)
    payload["agent"]["config"] = dict(config)

    resolved = resolve_detected_connector(payload, detected)

    assert resolved["agent"]["connector"] == settled
    assert payload["agent"]["connector"] == "auto"


@pytest.mark.parametrize("connector", ["vapi", "retell", "livekit", "phone"])
def test_admission_never_changes_an_explicit_connector(connector):
    payload = _payload("auto")
    payload["agent"] = {
        "connector": connector,
        "config": {},
        "secret_refs": {"VAPI_API_KEY": _REF, "RETELL_API_KEY": _REF},
    }

    resolved = resolve_detected_connector(payload, ["vapi"])

    assert resolved["agent"]["connector"] == connector


@pytest.mark.django_db
@pytest.mark.parametrize("settle", [True, False], ids=["settled-auto", "explicit"])
@pytest.mark.parametrize("connector", sorted(_PROVIDERS))
def test_a_vapi_or_retell_launch_gets_its_telephony_egress_and_media_ranges(
    organization, settings, monkeypatch, connector, settle
):
    settings.ALK_HOSTED_WEBRTC_EGRESS_CIDRS = _WEBRTC_CIDRS
    name, host = _PROVIDERS[connector]
    if settle:
        # An ``auto`` job whose source scan found the provider and that carries its
        # key is stored on the provider's connector.
        stored = resolve_detected_connector({"agent": _auto_agent(name)}, [connector])
        agent = stored["agent"]
        assert agent["connector"] == connector
    else:
        agent = {"connector": connector, "config": {}, "secret_refs": {name: _REF}}

    handed = _launch(
        organization,
        settings,
        monkeypatch,
        "auto",
        secrets={name: "customer-value"},
        agent=agent,
    )

    _assert_absent(handed, NEVER_HOSTED)
    _assert_absent(handed, set(TELEPHONY) - set(LIVEKIT))
    # The simulated caller joins the platform LiveKit project.
    _assert_simulator_file_holds(handed, LIVEKIT)
    [spec] = handed.specs
    assert host in spec.allowed_domains
    assert LIVEKIT_HOST in spec.allowed_domains
    assert spec.allowed_cidrs == tuple(sorted(_WEBRTC_CIDRS))
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)


@pytest.mark.parametrize("connector", sorted(_PROVIDERS))
def test_an_auto_job_with_only_a_provider_key_name_gets_nothing_for_it(
    settings, connector
):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_WEBRTC_EGRESS_CIDRS = _WEBRTC_CIDRS
    name, host = _PROVIDERS[connector]
    payload = _payload("auto")
    payload["agent"] = _auto_agent(name)
    secrets = {name: "customer-value"}

    # No scan detection: admission leaves it on ``auto``.
    stored = resolve_detected_connector(payload, [])

    assert stored["agent"]["connector"] == "auto"
    assert sandbox_phone_telephony(stored) == {}
    assert host not in _resolved_egress_domains(
        stored, secrets, {}, None, browser_sites=[]
    )
    assert _webrtc_egress_cidrs(stored, secrets) == ()
    # Its launch is refused (see below) rather than run without telephony.
    refusal = _explicit_connector_refusal(stored, secrets)
    assert refusal is not None
    assert refusal.code == "explicit_connector_required"
    assert refusal.status_code == 422
    assert refusal.retryable is False


@pytest.mark.parametrize(
    "agent, secrets",
    [
        # No voice provider key: it launches as before.
        pytest.param(_AGENTS["auto"], {"OPENAI_API_KEY": "v"}, id="auto-no-key"),
        # A LiveKit URL still decides first, as before.
        pytest.param(
            _AGENTS["auto"],
            {"LIVEKIT_URL": "wss://agent.example.test", "VAPI_API_KEY": "v"},
            id="auto-livekit-url",
        ),
        pytest.param(_AGENTS["vapi_web"], {"VAPI_API_KEY": "v"}, id="explicit-vapi"),
        pytest.param(
            _AGENTS["retell_web"], {"RETELL_API_KEY": "v"}, id="explicit-retell"
        ),
    ],
)
def test_only_a_stored_auto_job_with_provider_keys_is_refused(agent, secrets):
    assert _explicit_connector_refusal({"agent": agent}, secrets) is None


@pytest.mark.django_db
@pytest.mark.parametrize("connector", sorted(_PROVIDERS))
def test_a_stored_auto_launch_with_a_provider_key_is_refused_before_any_sandbox(
    organization, settings, monkeypatch, connector
):
    # Stored before admission settled connectors, or its source did not show the
    # provider: a launch no longer reads Vapi or Retell from the key's name.
    name, _host = _PROVIDERS[connector]

    attempt, handed = _launch_attempt(
        organization,
        settings,
        monkeypatch,
        "auto",
        secrets={name: "customer-value"},
        agent=_auto_agent(name),
    )

    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.terminal_failure["code"] == "explicit_connector_required"
    assert attempt.terminal_failure["domain"] == "environment"
    # Nothing was launched: no sandbox, no upload, no command.
    assert handed.specs == []
    assert handed.uploads == []
    assert handed.commands == []


@pytest.mark.django_db
def test_a_phone_launch_gets_the_fallback_dialer_names(
    organization, settings, monkeypatch, fallback_dialer
):
    handed = _launch(organization, settings, monkeypatch, "phone")

    expected = _expected("phone", fallback=True)
    _assert_absent(handed, NEVER_HOSTED)
    _assert_absent(handed, set(TELEPHONY) - expected)
    _assert_simulator_file_holds(handed, expected)
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)


@pytest.mark.django_db
@pytest.mark.parametrize("deployment", ["", *HOSTED_DEPLOYMENTS], ids=_deployment_id)
def test_a_launch_on_any_deployment_sends_no_observe_keys(
    organization, settings, monkeypatch, deployment
):
    settings.CLOUD_DEPLOYMENT = deployment

    handed = _launch(organization, settings, monkeypatch, "retell_chat")

    _assert_absent(handed, (*NEVER, *TELEPHONY))


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["e2b", "daytona"])
@pytest.mark.parametrize("kind", ["phone", "retell_chat"])
def test_a_launch_through_each_provider_adapter_sends_only_what_its_job_needs(
    organization, settings, monkeypatch, kind, provider
):
    handed = _launch(organization, settings, monkeypatch, kind, provider=provider)

    expected = _expected(kind)
    _assert_absent(handed, NEVER_HOSTED)
    _assert_absent(handed, set(TELEPHONY) - expected)
    _assert_simulator_file_holds(handed, expected)
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)
    if provider == "daytona":
        _assert_daytona_command_strings(handed)


# ---------------------------------------------------------------------------
# Authoring, chat, the agent reading and the reviewed scenario writer
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_authoring_gets_no_telephony_even_for_a_phone_job(monkeypatch, settings):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    handed = _Handed()
    client = _Client(handed, _Sandbox(handed, stop_at="authoring_entrypoint"))
    monkeypatch.setattr(f"{_GATEWAY}._mark_stage", lambda *_: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._provider_import_authoring_material", lambda *_: ({}, "")
    )
    job = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        run_test_id=None,
        test_execution_id=None,
        payload=_payload("phone"),
        environment=None,
    )

    with pytest.raises(_Stop):
        _gateway(client).author(job)

    # The authoring command was handed its environment before the stop.
    assert handed.envs
    _assert_absent(handed, (*NEVER_HOSTED, *TELEPHONY, "AGENTCC_HARNESS_API_KEY"))
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("provider", ["recording", "e2b", "daytona"])
def test_chat_beside_a_phone_run_gets_no_platform_telephony(
    organization, monkeypatch, provider
):
    from simulate.services.hosted_harness_conversation import ensure_conversation

    job, _ = create_hosted_job(
        organization, _payload("phone"), idempotency_key=f"sweep-chat-{provider}"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example.com"
    ).attempt
    attempt.provider_ref = "sandbox-sweep"
    attempt.state = HostedHarnessAttempt.State.RUNNING
    attempt.save()
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    handed = _Handed()
    client = _client(provider, handed, monkeypatch)

    lease = _gateway(client).ensure_conversation_runtime(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example.com",
    )

    assert lease.state == "starting"
    _collect_sdk_calls(client, handed)
    assert handed.envs or handed.daytona_commands
    _assert_absent(handed, (*NEVER_HOSTED, *TELEPHONY))
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)
    if provider == "daytona":
        _assert_daytona_command_strings(handed)


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["recording", "e2b", "daytona"])
def test_a_chat_sandbox_of_its_own_gets_no_telephony(
    organization, monkeypatch, provider
):
    job, _ = create_hosted_job(
        organization,
        _payload("phone"),
        idempotency_key=f"sweep-own-chat-{provider}",
    )
    job.state = HostedHarnessJob.State.FAILED
    job.current_stage = "failed"
    job.save(update_fields=["state", "current_stage", "updated_at"])
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _chat: None)
    monkeypatch.setattr(f"{_GATEWAY}._authoring_archive_for", lambda _job: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire",
        lambda _self, _job: (b"source", None),
    )
    handed = _Handed()
    client = _client(provider, handed, monkeypatch)

    lease = _gateway(client).ensure_conversation_runtime(
        job,
        conversation=job.conversation,
        endpoint_base_url="https://platform.example.com",
    )

    assert lease.state == "starting"
    _collect_sdk_calls(client, handed)
    assert handed.specs
    _assert_absent(handed, (*NEVER_HOSTED, *TELEPHONY))
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)
    if provider == "daytona":
        _assert_daytona_command_strings(handed)


@pytest.mark.django_db
def test_an_agent_reading_gets_no_telephony_even_for_a_phone_agent(
    monkeypatch, settings
):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    handed = _Handed()
    client = _Client(handed, _Sandbox(handed))
    monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: client)
    monkeypatch.setattr(agent_reading_sandbox, "_alk_source_overlay", lambda: None)

    run = agent_reading_sandbox.run_reading(
        b"source",
        {"job_id": "job-1", "agent": _AGENTS["phone"]},
        args=agent_reading_sandbox.READ_ARGS,
        labels={},
        collect=lambda run: run,
        organization_id=str(uuid.uuid4()),
    )

    assert run.exit_code == 0
    assert handed.envs
    _assert_absent(handed, (*NEVER_HOSTED, *TELEPHONY))
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)
    # Its model calls go through the platform's endpoint on its run's own token.
    _assert_absent(handed, ("AGENTCC_HARNESS_API_KEY",))


@pytest.mark.django_db
def test_the_reviewed_scenario_writer_gets_no_telephony(
    monkeypatch, settings, organization
):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    files = {"manifest.json": b"{}", "scenarios.json": b"[]"}
    handed = _Handed()

    def read_whole(path, timeout=None):
        raise AssertionError(f"{path} read whole")

    sandbox = _Sandbox(handed, download=archives.pack_archive(files))
    # The guest decides the additions' size, so the writer only streams them.
    sandbox.fs.download_file = read_whole
    client = _Client(handed, sandbox)
    monkeypatch.setattr(
        hosted_harness_gateway,
        "HostedHarnessGateway",
        lambda: SimpleNamespace(client=client),
    )
    monkeypatch.setattr(hosted_harness_gateway, "_alk_source_overlay", lambda: None)
    owner = SimpleNamespace(
        pk="owner-1",
        organization_id=organization.id,
        payload={
            "runtime": {"cpu_units": 2, "memory_mb": 2048},
            "agent": _AGENTS["phone"],
        },
    )

    assert harness_source_writer.author_additions(owner, files, {}, []) == files

    assert handed.envs
    _assert_absent(handed, (*NEVER_HOSTED, *TELEPHONY))
    _assert_harness_key_interim(handed)
    _assert_authoring_key_scoped(handed)
    # Its model calls go through the platform's endpoint on its run's own token.
    _assert_absent(handed, ("AGENTCC_HARNESS_API_KEY",))
