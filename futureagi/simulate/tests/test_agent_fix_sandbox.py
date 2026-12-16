"""The fix engine's sandbox: credentials, launch, watch and release, against a fake E2B."""

import json
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from django.db import OperationalError, connection
from django.test import RequestFactory
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from simulate.authentication import AgentFixEngineAuthentication
from simulate.models import AgentFixRun, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix import FixRequest, Surface
from simulate.selectors.agent_fix import is_retryable
from simulate.services import agent_fix_sandbox
from simulate.services.agent_fix_runs import (
    close_fix_run,
    continue_fix_run,
    request_stop,
)
from simulate.services.agent_fix_sandbox import (
    CAPABILITY_PATH,
    LEASE_SECONDS,
    claim,
    launch,
    observe,
    promote_queued_fix_runs,
    release,
    rotate_credentials,
)
from simulate.services.agent_fix_variations import advance as advance_variations
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    hash_secret,
)
from simulate.services.hosted_sandbox import (
    SandboxNotFoundError,
    SandboxProviderConfigurationError,
    SandboxProviderError,
)
from simulate.temporal.types.agent_fix import Observation, VariationsStep
from simulate.tests.e2b_commands import E2BBackedSandbox
from simulate.tests.test_harness_versioning_backfill import _agent_version, _definition
from simulate.tests.test_hosted_harness_gateway import _payload

pytestmark = pytest.mark.django_db

TEMPLATE = "agent-fix:build-7"
# The platform's own gateway key: in the environment, never in a sandbox.
MODEL_KEY = "harness-virtual-key"
GRACE_SECONDS = 600


class _Filesystem:
    def __init__(self):
        self.uploads = {}

    def upload_file(self, data, path):
        self.uploads[path] = data


class _Process:
    def __init__(self):
        self.exec_calls = []
        self.started = []
        self.exit_code = None

    def exec(self, command, **_kwargs):
        self.exec_calls.append(command)
        return SimpleNamespace(exit_code=0, result="")

    def create_session(self, _session_id):
        return None

    def execute_session_command(self, session_id, request):
        self.started.append((session_id, request))
        return SimpleNamespace(cmd_id="4242:engine")

    def get_session_command(self, _session_id, command_id, request_timeout=None):
        assert command_id == "4242:engine"
        return SimpleNamespace(exit_code=self.exit_code)

    def get_session_command_logs(self, _session_id, command_id, request_timeout=None):
        assert command_id == "4242:engine"
        return SimpleNamespace(output="improve.mjs exited (13) before the fix ended")


class _Sandbox:
    def __init__(self, sandbox_id):
        self.id = sandbox_id
        self.fs = _Filesystem()
        self.process = _Process()


class _E2B:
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
        sandbox = _Sandbox(f"sandbox-{len(self.specs)}")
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


@pytest.fixture(autouse=True)
def platform(settings, monkeypatch):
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
    fake = _E2B()
    monkeypatch.setattr(agent_fix_sandbox, "get_sandbox_provider", lambda: fake)
    return fake


def _new_fix(user, workspace, *, max_minutes=60):
    environment, _ = create_hosted_job(
        user.organization,
        _payload(),
        idempotency_key=str(uuid.uuid4()),
        workspace=workspace,
    )
    return AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        base_agent_version=_agent_version(_definition(user, workspace)),
        request=FixRequest(
            target_scenario_keys=["refund-request"],
            failing_sub_goals=["refund_issued"],
            surfaces=[Surface.PROMPT],
            budget_usd=5,
            max_minutes=max_minutes,
        ).model_dump(mode="json"),
    )


@pytest.fixture
def fix_run(user, workspace):
    return _new_fix(user, workspace)


def _running(fix_run, **fields):
    values = {
        "state": AgentFixRun.State.RUNNING,
        "started_at": timezone.now(),
        **fields,
    }
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(**values)
    fix_run.refresh_from_db()
    return fix_run


def _capability(sandbox):
    return json.loads(sandbox.fs.uploads[CAPABILITY_PATH])


def _engine_request(fix_run, credentials):
    request = RequestFactory().post(
        "/", HTTP_AUTHORIZATION=f"Bearer {credentials.token}"
    )
    request.resolver_match = SimpleNamespace(kwargs={"pk": str(fix_run.id)})
    return request


def test_rotation_stores_only_a_hash_and_a_second_rotation_locks_out_the_first(
    fix_run,
):
    _running(fix_run)

    first = rotate_credentials(fix_run.id)
    second = rotate_credentials(fix_run.id)

    fix_run.refresh_from_db()
    assert fix_run.token_hash == hash_secret(second.token)
    # The first sandbox's token no longer matches what is stored.
    assert fix_run.token_hash != hash_secret(first.token)
    # Rotating starts no engine, so it uses up none of the run's attempts.
    assert fix_run.sandbox_attempt == 0
    # The token lives as long as the run may plus a grace, not one sandbox lease.
    assert fix_run.token_expires_at == fix_run.started_at + timedelta(
        minutes=60, seconds=GRACE_SECONDS
    )
    assert second.expires_at == fix_run.token_expires_at


def test_rotation_refuses_a_run_that_is_not_running(fix_run):
    _running(fix_run, state=AgentFixRun.State.STOPPING)

    assert rotate_credentials(fix_run.id) is None
    fix_run.refresh_from_db()
    assert fix_run.sandbox_attempt == 0
    assert fix_run.token_hash == ""


def test_a_report_sent_just_after_the_deadline_is_still_accepted(fix_run):
    # The deadline passed 30 seconds ago; the engine's final report is on its way.
    _running(fix_run, started_at=timezone.now() - timedelta(minutes=60, seconds=30))
    credentials = rotate_credentials(fix_run.id)

    user, _ = AgentFixEngineAuthentication().authenticate(
        _engine_request(fix_run, credentials)
    )

    assert user.fix_run.id == fix_run.id


def test_a_report_sent_after_the_grace_is_refused(fix_run):
    _running(
        fix_run,
        started_at=timezone.now() - timedelta(minutes=60, seconds=GRACE_SECONDS + 1),
    )
    credentials = rotate_credentials(fix_run.id)

    with pytest.raises(HostedHarnessError) as refused:
        AgentFixEngineAuthentication().authenticate(
            _engine_request(fix_run, credentials)
        )
    assert refused.value.code == "authentication_expired"


def test_launch_writes_the_capability_file_0600_and_never_the_environment(
    fix_run, provider
):
    launched = launch(str(fix_run.id))

    fix_run.refresh_from_db()
    sandbox = provider.live["sandbox-1"]
    capability = _capability(sandbox)
    assert launched.observation == Observation.RUNNING
    assert launched.command_id == "4242:engine"
    assert fix_run.state == AgentFixRun.State.RUNNING
    assert fix_run.started_at is not None
    assert fix_run.sandbox_ref == "sandbox-1"
    assert fix_run.sandbox_attempt == 1
    assert capability == {
        "fix_run_id": str(fix_run.id),
        "api_base": (
            f"https://platform.example.test/simulate/api/agent-fix-engine/{fix_run.id}/"
        ),
        "token": capability["token"],
        "expires_at": fix_run.token_expires_at.isoformat(),
        # The engine's model calls go to its own fix, on its own token.
        "models": {
            "base_url": (
                "https://platform.example.test/simulate/api/agent-fix-engine/"
                f"{fix_run.id}/v1"
            ),
            "api_key": capability["token"],
        },
    }
    assert hash_secret(capability["token"]) == fix_run.token_hash
    assert sandbox.process.exec_calls == [f"chmod 0600 {CAPABILITY_PATH}"]
    [(_session, request)] = sandbox.process.started
    assert request.command == "node /opt/agent-improvement/platform-entry.mjs"
    assert request.run_async is True
    # The environment carries only the template's PATH, so node resolves.
    assert set(request.env) == {"PATH"}
    assert "/opt/node22/bin" in request.env["PATH"]
    started_with = request.command + json.dumps(request.env)
    for secret in (capability["token"], MODEL_KEY):
        assert secret not in started_with
    # The platform's own gateway key never enters the sandbox.
    assert MODEL_KEY.encode() not in sandbox.fs.uploads[CAPABILITY_PATH]
    spec = provider.specs[0]
    assert spec.runtime_name == TEMPLATE
    assert spec.ttl_seconds == LEASE_SECONDS
    assert spec.labels == {"futureagi.fix_run": str(fix_run.id)}


class _E2BAdapter(_E2B):
    """Sandboxes whose process is the real E2B adapter. The engine's environment admits no
    setting of the platform's, so a weaker ALK_HANDLER_ISOLATION is handed to the adapter with
    each command directly, as a caller asking for it would."""

    def create(self, spec, *, timeout):
        sandbox = E2BBackedSandbox(
            super().create(spec, timeout=timeout),
            inject={"ALK_HANDLER_ISOLATION": "process"},
        )
        self.live[sandbox.id] = sandbox
        return sandbox


def test_the_engine_on_e2b_starts_with_handler_isolation(fix_run, monkeypatch):
    fake = _E2BAdapter()
    monkeypatch.setattr(agent_fix_sandbox, "get_sandbox_provider", lambda: fake)

    launched = launch(str(fix_run.id))

    assert launched.observation == Observation.RUNNING
    sandbox = fake.live["sandbox-1"]
    [handed] = sandbox.handed("node /opt/agent-improvement/platform-entry.mjs")
    assert handed["ALK_HANDLER_ISOLATION"] == "process"
    [(command, engine)] = sandbox.background()
    assert "node /opt/agent-improvement/platform-entry.mjs" in command
    # The template's PATH and the platform's handler isolation; still no credential.
    assert set(engine) == {"PATH", "ALK_HANDLER_ISOLATION"}
    assert "/opt/node22/bin" in engine["PATH"]
    assert engine["ALK_HANDLER_ISOLATION"] == "namespace"
    sent = sandbox.all_envs()
    assert all(env["ALK_HANDLER_ISOLATION"] == "namespace" for env in sent)


def test_launch_lets_the_engine_reach_only_the_platform(fix_run, provider):
    launch(str(fix_run.id))

    spec = provider.specs[0]
    assert spec.allowed_domains == ("platform.example.test",)
    assert spec.allowed_cidrs == ()
    assert spec.unrestricted_egress is False


def test_relaunch_deletes_the_previous_sandbox_and_locks_out_its_engine(
    fix_run, provider
):
    launch(str(fix_run.id))
    first = _capability(provider.live["sandbox-1"])

    launch(str(fix_run.id))

    fix_run.refresh_from_db()
    second = _capability(provider.live["sandbox-2"])
    assert provider.deleted == ["sandbox-1"]
    assert fix_run.sandbox_ref == "sandbox-2"
    assert fix_run.sandbox_attempt == 2
    assert fix_run.token_hash == hash_secret(second["token"])
    assert fix_run.token_hash != hash_secret(first["token"])
    # The new engine calls models on its own token; the old token no longer works.
    assert second["models"]["api_key"] == second["token"]


def test_a_relaunch_locks_out_the_old_engine_even_when_the_new_sandbox_fails(
    fix_run, provider
):
    launch(str(fix_run.id))

    def unavailable(spec, *, timeout):
        raise TimeoutError("sandbox create timed out")

    provider.create = unavailable
    with pytest.raises(TimeoutError):
        launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert fix_run.token_hash == ""
    # A create that never produced an engine does not use up one of the run's sandboxes.
    assert fix_run.sandbox_attempt == 1


def test_only_a_started_engine_uses_up_an_attempt(fix_run, provider, monkeypatch):
    # Three launches fail after their sandbox exists but before the engine starts; the run
    # allows two engines, and the fourth launch still starts its first.
    start = _Process.execute_session_command

    def unavailable(self, session_id, request):
        raise SandboxProviderError("E2B API timed out")

    monkeypatch.setattr(_Process, "execute_session_command", unavailable)
    for _ in range(3):
        with pytest.raises(SandboxProviderError):
            launch(str(fix_run.id))
    monkeypatch.setattr(_Process, "execute_session_command", start)

    launched = launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert launched.observation == Observation.RUNNING
    assert fix_run.state == AgentFixRun.State.RUNNING
    assert fix_run.sandbox_attempt == 1


def test_a_launch_forgets_the_models_lost_over_an_hour_ago(fix_run, provider):
    recent = (timezone.now() - timedelta(minutes=10)).isoformat()
    old = (timezone.now() - timedelta(minutes=61)).isoformat()
    _running(
        fix_run,
        engine_notes={
            "lost_models": {"deepseek/flash": old, "luna/coder": recent},
            "last_error": None,
        },
    )

    launch(str(fix_run.id))

    fix_run.refresh_from_db()
    # A model it loses again gets a new time instead of the expired one.
    assert fix_run.engine_notes["lost_models"] == {"luna/coder": recent}


def test_launch_after_the_last_sandbox_closes_the_run_as_engine_died(fix_run, provider):
    _running(fix_run, sandbox_attempt=2)

    launched = launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert launched.observation == Observation.ENDED
    assert fix_run.state == AgentFixRun.State.FAILED
    assert fix_run.failure["code"] == "fix_engine_died"
    assert provider.specs == []


def test_launch_past_the_deadline_closes_the_run(fix_run, provider):
    _running(fix_run, started_at=timezone.now() - timedelta(minutes=61))

    launched = launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert launched.observation == Observation.ENDED
    assert fix_run.state == AgentFixRun.State.OUT_OF_TIME
    assert fix_run.failure["code"] == "fix_deadline"
    assert provider.specs == []


@pytest.mark.django_db(transaction=True)
def test_organizations_share_a_transaction_lock_while_counting_slots(
    user, workspace, monkeypatch, settings
):
    settings.AGENT_FIX_MAX_RUNNING = 1
    first = _new_fix(user, workspace)
    second = _new_fix(user, workspace)
    AgentFixRun.no_workspace_objects.filter(pk=second.pk).update(
        organization=Organization.objects.create(name="Second admission organization")
    )

    def held_locks():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT classid, objid, objsubid FROM pg_locks "
                "WHERE pid = pg_backend_pid() AND locktype = 'advisory' "
                "AND mode = 'ExclusiveLock' AND granted"
            )
            return set(cursor.fetchall())

    observed = []
    promote = agent_fix_sandbox._promote_queued_locked

    def observe_lock(*args, **kwargs):
        observed.append(held_locks())
        return promote(*args, **kwargs)

    monkeypatch.setattr(agent_fix_sandbox, "_promote_queued_locked", observe_lock)
    assert agent_fix_sandbox.claim(str(first.pk)) is None
    assert not held_locks()  # The admission lock does not outlive the claim.
    assert agent_fix_sandbox.claim(str(second.pk)) == Observation.WAITING
    assert observed[0] & observed[1], "both capacity reads need the same lock"


def test_a_fix_waits_while_the_platform_is_full(
    fix_run, provider, user, workspace, settings
):
    settings.AGENT_FIX_MAX_RUNNING = 1
    _running(_new_fix(user, workspace))

    launched = launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert launched.observation == Observation.WAITING
    assert fix_run.state == AgentFixRun.State.QUEUED
    assert fix_run.started_at is None
    assert provider.specs == []


def test_a_fix_waits_while_its_organization_is_full(
    fix_run, provider, user, workspace, settings
):
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 1
    _running(_new_fix(user, workspace))

    assert launch(str(fix_run.id)).observation == Observation.WAITING
    assert provider.specs == []


def test_a_full_organization_does_not_hold_back_another(
    fix_run, provider, user, workspace, settings
):
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 1
    elsewhere = _new_fix(user, workspace)
    _running(
        elsewhere,
        organization=Organization.objects.create(name="Another organization"),
    )

    assert launch(str(fix_run.id)).observation == Observation.RUNNING


def test_the_oldest_waiting_fix_of_an_organization_goes_first(
    fix_run, provider, user, workspace, settings
):
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 1
    younger = _new_fix(user, workspace)

    assert launch(str(younger.id)).observation == Observation.WAITING
    assert launch(str(fix_run.id)).observation == Observation.RUNNING
    assert launch(str(younger.id)).observation == Observation.WAITING


def test_a_stopped_fix_frees_its_place(fix_run, provider, user, workspace, settings):
    settings.AGENT_FIX_MAX_RUNNING = 1
    other = _new_fix(user, workspace)
    _running(other)
    assert launch(str(fix_run.id)).observation == Observation.WAITING

    AgentFixRun.no_workspace_objects.filter(id=other.id).update(
        state=AgentFixRun.State.STOPPED
    )

    assert launch(str(fix_run.id)).observation == Observation.RUNNING


def test_a_running_fix_is_started_again_even_when_the_caps_are_full(
    fix_run, provider, settings
):
    settings.AGENT_FIX_MAX_RUNNING = 1
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 1
    _running(fix_run, sandbox_attempt=1)

    assert launch(str(fix_run.id)).observation == Observation.RUNNING


def _queued_for(fix_run, minutes):
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        created_at=timezone.now() - timedelta(minutes=minutes)
    )


def test_a_queued_fix_waits_as_long_as_its_own_time_limit(
    provider, user, workspace, settings
):
    settings.AGENT_FIX_MAX_RUNNING = 1
    settings.AGENT_FIX_MAX_QUEUED_SECONDS = 3600
    _running(_new_fix(user, workspace))
    fix_run = _new_fix(user, workspace, max_minutes=300)

    seen = []
    # A fix ahead with the same limit can end up to the 10-minute grace past its deadline.
    for minutes in (61, 309, 311):
        _queued_for(fix_run, minutes=minutes)
        seen.append(launch(str(fix_run.id)).observation)

    fix_run.refresh_from_db()
    assert seen == [Observation.WAITING, Observation.WAITING, Observation.ENDED]
    assert fix_run.failure["code"] == "fix_queue_timeout"
    assert provider.specs == []


def test_a_fix_that_waits_too_long_fails_free_to_retry(
    fix_run, provider, user, workspace, settings
):
    # Longer than the fix's own 60 minutes, so the setting is what it waits.
    settings.AGENT_FIX_MAX_RUNNING = 1
    settings.AGENT_FIX_MAX_QUEUED_SECONDS = 2 * 3600
    _running(_new_fix(user, workspace))
    _queued_for(fix_run, minutes=61)
    assert launch(str(fix_run.id)).observation == Observation.WAITING
    _queued_for(fix_run, minutes=121)

    launched = launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert launched.observation == Observation.ENDED
    assert fix_run.state == AgentFixRun.State.FAILED
    assert fix_run.failure["code"] == "fix_queue_timeout"
    assert is_retryable(fix_run) is True
    assert provider.specs == []


def test_launch_of_a_stopping_run_starts_nothing(fix_run, provider):
    _running(fix_run, state=AgentFixRun.State.STOPPING)

    launched = launch(str(fix_run.id))

    assert launched.observation == Observation.STOPPING
    assert provider.specs == []


def test_launch_refuses_a_provider_other_than_e2b(fix_run, provider):
    provider.name = "daytona"

    with pytest.raises(HostedHarnessError, match="E2B sandbox"):
        launch(str(fix_run.id))
    assert provider.specs == []


def test_a_running_engine_renews_its_sandbox_lease(fix_run, provider):
    launched = launch(str(fix_run.id))

    assert observe(str(fix_run.id), launched.command_id) == Observation.RUNNING
    assert provider.renewed == [("sandbox-1", LEASE_SECONDS)]


def test_an_exited_engine_is_gone(fix_run, provider):
    launched = launch(str(fix_run.id))
    provider.live["sandbox-1"].process.exit_code = 1

    with capture_logs() as logs:
        assert observe(str(fix_run.id), launched.command_id) == Observation.ENGINE_GONE

    assert provider.renewed == []
    [exited] = [log for log in logs if log["event"] == "agent_fix_engine_exited"]
    assert exited["output"] == "improve.mjs exited (13) before the fix ended"


def test_a_deleted_sandbox_means_the_engine_is_gone(fix_run, provider):
    launched = launch(str(fix_run.id))
    del provider.live["sandbox-1"]

    assert observe(str(fix_run.id), launched.command_id) == Observation.ENGINE_GONE


def test_an_engine_silent_past_the_report_timeout_is_gone(fix_run, provider):
    launched = launch(str(fix_run.id))
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        heartbeat_at=timezone.now() - timedelta(seconds=601)
    )

    assert observe(str(fix_run.id), launched.command_id) == Observation.ENGINE_GONE


def test_the_deadline_closes_the_run_as_out_of_time(fix_run, provider):
    launched = launch(str(fix_run.id))
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        started_at=timezone.now() - timedelta(minutes=61)
    )

    assert observe(str(fix_run.id), launched.command_id) == Observation.ENDED
    fix_run.refresh_from_db()
    assert fix_run.state == AgentFixRun.State.OUT_OF_TIME
    assert fix_run.failure["code"] == "fix_deadline"
    assert fix_run.token_hash == ""


def test_a_stopping_run_is_seen_before_the_sandbox(fix_run, provider):
    launched = launch(str(fix_run.id))
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        state=AgentFixRun.State.STOPPING
    )

    assert observe(str(fix_run.id), launched.command_id) == Observation.STOPPING
    assert provider.renewed == []


@pytest.mark.parametrize(
    "outage",
    [
        SandboxProviderError("E2B API timed out"),
        httpx.ConnectError("connection refused"),
        OperationalError("server closed the connection unexpectedly"),
    ],
)
def test_an_outage_is_raised_for_a_later_look_and_leaves_the_run_running(
    fix_run, provider, outage
):
    launched = launch(str(fix_run.id))

    def unavailable(sandbox_id, *, request_timeout=None):
        raise outage

    provider.get = unavailable
    with pytest.raises(type(outage)):
        observe(str(fix_run.id), launched.command_id)

    fix_run.refresh_from_db()
    assert fix_run.state == AgentFixRun.State.RUNNING


@pytest.mark.parametrize(
    "error",
    [
        ValueError("invalid E2B command identifier"),
        SandboxProviderConfigurationError("E2B_API_KEY is not set"),
    ],
)
def test_an_error_a_later_look_would_hit_again_fails_the_run(fix_run, provider, error):
    launched = launch(str(fix_run.id))

    def broken(sandbox_id, *, request_timeout=None):
        raise error

    provider.get = broken

    assert observe(str(fix_run.id), launched.command_id) == Observation.ENDED
    fix_run.refresh_from_db()
    assert fix_run.state == AgentFixRun.State.FAILED
    assert fix_run.failure["code"] == "fix_watch_failed"


def test_release_deletes_the_sandbox_once(fix_run, provider):
    launch(str(fix_run.id))

    release(str(fix_run.id))
    release(str(fix_run.id))

    fix_run.refresh_from_db()
    assert provider.deleted == ["sandbox-1"]
    assert fix_run.sandbox_ref == ""


def test_the_engine_s_last_error_reaches_the_failure_message_unchanged(
    fix_run, provider
):
    # One of the engine's fixed sentences: the failure message shows it as sent.
    last_error = "A model call kept failing or timing out, so the fix could not finish."
    _running(
        fix_run,
        sandbox_attempt=2,
        engine_notes={"lost_models": {}, "last_error": last_error},
    )

    launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert fix_run.failure == {
        "code": "fix_engine_died",
        "message": "the engine stopped 2 times before it finished; "
        f"last error: {last_error}",
    }


def test_an_engine_that_stopped_without_an_error_keeps_the_plain_message(
    fix_run, provider
):
    _running(fix_run, sandbox_attempt=2)

    launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert fix_run.failure["message"] == (
        "the engine stopped 2 times before it finished"
    )


def test_stale_segment_watch_release_claim_and_close_are_ignored_after_continue(
    fix_run, provider, monkeypatch
):
    """Segment 0's workflow waking after continue_fix_run bumped resume_segment to 1
    must no-op across observe, claim, launch, variations, release, and close without
    raising on heartbeat_at=None or deleting segment 1's sandbox."""
    first_launch = launch(str(fix_run.id), segment=0)
    assert first_launch.observation == Observation.RUNNING
    assert "sandbox-1" in provider.live

    close_fix_run(fix_run.id, AgentFixRun.State.OUT_OF_BUDGET)
    # Give fix_run a non-deleted source_run so is_continuable() returns True.
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        source_run=fix_run.environment
    )
    fix_run.refresh_from_db()
    assert fix_run.sandbox_ref == "sandbox-1"

    monkeypatch.setattr(
        "simulate.services.agent_fix_runs.require_agent_fix_usage", lambda _org: None
    )
    monkeypatch.setattr(
        "simulate.services.agent_fix_runs.launch_blocker",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "simulate.services.agent_fix_runs.require_tree_within_limits",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "simulate.services.agent_fix_runs.start_agent_fix_workflow",
        lambda *_args, **_kwargs: "wf-s1",
    )

    resumed = continue_fix_run(fix_run, budget_credits=2500, user=fix_run.created_by)
    assert resumed.state == AgentFixRun.State.QUEUED
    assert resumed.heartbeat_at is None
    assert resumed.sandbox_ref == "sandbox-1"
    assert resumed.engine_notes["resume_segment"] == 1

    # Segment 0 wakes before segment 1 claims: heartbeat_at is None, must NOT fail the run!
    assert (
        observe(str(resumed.id), first_launch.command_id, segment=0)
        == Observation.ENDED
    )
    assert claim(str(resumed.id), segment=0) == Observation.ENDED
    assert launch(str(resumed.id), segment=0) == agent_fix_sandbox.AgentFixLaunch(
        observation=Observation.ENDED
    )
    assert advance_variations(str(resumed.id), segment=0) == VariationsStep.ENDED
    close_fix_run(
        resumed.id,
        AgentFixRun.State.FAILED,
        failure={"code": "stale", "message": "stale"},
        expected_segment=0,
    )
    release(str(resumed.id), segment=0)

    resumed.refresh_from_db()
    assert resumed.state == AgentFixRun.State.QUEUED
    assert resumed.failure is None
    assert resumed.sandbox_ref == "sandbox-1"
    assert "sandbox-1" in provider.live
    assert provider.deleted == []

    # Segment 1 launches: cleanly deletes prior sandbox-1 and starts sandbox-2.
    second_launch = launch(str(resumed.id), segment=1)
    assert second_launch.observation == Observation.RUNNING
    resumed.refresh_from_db()
    assert resumed.state == AgentFixRun.State.RUNNING
    assert resumed.sandbox_ref == "sandbox-2"
    assert provider.deleted == ["sandbox-1"]
    assert "sandbox-2" in provider.live

    # Late segment-0 watch & release must NOT touch segment 1's live sandbox-2.
    assert (
        observe(str(resumed.id), first_launch.command_id, segment=0)
        == Observation.ENDED
    )
    release(str(resumed.id), segment=0)
    resumed.refresh_from_db()
    assert resumed.state == AgentFixRun.State.RUNNING
    assert resumed.sandbox_ref == "sandbox-2"
    assert provider.deleted == ["sandbox-1"]
    assert "sandbox-2" in provider.live


@pytest.mark.django_db(transaction=True)
def test_promote_queued_preserves_started_at_and_signals_resumed_segment(
    user, workspace, settings, monkeypatch
):
    settings.AGENT_FIX_MAX_RUNNING = 2
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 2
    resumed = _new_fix(user, workspace)
    original_started = timezone.now() - timedelta(hours=3)
    AgentFixRun.no_workspace_objects.filter(id=resumed.id).update(
        state=AgentFixRun.State.QUEUED,
        started_at=original_started,
        engine_notes={
            "resume_segment": 1,
            "segment_max_minutes": 30,
            "queued_at": timezone.now().isoformat(),
        },
    )

    signaled: list[tuple[str, int]] = []
    monkeypatch.setattr(
        agent_fix_sandbox,
        "signal_agent_fix_admitted",
        lambda run_id, *, segment=0: signaled.append((run_id, segment)),
    )

    promoted = promote_queued_fix_runs()

    assert promoted == [resumed.id]
    assert signaled == [(str(resumed.id), 1)]
    resumed.refresh_from_db()
    assert resumed.state == AgentFixRun.State.RUNNING
    assert resumed.started_at == original_started
    assert "segment_started_at" in (resumed.engine_notes or {})


def test_queued_fix_never_times_out_when_max_queued_seconds_is_zero(
    fix_run, provider, user, workspace, settings
):
    settings.AGENT_FIX_MAX_RUNNING = 1
    settings.AGENT_FIX_MAX_QUEUED_SECONDS = 0
    _running(_new_fix(user, workspace))
    _queued_for(fix_run, minutes=10 * 60)

    launched = launch(str(fix_run.id))

    fix_run.refresh_from_db()
    assert launched.observation == Observation.WAITING
    assert fix_run.state == AgentFixRun.State.QUEUED
    assert provider.specs == []


@pytest.mark.django_db(transaction=True)
def test_fair_share_admission_picks_least_running_org_first_and_fifo_within_org(
    user, workspace, settings, monkeypatch
):
    org_b = Organization.objects.create(name="Org B")
    org_c = Organization.objects.create(name="Org C")
    settings.AGENT_FIX_MAX_RUNNING = 5
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 5

    # Org A: 2 running + 2 queued; Org B: 0 running + 2 queued; Org C: 1 running + 1 queued.
    _running(_new_fix(user, workspace))
    _running(_new_fix(user, workspace))
    c_run = _new_fix(user, workspace)
    AgentFixRun.no_workspace_objects.filter(id=c_run.id).update(organization=org_c)
    _running(c_run)

    base = timezone.now() - timedelta(minutes=20)
    a1 = _new_fix(user, workspace)
    a2 = _new_fix(user, workspace)
    b1 = _new_fix(user, workspace)
    b2 = _new_fix(user, workspace)
    c1 = _new_fix(user, workspace)
    AgentFixRun.no_workspace_objects.filter(id__in=[b1.id, b2.id]).update(
        organization=org_b
    )
    AgentFixRun.no_workspace_objects.filter(id=c1.id).update(organization=org_c)

    for offset, row in enumerate([a1, a2, c1, b1, b2]):
        AgentFixRun.no_workspace_objects.filter(id=row.id).update(
            created_at=base + timedelta(seconds=offset)
        )

    signaled = []
    monkeypatch.setattr(
        agent_fix_sandbox,
        "signal_agent_fix_admitted",
        lambda run_id: signaled.append(run_id),
    )

    # Free slots = 5 - 3 = 2:
    # Slot 1 must pick Org B (running=0) -> b1 (despite a1, c1 being older!).
    # Slot 2 compares Org B (running=1, b2 offset 4) vs Org C (running=1, c1 offset 2) -> c1!
    promoted = promote_queued_fix_runs()

    assert set(promoted) == {b1.id, c1.id}
    assert set(signaled) == {str(b1.id), str(c1.id)}
    for run in (b1, c1):
        run.refresh_from_db()
        assert run.state == AgentFixRun.State.RUNNING
    for run in (a1, a2, b2):
        run.refresh_from_db()
        assert run.state == AgentFixRun.State.QUEUED


def test_verify_change_and_recheck_runs_do_not_consume_engine_slots(
    fix_run, provider, user, workspace, settings
):
    settings.AGENT_FIX_MAX_RUNNING = 1
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 1

    verify_run = _new_fix(user, workspace)
    recheck_run = _new_fix(user, workspace)
    AgentFixRun.no_workspace_objects.filter(id=verify_run.id).update(
        state=AgentFixRun.State.RUNNING,
        started_at=timezone.now(),
        request={
            **verify_run.request,
            "verify_change": {
                "candidate_agent_version_id": str(uuid.uuid4()),
                "number": 1,
            },
        },
    )
    AgentFixRun.no_workspace_objects.filter(id=recheck_run.id).update(
        state=AgentFixRun.State.RUNNING,
        started_at=timezone.now(),
        request={
            **recheck_run.request,
            "recheck": {"source_fix_run_id": str(uuid.uuid4())},
        },
    )

    assert launch(str(fix_run.id)).observation == Observation.RUNNING


@pytest.mark.django_db(transaction=True)
def test_close_fix_run_promotes_queued_run_and_is_fail_open_on_signal_error(
    user, workspace, settings, monkeypatch
):
    settings.AGENT_FIX_MAX_RUNNING = 1
    r1 = _new_fix(user, workspace)
    _running(r1)
    q1 = _new_fix(user, workspace)

    def boom(_fix_run_id):
        raise RuntimeError("temporal unavailable")

    monkeypatch.setattr(agent_fix_sandbox, "signal_agent_fix_admitted", boom)

    with capture_logs() as logs:
        close_fix_run(r1.id, AgentFixRun.State.READY)

    q1.refresh_from_db()
    assert q1.state == AgentFixRun.State.RUNNING
    assert q1.started_at is not None
    assert any(
        log["event"] == "agent_fix_admit_signal_failed" and log["fix_run"] == str(q1.id)
        for log in logs
    )


def test_claim_running_fast_path_skips_advisory_lock(
    fix_run, provider, settings, monkeypatch
):
    _running(fix_run, sandbox_attempt=1)
    called = []
    monkeypatch.setattr(
        agent_fix_sandbox,
        "_acquire_admission_lock",
        lambda: called.append(True),
    )

    assert agent_fix_sandbox.claim(str(fix_run.id)) is None
    assert called == []


@pytest.mark.django_db(transaction=True)
def test_concurrent_stop_wins_over_promotion(user, workspace, settings):
    settings.AGENT_FIX_MAX_RUNNING = 2
    q1 = _new_fix(user, workspace)
    with patch("simulate.services.agent_fix_runs.cancel_agent_fix_workflow"):
        request_stop(q1)

    promoted = promote_queued_fix_runs()

    q1.refresh_from_db()
    assert promoted == []
    assert q1.state == AgentFixRun.State.STOPPING


def test_signal_agent_fix_admitted_handles_not_found_and_signals_admit():
    import asyncio

    from temporalio.service import RPCError, RPCStatusCode

    from simulate.temporal.client import _signal_agent_fix_admitted_async

    handle = MagicMock()
    handle.signal = AsyncMock()
    client = MagicMock()
    client.get_workflow_handle.return_value = handle

    async def run():
        with patch(
            "tfc.temporal.common.client.get_client", AsyncMock(return_value=client)
        ):
            await _signal_agent_fix_admitted_async("run-123")
            handle.signal.assert_awaited_once_with("admit")

            handle.signal = AsyncMock(
                side_effect=RPCError("missing", RPCStatusCode.NOT_FOUND, b"")
            )
            await _signal_agent_fix_admitted_async("run-123")

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_strict_lock_order_advisory_before_select_for_update(user, workspace, settings):
    from django.test.utils import CaptureQueriesContext

    settings.AGENT_FIX_MAX_RUNNING = 5
    queued = _new_fix(user, workspace)

    with CaptureQueriesContext(connection) as ctx:
        promoted = agent_fix_sandbox.promote_queued_fix_runs()

    assert promoted == [queued.id]
    sqls = [q["sql"] for q in ctx.captured_queries]
    advisory_idx = next(
        i for i, sql in enumerate(sqls) if "pg_advisory_xact_lock" in sql
    )
    for_update_idx = next(i for i, sql in enumerate(sqls) if "FOR UPDATE" in sql)
    assert advisory_idx < for_update_idx


@pytest.mark.parametrize("total", ["15.0000", "31.7937"])
def test_budget_stops_an_active_baseline_and_revokes_its_engine(
    fix_run, provider, monkeypatch, total
):
    fix_run.request = {**fix_run.request, "budget_usd": 15}
    fix_run.save(update_fields=["request"])
    launched = launch(str(fix_run.id))
    credentials = rotate_credentials(fix_run.id)
    checks = []
    for cost in (Decimal(total) - 2, Decimal(0)):
        check, _ = create_hosted_job(
            fix_run.organization,
            _payload(),
            idempotency_key=str(uuid.uuid4()),
            workspace=fix_run.workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=check.id).update(
            fix_run=fix_run,
            fix_cost_usd=cost,
            state=HostedHarnessJob.State.RUNNING,
        )
        checks.append(check)
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(spent_usd=Decimal(2))
    canceled = []
    monkeypatch.setattr(
        "simulate.services.agent_fix_runs.cancel_hosted_harness_gateway_workflow",
        canceled.append,
    )

    assert observe(str(fix_run.id), launched.command_id) == Observation.ENDED

    fix_run.refresh_from_db()
    assert fix_run.state == AgentFixRun.State.OUT_OF_BUDGET
    assert fix_run.failure["code"] == "fix_budget_exhausted"
    assert fix_run.token_hash == ""
    assert provider.renewed == []
    assert set(canceled) == {str(check.id) for check in checks}
    for check in checks:
        check.refresh_from_db()
        assert check.cancel_requested_at is not None
        assert check.state == HostedHarnessJob.State.CLEANING_UP
    with pytest.raises(HostedHarnessError):
        AgentFixEngineAuthentication().authenticate(
            _engine_request(fix_run, credentials)
        )
    # Neither another monitor tick nor a stale retry restarts paid work.
    assert observe(str(fix_run.id), launched.command_id) == Observation.ENDED
    assert launch(str(fix_run.id)).observation == Observation.ENDED
    assert len(provider.specs) == 1


def test_budget_reservations_do_not_stop_running_work(fix_run, provider, settings):
    settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.05"
    launched = launch(str(fix_run.id))
    check, _ = create_hosted_job(
        fix_run.organization,
        _payload(),
        idempotency_key=str(uuid.uuid4()),
        workspace=fix_run.workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=check.id).update(
        fix_run=fix_run,
        scenario_count=100,
        fix_cost_usd=None,
        state=HostedHarnessJob.State.RUNNING,
    )
    # The whole $5 limit is reserved, but no usage has been billed yet.
    assert observe(str(fix_run.id), launched.command_id) == Observation.RUNNING
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        spent_usd=Decimal("4.9999")
    )
    assert observe(str(fix_run.id), launched.command_id) == Observation.RUNNING
    fix_run.refresh_from_db()
    assert fix_run.state == AgentFixRun.State.RUNNING


def test_budget_exhaustion_prevents_relaunching_a_lost_engine(fix_run, provider):
    _running(fix_run, spent_usd=Decimal("5.00"))
    assert launch(str(fix_run.id)).observation == Observation.ENDED
    fix_run.refresh_from_db()
    assert fix_run.state == AgentFixRun.State.OUT_OF_BUDGET
    assert provider.specs == []


def test_capacity_wait_reverts_preserving_started_at_on_resumed_segment_and_sets_flag(
    fix_run, provider, monkeypatch
):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.services.hosted_sandbox import SandboxCapacityError

    original_started = timezone.now() - timedelta(minutes=20)
    original_segment_ts = (timezone.now() - timedelta(minutes=10)).isoformat()
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        state=AgentFixRun.State.QUEUED,
        started_at=original_started,
        engine_notes={
            "resume_segment": 1,
            "segment_started_at": original_segment_ts,
        },
    )
    monkeypatch.setattr(
        "simulate.services.agent_fix_sandbox.acquire_platform_slot",
        lambda *args, **kwargs: None,
    )
    result = launch(str(fix_run.id), segment=1)
    assert result.observation == Observation.WAITING
    assert result.capacity_wait is True
    fix_run.refresh_from_db()
    assert fix_run.state == AgentFixRun.State.QUEUED
    assert fix_run.started_at == original_started
    assert fix_run.engine_notes["segment_started_at"] == original_segment_ts

    # Provider 429 during create also sets capacity_wait=True.
    from simulate.services import sandbox_admission

    monkeypatch.setattr(
        "simulate.services.agent_fix_sandbox.acquire_platform_slot",
        sandbox_admission.acquire_platform_slot,
    )
    monkeypatch.setattr(
        provider,
        "create",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            SandboxCapacityError("429", retry_after_seconds=5.0)
        ),
    )
    result_429 = launch(str(fix_run.id), segment=1)
    assert result_429.observation == Observation.WAITING
    assert result_429.capacity_wait is True
    fix_run.refresh_from_db()
    assert fix_run.started_at == original_started
