"""Targeted tests for Open Reward Standard (ORS) and TRL OpenRewardSpec(url) compatibility."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    RlEvaluation,
    RlSession,
)
from simulate.services import rl_sessions
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.tests.test_harness_locked_versions import _environment, _scenarios, _suite
from simulate.tests.test_rl_front_door import (
    BASE,
    ENV,
    FakeSandbox,
    _call,
    _content,
    _create,
    _events,
    _key,
    _open,
    _Response,
    published_lock,
)
from simulate.tests.test_rl_front_door import provider as _front_door_provider
from tfc.middleware.workspace_context import clear_workspace_context

provider = _front_door_provider

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    cache.clear()


def _install_sandbox_tools(monkeypatch, *, env_name: str, include_speech: bool = True):
    """Patch FakeSandbox.handle to serve ALK-style `/{env}/tools` (with speech_tool
    and without unexecuted hollow writes, matching `ors_adapter.tools_response`)."""
    ors_tools = [
        {
            "name": "orders.get",
            "description": "Look up an order",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        }
    ]
    if include_speech:
        ors_tools.append(
            {
                "name": "say",
                "description": "Speak to the customer.",
                "input_schema": {
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                },
            }
        )
    terminal = {"name": "end_conversation", "arg": None, "description": "End"}

    def _tools_body(fmt: str):
        if fmt == "ors":
            return {"tools": ors_tools, "terminal_tool": terminal}
        if fmt == "openai":
            shaped = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"].replace(".", "_"),
                        "description": t["description"],
                        "parameters": t["input_schema"],
                    },
                }
                for t in ors_tools
            ]
            shaped.append(
                {
                    "type": "function",
                    "function": {
                        "name": terminal["name"],
                        "description": terminal["description"],
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            )
            return {"format": "openai", "tools": shaped, "terminal_tool": terminal}
        if fmt == "mcp":
            shaped = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "inputSchema": t["input_schema"],
                }
                for t in ors_tools
            ]
            shaped.append(
                {
                    "name": terminal["name"],
                    "description": terminal["description"],
                    "inputSchema": {"type": "object", "properties": {}},
                }
            )
            return {"format": "mcp", "tools": shaped, "terminal_tool": terminal}
        if fmt == "anthropic":
            shaped = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": t["input_schema"],
                }
                for t in ors_tools
            ]
            shaped.append(
                {
                    "name": terminal["name"],
                    "description": terminal["description"],
                    "input_schema": {"type": "object", "properties": {}},
                }
            )
            return {"format": "anthropic", "tools": shaped, "terminal_tool": terminal}
        return None

    orig_handle = FakeSandbox.handle

    def handle_with_tools(self, method, url, headers, body):
        path, _, query = url.removeprefix(self.URL + "/").partition("?")
        if method == "GET" and path == f"{env_name}/tools":
            if headers.get("Authorization") != f"Bearer {self.token}":
                return _Response(401, {"detail": "invalid token"})
            fmt = "ors"
            for part in query.split("&"):
                if part.startswith("format="):
                    fmt = part.split("=", 1)[1]
            payload = _tools_body(fmt)
            if payload is None:
                return _Response(400, {"error": "unknown_tool_format"})
            return _Response(200, payload)
        return orig_handle(self, method, url, headers, body)

    monkeypatch.setattr(FakeSandbox, "handle", handle_with_tools)


@pytest.fixture
def ors_lock(user, workspace, storage, monkeypatch):
    lock = published_lock(user, workspace, storage, monkeypatch)
    # Include a hollow/unexecuted write tool in raw release.tools to prove pre-session
    # discovery serves the sandbox's own published listing, not raw tools.json.
    HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=lock.environment_version.hash
    ).update(
        tools=[
            {"name": "hollow_write_not_executed", "description": "Unused"},
            {"name": "orders.get", "description": "Look up an order"},
        ]
    )
    return lock


def _client_with_headers(**headers):
    client = APIClient()
    client.credentials(**headers)
    return client


def test_health_endpoint_is_unauthenticated():
    clear_workspace_context()
    resp = APIClient().get(f"{BASE}/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_pre_session_tools_matches_in_session_and_caches(
    trainer, ors_lock, provider, monkeypatch
):
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)

    # 1. Pre-session discovery (cold cache): fetches sandbox's own ListToolsOutput,
    # caches all formats, and closes its temporary discovery session.
    pre_ors = trainer.get(f"{BASE}/{ENV}/tools")
    assert pre_ors.status_code == 200, pre_ors.content
    pre_body = pre_ors.json()
    tool_names = [t["name"] for t in pre_body["tools"]]
    assert "say" in tool_names  # speech tool included
    assert "hollow_write_not_executed" not in tool_names  # hollow write excluded

    # 2. Second pre-session call hits cache (no new sandbox booted).
    servers_before = len(provider.servers)
    pre_openai = trainer.get(f"{BASE}/{ENV}/tools", {"format": "openai"})
    assert pre_openai.status_code == 200
    assert len(provider.servers) == servers_before
    openai_names = [t["function"]["name"] for t in pre_openai.json()["tools"]]
    assert "orders_get" in openai_names  # sanitized provider alias

    bad_fmt = trainer.get(f"{BASE}/{ENV}/tools", {"format": "bogus"})
    assert bad_fmt.status_code == 400
    assert bad_fmt.json()["error"] == "unknown_tool_format"

    # 3. Parity: in-session GET /{env}/tools returns the exact same payload.
    sid = _open(trainer)
    assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
    in_ors = _call(trainer, "get", f"/{ENV}/tools", sid)
    assert in_ors.status_code == 200
    assert json.loads(_content(in_ors)) == pre_body
    in_openai = trainer.get(
        f"{BASE}/{ENV}/tools", {"format": "openai"}, HTTP_X_SESSION_ID=sid
    )
    assert in_openai.status_code == 200
    assert json.loads(_content(in_openai)) == pre_openai.json()

    assert _call(trainer, "post", "/delete", sid).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid).status_code == 200


def test_pre_session_tools_works_for_built_lock_and_matches_in_session(
    user, workspace, storage, provider, monkeypatch
):
    env = _environment(user, workspace, storage)
    _suite(environment=env, scenarios=_scenarios(20))
    lock_version(
        env,
        environment_version_id=env.environment_version_id,
        suite_version_id=env.suite_version_id,
        user=user,
    )
    lock = HarnessLockedVersion.no_workspace_objects.get(environment=env)
    env_name = rl_sessions.served_name(lock)

    monkeypatch.setattr("simulate.services.rl_built.refusal", lambda _lock: None)
    monkeypatch.setattr(
        "simulate.services.rl_built.staged_archives",
        lambda _lock: [("authoring", b"a"), ("source", b"s")],
    )
    monkeypatch.setattr("simulate.services.rl_built.serve_secrets", lambda _lock: {})
    _install_sandbox_tools(monkeypatch, env_name=env_name, include_speech=True)

    key = _key(env.organization, workspace, user)
    client = _client_with_headers(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

    pre = client.get(f"{BASE}/{env_name}/tools")
    assert pre.status_code == 200, pre.content
    assert [t["name"] for t in pre.json()["tools"]] == ["orders.get", "say"]

    sid = _open(client, env_name)
    assert (
        client.post(
            f"{BASE}/create",
            data=json.dumps({"split": "train", "index": 0}),
            content_type="application/json",
            HTTP_X_SESSION_ID=sid,
            HTTP_X_DEPLOYMENT=env_name,
            HTTP_X_ORS_WAIT="1",
        ).status_code
        == 200
    )
    in_session = _call(client, "get", f"/{env_name}/tools", sid)
    assert in_session.status_code == 200
    assert json.loads(_content(in_session)) == pre.json()
    assert _call(client, "post", "/delete_session", sid).status_code == 200


def test_in_session_tools_serves_open_and_preserves_starting_status(
    trainer, ors_lock, provider, monkeypatch
):
    """Exact `openreward==0.1.170` call order: POST /create_session -> GET /tools with
    X-Session-ID (OPEN) -> POST /create (STARTING keeps 503)."""
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)
    sid = _open(trainer)
    open_resp = trainer.get(
        f"{BASE}/{ENV}/tools", HTTP_X_SESSION_ID=sid, HTTP_X_DEPLOYMENT=ENV
    )
    assert open_resp.status_code == 200, open_resp.content
    assert "say" in [t["name"] for t in open_resp.json()["tools"]]

    sid_starting = _open(trainer)
    monkeypatch.setattr(rl_sessions, "_start_boot", lambda _sid: None)
    starting_create = trainer.post(
        f"{BASE}/create",
        data=json.dumps({"split": "train", "index": 0}),
        content_type="application/json",
        HTTP_X_SESSION_ID=sid_starting,
        HTTP_X_DEPLOYMENT=ENV,
    )
    assert starting_create.status_code == 503

    starting_tools = trainer.get(
        f"{BASE}/{ENV}/tools", HTTP_X_SESSION_ID=sid_starting, HTTP_X_DEPLOYMENT=ENV
    )
    assert starting_tools.status_code == 503
    assert starting_tools["X-Backend-State"] == "starting"
    assert _call(trainer, "post", "/delete_session", sid).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid_starting).status_code == 200


def test_num_tasks_task_and_task_range_enforce_train_split(trainer, ors_lock, provider):
    expected_train = rl_sessions.Playable.of(ors_lock).train_tasks()

    r_num = trainer.get(f"{BASE}/{ENV}/num_tasks")
    assert r_num.status_code == 200
    assert r_num.json() == {"num_tasks": len(expected_train), "env_name": ENV}

    r_num_test = trainer.get(f"{BASE}/{ENV}/num_tasks", {"split": "test"})
    assert r_num_test.status_code == 403
    assert r_num_test.json()["error"] == "test_split_refused"

    r_task = trainer.post(
        f"{BASE}/{ENV}/task",
        data=json.dumps({"split": "train", "index": 0}),
        content_type="application/json",
    )
    assert r_task.status_code == 200
    assert r_task.json() == {"task": expected_train[0], "env_name": ENV}

    r_bad_idx = trainer.post(
        f"{BASE}/{ENV}/task",
        data=json.dumps({"split": "train", "index": 9999}),
        content_type="application/json",
    )
    assert r_bad_idx.status_code == 400
    assert r_bad_idx.json()["error"] == "invalid_index"

    r_range = trainer.post(
        f"{BASE}/{ENV}/task_range",
        data=json.dumps({"split": "train", "start": 1, "stop": 4}),
        content_type="application/json",
    )
    assert r_range.status_code == 200
    assert r_range.json() == {"tasks": expected_train[1:4], "env_name": ENV}

    r_range_test = trainer.post(
        f"{BASE}/{ENV}/task_range",
        data=json.dumps({"split": "test", "start": 0, "stop": 2}),
        content_type="application/json",
    )
    assert r_range_test.status_code == 403
    assert provider.server is None


def test_bare_path_resolves_sole_environment_without_x_deployment(
    trainer, ors_lock, provider, monkeypatch
):
    _install_sandbox_tools(monkeypatch, env_name=ENV)
    assert trainer.get(f"{BASE}/tools").status_code == 200
    assert trainer.get(f"{BASE}/splits").status_code == 200
    assert trainer.get(f"{BASE}/num_tasks").status_code == 200


def test_bearer_api_key_pair_authenticates_while_plain_bearer_is_rejected(
    user, workspace, ors_lock
):
    key = _key(ors_lock.environment.organization, workspace, user)
    pair = f"{key.api_key}:{key.secret_key}"
    bearer_client = _client_with_headers(HTTP_AUTHORIZATION=f"Bearer {pair}")
    assert bearer_client.get(f"{BASE}/list_environments").status_code == 200

    plain_bearer = _client_with_headers(HTTP_AUTHORIZATION="Bearer not-a-pair-jwt")
    assert plain_bearer.get(f"{BASE}/list_environments").status_code == 401


def test_create_with_ors_wait_polls_until_ready_and_caps_at_120s(
    trainer, ors_lock, provider, monkeypatch
):
    pending = []
    monkeypatch.setattr(rl_sessions, "_start_boot", pending.append)

    def complete_boot(_seconds):
        if pending:
            rl_sessions.boot(pending.pop(0))

    monkeypatch.setattr(rl_sessions.time, "sleep", complete_boot)

    sid = _open(trainer)
    no_wait = trainer.post(
        f"{BASE}/create",
        data=json.dumps({"split": "train", "index": 0}),
        content_type="application/json",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_DEPLOYMENT=ENV,
    )
    assert no_wait.status_code == 503
    assert no_wait["X-Backend-State"] == "starting"
    pending.clear()

    sid2 = _open(trainer)
    waited = trainer.post(
        f"{BASE}/create",
        data=json.dumps({"split": "train", "index": 0}),
        content_type="application/json",
        HTTP_X_SESSION_ID=sid2,
        HTTP_X_DEPLOYMENT=ENV,
        HTTP_X_ORS_WAIT="1",
    )
    assert waited.status_code == 200, waited.content
    assert waited.json() == {"sid": sid2}

    # Verify wait timeout is capped at 120s even when ?wait=999 or X-ORS-Wait: 999.
    seen_timeouts = []
    orig_wait = rl_sessions.wait_for_boot

    def spy_wait(session, *, timeout=90.0, poll_interval=1.0):
        seen_timeouts.append(timeout)
        return orig_wait(session, timeout=timeout, poll_interval=poll_interval)

    monkeypatch.setattr(rl_sessions, "wait_for_boot", spy_wait)
    sid3 = _open(trainer)
    capped = trainer.post(
        f"{BASE}/create?wait=999",
        data=json.dumps({"split": "train", "index": 0}),
        content_type="application/json",
        HTTP_X_SESSION_ID=sid3,
        HTTP_X_DEPLOYMENT=ENV,
    )
    assert capped.status_code == 200
    assert seen_timeouts == [120.0]

    for s in (sid2, sid3):
        assert _call(trainer, "post", "/delete", s).status_code == 200
        assert _call(trainer, "post", "/delete_session", s).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid).status_code == 200


def test_open_reward_spec_style_end_to_end_flow_and_ungraded_null(
    trainer, ors_lock, provider, monkeypatch
):
    """Stock ORS / TRL OpenRewardSpec(url, env_name=...) end-to-end flow."""
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)

    assert APIClient().get(f"{BASE}/health").status_code == 200
    assert ENV in trainer.get(f"{BASE}/list_environments").json()

    tools_resp = trainer.get(f"{BASE}/{ENV}/tools")
    assert tools_resp.status_code == 200
    terminal_name = tools_resp.json()["terminal_tool"]["name"]
    num_tasks = trainer.get(f"{BASE}/{ENV}/num_tasks").json()["num_tasks"]
    tasks_slice = trainer.post(
        f"{BASE}/{ENV}/task_range",
        data=json.dumps({"split": "train", "start": 0, "stop": min(2, num_tasks)}),
        content_type="application/json",
    ).json()["tasks"]
    assert len(tasks_slice) == 2

    sid = _open(trainer)
    created = trainer.post(
        f"{BASE}/create",
        data=json.dumps({"env_name": ENV, "task_spec": tasks_slice[0]}),
        content_type="application/json",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_ORS_WAIT="1",
    )
    assert created.status_code == 200
    assert _call(trainer, "get", f"/{ENV}/prompt", sid).status_code == 200
    assert (
        _call(
            trainer, "post", f"/{ENV}/call", sid, {"name": "orders.get", "input": {}}
        ).status_code
        == 200
    )
    end = _call(
        trainer, "post", f"/{ENV}/call", sid, {"name": terminal_name, "input": {}}
    )
    end_payload = json.loads(dict(_events(_content(end)))["end"])
    assert end_payload["output"]["finished"] is True
    assert end_payload["output"]["reward"] == 1.0
    assert _call(trainer, "post", "/delete", sid).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid).status_code == 200

    sid_ungraded = _open(trainer)
    assert (
        trainer.post(
            f"{BASE}/create",
            data=json.dumps({"env_name": ENV, "task_spec": tasks_slice[1]}),
            content_type="application/json",
            HTTP_X_SESSION_ID=sid_ungraded,
            HTTP_X_ORS_WAIT="1",
        ).status_code
        == 200
    )
    provider.server.graded = False
    end_ungraded = _call(
        trainer,
        "post",
        f"/{ENV}/call",
        sid_ungraded,
        {"name": terminal_name, "input": {}},
    )
    ungraded_payload = json.loads(dict(_events(_content(end_ungraded)))["end"])
    assert ungraded_payload["output"]["finished"] is True
    assert ungraded_payload["output"]["reward"] is None
    assert (
        ungraded_payload["output"]["metadata"]["futureagi_grading"]["graded"] is False
    )
    assert _call(trainer, "post", "/delete", sid_ungraded).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid_ungraded).status_code == 200


def test_boot_succeeds_when_cache_fails(trainer, ors_lock, provider, monkeypatch):
    def boom(*_args, **_kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(rl_sessions.cache, "get", boom)
    monkeypatch.setattr(rl_sessions.cache, "set", boom)
    monkeypatch.setattr(rl_sessions.cache, "add", boom)
    monkeypatch.setattr(rl_sessions.cache, "delete", boom)

    sid = _open(trainer)
    assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
    assert _call(trainer, "post", "/delete", sid).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid).status_code == 200


def test_discovery_closes_session_and_caches_negative_on_non_200(
    trainer, ors_lock, provider
):
    # FakeSandbox does not implement GET /{env}/tools by default -> 404.
    before_sessions = RlSession.no_workspace_objects.count()
    r1 = trainer.get(f"{BASE}/{ENV}/tools")
    assert r1.status_code == 502
    assert r1.json()["error"] == "tools_unavailable"
    assert RlSession.no_workspace_objects.count() == before_sessions + 1
    assert (
        RlSession.no_workspace_objects.order_by("-created_at").first().state
        == RlSession.State.CLOSED
    )
    servers_after_first = len(provider.servers)

    # Second call (even with a different format!) hits shared negative cache -> no new sandbox.
    r2 = trainer.get(f"{BASE}/{ENV}/tools", {"format": "openai"})
    assert r2.status_code == 502
    assert len(provider.servers) == servers_after_first


def test_discovery_timeout_returns_503_with_headers_and_negative_caches(
    trainer, ors_lock, provider, monkeypatch
):
    monkeypatch.setattr(rl_sessions, "_start_boot", lambda _sid: None)
    monkeypatch.setattr(rl_sessions, "wait_for_boot", lambda _s, timeout=120.0: None)
    before_servers = len(provider.servers)

    r1 = trainer.get(f"{BASE}/{ENV}/tools")
    assert r1.status_code == 503
    assert r1["X-Backend-State"] == "starting"
    assert r1["Retry-After"] == str(rl_sessions.STARTING_RETRY_SECONDS)

    # Subsequent call within 60s hits timeout negative cache -> 503 with remaining Retry-After, no new sandbox.
    r2 = trainer.get(f"{BASE}/{ENV}/tools", {"format": "openai"})
    assert r2.status_code == 503
    assert r2["X-Backend-State"] == "starting"
    assert 1 <= int(r2["Retry-After"]) <= rl_sessions._TOOLS_NEGATIVE_SECONDS
    assert r2.json()["retry_after"] == int(r2["Retry-After"])
    assert len(provider.servers) == before_servers


def test_cross_pod_flight_key_waits_for_leader_and_uses_cache(ors_lock, monkeypatch):
    playable = rl_sessions.Playable.of(ors_lock)
    flight_key = (
        f"{rl_sessions._TOOLS_FLIGHT_CACHE}{rl_sessions._tools_cache_base(playable)}"
    )
    cache_key = rl_sessions._tools_cache_key(playable, "ors")

    # Simulate another pod already holding the distributed flight key.
    rl_sessions._cache_set(flight_key, "1", 60)
    monkeypatch.setattr(
        rl_sessions,
        "open_session",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not open")),
    )
    monkeypatch.setattr(rl_sessions, "_ready_session_for", lambda _r, _p: None)

    def populate_on_sleep(_sec):
        rl_sessions._cache_set(
            cache_key,
            b'{"tools": [{"name": "say"}], "terminal_tool": {"name": "end_conversation", "arg": null}}',
            60,
        )
        rl_sessions._cache_delete(flight_key)

    monkeypatch.setattr(rl_sessions.time, "sleep", populate_on_sleep)
    status, body, _ct = rl_sessions.discover_tools(None, playable, "ors")
    assert status == 200
    assert json.loads(body)["tools"][0]["name"] == "say"


def test_follower_past_deadline_returns_503_and_preserves_leader_flight_key(
    trainer, ors_lock, provider, monkeypatch
):
    playable = rl_sessions.Playable.of(ors_lock)
    flight_key = (
        f"{rl_sessions._TOOLS_FLIGHT_CACHE}{rl_sessions._tools_cache_base(playable)}"
    )
    rl_sessions._cache_set(flight_key, "1", 120)
    monkeypatch.setattr(rl_sessions, "_DISCOVERY_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(rl_sessions.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        rl_sessions,
        "open_session",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("follower must not boot a second sandbox")
        ),
    )

    resp = trainer.get(f"{BASE}/{ENV}/tools")
    assert resp.status_code == 503
    assert resp["X-Backend-State"] == "starting"
    assert int(resp["Retry-After"]) >= 1
    assert rl_sessions._cache_get(flight_key) == "1"


def test_flight_key_ttl_covers_leader_boot_and_fetches(
    trainer, ors_lock, provider, monkeypatch
):
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)
    recorded_ttls: list[int] = []
    real_add = rl_sessions._cache_add

    def spy_add(key: str, value, timeout: int) -> bool:
        recorded_ttls.append(timeout)
        return real_add(key, value, timeout)

    monkeypatch.setattr(rl_sessions, "_cache_add", spy_add)
    resp = trainer.get(f"{BASE}/{ENV}/tools")
    assert resp.status_code == 200
    worst_case_leader = rl_sessions._DISCOVERY_WAIT_SECONDS + len(
        rl_sessions._TOOL_FORMATS
    ) * sum(rl_sessions._TOOLS_FETCH_TIMEOUT)
    assert recorded_ttls and recorded_ttls[0] >= worst_case_leader


def test_leader_flight_key_vanishes_without_cache_write_waiter_acquires_and_boots(
    ors_lock, provider, monkeypatch
):
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)
    playable = rl_sessions.Playable.of(ors_lock)
    flight_key = (
        f"{rl_sessions._TOOLS_FLIGHT_CACHE}{rl_sessions._tools_cache_base(playable)}"
    )
    rl_sessions._cache_set(flight_key, "1", 60)
    monkeypatch.setattr(rl_sessions, "_ready_session_for", lambda _r, _p: None)

    def vanish_on_sleep(_sec):
        rl_sessions._cache_delete(flight_key)

    monkeypatch.setattr(rl_sessions.time, "sleep", vanish_on_sleep)

    boots: list[str] = []
    real_open = rl_sessions.open_session

    def spy_open(req, p):
        assert rl_sessions._cache_get(flight_key) == "1"
        boots.append("boot")
        return real_open(req, p)

    monkeypatch.setattr(rl_sessions, "open_session", spy_open)

    status, body, _ct = rl_sessions.discover_tools(None, playable, "ors")
    assert status == 200
    assert json.loads(body)["tools"]
    assert len(boots) == 1
    assert rl_sessions._cache_get(flight_key) is None


def test_waiter_returns_cache_when_leader_populates_between_reads(
    ors_lock, monkeypatch
):
    playable = rl_sessions.Playable.of(ors_lock)
    flight_key = (
        f"{rl_sessions._TOOLS_FLIGHT_CACHE}{rl_sessions._tools_cache_base(playable)}"
    )
    cache_key = rl_sessions._tools_cache_key(playable, "ors")
    rl_sessions._cache_set(flight_key, "1", 60)
    monkeypatch.setattr(rl_sessions, "_ready_session_for", lambda _r, _p: None)
    monkeypatch.setattr(
        rl_sessions,
        "open_session",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("must not boot when cache became warm before open_session")
        ),
    )

    real_add = rl_sessions._cache_add

    def add_and_warm(key, value, timeout):
        acquired = real_add(key, value, timeout)
        if acquired:
            rl_sessions._cache_set(
                cache_key,
                b'{"tools": [{"name": "say"}], "terminal_tool": {"name": "end_conversation", "arg": null}}',
                60,
            )
        return acquired

    monkeypatch.setattr(
        rl_sessions.time, "sleep", lambda _s: rl_sessions._cache_delete(flight_key)
    )
    monkeypatch.setattr(rl_sessions, "_cache_add", add_and_warm)

    status, body, _ct = rl_sessions.discover_tools(None, playable, "ors")
    assert status == 200
    assert json.loads(body)["tools"][0]["name"] == "say"
    assert rl_sessions._cache_get(flight_key) is None


def test_concurrent_cold_tools_discovery_boots_single_sandbox(
    ors_lock, provider, monkeypatch
):
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)
    playable = rl_sessions.Playable.of(ors_lock)
    boots = []

    class _FakeSession:
        id = "sess-1"
        provider_ref = "sbx-0"

        def bearer(self):
            return "tok"

    def fake_open(_req, _playable):
        boots.append(1)
        return _FakeSession()

    monkeypatch.setattr(rl_sessions, "open_session", fake_open)
    monkeypatch.setattr(rl_sessions, "ensure_booting", lambda _s: True)
    monkeypatch.setattr(
        rl_sessions,
        "_preview",
        lambda _ref: type(
            "P", (), {"url": "https://8788-sbx.example", "headers": {}}
        )(),
    )
    monkeypatch.setattr(
        rl_sessions,
        "_warm_tools_cache",
        lambda p, n, pv, tok, only=None: (
            rl_sessions._cache_set(
                rl_sessions._tools_cache_key(p, "ors"),
                b'{"tools": [{"name": "say"}], "terminal_tool": {"name": "end_conversation", "arg": null}}',
                60,
            )
            or (
                200,
                b'{"tools": [{"name": "say"}], "terminal_tool": {"name": "end_conversation", "arg": null}}',
                "application/json",
            )
        ),
    )
    closed = []
    monkeypatch.setattr(rl_sessions, "close_session", lambda s: closed.append(s.id))
    monkeypatch.setattr(rl_sessions, "_ready_session_for", lambda _r, _p: None)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _i: rl_sessions.discover_tools(None, playable, "ors"), range(4)
            )
        )

    assert all(status == 200 for status, _, _ in results)
    assert len(boots) == 1
    assert len(closed) == 1


def test_cache_key_includes_lock_version(ors_lock):
    p1 = rl_sessions.Playable.of(ors_lock)
    k1 = rl_sessions._tools_cache_key(p1, "ors")
    ors_lock.environment_version.hash = "sha256:" + "f" * 64
    p2 = rl_sessions.Playable.of(ors_lock)
    k2 = rl_sessions._tools_cache_key(p2, "ors")
    assert k1 != k2


def test_ready_test_evaluation_session_never_reused_by_discovery(
    trainer, ors_lock, provider, user, workspace, monkeypatch
):
    _install_sandbox_tools(monkeypatch, env_name=ENV, include_speech=True)
    evaluation = RlEvaluation.no_workspace_objects.create(
        organization=ors_lock.environment.organization,
        workspace=workspace,
        locked_version=ors_lock,
        checkpoint_id="ckpt-1",
        trials=1,
        test_tasks=6,
    )
    now = timezone.now()
    eval_session = RlSession.no_workspace_objects.create(
        organization=ors_lock.environment.organization,
        workspace=workspace,
        locked_version=ors_lock,
        test_evaluation=evaluation,
        state=RlSession.State.READY,
        provider_ref="sbx-eval",
        sandbox_session_id="eval-sbx-sid",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    eval_preview_hits = []
    orig_preview = rl_sessions._preview

    def spy_preview(ref):
        if ref == "sbx-eval":
            eval_preview_hits.append(ref)
        return orig_preview(ref)

    monkeypatch.setattr(rl_sessions, "_preview", spy_preview)

    resp = trainer.get(f"{BASE}/{ENV}/tools")
    assert resp.status_code == 200
    assert eval_preview_hits == []
    assert (
        eval_session.id
        != RlSession.no_workspace_objects.order_by("-created_at").first().id
    )
