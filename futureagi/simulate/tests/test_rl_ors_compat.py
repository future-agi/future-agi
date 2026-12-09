"""Targeted tests for Open Reward Standard (ORS) and TRL OpenRewardSpec(url) compatibility."""

from __future__ import annotations

import json

import pytest
from rest_framework.test import APIClient

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
)
from simulate.models.harness_versioning import HarnessEnvironmentVersion
from simulate.services import rl_sessions
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.tests.test_harness_locked_versions import _environment, _scenarios, _suite
from simulate.tests.test_rl_front_door import (
    BASE,
    ENV,
    _call,
    _content,
    _events,
    _key,
    _open,
    published_lock,
)
from simulate.tests.test_rl_front_door import provider as _front_door_provider
from tfc.middleware.workspace_context import clear_workspace_context

provider = _front_door_provider

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture
def ors_lock(user, workspace, storage, monkeypatch):
    lock = published_lock(user, workspace, storage, monkeypatch)
    HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=lock.environment_version.hash
    ).update(
        tools=[
            {
                "name": "lookup_order",
                "description": "Look up an order",
                "arguments": [
                    {
                        "name": "order_id",
                        "type": "string",
                        "description": "Order ID",
                        "required": True,
                    }
                ],
            }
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


def test_tools_discovery_requires_no_session_and_starts_no_sandbox(
    trainer, ors_lock, provider
):
    resp = trainer.get(f"{BASE}/{ENV}/tools")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["tools"] == [
        {
            "name": "lookup_order",
            "description": "Look up an order",
            "input_schema": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order ID"}
                },
                "required": ["order_id"],
            },
        }
    ]
    assert body["terminal_tool"]["name"] == "end_conversation"
    assert body["terminal_tool"]["arg"] is None
    assert provider.server is None  # No sandbox booted for tool discovery.

    openai_resp = trainer.get(f"{BASE}/{ENV}/tools", {"format": "openai"})
    assert openai_resp.status_code == 200
    assert openai_resp.json()["format"] == "openai"
    assert openai_resp.json()["tools"][0]["type"] == "function"

    bad_fmt = trainer.get(f"{BASE}/{ENV}/tools", {"format": "bogus"})
    assert bad_fmt.status_code == 400
    assert bad_fmt.json()["error"] == "unknown_tool_format"


def test_tools_discovery_works_for_built_lock(user, workspace, storage, monkeypatch):
    env = _environment(user, workspace, storage)
    _suite(environment=env, scenarios=_scenarios(20))
    lock_version(
        env,
        environment_version_id=env.environment_version_id,
        suite_version_id=env.suite_version_id,
        user=user,
    )
    lock = HarnessLockedVersion.no_workspace_objects.get(environment=env)
    ev = HarnessEnvironmentVersion.no_workspace_objects.get(
        id=lock.environment_version_id
    )
    ev.documents = {
        **(ev.documents or {}),
        "tools": [
            {
                "name": "refund_order",
                "description": "Issue refund",
                "input_schema": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            }
        ],
    }
    ev.save(update_fields=["documents"])
    monkeypatch.setattr(
        "simulate.services.rl_built.refusal",
        lambda _lock: None,
    )
    key = _key(env.organization, workspace, user)
    client = _client_with_headers(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
    env_name = rl_sessions.served_name(lock)
    resp = client.get(f"{BASE}/{env_name}/tools")
    assert resp.status_code == 200
    assert [t["name"] for t in resp.json()["tools"]] == ["refund_order"]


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
    trainer, ors_lock, provider
):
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


def test_create_with_ors_wait_polls_until_ready(
    trainer, ors_lock, provider, monkeypatch
):
    # Simulate async boot: _start_boot leaves session STARTING, then the first
    # wait_for_boot poll completes boot on the same DB connection.
    pending = []
    monkeypatch.setattr(rl_sessions, "_start_boot", pending.append)

    def complete_boot(_seconds):
        if pending:
            rl_sessions.boot(pending.pop(0))

    monkeypatch.setattr(rl_sessions.time, "sleep", complete_boot)

    sid = _open(trainer)
    # Without X-ORS-Wait, returns 503 starting immediately.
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

    # With X-ORS-Wait: 1 on a fresh session, waits and returns 200 {"sid": ...}.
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

    assert _call(trainer, "post", "/delete", sid2).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid2).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid).status_code == 200


def test_open_reward_spec_style_end_to_end_flow_and_ungraded_null(
    trainer, ors_lock, provider
):
    """Simulate TRL OpenRewardSpec(url, env_name=...) end-to-end flow."""
    assert APIClient().get(f"{BASE}/health").status_code == 200
    assert ENV in trainer.get(f"{BASE}/list_environments").json()

    # 1. Pre-session discovery (what OpenRewardSpec does at init)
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

    # 2. Graded rollout
    sid = _open(trainer)
    created = trainer.post(
        f"{BASE}/create",
        data=json.dumps({"env_name": ENV, "task_spec": tasks_slice[0]}),
        content_type="application/json",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_ORS_WAIT="1",
    )
    assert created.status_code == 200
    prompt = _call(trainer, "get", f"/{ENV}/prompt", sid)
    assert prompt.status_code == 200
    step = _call(
        trainer, "post", f"/{ENV}/call", sid, {"name": "lookup_order", "input": {}}
    )
    assert step.status_code == 200
    end = _call(
        trainer, "post", f"/{ENV}/call", sid, {"name": terminal_name, "input": {}}
    )
    end_payload = json.loads(dict(_events(_content(end)))["end"])
    assert end_payload["output"]["finished"] is True
    assert end_payload["output"]["reward"] == 1.0
    assert _call(trainer, "post", "/delete", sid).status_code == 200
    assert _call(trainer, "post", "/delete_session", sid).status_code == 200

    # 3. Ungraded rollout preserves reward: null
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
