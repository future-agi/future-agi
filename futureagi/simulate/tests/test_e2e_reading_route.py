"""Unit tests for the E2E reading route fixture, route-log capture, and reading-route worker helpers."""

from __future__ import annotations

import importlib.util
import json
import socket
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
    assert parsed.hostname == "127.0.0.2"
    assert parsed.port is not None and parsed.port > 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        assert sock.connect_ex(("127.0.0.2", parsed.port)) != 0


def test_stalled_loopback_listener_accepts_and_stalls_without_bytes():
    worker = _load_module("reading_route_worker_stall", READING_ROUTE_WORKER_PATH)
    listener = worker._StalledLoopbackListener()
    try:
        parsed = urlsplit(listener.url)
        assert parsed.scheme == "https"
        assert parsed.hostname == "127.0.0.2"
        assert parsed.port is not None and parsed.port > 0
        with socket.create_connection(("127.0.0.2", parsed.port), timeout=1.0) as sock:
            sock.settimeout(0.2)
            with pytest.raises(TimeoutError):
                sock.recv(1)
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
