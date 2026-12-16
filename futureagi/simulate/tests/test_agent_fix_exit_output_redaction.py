"""Exit-output redaction tests for AgentFixRun sandbox observation."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from simulate.models import AgentFixRun
from simulate.pydantic_schemas.agent_fix import FixRequest, Surface
from simulate.services import agent_fix_sandbox
from simulate.services.agent_fix_sandbox import (
    _EXIT_OUTPUT_CHARS,
    CAPABILITY_PATH,
    _redaction_cache_key,
    launch,
    observe,
    release,
)
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_diagnostics import (
    cache_attempt_redaction_values,
    forget_attempt_redaction_values,
)
from simulate.services.hosted_sandbox import SandboxNotFoundError
from simulate.temporal.types.agent_fix import Observation
from simulate.tests.test_harness_versioning_backfill import _agent_version, _definition
from simulate.tests.test_hosted_harness_gateway import _payload

pytestmark = pytest.mark.django_db

TEMPLATE = "agent-fix:build-7"
MODEL_KEY = "harness-virtual-key"
GRACE_SECONDS = 600


class _FakeFilesystem:
    def __init__(self):
        self.uploads = {}

    def upload_file(self, data, path):
        self.uploads[path] = data


class _FakeProcess:
    def __init__(self):
        self.started = []
        self.exit_code = None
        self.output = "improve.mjs exited (13) before the fix ended"

    def exec(self, _command, **_kwargs):
        return SimpleNamespace(exit_code=0, result="")

    def create_session(self, _session_id):
        return None

    def execute_session_command(self, session_id, request):
        cmd_id = f"cmd-{len(self.started) + 1}:engine"
        self.started.append((session_id, request, cmd_id))
        return SimpleNamespace(cmd_id=cmd_id)

    def get_session_command(self, _session_id, command_id, request_timeout=None):
        assert command_id == self.started[-1][2]
        return SimpleNamespace(exit_code=self.exit_code)

    def get_session_command_logs(self, _session_id, command_id, request_timeout=None):
        assert command_id == self.started[-1][2]
        return SimpleNamespace(output=self.output)


class _FakeSandbox:
    def __init__(self, sandbox_id):
        self.id = sandbox_id
        self.fs = _FakeFilesystem()
        self.process = _FakeProcess()


class _FakeE2BProvider:
    name = "e2b"
    max_egress_domains = None
    create_timeout_seconds = 300

    def __init__(self):
        self.specs = []
        self.live = {}
        self.deleted = []
        self.renewed = []

    def create(self, spec, *, timeout):
        self.specs.append(spec)
        sandbox = _FakeSandbox(f"sandbox-{len(self.specs)}")
        self.live[sandbox.id] = sandbox
        return sandbox

    def get(self, sandbox_id, *, request_timeout=None):
        if sandbox_id not in self.live:
            raise SandboxNotFoundError("sandbox not found", status_code=404)
        return self.live[sandbox_id]

    def delete(self, sandbox, *, timeout, wait):
        self.deleted.append(sandbox.id)
        del self.live[sandbox.id]
        return True

    def renew_ttl(self, sandbox, ttl_seconds):
        self.renewed.append((sandbox.id, ttl_seconds))


def _pem_private_key(kind: str, *body_lines: str) -> str:
    begin = f"-----BEGIN {kind}-----"
    end = f"-----END {kind}-----"
    return "\n".join((begin, *body_lines, end))


def _uploaded_capability_token(sandbox: _FakeSandbox) -> str:
    payload = json.loads(sandbox.fs.uploads[CAPABILITY_PATH])
    return str(payload["token"])


def _exited_event(logs: list[dict]) -> dict:
    matches = [log for log in logs if log["event"] == "agent_fix_engine_exited"]
    assert len(matches) == 1
    return matches[0]


@pytest.fixture(autouse=True)
def platform(settings, monkeypatch, storage):
    settings.AGENT_FIX_E2B_TEMPLATE_REFERENCE = TEMPLATE
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test/"
    settings.AGENT_FIX_MAX_SANDBOX_ATTEMPTS = 2
    settings.AGENT_FIX_HEARTBEAT_TIMEOUT_SECONDS = 600
    settings.AGENT_FIX_TOKEN_GRACE_SECONDS = GRACE_SECONDS
    for name in ("ALK_HOSTED_AGENTCC_BASE_URL", "AGENTCC_INTERNAL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test/")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", MODEL_KEY)
    monkeypatch.setattr(agent_fix_sandbox, "signal_agent_fix_admitted", MagicMock())


@pytest.fixture
def provider(monkeypatch):
    fake = _FakeE2BProvider()
    monkeypatch.setattr(agent_fix_sandbox, "get_sandbox_provider", lambda: fake)
    return fake


@pytest.fixture
def fix_run(user, workspace):
    environment, _ = create_hosted_job(
        user.organization,
        _payload(),
        idempotency_key=str(uuid.uuid4()),
        workspace=workspace,
    )
    run = AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        base_agent_version=_agent_version(_definition(user, workspace)),
        request=FixRequest(
            target_scenario_keys=["refund-request"],
            failing_sub_goals=["refund_issued"],
            surfaces=[Surface.PROMPT],
            budget_usd=5,
            max_minutes=60,
        ).model_dump(mode="json"),
    )
    try:
        yield run
    finally:
        for attempt in range(1, 5):
            forget_attempt_redaction_values(_redaction_cache_key(run.id, attempt))


def test_observe_redacts_configured_secret_and_private_key_block_in_exit_output(
    fix_run, provider, storage
):
    launched = launch(str(fix_run.id))
    sandbox = provider.live["sandbox-1"]
    engine_token = _uploaded_capability_token(sandbox)
    configured_secret = "opaque-configured-secret-94827163"
    cache_attempt_redaction_values(
        _redaction_cache_key(fix_run.id, 1), [engine_token, configured_secret]
    )
    key_block = _pem_private_key(
        "RSA PRIVATE KEY",
        "MIIEowIBAAKCAQEAfakeBodyOne1111",
        "MIIEowIBAAKCAQEAfakeBodyTwo2222",
    )
    safe_tail = "improve.mjs exited (13): schema mismatch"
    sandbox.process.exit_code = 13
    sandbox.process.output = "\n".join(
        [
            f"engine capability echo {engine_token}",
            f"configured secret echo {configured_secret}",
            key_block,
            safe_tail,
        ]
    )

    with capture_logs() as logs:
        result = observe(str(fix_run.id), launched.command_id)

    assert result == Observation.ENGINE_GONE
    assert storage.objects
    exited = _exited_event(logs)
    output = exited["output"]
    assert exited["exit_code"] == 13
    assert exited["fix_run"] == str(fix_run.id)
    assert engine_token not in output
    assert configured_secret not in output
    assert "fakeBodyOne1111" not in output
    assert "fakeBodyTwo2222" not in output
    assert "BEGIN RSA PRIVATE KEY" not in output
    assert "END RSA PRIVATE KEY" not in output
    assert "[REDACTED]" in output
    assert "[REDACTED PRIVATE KEY]" in output
    assert safe_tail in output


def test_observe_redacts_key_block_straddling_tail_boundary(fix_run, provider):
    launched = launch(str(fix_run.id))
    sandbox = provider.live["sandbox-1"]
    begin_line = "-----BEGIN " + "PRIVATE KEY-----"
    end_line = "-----END " + "PRIVATE KEY-----"
    before_body = "MIIEowIBAAKCAQEAKeyBeforeCut111111111111"
    inside_body = "MIIEowIBAAKCAQEAKeyInsideTail2222222222"
    trailing_safe = "t" * (_EXIT_OUTPUT_CHARS - 100) + "\ntail-marker-ok"
    key_block = "\n".join((begin_line, before_body, inside_body, end_line))
    raw_output = ("p" * 500) + "\n" + key_block + "\n" + trailing_safe

    # Confirm the PEM header sits before the 4000-char tail while its body enters it.
    raw_tail = raw_output[-_EXIT_OUTPUT_CHARS:]
    assert begin_line not in raw_tail
    assert inside_body in raw_tail

    sandbox.process.exit_code = 1
    sandbox.process.output = raw_output

    with capture_logs() as logs:
        result = observe(str(fix_run.id), launched.command_id)

    assert result == Observation.ENGINE_GONE
    output = _exited_event(logs)["output"]
    assert len(output) == _EXIT_OUTPUT_CHARS
    assert before_body not in output
    assert inside_body not in output
    assert begin_line not in output
    assert end_line not in output
    assert "[REDACTED PRIVATE KEY]" in output
    assert "tail-marker-ok" in output


def test_observe_redacts_secret_straddling_tail_boundary(fix_run, provider):
    launched = launch(str(fix_run.id))
    sandbox = provider.live["sandbox-1"]
    configured_secret = "vault-boundary-prefix-SECRET_SUFFIX_9876543210"
    cache_attempt_redaction_values(
        _redaction_cache_key(fix_run.id, 1), [configured_secret]
    )
    trailing_safe = "z" * (_EXIT_OUTPUT_CHARS - 35) + "\nsecret-tail-ok"
    raw_output = ("x" * 200) + configured_secret + trailing_safe

    # Confirm the secret starts before the 4000-char tail and its suffix enters it.
    raw_tail = raw_output[-_EXIT_OUTPUT_CHARS:]
    assert configured_secret not in raw_tail
    assert "SUFFIX_9876543210" in raw_tail

    sandbox.process.exit_code = 1
    sandbox.process.output = raw_output

    with capture_logs() as logs:
        result = observe(str(fix_run.id), launched.command_id)

    assert result == Observation.ENGINE_GONE
    output = _exited_event(logs)["output"]
    assert len(output) == _EXIT_OUTPUT_CHARS
    assert configured_secret not in output
    assert "SUFFIX_9876543210" not in output
    assert "9876543210" not in output
    assert "[REDACTED]" in output
    assert "secret-tail-ok" in output


def test_observe_redacts_engine_token_on_cold_worker_without_redaction_cache(
    fix_run, provider
):
    launched = launch(str(fix_run.id))
    sandbox = provider.live["sandbox-1"]
    engine_token = _uploaded_capability_token(sandbox)
    forget_attempt_redaction_values(_redaction_cache_key(fix_run.id, 1))
    bearer_secret = "cold-worker-bearer-secret-44556677"
    key_block = _pem_private_key("PRIVATE KEY", "MIIEowIBAAKCAQEAcoldKey999")
    sandbox.process.exit_code = 2
    sandbox.process.output = "\n".join(
        [
            f"bare echo {engine_token} failed",
            f"Authorization: Bearer {bearer_secret}",
            key_block,
            "cold-worker-exit-marker",
        ]
    )

    with capture_logs() as logs:
        result = observe(str(fix_run.id), launched.command_id)

    assert result == Observation.ENGINE_GONE
    output = _exited_event(logs)["output"]
    assert engine_token not in output
    assert bearer_secret not in output
    assert "coldKey999" not in output
    assert "[REDACTED]" in output
    assert "[REDACTED PRIVATE KEY]" in output
    assert "cold-worker-exit-marker" in output


def test_observe_uses_current_attempt_redaction_cache_key_after_retry(
    fix_run, provider
):
    first = launch(str(fix_run.id))
    provider.live["sandbox-1"].process.exit_code = 1
    assert observe(str(fix_run.id), first.command_id) == Observation.ENGINE_GONE
    release(str(fix_run.id))

    second = launch(str(fix_run.id))
    fix_run.refresh_from_db()
    assert fix_run.sandbox_attempt == 2
    sandbox2 = provider.live["sandbox-2"]
    token2 = _uploaded_capability_token(sandbox2)
    attempt2_secret = "attempt-two-only-secret-77331199"
    cache_attempt_redaction_values(
        _redaction_cache_key(fix_run.id, 2), [token2, attempt2_secret]
    )
    sandbox2.process.exit_code = 17
    sandbox2.process.output = f"retry2 {attempt2_secret} {token2}\nretry2-marker"

    with capture_logs() as logs:
        result = observe(str(fix_run.id), second.command_id)

    assert result == Observation.ENGINE_GONE
    exited = _exited_event(logs)
    output = exited["output"]
    assert exited["exit_code"] == 17
    assert attempt2_secret not in output
    assert token2 not in output
    assert "[REDACTED]" in output
    assert "retry2-marker" in output


def test_observe_still_redacts_exit_output_when_diagnostics_capture_fails(
    fix_run, provider, monkeypatch
):
    launched = launch(str(fix_run.id))
    sandbox = provider.live["sandbox-1"]
    configured_secret = "diagnostics-fail-secret-55443322"
    cache_attempt_redaction_values(
        _redaction_cache_key(fix_run.id, 1), [configured_secret]
    )
    monkeypatch.setattr(
        agent_fix_sandbox,
        "_capture_fix_diagnostics",
        MagicMock(side_effect=RuntimeError("storage unavailable")),
    )
    key_block = _pem_private_key("RSA PRIVATE KEY", "MIIEowIBAAKCAQEAfailKey888")
    sandbox.process.exit_code = 9
    sandbox.process.output = f"err {configured_secret}\n{key_block}\nfail-open-marker"

    with capture_logs() as logs:
        result = observe(str(fix_run.id), launched.command_id)

    assert result == Observation.ENGINE_GONE
    assert any(log["event"] == "agent_fix_diagnostics_capture_failed" for log in logs)
    output = _exited_event(logs)["output"]
    assert configured_secret not in output
    assert "failKey888" not in output
    assert "[REDACTED]" in output
    assert "[REDACTED PRIVATE KEY]" in output
    assert "fail-open-marker" in output


def test_observe_preserves_plain_output_and_caps_at_4000_chars(fix_run, provider):
    launched = launch(str(fix_run.id))
    sandbox = provider.live["sandbox-1"]
    head_marker = "HEAD_BEYOND_CAP_MARKER"
    tail_marker = "improve.mjs exited (3) cleanly"
    padding = "a" * (_EXIT_OUTPUT_CHARS + 200)
    sandbox.process.exit_code = 3
    sandbox.process.output = f"{head_marker}{padding}{tail_marker}"

    with capture_logs() as logs:
        result = observe(str(fix_run.id), launched.command_id)

    assert result == Observation.ENGINE_GONE
    output = _exited_event(logs)["output"]
    assert len(output) == _EXIT_OUTPUT_CHARS
    assert head_marker not in output
    assert output.endswith(tail_marker)
