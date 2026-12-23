"""Unit tests for the E2E reading route fixture, route-log capture, and reading-route worker helpers."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache

REPO_ROOT = Path(__file__).resolve().parents[3]
E2E_READING_ROUTE_PATH = (
    REPO_ROOT / "e2e" / "stack" / "backend" / "e2e_reading_route.py"
)
READING_ROUTE_WORKER_PATH = REPO_ROOT / "e2e" / "stack" / "reading-route" / "worker.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_override_and_log_capture_helpers_scope_by_org_and_scan():
    mod = _load_module("e2e_reading_route_test_mod", E2E_READING_ROUTE_PATH)
    cache.clear()
    org_a = "11111111-1111-4111-8111-111111111111"
    org_b = "22222222-2222-4222-8222-222222222222"

    mod._capture_launch_log(
        "agent_reading_model_route_selected",
        {
            "route": "direct",
            "sandbox_id": "sbx-1",
            "organization_id": org_a,
            "run_id": "abcd1234-scan-1",
            "reading": "scan",
        },
    )
    mod._capture_launch_log(
        "unrelated_event", {"sandbox_id": "sbx-1", "organization_id": org_a}
    )

    mod._capture_backend_route_log(
        "reading_model_used_backend_route",
        {
            "detail": "used the backend route",
            "label": "futureagi.agent_scan=scan-1,futureagi.reading=scan",
            "organization_id": org_a,
            "model": "gpt-4o",
            "endpoint": "messages",
        },
    )
    mod._capture_backend_route_log(
        "reading_model_used_backend_route",
        {
            "detail": "used the backend route",
            "label": "futureagi.agent_scan=scan-2,futureagi.reading=scan",
            "organization_id": org_b,
            "model": "gpt-4o",
            "endpoint": "messages",
        },
    )

    assert mod._read_records(mod._launch_logs_key(org_a, "sbx-1")) == [
        {
            "event": "agent_reading_model_route_selected",
            "route": "direct",
            "reason": "",
            "sandbox_id": "sbx-1",
            "organization_id": org_a,
            "run_id": "abcd1234-scan-1",
            "reading": "scan",
        }
    ]
    assert mod._read_records(mod._launch_logs_key(org_b, "sbx-1")) == []
    a_logs = mod._read_records(mod._backend_logs_key(org_a))
    b_logs = mod._read_records(mod._backend_logs_key(org_b))
    assert len(a_logs) == 1 and a_logs[0]["detail"] == "used the backend route"
    assert len(b_logs) == 1 and b_logs[0]["organization_id"] == org_b


def test_logs_view_isolates_launch_logs_across_organizations():
    mod = _load_module("e2e_reading_route_cross_org_mod", E2E_READING_ROUTE_PATH)
    cache.clear()
    org_a = "11111111-1111-4111-8111-111111111111"
    org_b = "22222222-2222-4222-8222-222222222222"

    token = mod._current_launch_org.set(org_a)
    try:
        mod._capture_launch_log(
            "agent_reading_model_route_selected",
            {
                "route": "direct",
                "sandbox_id": "sbx-shared-id",
                "run_id": "run-a",
                "reading": "scan",
            },
        )
    finally:
        mod._current_launch_org.reset(token)

    view = mod.E2EReadingRouteLogsView()
    req_a = SimpleNamespace(
        organization=SimpleNamespace(id=org_a),
        query_params={"sandbox_id": "sbx-shared-id"},
    )
    req_b = SimpleNamespace(
        organization=SimpleNamespace(id=org_b),
        query_params={"sandbox_id": "sbx-shared-id"},
    )
    resp_a = view.get(req_a)
    resp_b = view.get(req_b)
    assert len(resp_a.data["launchLogs"]) == 1
    assert resp_a.data["launchLogs"][0]["organization_id"] == org_a
    assert resp_b.data["launchLogs"] == []


@pytest.mark.django_db
def test_hooks_route_platform_org_and_disable_direct_key_per_customer_org(monkeypatch):
    from simulate.services import agent_reading_sandbox, sandbox_ephemeral_key
    from simulate.views import reading_model

    mod = _load_module("e2e_reading_route_hooks_mod", E2E_READING_ROUTE_PATH)
    cache.clear()
    seen_resolved: list[str | None] = []

    def _fake_resolve():
        return "default-platform-org"

    def _fake_issue(*args, **kwargs):
        seen_resolved.append(sandbox_ephemeral_key._resolve_platform_org_id())
        return None

    monkeypatch.setattr(
        sandbox_ephemeral_key, "_resolve_platform_org_id", _fake_resolve
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key, "issue_platform_sandbox_key", _fake_issue
    )
    monkeypatch.setattr(
        agent_reading_sandbox, "issue_platform_sandbox_key", _fake_issue
    )
    monkeypatch.setattr(
        agent_reading_sandbox, "_sandbox", agent_reading_sandbox._sandbox
    )
    monkeypatch.setattr(agent_reading_sandbox, "logger", agent_reading_sandbox.logger)
    monkeypatch.setattr(reading_model, "logger", reading_model.logger)
    monkeypatch.setattr(
        reading_model.AgentReadingModelView,
        "post",
        reading_model.AgentReadingModelView.post,
    )

    mod.install_e2e_reading_route_hooks()
    # Idempotent: calling twice does not double-wrap.
    mod.install_e2e_reading_route_hooks()

    org_plain = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    org_bound = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    org_disabled = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    platform_org = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"

    cache.set(
        mod._override_cache_key(org_bound),
        {"platform_org_id": platform_org, "disable_direct_key": False},
        60,
    )
    cache.set(
        mod._override_cache_key(org_disabled),
        {"platform_org_id": platform_org, "disable_direct_key": True},
        60,
    )

    agent_reading_sandbox.issue_platform_sandbox_key(
        run_id="r1", models=["gpt-4o"], customer_organization_id=org_plain
    )
    agent_reading_sandbox.issue_platform_sandbox_key(
        run_id="r2", models=["gpt-4o"], customer_organization_id=org_bound
    )
    agent_reading_sandbox.issue_platform_sandbox_key(
        run_id="r3", models=["gpt-4o"], customer_organization_id=org_disabled
    )
    assert seen_resolved == ["default-platform-org", platform_org, None]


@pytest.mark.django_db(transaction=True)
async def test_wrapped_reading_model_view_records_backend_calls(monkeypatch):
    from django.http import HttpResponse

    from simulate.services import agent_reading_sandbox, sandbox_ephemeral_key
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.views import reading_model

    mod = _load_module("e2e_reading_route_view_mod", E2E_READING_ROUTE_PATH)
    await sync_to_async(cache.clear)()

    async def _fake_post(self, request, endpoint: str):
        if endpoint == "denied":
            raise HostedHarnessError(
                "reading_model_not_allowed", "denied", status_code=403
            )
        return HttpResponse(b'{"ok":true}', status=200)

    monkeypatch.setattr(agent_reading_sandbox, "logger", agent_reading_sandbox.logger)
    monkeypatch.setattr(reading_model, "logger", reading_model.logger)
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_resolve_platform_org_id",
        sandbox_ephemeral_key._resolve_platform_org_id,
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "issue_platform_sandbox_key",
        sandbox_ephemeral_key.issue_platform_sandbox_key,
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "issue_platform_sandbox_key",
        agent_reading_sandbox.issue_platform_sandbox_key,
    )
    monkeypatch.setattr(
        agent_reading_sandbox, "_sandbox", agent_reading_sandbox._sandbox
    )
    monkeypatch.setattr(reading_model.AgentReadingModelView, "post", _fake_post)

    mod.install_e2e_reading_route_hooks()

    org_id = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    grant = SimpleNamespace(
        organization_id=org_id,
        label="futureagi.agent_scan=scan-99,futureagi.reading=scan",
    )
    req = SimpleNamespace(auth=grant)
    view = reading_model.AgentReadingModelView()

    resp = await view.post(req, "messages")
    assert resp.status_code == 200
    with pytest.raises(HostedHarnessError):
        await view.post(req, "denied")

    recorded = await sync_to_async(mod._read_records)(mod._backend_calls_key(org_id))
    assert recorded == [
        {
            "label": "futureagi.agent_scan=scan-99,futureagi.reading=scan",
            "organization_id": org_id,
            "endpoint": "messages",
            "status": 200,
            "error": "",
        },
        {
            "label": "futureagi.agent_scan=scan-99,futureagi.reading=scan",
            "organization_id": org_id,
            "endpoint": "denied",
            "status": 403,
            "error": "reading_model_not_allowed",
        },
    ]


@pytest.mark.django_db(transaction=True)
async def test_wrapped_reading_model_view_never_masks_response_or_error_on_cache_failure(
    monkeypatch,
):
    from django.http import HttpResponse

    from simulate.services import agent_reading_sandbox, sandbox_ephemeral_key
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.views import reading_model

    mod = _load_module("e2e_reading_route_cache_fail_mod", E2E_READING_ROUTE_PATH)

    async def _fake_post(self, request, endpoint: str):
        if endpoint == "denied":
            raise HostedHarnessError(
                "reading_model_not_allowed", "denied", status_code=403
            )
        return HttpResponse(b'{"ok":true}', status=200)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("cache unavailable")

    monkeypatch.setattr(agent_reading_sandbox, "logger", agent_reading_sandbox.logger)
    monkeypatch.setattr(reading_model, "logger", reading_model.logger)
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_resolve_platform_org_id",
        sandbox_ephemeral_key._resolve_platform_org_id,
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "issue_platform_sandbox_key",
        sandbox_ephemeral_key.issue_platform_sandbox_key,
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "issue_platform_sandbox_key",
        agent_reading_sandbox.issue_platform_sandbox_key,
    )
    monkeypatch.setattr(
        agent_reading_sandbox, "_sandbox", agent_reading_sandbox._sandbox
    )
    monkeypatch.setattr(reading_model.AgentReadingModelView, "post", _fake_post)
    monkeypatch.setattr(mod, "_redis_client_and_key", lambda _key: None)
    monkeypatch.setattr(mod.cache, "get", _boom)
    monkeypatch.setattr(mod.cache, "set", _boom)

    mod.install_e2e_reading_route_hooks()

    org_id = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    grant = SimpleNamespace(organization_id=org_id, label="scan-1")
    req = SimpleNamespace(auth=grant)
    view = reading_model.AgentReadingModelView()

    resp = await view.post(req, "messages")
    assert resp.status_code == 200
    with pytest.raises(HostedHarnessError) as exc_info:
        await view.post(req, "denied")
    assert exc_info.value.code == "reading_model_not_allowed"


@pytest.mark.django_db
def test_wrapped_sandbox_scopes_launch_logs_by_organization_id(monkeypatch):
    from simulate.services import agent_reading_sandbox, sandbox_ephemeral_key
    from simulate.views import reading_model

    mod = _load_module("e2e_reading_route_sandbox_org_mod", E2E_READING_ROUTE_PATH)
    cache.clear()

    @contextmanager
    def _fake_sandbox(*args, organization_id=None, **kwargs):
        agent_reading_sandbox.logger.info(
            "agent_reading_model_route_selected",
            route="direct",
            sandbox_id="sbx-wrapped",
            run_id="run-wrapped",
            reading="scan",
        )
        yield SimpleNamespace(sandbox_id="sbx-wrapped")

    monkeypatch.setattr(agent_reading_sandbox, "_sandbox", _fake_sandbox)
    monkeypatch.setattr(agent_reading_sandbox, "logger", agent_reading_sandbox.logger)
    monkeypatch.setattr(reading_model, "logger", reading_model.logger)
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_resolve_platform_org_id",
        sandbox_ephemeral_key._resolve_platform_org_id,
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "issue_platform_sandbox_key",
        sandbox_ephemeral_key.issue_platform_sandbox_key,
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "issue_platform_sandbox_key",
        agent_reading_sandbox.issue_platform_sandbox_key,
    )
    monkeypatch.setattr(
        reading_model.AgentReadingModelView,
        "post",
        reading_model.AgentReadingModelView.post,
    )

    mod.install_e2e_reading_route_hooks()

    org_a = "12121212-1212-4121-8121-121212121212"
    org_b = "34343434-3434-4343-8343-343434343434"
    with agent_reading_sandbox._sandbox(organization_id=org_a):
        pass

    assert len(mod._read_records(mod._launch_logs_key(org_a, "sbx-wrapped"))) == 1
    assert mod._read_records(mod._launch_logs_key(org_b, "sbx-wrapped")) == []


def test_parse_command_exports_handles_daytona_space_separated_exports():
    worker = _load_module("reading_route_worker_test", READING_ROUTE_WORKER_PATH)
    cmd = (
        "export AGENTCC_API_KEY='fagi_ep_rd_abc=123' "
        "AGENTCC_BASE_URL='https://platform.e2e.invalid/simulate/api/agent-reading-model' "
        "ALK_CLAUDE_GATEWAY_API_KEY='fagi_ep_rd_abc=123' "
        "ALK_CLAUDE_GATEWAY_URL='https://platform.e2e.invalid/simulate/api/agent-reading-model' "
        "&& python -m fi.alk.harness.hosted_authoring_entrypoint"
    )
    parsed = worker.parse_command_exports(cmd)
    assert parsed == {
        "AGENTCC_API_KEY": "fagi_ep_rd_abc=123",
        "AGENTCC_BASE_URL": "https://platform.e2e.invalid/simulate/api/agent-reading-model",
        "ALK_CLAUDE_GATEWAY_API_KEY": "fagi_ep_rd_abc=123",
        "ALK_CLAUDE_GATEWAY_URL": "https://platform.e2e.invalid/simulate/api/agent-reading-model",
    }


def test_swap_origin_preserves_backend_model_route_path():
    worker = _load_module("reading_route_worker_swap", READING_ROUTE_WORKER_PATH)
    assert (
        worker.swap_origin(
            "https://platform.e2e.invalid/simulate/api/agent-reading-model",
            "http://backend",
        )
        == "http://backend/simulate/api/agent-reading-model"
    )
    assert (
        worker.swap_origin(
            "https://platform.e2e.invalid/simulate/api/agent-reading-model",
            "http://127.0.0.1:8100",
        )
        == "http://127.0.0.1:8100/simulate/api/agent-reading-model"
    )


def test_allocate_closed_loopback_url_refuses_connection():
    worker = _load_module("reading_route_worker_dead", READING_ROUTE_WORKER_PATH)
    url = worker.allocate_closed_loopback_url()
    parsed = urlsplit(url)
    assert parsed.scheme == "http"
    assert parsed.hostname in {"127.0.0.1", "127.0.0.2"}
    assert parsed.port is not None and parsed.port > 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        assert sock.connect_ex((parsed.hostname, parsed.port)) != 0


def test_stalled_loopback_listener_accepts_and_stalls_without_bytes():
    worker = _load_module("reading_route_worker_stall", READING_ROUTE_WORKER_PATH)
    listener = worker._StalledLoopbackListener()
    try:
        parsed = urlsplit(listener.url)
        assert parsed.scheme == "https"
        assert parsed.hostname in {"127.0.0.1", "127.0.0.2"}
        assert parsed.port is not None and parsed.port > 0
        with socket.create_connection(
            (parsed.hostname, parsed.port), timeout=1.0
        ) as sock:
            sock.settimeout(0.2)
            with pytest.raises(TimeoutError):
                sock.recv(1)
    finally:
        listener.close()


def test_loopback_helpers_fall_back_to_127_0_0_1_on_eaddrnotavail(monkeypatch):
    worker = _load_module("reading_route_worker_fallback", READING_ROUTE_WORKER_PATH)
    real_socket = socket.socket

    class _No127002Socket(real_socket):
        def bind(self, address):
            if isinstance(address, tuple) and address[0] == "127.0.0.2":
                raise OSError(errno.EADDRNOTAVAIL, "cannot assign 127.0.0.2")
            return super().bind(address)

    monkeypatch.setattr(worker.socket, "socket", _No127002Socket)

    dead_parsed = urlsplit(worker.allocate_closed_loopback_url())
    assert dead_parsed.scheme == "http"
    assert dead_parsed.hostname == "127.0.0.1"
    assert dead_parsed.port is not None and dead_parsed.port > 0

    listener = worker._StalledLoopbackListener()
    try:
        stall_parsed = urlsplit(listener.url)
        assert stall_parsed.scheme == "https"
        assert stall_parsed.hostname == "127.0.0.1"
        assert stall_parsed.port is not None and stall_parsed.port > 0
        with real_socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.settimeout(0.2)
            client.connect(("127.0.0.1", stall_parsed.port))
            with pytest.raises(TimeoutError):
                client.recv(1)
    finally:
        listener.close()


def test_serialize_json_body_pads_with_valid_json_whitespace_without_mutating_input():
    worker = _load_module("reading_route_worker_pad", READING_ROUTE_WORKER_PATH)
    body = {
        "model": "gpt-4o",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "keep-this-prompt"}],
    }
    wire = worker._serialize_json_body(body, 65_536)
    assert len(wire) == 65_536
    assert json.loads(wire) == body
    assert worker._serialize_json_body(body, 0) == json.dumps(
        body, separators=(",", ":")
    ).encode("utf-8")
    assert body == {
        "model": "gpt-4o",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "keep-this-prompt"}],
    }


def test_settings_e2e_django_setup_succeeds_without_fake_guest_driver(tmp_path: Path):
    overlay = tmp_path / "overlay"
    (overlay / "tfc" / "settings").mkdir(parents=True)
    (overlay / "simulate" / "views").mkdir(parents=True)
    extend_init = (
        "from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)\n"
    )
    (overlay / "tfc" / "__init__.py").write_text(extend_init, encoding="utf-8")
    (overlay / "tfc" / "settings" / "__init__.py").write_text(
        extend_init, encoding="utf-8"
    )
    (overlay / "simulate" / "__init__.py").write_text(extend_init, encoding="utf-8")
    real_views_init = (
        REPO_ROOT / "futureagi" / "simulate" / "views" / "__init__.py"
    ).read_text(encoding="utf-8")
    (overlay / "simulate" / "views" / "__init__.py").write_text(
        extend_init + real_views_init, encoding="utf-8"
    )
    shutil.copy2(
        REPO_ROOT / "e2e" / "stack" / "backend" / "settings_e2e.py",
        overlay / "tfc" / "settings" / "e2e.py",
    )
    shutil.copy2(
        REPO_ROOT / "e2e" / "stack" / "backend" / "e2e_reading_route.py",
        overlay / "simulate" / "views" / "e2e_reading_route.py",
    )

    env = dict(os.environ)
    env.pop("HARNESS_GUEST_DRIVER", None)
    env["DJANGO_SETTINGS_MODULE"] = "tfc.settings.e2e"
    env["PYTHONPATH"] = f"{overlay}{os.pathsep}{REPO_ROOT / 'futureagi'}"

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import django; django.setup(); "
                "from django.apps import apps; "
                "import simulate.temporal.client as tc; "
                "import simulate.views.e2e_reading_route as err; "
                "assert apps.get_app_config('e2e_backend_hooks') is not None; "
                "assert getattr(tc, '_e2e_fake_guest_routing_installed', False) is True; "
                "assert err._hooks_installed is True"
            ),
        ],
        cwd=str(overlay),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


def test_release_image_absence_check_runs_without_django_settings_and_detects_module(
    tmp_path: Path,
):
    check_snippet = (
        "import os; from importlib.util import find_spec; "
        'root = os.path.dirname(os.path.dirname(find_spec("tfc").origin)); '
        'target = os.path.join(root, "simulate", "views", "e2e_reading_route"); '
        'assert find_spec("e2e_attachment_storage") is None '
        'and find_spec("tfc.settings.e2e") is None '
        'and not os.path.exists(target + ".py") '
        "and not os.path.exists(target)"
    )

    clean_env = dict(os.environ)
    clean_env.pop("DJANGO_SETTINGS_MODULE", None)
    clean_env["PYTHONPATH"] = str(REPO_ROOT / "futureagi")
    absent = subprocess.run(
        [sys.executable, "-c", check_snippet],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert absent.returncode == 0, (
        f"clean checkout check failed:\nstdout:\n{absent.stdout}\nstderr:\n{absent.stderr}"
    )

    fake_root = tmp_path / "release_root"
    (fake_root / "tfc" / "settings").mkdir(parents=True)
    (fake_root / "tfc" / "__init__.py").write_text("", encoding="utf-8")
    (fake_root / "tfc" / "settings" / "__init__.py").write_text("", encoding="utf-8")
    (fake_root / "simulate" / "views").mkdir(parents=True)
    (fake_root / "simulate" / "views" / "e2e_reading_route.py").write_text(
        "# dummy\n", encoding="utf-8"
    )
    present_env = dict(clean_env)
    present_env["PYTHONPATH"] = str(fake_root)
    present = subprocess.run(
        [sys.executable, "-c", check_snippet],
        cwd=str(fake_root),
        env=present_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert present.returncode != 0
    assert "AssertionError" in present.stderr

    ci_text = (REPO_ROOT / ".github" / "workflows" / "e2e-ci.yml").read_text(
        encoding="utf-8"
    )
    assert 'find_spec("simulate.views.e2e_reading_route")' not in ci_text
    assert 'os.path.join(root, "simulate", "views", "e2e_reading_route")' in ci_text


def test_reading_route_server_session_times_out_and_kills_hung_worker(tmp_path: Path):
    server_mod = _load_module(
        "reading_route_server_timeout_mod",
        REPO_ROOT / "e2e" / "stack" / "reading-route" / "server.py",
    )
    hung_worker = tmp_path / "hung_worker.py"
    hung_worker.write_text(
        "import sys, time\nsys.stdin.readline()\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="timed out"):
        server_mod._Session(
            "sbx-hung",
            {"op": "init"},
            worker_path=str(hung_worker),
            exchange_timeout=0.25,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 3.0


def test_reading_route_server_session_drains_heavy_stderr_without_deadlock(
    tmp_path: Path,
):
    server_mod = _load_module(
        "reading_route_server_stderr_mod",
        REPO_ROOT / "e2e" / "stack" / "reading-route" / "server.py",
    )
    noisy_worker = tmp_path / "noisy_worker.py"
    noisy_worker.write_text(
        "import json, sys\n"
        "line = sys.stdin.readline()\n"
        "for i in range(4096):\n"
        "    sys.stderr.write(f'noise-{i:04d}-' + ('x' * 64) + '\\n')\n"
        "sys.stderr.flush()\n"
        "sys.stdout.write(json.dumps({'ready': True}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    if req.get('op') == 'close':\n"
        "        break\n"
        "    sys.stdout.write(json.dumps({'ok': True}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    session = server_mod._Session(
        "sbx-noisy",
        {"op": "init"},
        worker_path=str(noisy_worker),
        exchange_timeout=5.0,
    )
    try:
        assert session.metadata == {"ready": True}
        assert session.status() == {"ok": True}
    finally:
        session.close()
