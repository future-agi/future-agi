"""Live: the boxd hosted sandbox provider on real boxd machines.

Opt-in and costly, so marked e2e (deselected by default). Run it with the boxd settings
(BOXD_API_KEY, ALK_BOXD_SNAPSHOT, ALK_BOXD_SNAPSHOT_DIGEST, and BOXD_ORG, BOXD_REGION where
needed; see INSTALLATION.md, Hosted agent runs on boxd):

    pytest -m "e2e or live_llm" -s simulate/tests/test_hosted_sandbox_boxd_live.py

One sandbox is created for the module and deleted by its last test; a wrong key is checked to
fail before anything is created. Machine ids are printed (-s) so a failed run's machine can be
found and deleted.

The last test, also marked live_llm, runs the platform's own agent scan on a public repository
end to end: source clone, sandbox, agent-learning-kit reading with a real model, result, sandbox
deleted. It needs ALK_HOSTED_AGENTCC_BASE_URL and AGENTCC_INTERNAL_API_KEY for an AgentCC the
sandbox can reach.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
import uuid

import pytest

from simulate.models import AgentScan
from simulate.services.agent_reading_sandbox import scan_source
from simulate.services.hosted_sandbox import (
    BoxdSandboxRuntimeProvider,
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxFileNotFoundError,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxProviderConfigurationError,
    SandboxProviderError,
)
from simulate.services.hosted_sandbox import boxd as boxd_module
from simulate.tests.test_code_archives import storage as storage  # noqa: F401

pytestmark = pytest.mark.e2e

ALLOWED = "pypi.org"
SCANNED = "future-agi/hello-node-chat-agent"
BLOCKED = "example.com"


def _spec(**overrides) -> SandboxLaunchSpec:
    values = {
        "cpu_units": 4,
        "memory_mb": 8192,
        "disk_gb": 10,
        "ttl_seconds": 3600,
        "os_user": "svc-control",
        "labels": {"futureagi.test": "sandbox-live-boxd"},
        "allowed_domains": (ALLOWED, "files.pythonhosted.org"),
        "allowed_cidrs": (),
        "unrestricted_egress": False,
    }
    values.update(overrides)
    return SandboxLaunchSpec(**values)


def _wait(process, command_id, *, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        polled = process.get_session_command("live", command_id)
        if polled.status == "finished":
            return polled
        time.sleep(1)
    raise AssertionError(f"{command_id} did not finish in {seconds} s")


@pytest.fixture(scope="module")
def provider():
    return BoxdSandboxRuntimeProvider()


@pytest.fixture(scope="module")
def sandbox(provider):
    started = time.monotonic()
    created = provider.create(_spec(), timeout=provider.create_timeout_seconds)
    print(
        f"\nboxd sandbox {created.id} ({created.machine.name}) ready in "
        f"{time.monotonic() - started:.1f} s"
    )
    try:
        yield created
    finally:
        # Gone already when the last test passed; deleted here when a test failed or -k
        # picked a subset.
        provider.delete(created, timeout=60, wait=True)


def test_live_machine_is_isolated_closed_and_leased(provider, sandbox):
    machine = provider._client.machines.get(sandbox.id, region=provider.region)

    assert machine.networking.isolated is True
    assert machine.ssh is False
    assert machine.delete_at is not None
    assert sorted(machine.egress_allow) == sorted([ALLOWED, "files.pythonhosted.org"])
    routes = provider._client.machines.proxies.list(sandbox.id, region=provider.region)
    assert all(route.auth for route in routes)


def test_live_exec_runs_in_the_alk_container_as_the_sandbox_user(sandbox):
    result = sandbox.process.exec(
        "test -f /opt/alk/process-isolation && "
        "python -c 'import fi.alk.harness.hosted_entrypoint' && "
        "test -d /run/futureagi && test -x /opt/alk-venv/bin/python && "
        'id -un && printf "%s" "$SECRET_VALUE" >&2 && exit 3',
        env={"SECRET_VALUE": 'it\'s a "secret"\nwith $dollar'},
    )

    assert result.exit_code == 3
    assert result.stdout.strip() == "svc-control"
    assert result.stderr == 'it\'s a "secret"\nwith $dollar'


def test_live_exec_timeout(sandbox):
    started = time.monotonic()
    with pytest.raises(SandboxProviderError, match="timed out"):
        sandbox.process.exec("sleep 30", timeout=3)
    assert time.monotonic() - started < 20


def test_live_files_round_trip_five_mib(sandbox):
    body = os.urandom(5 * 1024 * 1024)
    path = "/work/live/blob.bin"

    sandbox.fs.upload_file(body, path)
    back = sandbox.fs.download_file(path)
    streamed = b"".join(sandbox.fs.download_file_stream(path))
    owner = sandbox.process.exec(f"stat -c %U {path}").stdout.strip()

    assert hashlib.sha256(back).hexdigest() == hashlib.sha256(body).hexdigest()
    assert streamed == body
    assert owner == "svc-control"
    with pytest.raises(SandboxFileNotFoundError):
        sandbox.fs.download_file("/work/live/absent.bin")
    # On the machine: the staged copies passed through the machine user's own 0700
    # directory in its home, and none is left there.
    staging = boxd_module._run(
        sandbox._client,
        sandbox.id,
        'd="$HOME/.futureagi-staging"; stat -c %a "$d"; ls -A "$d" | wc -l',
    )
    assert staging.text.split() == ["700", "0"]


def test_live_egress_allows_only_the_listed_hosts(sandbox):
    probe = "curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://"
    allowed = sandbox.process.exec(f"{probe}{ALLOWED}/simple/ || true", timeout=30)
    blocked = sandbox.process.exec(f"{probe}{BLOCKED}/ || true", timeout=30)

    assert allowed.stdout.strip() == "200"
    assert blocked.stdout.strip() in {"000", "403"}


def test_live_session_command_outlives_the_call_and_reports_its_exit(sandbox):
    process = sandbox.process
    started = process.execute_session_command(
        "live",
        SandboxCommandRequest(
            command='sleep 4; echo "token=$LIVE_TOKEN"; exit 5',
            env={"LIVE_TOKEN": "t-123"},
            run_async=True,
        ),
    )
    assert process.get_session_command("live", started.cmd_id).status == "running"

    finished = _wait(process, started.cmd_id)

    assert finished.exit_code == 5
    logs = process.get_session_command_logs("live", started.cmd_id)
    assert logs.output.strip() == "token=t-123"


def test_live_isolated_session_drops_to_the_sandbox_user(sandbox):
    step = SandboxCommandStep('echo "$(id -un) $ALK_PROCESS_ISOLATION"', harness=True)
    process = sandbox.process
    started = process.execute_session_command(
        "live",
        SandboxCommandRequest(command=step.command, run_async=True, steps=(step,)),
    )

    finished = _wait(process, started.cmd_id)

    assert finished.exit_code == 0
    logs = process.get_session_command_logs("live", started.cmd_id).output
    assert logs.strip().splitlines()[-1] == "svc-control required"


def test_live_session_command_is_recovered_by_its_token(sandbox):
    # A worker that lost the submission reply has only the token it sent.
    step = SandboxCommandStep("sleep 6; echo recovered; exit 3", harness=True)
    token = uuid.uuid4()
    process = sandbox.process
    started = process.execute_session_command(
        "live",
        SandboxCommandRequest(
            command=step.command,
            run_async=True,
            steps=(step,),
            recovery_token=token,
        ),
    )
    assert started.cmd_id.endswith(f":{token.hex}")

    running = process.recover_command_id("live", token, request_timeout=60)
    assert running == started.cmd_id
    assert process.get_session_command("live", running).status == "running"
    _wait(process, started.cmd_id)

    finished = process.recover_command_id("live", token, request_timeout=60)
    assert finished == f"0:{token.hex}"
    assert process.get_session_command("live", finished).exit_code == 3
    logs = process.get_session_command_logs("live", finished).output
    assert logs.strip().splitlines()[-1] == "recovered"
    assert process.recover_command_id("live", uuid.uuid4(), request_timeout=60) is None


def test_live_lease_renewal_moves_the_deadline(provider, sandbox):
    machines = provider._client.machines
    before = machines.get(sandbox.id, region=provider.region).delete_at

    provider.renew_ttl(sandbox, 7200)

    after = machines.get(sandbox.id, region=provider.region).delete_at
    assert after > before


def test_live_hibernated_sandbox_wakes_on_its_next_command(provider, sandbox):
    machines = provider._client.machines
    machines.hibernate(sandbox.id, region=provider.region)
    deadline = time.monotonic() + 120
    while machines.get(sandbox.id, region=provider.region).status != "hibernated":
        assert time.monotonic() < deadline
        time.sleep(2)

    again = provider.get(sandbox.id)
    started = time.monotonic()
    result = again.process.exec("cat /work/live/blob.bin | wc -c")
    print(f"\nwake and first command: {time.monotonic() - started:.1f} s")

    assert result.stdout.strip() == str(5 * 1024 * 1024)


def test_live_preview_is_refused(provider, sandbox):
    with pytest.raises(SandboxProviderConfigurationError, match="no public ingress"):
        provider.create_preview_url(sandbox, 8000, expires_in_seconds=600)


def test_live_wrong_key_fails_with_a_provider_error(settings):
    settings.BOXD_API_KEY = "bxd_" + "0" * 40
    wrong = BoxdSandboxRuntimeProvider()

    with pytest.raises(SandboxProviderError) as raised:
        wrong.create(_spec(), timeout=60)

    assert raised.value.status_code in {401, 403}


def _gone(provider, sandbox_id, *, seconds=60):
    deadline = time.monotonic() + seconds
    while True:
        try:
            provider.get(sandbox_id)
        except SandboxNotFoundError:
            return True
        assert time.monotonic() < deadline, f"{sandbox_id} is still there"
        time.sleep(2)


def test_live_delete_then_get_is_not_found(provider, sandbox):
    assert provider.delete(sandbox, timeout=60, wait=True) is True

    assert _gone(provider, sandbox.id)


@pytest.mark.django_db
@pytest.mark.live_llm
def test_live_scan_finds_the_agent_in_a_public_repository(
    organization,
    workspace,
    storage,  # noqa: F811
    monkeypatch,
):
    head = subprocess.run(
        ["git", "ls-remote", f"https://github.com/{SCANNED}", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[0]
    created = []
    create = BoxdSandboxRuntimeProvider.create

    def recorded(self, spec, *, timeout):
        sandbox = create(self, spec, timeout=timeout)
        created.append(sandbox.id)
        print(f"\nscan sandbox {sandbox.id} ({sandbox.machine.name})")
        return sandbox

    monkeypatch.setattr(BoxdSandboxRuntimeProvider, "create", recorded)
    scan = AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        source={
            "kind": "github",
            "repository": SCANNED,
            "ref": "main",
            "commit_sha": head,
            "visibility": "public",
        },
        status=AgentScan.Status.PENDING,
    )

    started = time.monotonic()
    scan_source(scan.id)
    print(f"\nscan took {time.monotonic() - started:.0f} s")

    scan.refresh_from_db()
    assert scan.status == AgentScan.Status.FOUND, (scan.status, scan.failure)
    print(f"agents found: {[agent.get('name') for agent in scan.report['agents']]}")
    assert scan.report["agents"]
    (sandbox_id,) = created
    assert _gone(BoxdSandboxRuntimeProvider(), sandbox_id)
