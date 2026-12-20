"""Unit tests for admin password-change session revocation and closed-socket frame guards."""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
import sys
import types
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _extract_method(rel_path: str, class_name: str, method_name: str) -> ast.AST:
    tree = ast.parse((_REPO_ROOT / rel_path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == method_name
                ):
                    return item
    raise AssertionError(f"{class_name}.{method_name} not found in {rel_path}")


def _compile_class_methods(
    rel_path: str,
    class_name: str,
    method_names: list[str],
    extra_globals: dict[str, Any],
) -> Any:
    body = [_extract_method(rel_path, class_name, m) for m in method_names]
    cls_def = ast.ClassDef(
        name=class_name,
        bases=[],
        keywords=[],
        body=body,  # type: ignore[arg-type]
        decorator_list=[],
        type_params=[],
    )
    future_import = ast.ImportFrom(
        module="__future__", names=[ast.alias(name="annotations")], level=0
    )
    module = ast.Module(body=[future_import, cls_def], type_ignores=[])
    ast.fix_missing_locations(module)
    ns: dict[str, Any] = {"Any": Any, **extra_globals}
    exec(compile(module, str(_REPO_ROOT / rel_path), "exec"), ns)  # noqa: S102
    return ns[class_name]


def _make_admin_form_save_harness():
    """Return (form_cls, calls) backed by either real Django admin or AST-compiled method."""
    calls: dict[str, Any] = {
        "order": [],
        "challenges": [],
        "sockets": [],
        "cache_deletes": [],
        "updated_ids": [],
    }

    class _FakeAuthTokenType:
        class REFRESH:
            value = "refresh"

        class ACCESS:
            value = "access"

    class _FakeTokenQS:
        def __init__(self, ids: list[str], kind: str) -> None:
            self._ids = ids
            self._kind = kind

        def values_list(self, *_a: Any, **_kw: Any) -> list[str]:
            calls["order"].append(f"read_{self._kind}")
            return list(self._ids)

        def update(self, **kw: Any) -> int:
            calls["order"].append(f"update_{self._kind}")
            calls["updated_ids"].append((self._kind, list(self._ids), kw))
            return len(self._ids)

    class _FakeAuthTokenManager:
        def filter(self, **kw: Any) -> _FakeTokenQS:
            if kw.get("auth_type") == "refresh":
                return _FakeTokenQS(["ref-1", "ref-2"], "refresh")
            if kw.get("auth_type") == "access":
                return _FakeTokenQS(["acc-1"], "access")
            ids = list(kw.get("id__in") or [])
            kind = "refresh" if ids and ids[0].startswith("ref-") else "access"
            return _FakeTokenQS(ids, kind)

    fake_auth_token = types.SimpleNamespace(objects=_FakeAuthTokenManager())
    fake_user_lock_qs = MagicMock()
    fake_user_lock_qs.filter.return_value = fake_user_lock_qs
    fake_user_lock_qs.exists.return_value = True
    fake_user_mgr = MagicMock()
    fake_user_mgr.select_for_update.return_value = fake_user_lock_qs
    fake_user_model = types.SimpleNamespace(objects=fake_user_mgr)
    fake_transaction = types.SimpleNamespace(atomic=lambda: nullcontext())
    fake_cache = types.SimpleNamespace(
        delete=lambda key: calls["cache_deletes"].append(key)
    )

    fake_challenge_mod = types.ModuleType("accounts.services.two_factor_challenge")
    fake_challenge_mod.invalidate_challenges = lambda u: calls["challenges"].append(  # type: ignore[attr-defined]
        u.pk
    )
    fake_membership_mod = types.ModuleType("sockets.membership")
    fake_membership_mod.revalidate_user_sockets = lambda uid: calls["sockets"].append(  # type: ignore[attr-defined]
        uid
    )
    fake_cache_mod = types.ModuleType("django.core.cache")
    fake_cache_mod.cache = fake_cache  # type: ignore[attr-defined]

    with suppress(Exception):
        from django.conf import settings

        if settings.configured:
            admin_mod = importlib.import_module("accounts.admin")
            return (
                admin_mod,
                admin_mod.CustomUserAdmin._PasswordOnlyAdminChangeForm,
                calls,
                fake_auth_token,
                _FakeAuthTokenType,
                fake_user_model,
                fake_transaction,
                fake_challenge_mod,
                fake_membership_mod,
                fake_cache_mod,
            )

    form_cls = _compile_class_methods(
        "accounts/admin.py",
        "_PasswordOnlyAdminChangeForm",
        ["save"],
        {
            "transaction": fake_transaction,
            "User": fake_user_model,
            "AuthToken": fake_auth_token,
            "AuthTokenType": _FakeAuthTokenType,
            "logging": logging,
        },
    )
    return (
        None,
        form_cls,
        calls,
        fake_auth_token,
        _FakeAuthTokenType,
        fake_user_model,
        fake_transaction,
        fake_challenge_mod,
        fake_membership_mod,
        fake_cache_mod,
    )


def test_admin_password_change_revokes_refresh_then_access_tokens_and_notifies_sockets() -> (
    None
):
    (
        admin_mod,
        form_cls,
        calls,
        fake_auth_token,
        fake_token_type,
        fake_user_model,
        fake_transaction,
        fake_challenge_mod,
        fake_membership_mod,
        fake_cache_mod,
    ) = _make_admin_form_save_harness()

    user = MagicMock()
    user.pk = "user-42"
    form = object.__new__(form_cls)
    form.user = user
    form.cleaned_data = {"password1": "NewStr0ngP@ss!"}

    mod_patches = {
        "accounts.services.two_factor_challenge": fake_challenge_mod,
        "sockets.membership": fake_membership_mod,
        "django.core.cache": fake_cache_mod,
    }
    if admin_mod is not None:
        with (
            patch.dict(sys.modules, mod_patches),
            patch.object(admin_mod, "User", fake_user_model),
            patch.object(admin_mod, "AuthToken", fake_auth_token),
            patch.object(admin_mod, "AuthTokenType", fake_token_type),
            patch.object(admin_mod, "transaction", fake_transaction),
        ):
            result = form.save(commit=True)
    else:
        with patch.dict(sys.modules, mod_patches):
            result = form.save(commit=True)

    assert result is user
    user.set_password.assert_called_once_with("NewStr0ngP@ss!")
    user.save.assert_called_once_with(update_fields=["password"])
    assert calls["order"] == [
        "read_refresh",
        "update_refresh",
        "read_access",
        "update_access",
    ]
    assert calls["sockets"] == ["user-42"]
    assert calls["challenges"] == ["user-42", "user-42"]
    assert calls["cache_deletes"] == [
        "refresh_token_ref-1",
        "refresh_token_ref-2",
        "access_token_acc-1",
    ]


def test_admin_password_change_commit_false_does_not_revoke_sessions() -> None:
    (
        _admin_mod,
        form_cls,
        calls,
        *_rest,
    ) = _make_admin_form_save_harness()

    user = MagicMock()
    user.pk = "user-43"
    form = object.__new__(form_cls)
    form.user = user
    form.cleaned_data = {"password1": "NewStr0ngP@ss!"}

    result = form.save(commit=False)

    assert result is user
    user.set_password.assert_called_once_with("NewStr0ngP@ss!")
    user.save.assert_not_called()
    assert calls["order"] == []
    assert calls["sockets"] == []


def test_simulation_consumer_forward_epoch_event_stops_when_socket_closed() -> None:
    cls = _compile_class_methods(
        "sockets/simulation_consumer.py",
        "SimulationUpdateConsumer",
        ["_socket_closed", "_forward_epoch_event", "receive_json"],
        {"logger": MagicMock()},
    )

    # 1. Already closed before check -> returns early without calling ensure_live or send_json.
    consumer: Any = object.__new__(cls)
    consumer._rejected = False
    consumer._guard = types.SimpleNamespace(
        revoked=False, closed=True, ensure_live=AsyncMock(return_value=True)
    )
    consumer._membership = types.SimpleNamespace(
        closed=False, ensure_member=AsyncMock(return_value=True)
    )
    consumer.workspace_id = None
    consumer.environment_id = None
    consumer.fix_run_id = None
    consumer.send_json = AsyncMock()

    asyncio.run(consumer._forward_epoch_event({"payload": {"type": "epoch_update"}}))
    consumer._guard.ensure_live.assert_not_called()
    consumer.send_json.assert_not_called()

    # 2. Closes mid-check (between ensure_live and send_json) -> send_json must not run.
    consumer2: Any = object.__new__(cls)
    consumer2._rejected = False
    consumer2._guard = types.SimpleNamespace(
        revoked=False, closed=False, ensure_live=AsyncMock(return_value=True)
    )

    async def close_during_member_check() -> bool:
        consumer2._membership.closed = True
        return True

    consumer2._membership = types.SimpleNamespace(
        closed=False, ensure_member=AsyncMock(side_effect=close_during_member_check)
    )
    consumer2.workspace_id = None
    consumer2.environment_id = None
    consumer2.fix_run_id = None
    consumer2.send_json = AsyncMock()

    asyncio.run(consumer2._forward_epoch_event({"payload": {"type": "epoch_update"}}))
    consumer2.send_json.assert_not_called()


def test_data_consumer_send_data_and_revoked_token_close_guard() -> None:
    class _FakeContextVar:
        def set(self, _v: Any) -> str:
            return "tok"

        def reset(self, _tok: str) -> None:
            pass

    cls = _compile_class_methods(
        "sockets/consumer.py",
        "DataConsumer",
        ["_socket_closed", "send_data", "membership_changed"],
        {
            "live_update_send": _FakeContextVar(),
            "WebsocketSendAfterClose": RuntimeError,
            "TOKEN_REVOKED_CLOSE_CODE": 4401,
            "logger": MagicMock(),
        },
    )

    # 1. Socket closes during _can_receive_workspace_event -> send_json must not fire.
    consumer: Any = object.__new__(cls)
    consumer._guard = types.SimpleNamespace(
        revoked=False, closed=False, ensure_live=AsyncMock(return_value=True)
    )
    consumer._membership = types.SimpleNamespace(
        closed=False, ensure_member=AsyncMock(return_value=True)
    )
    consumer._pending_subscription_frames = []
    consumer.organization_id = "org-1"
    consumer.current_subscription = None
    consumer.send_json = AsyncMock()

    async def close_mid_flight(_ws_id: str) -> bool:
        consumer._guard.closed = True
        return True

    consumer._can_receive_workspace_event = AsyncMock(side_effect=close_mid_flight)

    asyncio.run(
        consumer.send_data(
            {
                "data": {"x": 1},
                "target": {
                    "kind": "organization",
                    "id": "org-1",
                    "workspace_id": "ws-1",
                },
            }
        )
    )
    consumer.send_json.assert_not_called()

    # 2. membership_changed with revoked_token_ids marks _guard.closed = True before closing.
    consumer2: Any = object.__new__(cls)
    consumer2._guard = types.SimpleNamespace(revoked=False, closed=False)
    consumer2._membership = types.SimpleNamespace(closed=False)
    consumer2.scope = {"auth_token_id": "tok-99"}
    consumer2.close = AsyncMock()

    asyncio.run(consumer2.membership_changed({"revoked_token_ids": {"tok-99"}}))
    assert consumer2._guard.closed is True
    consumer2.close.assert_awaited_once_with(code=4401)

    # 3. AsyncMock guards (truthy attributes, not bool True) must not suppress send_data.
    consumer3: Any = object.__new__(cls)
    consumer3._guard = AsyncMock()
    consumer3._guard.ensure_live = AsyncMock(return_value=True)
    consumer3._membership = AsyncMock()
    consumer3._membership.ensure_member = AsyncMock(return_value=True)
    consumer3._pending_subscription_frames = []
    consumer3.organization_id = "org-1"
    consumer3.current_subscription = None
    consumer3.send_json = AsyncMock()

    asyncio.run(
        consumer3.send_data(
            {
                "data": {"ok": True},
                "target": {"kind": "organization", "id": "org-1"},
            }
        )
    )
    consumer3.send_json.assert_awaited_once_with({"ok": True})


def test_simulation_consumer_revoked_token_marks_guard_closed_before_close() -> None:
    cls = _compile_class_methods(
        "sockets/simulation_consumer.py",
        "SimulationUpdateConsumer",
        ["_socket_closed", "membership_changed", "_forward_epoch_event"],
        {"TOKEN_REVOKED_CLOSE_CODE": 4401, "logger": MagicMock()},
    )
    consumer: Any = object.__new__(cls)
    consumer._rejected = False
    consumer._guard = types.SimpleNamespace(
        revoked=False, closed=False, ensure_live=AsyncMock(return_value=True)
    )
    consumer._membership = types.SimpleNamespace(
        closed=False, ensure_member=AsyncMock(return_value=True)
    )
    consumer.scope = {"auth_token_id": "tok-sim-1"}
    consumer.workspace_id = None
    consumer.fix_run_id = None
    consumer.send_json = AsyncMock()
    consumer._stop_subscriber = AsyncMock()

    observed_closed_during_close: list[bool] = []

    async def fake_close(*, code: int) -> None:
        assert code == 4401
        observed_closed_during_close.append(consumer._guard.closed is True)
        await consumer._forward_epoch_event({"payload": {"type": "epoch_update"}})

    consumer.close = AsyncMock(side_effect=fake_close)

    asyncio.run(consumer.membership_changed({"revoked_token_ids": {"tok-sim-1"}}))
    assert observed_closed_during_close == [True]
    assert consumer._guard.closed is True
    consumer.send_json.assert_not_called()
    consumer._stop_subscriber.assert_awaited_once()


def test_admin_password_change_invalidates_challenges_in_finally_on_cache_error() -> (
    None
):
    (
        admin_mod,
        form_cls,
        calls,
        fake_auth_token,
        fake_token_type,
        fake_user_model,
        fake_transaction,
        fake_challenge_mod,
        fake_membership_mod,
        _fake_cache_mod,
    ) = _make_admin_form_save_harness()

    broken_cache_mod = types.ModuleType("django.core.cache")
    broken_cache_mod.cache = types.SimpleNamespace(  # type: ignore[attr-defined]
        delete=MagicMock(side_effect=RuntimeError("redis down"))
    )

    user = MagicMock()
    user.pk = "user-44"
    form = object.__new__(form_cls)
    form.user = user
    form.cleaned_data = {"password1": "NewStr0ngP@ss!"}

    mod_patches = {
        "accounts.services.two_factor_challenge": fake_challenge_mod,
        "sockets.membership": fake_membership_mod,
        "django.core.cache": broken_cache_mod,
    }
    if admin_mod is not None:
        with (
            patch.dict(sys.modules, mod_patches),
            patch.object(admin_mod, "User", fake_user_model),
            patch.object(admin_mod, "AuthToken", fake_auth_token),
            patch.object(admin_mod, "AuthTokenType", fake_token_type),
            patch.object(admin_mod, "transaction", fake_transaction),
        ):
            form.save(commit=True)
    else:
        with patch.dict(sys.modules, mod_patches):
            form.save(commit=True)

    # First call inside atomic(), second call in finally even after cache.delete raised.
    assert calls["challenges"] == ["user-44", "user-44"]
