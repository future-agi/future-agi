"""Unit tests for environment-scoped Epoch WebSocket group delivery and access checks."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


def _ensure_futureagi_on_path() -> None:
    repo_futureagi = str(Path(__file__).resolve().parents[2])
    if repo_futureagi not in sys.path:
        sys.path.insert(0, repo_futureagi)


_ensure_futureagi_on_path()


def _install_stubs_if_needed() -> None:
    """Install minimal module stubs only when Django/Channels are not installed."""
    try:
        import channels  # noqa: F401
        import django  # noqa: F401

        return
    except Exception:
        pass

    def _mod(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    if "structlog" not in sys.modules:
        _mod("structlog", get_logger=lambda *a, **kw: MagicMock())
    if "redis" not in sys.modules:
        _mod("redis", from_url=MagicMock())
        _mod("redis.asyncio", from_url=MagicMock())
    if "asgiref" not in sys.modules:
        _mod("asgiref")

        def _async_to_sync(fn):
            def _wrapped(*args, **kwargs):
                res = fn(*args, **kwargs)
                if asyncio.iscoroutine(res):
                    return asyncio.run(res)
                return res

            return _wrapped

        _mod("asgiref.sync", async_to_sync=_async_to_sync)
    if "channels" not in sys.modules:
        _mod("channels")
        _mod("channels.layers", get_channel_layer=MagicMock())

        def _db_sync_to_async(fn):
            async def _wrapped(*args, **kwargs):
                return fn(*args, **kwargs)

            return _wrapped

        _mod("channels.db", database_sync_to_async=_db_sync_to_async)
        _mod("channels.generic")

        class _AsyncJsonWebsocketConsumer:
            def __init__(self, *args, **kwargs):
                pass

        _mod(
            "channels.generic.websocket",
            AsyncJsonWebsocketConsumer=_AsyncJsonWebsocketConsumer,
        )
    if "django" not in sys.modules:
        _mod("django")
        _mod(
            "django.conf",
            settings=SimpleNamespace(REDIS_URL="redis://localhost:6379/0"),
        )
        _mod("django.core")
        _mod("django.core.exceptions", ValidationError=ValueError)
        _mod("django.db", transaction=SimpleNamespace(on_commit=lambda fn, **kw: fn()))
    if "accounts" not in sys.modules:
        _mod("accounts")
        _mod("accounts.authentication", WORKSPACE_WRITE_DENIED="denied")

        class _FakeWorkspace:
            objects = MagicMock()
            no_workspace_objects = MagicMock()
            DoesNotExist = Exception

        _mod("accounts.models", Workspace=_FakeWorkspace)
    if "tfc" not in sys.modules:
        _mod("tfc")
        _mod("tfc.middleware")
        _mod("tfc.middleware.jwt_auth", AUTH_PROTOCOL="futureagi-auth")
    if "sockets.membership" not in sys.modules:
        _mod(
            "sockets.membership",
            TOKEN_REVOKED_CLOSE_CODE=4401,
            MembershipSocketGuard=MagicMock,
            user_socket_group=lambda uid: f"socket_user_{uid}",
        )
        _mod(
            "sockets.no_workspace",
            mark_socket=AsyncMock(),
            refuse_marked_socket=AsyncMock(return_value=False),
        )
        _mod("sockets.saml_guard", SamlSocketGuard=MagicMock)


def _load_modules():
    _install_stubs_if_needed()
    org_scope = importlib.import_module("sockets.org_scope")
    ws_access = importlib.import_module("sockets.workspace_access")
    consumer_mod = importlib.import_module("sockets.simulation_consumer")
    notif_mod = importlib.import_module("simulate.utils.websocket_notifications")
    return org_scope, ws_access, consumer_mod, notif_mod


def test_epoch_updates_environment_group_name_and_channels_length_bound():
    org_scope, _, _, _ = _load_modules()
    org_id = str(uuid.uuid4())
    env_id = str(uuid.uuid4())

    group = org_scope.epoch_updates_environment_group(org_id, env_id)
    assert group == f"epoch_updates_{org_id}_env_{env_id}"
    assert len(group) < 100
    assert org_scope.epoch_updates_group(org_id) == f"epoch_updates_{org_id}"


def test_notify_epoch_update_targets_environment_and_org_groups():
    org_scope, _, _, wn = _load_modules()
    layer = MagicMock()
    layer.group_send = AsyncMock()
    org_id = str(uuid.uuid4())
    env_id = str(uuid.uuid4())
    fix_id = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())

    with patch.object(wn, "get_channel_layer", return_value=layer):
        wn.notify_epoch_update(
            fix_run_id=fix_id,
            organization_id=org_id,
            environment_id=env_id,
            workspace_id=ws_id,
            event="state_changed",
            state="running",
            stage="reproduce",
            step="reproduce",
        )

    sent_groups = [call.args[0] for call in layer.group_send.await_args_list]
    assert sent_groups == [
        org_scope.epoch_updates_environment_group(org_id, env_id),
        org_scope.epoch_updates_group(org_id),
    ]


def test_notify_epoch_queue_changed_targets_affected_environment_groups_and_org_group():
    org_scope, _, _, wn = _load_modules()
    layer = MagicMock()
    layer.group_send = AsyncMock()
    org_id = str(uuid.uuid4())
    env_a = str(uuid.uuid4())
    env_b = str(uuid.uuid4())

    with patch.object(wn, "get_channel_layer", return_value=layer):
        wn.notify_epoch_queue_changed(
            organization_id=org_id,
            workspace_id="ws-1",
            affected_fix_run_ids=["f1", "f2"],
            environment_ids=[env_a, env_b, env_a],
            debounce=False,
        )

    sent_groups = [call.args[0] for call in layer.group_send.await_args_list]
    assert sent_groups == [
        org_scope.epoch_updates_environment_group(org_id, env_a),
        org_scope.epoch_updates_environment_group(org_id, env_b),
        org_scope.epoch_updates_group(org_id),
    ]


def test_notify_issue_epoch_update_targets_environment_and_org_groups():
    org_scope, _, _, wn = _load_modules()
    layer = MagicMock()
    layer.group_send = AsyncMock()
    org_id = str(uuid.uuid4())
    env_id = str(uuid.uuid4())

    with patch.object(wn, "get_channel_layer", return_value=layer):
        wn.notify_issue_epoch_update(
            job_id="job-1",
            organization_id=org_id,
            environment_id=env_id,
            workspace_id="ws-1",
            fix_run_id="fix-1",
        )

    sent_groups = [call.args[0] for call in layer.group_send.await_args_list]
    assert sent_groups == [
        org_scope.epoch_updates_environment_group(org_id, env_id),
        org_scope.epoch_updates_group(org_id),
    ]


def test_environment_workspace_access_enforces_org_and_workspace_ownership():
    _, ws_access, _, _ = _load_modules()
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    ws_1 = uuid.uuid4()
    ws_2 = uuid.uuid4()
    env_id = uuid.uuid4()

    workspace_1 = SimpleNamespace(
        id=ws_1, organization_id=org_a, deleted=False, is_active=True
    )
    user = SimpleNamespace(
        is_authenticated=True,
        can_access_workspace=lambda ws: ws.id == ws_1,
        has_global_workspace_access=lambda org: False,
    )

    def _run_with_env(env_obj, *, req_ws=None, org=org_a, target_env=env_id):
        qs = MagicMock()
        qs.select_related.return_value = qs
        qs.first.return_value = env_obj
        fake_model = SimpleNamespace(
            _base_manager=SimpleNamespace(filter=lambda **kw: qs)
        )
        fake_mod = types.ModuleType("simulate.models.hosted_harness")
        fake_mod.HostedHarnessJob = fake_model
        with patch.dict(sys.modules, {"simulate.models.hosted_harness": fake_mod}):
            return ws_access.environment_workspace_access(
                user, org, target_env, requested_workspace_id=req_ws
            )

    # Same org & accessible workspace -> allowed
    env_ok = SimpleNamespace(
        id=env_id, organization_id=org_a, workspace=workspace_1, deleted=False
    )
    assert _run_with_env(env_ok, req_ws=str(ws_1)) == (True, str(ws_1), False)

    # Cross-org environment -> denied
    env_other_org = SimpleNamespace(
        id=env_id, organization_id=org_b, workspace=workspace_1, deleted=False
    )
    assert _run_with_env(env_other_org, req_ws=str(ws_1)) == (False, None, False)

    # Mismatched workspace -> denied
    assert _run_with_env(env_ok, req_ws=str(ws_2)) == (False, None, False)

    # Deleted or nonexistent environment -> denied
    env_deleted = SimpleNamespace(
        id=env_id, organization_id=org_a, workspace=workspace_1, deleted=True
    )
    assert _run_with_env(env_deleted, req_ws=str(ws_1)) == (False, None, False)
    assert _run_with_env(None, req_ws=str(ws_1)) == (False, None, False)

    # Invalid UUID -> denied
    assert _run_with_env(env_ok, target_env="not-a-uuid") == (False, None, False)


def test_consumer_environment_scoped_group_and_cross_org_rejection():
    org_scope, _, consumer_mod, _ = _load_modules()
    SimulationUpdateConsumer = consumer_mod.SimulationUpdateConsumer

    org_id = str(uuid.uuid4())
    env_a = str(uuid.uuid4())
    env_b = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())

    def _make_consumer(query_string: str):
        c = SimulationUpdateConsumer()
        c.scope = {
            "user": SimpleNamespace(id="u1", is_authenticated=True),
            "query_string": query_string.encode(),
            "subprotocols": [],
        }
        c.channel_name = "chan-1"
        c.channel_layer = MagicMock()
        c.channel_layer.group_add = AsyncMock()
        c.channel_layer.group_discard = AsyncMock()
        c.accept = AsyncMock()
        c.close = AsyncMock()
        c.send_json = AsyncMock()
        c._guard = MagicMock()
        c._guard.ensure_live = AsyncMock(return_value=True)
        c._guard.stop = MagicMock()
        c._membership = MagicMock()
        c._membership.ensure_member = AsyncMock(return_value=True)
        c._membership.set_workspace = MagicMock()
        c._membership.set_global_workspace_access = MagicMock()
        c._membership.mark_validated = MagicMock()
        c._membership.stop = MagicMock()
        c._get_organization_id = AsyncMock(return_value=org_id)
        return c

    async def _run():
        # 1. Environment-scoped tab joins ONLY the environment group and drops other envs
        c_env = _make_consumer(
            f"scope=epochs&workspace_id={ws_id}&environment_id={env_a}"
        )
        c_env._authorize_environment_subscription = AsyncMock(
            return_value=(True, ws_id, False)
        )
        with (
            patch.object(
                consumer_mod, "refuse_marked_socket", AsyncMock(return_value=False)
            ),
            patch.object(
                consumer_mod.WorkspaceAccessGate,
                "resolve",
                AsyncMock(
                    return_value=SimpleNamespace(
                        ok=True, org_id=org_id, reason=None, workspace=None
                    )
                ),
            ),
        ):
            await c_env.connect()

        expected_env_group = org_scope.epoch_updates_environment_group(org_id, env_a)
        assert c_env.epoch_group_name == expected_env_group
        c_env.channel_layer.group_add.assert_any_await(expected_env_group, "chan-1")

        # Event for env_b is dropped; event for env_a is forwarded
        await c_env.epoch_update(
            {
                "payload": {
                    "type": "epoch_update",
                    "data": {
                        "fix_run_id": "fix-b",
                        "environment_id": env_b,
                        "workspace_id": ws_id,
                    },
                }
            }
        )
        c_env.send_json.assert_not_awaited()

        matching = {
            "type": "epoch_update",
            "data": {
                "fix_run_id": "fix-a",
                "environment_id": env_a,
                "workspace_id": ws_id,
            },
        }
        await c_env.epoch_update({"payload": matching})
        c_env.send_json.assert_awaited_once_with(matching)

        # 2. Cross-org / unauthorized environment_id is rejected with 4403 and joins 0 groups
        c_denied = _make_consumer(
            f"scope=epochs&workspace_id={ws_id}&environment_id={env_b}"
        )
        c_denied._authorize_environment_subscription = AsyncMock(
            return_value=(False, None, False)
        )
        with (
            patch.object(
                consumer_mod, "refuse_marked_socket", AsyncMock(return_value=False)
            ),
            patch.object(
                consumer_mod.WorkspaceAccessGate,
                "resolve",
                AsyncMock(
                    return_value=SimpleNamespace(
                        ok=True, org_id=org_id, reason=None, workspace=None
                    )
                ),
            ),
        ):
            await c_denied.connect()

        c_denied.close.assert_awaited_once_with(code=4403)
        c_denied.channel_layer.group_add.assert_not_awaited()

        # 3. Mixed-version rolling-deploy tab omitting environment_id joins org group
        c_legacy = _make_consumer(f"scope=epochs&workspace_id={ws_id}")
        with (
            patch.object(
                consumer_mod, "refuse_marked_socket", AsyncMock(return_value=False)
            ),
            patch.object(
                consumer_mod.WorkspaceAccessGate,
                "resolve",
                AsyncMock(
                    return_value=SimpleNamespace(
                        ok=True, org_id=org_id, reason=None, workspace=None
                    )
                ),
            ),
        ):
            await c_legacy.connect()

        assert c_legacy.epoch_group_name == org_scope.epoch_updates_group(org_id)

    asyncio.run(_run())
