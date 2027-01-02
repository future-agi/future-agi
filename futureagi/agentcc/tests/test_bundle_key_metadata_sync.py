"""Unit & security tests for reserved bundle key metadata and cloud-only seat sync."""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import django
import pytest
from django.conf import settings as django_settings

REPO_FUTUREAGI = Path(__file__).resolve().parents[2]
if str(REPO_FUTUREAGI) not in sys.path:
    sys.path.insert(0, str(REPO_FUTUREAGI))

if not django_settings.configured:
    django_settings.configure(
        DEBUG=True,
        SECRET_KEY="test-only-agentcc-bundle-key-metadata",
        USE_TZ=True,
        TIME_ZONE="UTC",
        INSTALLED_APPS=[],
        DATABASES={
            "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
        },
    )
    django.setup()

from agentcc.services import key_metadata  # noqa: E402
from agentcc.services.gateway_client import GatewayClient  # noqa: E402
from agentcc.validators import (  # noqa: E402
    RESERVED_KEY_METADATA,
    reserved_key_metadata,
)


def test_reserved_bundle_metadata_blocked_in_validators_and_key_metadata():
    for key in (
        "billing_mode",
        "bundle_tier",
        "bundle_promo",
        "bundle_promo_expires_at",
        "bundle_seat_user_id",
        "bundle_account_age_days",
    ):
        assert key in RESERVED_KEY_METADATA
        assert key in key_metadata.RESERVED_KEY_METADATA_NAMES
        assert reserved_key_metadata({key: "tier_c", "env": "prod"}) == [key]
        assert key_metadata.reserved_key_metadata_names(
            {key: "tier_c", "env": "prod"}
        ) == [key]

    # Arbitrary bundle_* prefix keys are also blocked
    assert reserved_key_metadata({"bundle_anything": "1", "env": "prod"}) == [
        "bundle_anything"
    ]
    assert key_metadata.reserved_key_metadata_names(
        {"bundle_anything": "1", "env": "prod"}
    ) == ["bundle_anything"]


def test_cloud_bundle_hook_is_strict_noop_in_ce_oss(monkeypatch):
    monkeypatch.setattr(key_metadata.apps, "is_installed", lambda name: False)
    assert key_metadata.cloud_bundle_key_metadata("org-1", user_id="user-1") == {}
    cleaned = key_metadata.platform_key_metadata(
        {"bundle_tier": "tier_c", "billing_mode": "bundle_then_wallet", "env": "prod"},
        organization_id="org-1",
        user_id="user-1",
    )
    assert cleaned == {"env": "prod", "org_id": "org-1", "user_id": "user-1"}


def test_cloud_bundle_hook_attaches_per_seat_metadata_when_ee_cloud_installed(
    monkeypatch,
):
    now = datetime(2028, 6, 10, 12, 0, 0, tzinfo=UTC)
    expires = datetime(2028, 6, 15, 0, 0, 0, tzinfo=UTC)
    created = now - timedelta(days=25)

    seats = {
        ("org-1", "user-promo"): SimpleNamespace(
            org_id="org-1",
            user_id="user-promo",
            tier_id="tier_b",
            is_promo=True,
            promo_expires_at=expires,
            billing_mode="bundle_only",
            account_created_at=created,
            status="active",
        ),
        ("org-1", "user-revoked"): SimpleNamespace(
            org_id="org-1",
            user_id="user-revoked",
            tier_id="tier_c",
            is_promo=False,
            promo_expires_at=None,
            billing_mode="bundle_then_wallet",
            account_created_at=created,
            status="revoked",
        ),
        ("org-1", "user-expired-promo"): SimpleNamespace(
            org_id="org-1",
            user_id="user-expired-promo",
            tier_id="tier_b",
            is_promo=True,
            promo_expires_at=now - timedelta(seconds=1),
            billing_mode="bundle_only",
            account_created_at=created,
            status="active",
        ),
    }

    class _SeatStatus:
        ACTIVE = "active"

    class _SeatQS:
        def __init__(self, filters):
            self._filters = filters

        def first(self):
            row = seats.get((self._filters.get("org_id"), self._filters.get("user_id")))
            if row is None:
                return None
            if row.status != self._filters.get("status"):
                return None
            return row

    class _FakeCloudBundleSeat:
        Status = _SeatStatus
        objects = SimpleNamespace(filter=lambda **kw: _SeatQS(kw))

    for mod_name in ("ee", "ee.cloud", "ee.cloud.control_plane"):
        if mod_name not in sys.modules:
            pkg = types.ModuleType(mod_name)
            pkg.__path__ = []
            monkeypatch.setitem(sys.modules, mod_name, pkg)
    models_mod = types.ModuleType("ee.cloud.control_plane.models")
    models_mod.CloudBundleSeat = _FakeCloudBundleSeat
    monkeypatch.setitem(sys.modules, "ee.cloud.control_plane.models", models_mod)
    monkeypatch.setattr(key_metadata.apps, "ready", True, raising=False)
    monkeypatch.setattr(
        key_metadata.apps,
        "is_installed",
        lambda name: name == "ee.cloud.control_plane",
    )

    # Active seat gets server-minted per-seat bundle metadata; tenant spoof is stripped!
    meta = key_metadata.cloud_bundle_key_metadata(
        "org-1", user_id="user-promo", now=now
    )
    assert meta == {
        "bundle_tier": "tier_b",
        "bundle_promo": "true",
        "bundle_promo_expires_at": "2028-06-15T00:00:00Z",
        "billing_mode": "bundle_only",
        "bundle_seat_user_id": "user-promo",
        "bundle_account_age_days": "25",
    }

    # N7: Existing legacy production key WITHOUT an explicit bundle opt-in marker
    # MUST NEVER be stamped with bundle_* / billing_mode (prevents bricking prod keys!).
    legacy_prod = key_metadata.platform_key_metadata(
        {"env": "prod"},
        organization_id="org-1",
        user_id="user-promo",
    )
    assert legacy_prod == {
        "env": "prod",
        "org_id": "org-1",
        "user_id": "user-promo",
    }

    # Even if a legacy key carries a spoofed bundle_tier without opt-in, the spoof is
    # stripped and the legacy key stays free of bundle_* keys!
    legacy_spoofed = key_metadata.platform_key_metadata(
        {"bundle_tier": "tier_c", "billing_mode": "bundle_then_wallet", "env": "prod"},
        organization_id="org-1",
        user_id="user-promo",
    )
    assert legacy_spoofed == {
        "env": "prod",
        "org_id": "org-1",
        "user_id": "user-promo",
    }

    # Explicitly opted-in bundle keys (use_model_bundle="true", purpose="model_bundle",
    # or surface in omega_tui/omega_console/omega_eval) DO receive authoritative
    # server-minted per-seat bundle metadata, overriding any tenant spoof!
    for opt_in_marker in (
        {"use_model_bundle": "true"},
        {"purpose": "model_bundle"},
        {"surface": "omega_console"},
    ):
        synced = key_metadata.platform_key_metadata(
            {
                **opt_in_marker,
                "bundle_tier": "tier_c",
                "billing_mode": "bundle_then_wallet",
                "env": "prod",
            },
            organization_id="org-1",
            user_id="user-promo",
        )
        assert synced["bundle_tier"] == "tier_b"
        assert synced["bundle_promo"] == "true"
        assert synced["bundle_promo_expires_at"] == "2028-06-15T00:00:00Z"
        assert synced["billing_mode"] == "bundle_only"
        assert synced["bundle_seat_user_id"] == "user-promo"
        assert synced["env"] == "prod"

    # Revoked seat in same org gets fail-closed inactive marker on opted-in key
    # (never falls back to wallet billing and never aborts bulk sync for other orgs!).
    revoked_synced = key_metadata.platform_key_metadata(
        {"use_model_bundle": "true", "bundle_tier": "tier_c", "env": "prod"},
        organization_id="org-1",
        user_id="user-revoked",
    )
    assert revoked_synced == {
        "use_model_bundle": "true",
        "env": "prod",
        "org_id": "org-1",
        "user_id": "user-revoked",
        "bundle_tier": "inactive",
        "billing_mode": "bundle_only",
        "bundle_seat_user_id": "user-revoked",
    }

    # Unenrolled colleague in same org also fails closed when key explicitly opts into bundle!
    other_synced = key_metadata.platform_key_metadata(
        {"use_model_bundle": "true", "env": "prod"},
        organization_id="org-1",
        user_id="user-unassigned",
    )
    assert other_synced == {
        "use_model_bundle": "true",
        "env": "prod",
        "org_id": "org-1",
        "user_id": "user-unassigned",
        "bundle_tier": "inactive",
        "billing_mode": "bundle_only",
        "bundle_seat_user_id": "user-unassigned",
    }

    # Elapsed active promo seat is treated as lapsed/inactive (fail-closed on opted-in keys, {} otherwise).
    assert (
        key_metadata.cloud_bundle_key_metadata(
            "org-1", user_id="user-expired-promo", now=now, fail_closed_on_missing=False
        )
        == {}
    )
    assert key_metadata.cloud_bundle_key_metadata(
        "org-1", user_id="user-expired-promo", now=now, fail_closed_on_missing=True
    ) == {
        "bundle_tier": "inactive",
        "billing_mode": "bundle_only",
        "bundle_seat_user_id": "user-expired-promo",
    }

    # Transient DB failure MUST raise instead of silently downgrading opted-in key to wallet billing!
    def _boom(**_kw):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(_FakeCloudBundleSeat.objects, "filter", _boom)
    with pytest.raises(RuntimeError, match="db unavailable"):
        key_metadata.platform_key_metadata(
            {"use_model_bundle": "true", "env": "prod"},
            organization_id="org-1",
            user_id="user-promo",
        )

    # Legacy key without bundle opt-in stays unaffected even during bundle DB failure!
    assert key_metadata.platform_key_metadata(
        {"env": "prod"},
        organization_id="org-1",
        user_id="user-promo",
    ) == {"env": "prod", "org_id": "org-1", "user_id": "user-promo"}

    # include_cloud_bundle=False keeps local tenant DB copy clean of server bundle keys
    local_only = key_metadata.platform_key_metadata(
        {"use_model_bundle": "true", "bundle_tier": "tier_c", "env": "prod"},
        organization_id="org-1",
        user_id="user-promo",
        include_cloud_bundle=False,
    )
    assert local_only == {
        "use_model_bundle": "true",
        "env": "prod",
        "org_id": "org-1",
        "user_id": "user-promo",
    }


def test_gateway_client_bundle_freeze_and_revoke_http_endpoints(monkeypatch):
    client = GatewayClient(
        "http://gw-public:8080",
        admin_token="adm-secret",
        admin_base_url="http://gw-admin:8081",
    )
    captured: list[tuple] = []

    def _fake_request(method, path, params=None, json_body=None, extra_headers=None):
        captured.append((method, path, json_body))
        return {"ok": True}

    monkeypatch.setattr(client, "_request", _fake_request)

    client.set_bundle_freeze(True, reason="campaign_cap", actor="ops@example.com")
    client.set_bundle_revocation(
        "org-1", user_id="user-1", revoked=True, reason="charge.dispute.created"
    )
    client.set_bundle_revocation(
        "org-1", user_id="user-1", revoked=False, reason="dispute_won"
    )

    assert captured == [
        (
            "POST",
            "/-/bundle/freeze",
            {"frozen": True, "reason": "campaign_cap", "actor": "ops@example.com"},
        ),
        (
            "POST",
            "/-/bundle/revoke",
            {
                "org_id": "org-1",
                "user_id": "user-1",
                "revoked": True,
                "reason": "charge.dispute.created",
            },
        ),
        (
            "POST",
            "/-/bundle/revoke",
            {
                "org_id": "org-1",
                "user_id": "user-1",
                "revoked": False,
                "reason": "dispute_won",
            },
        ),
    ]


def test_auth_bridge_and_seat_sync_respect_gateway_reserved_metadata_contract(
    monkeypatch,
):
    """Runtime + source-level contract with agentcc-gateway (admin_keys.go / keystore.go):
    - POST /-/keys (provision_key) and PUT /-/keys/{id} (update_key / notify_gateway_key_change)
      MUST NOT send bundle_* or billing_mode (gateway rejects them with 400/409).
    - Control-plane bulk pull (GET /agentcc/api-keys/bulk/ -> gateway_key_payload)
      DOES carry authoritative per-seat bundle_* and billing_mode metadata.
    - push_seat_bundle_key_metadata defers to periodic bulk pull (no PUT /-/keys/{id}).
    """
    import ast
    import importlib
    from contextlib import nullcontext

    # Install an active CloudBundleSeat for (org-1, user-1)
    expires = datetime(2028, 6, 15, 0, 0, 0, tzinfo=UTC)
    created = datetime.now(tz=UTC) - timedelta(days=12)
    active_seat = SimpleNamespace(
        org_id="org-1",
        user_id="user-1",
        tier_id="tier_b",
        is_promo=True,
        promo_expires_at=expires,
        billing_mode="bundle_only",
        account_created_at=created,
        status="active",
    )

    class _SeatStatus:
        ACTIVE = "active"

    class _FakeCloudBundleSeat:
        Status = _SeatStatus
        objects = SimpleNamespace(
            filter=lambda **kw: SimpleNamespace(
                first=lambda: (
                    active_seat
                    if kw.get("org_id") == "org-1"
                    and kw.get("user_id") == "user-1"
                    and kw.get("status") == "active"
                    else None
                )
            )
        )

    for mod_name in ("ee", "ee.cloud", "ee.cloud.control_plane"):
        if mod_name not in sys.modules:
            pkg = types.ModuleType(mod_name)
            pkg.__path__ = []
            monkeypatch.setitem(sys.modules, mod_name, pkg)
    models_mod = types.ModuleType("ee.cloud.control_plane.models")
    models_mod.CloudBundleSeat = _FakeCloudBundleSeat
    monkeypatch.setitem(sys.modules, "ee.cloud.control_plane.models", models_mod)
    monkeypatch.setattr(key_metadata.apps, "ready", True, raising=False)
    monkeypatch.setattr(
        key_metadata.apps,
        "is_installed",
        lambda name: name == "ee.cloud.control_plane",
    )

    # Stub lightweight AgentccAPIKey / User so real auth_bridge runs standalone
    saved_key_row = SimpleNamespace(
        pk="pk-1",
        id="pk-1",
        gateway_key_id="gw-key-1",
        name="dev-key",
        owner="alice",
        key_hash="a" * 64,
        key_prefix="acc_live_",
        allowed_models=[],
        allowed_providers=[],
        metadata={"env": "prod", "bundle_tier": "tier_c"},
        metadata_enforcement="off",
        expires_at=None,
        organization_id="org-1",
        user_id="user-1",
        workspace_id=None,
        status="active",
        deleted=False,
        save=lambda **kw: None,
    )

    class _FakeQS:
        def __init__(self, items):
            self._items = items

        def first(self):
            return self._items[0] if self._items else None

        def exists(self):
            return bool(self._items)

        def __iter__(self):
            return iter(self._items)

    class _FakeAgentccAPIKey:
        ACTIVE = "active"
        REVOKED = "revoked"
        _base_manager = SimpleNamespace(filter=lambda **kw: _FakeQS([saved_key_row]))
        no_workspace_objects = SimpleNamespace(
            filter=lambda **kw: _FakeQS([]),
            update_or_create=lambda **kw: (saved_key_row, True),
            select_for_update=lambda: SimpleNamespace(
                filter=lambda **kw: SimpleNamespace(
                    values=lambda *a: _FakeQS(
                        [
                            {
                                "status": saved_key_row.status,
                                "metadata": saved_key_row.metadata,
                            }
                        ]
                    )
                )
            ),
        )

    fake_agentcc_models = types.ModuleType("agentcc.models")
    fake_agentcc_models.AgentccAPIKey = _FakeAgentccAPIKey
    monkeypatch.setitem(sys.modules, "agentcc.models", fake_agentcc_models)

    for mod_name in ("accounts", "accounts.models"):
        if mod_name not in sys.modules:
            pkg = types.ModuleType(mod_name)
            pkg.__path__ = []
            monkeypatch.setitem(sys.modules, mod_name, pkg)
    fake_user_mod = types.ModuleType("accounts.models.user")
    fake_user_mod.User = SimpleNamespace(
        objects=SimpleNamespace(
            select_for_update=lambda **kw: SimpleNamespace(
                filter=lambda **fkw: _FakeQS([SimpleNamespace(pk="user-1")])
            )
        )
    )
    monkeypatch.setitem(sys.modules, "accounts.models.user", fake_user_mod)
    monkeypatch.delitem(sys.modules, "agentcc.services.auth_bridge", raising=False)

    auth_bridge = importlib.import_module("agentcc.services.auth_bridge")
    monkeypatch.setattr(auth_bridge.transaction, "atomic", lambda: nullcontext())

    create_calls: list[dict] = []
    update_calls: list[dict] = []

    class _FakeGatewayClient:
        def create_key(self, **kwargs):
            create_calls.append(kwargs)
            return {
                "id": "gw-key-1",
                "key": "acc_live_secret_raw_key",
                "key_prefix": "acc_live_",
                "models": [],
                "providers": [],
            }

        def update_key(self, key_id, **kwargs):
            update_calls.append({"key_id": key_id, **kwargs})
            return {"id": key_id}

        def import_keys(self, keys):
            return {"received": len(keys), "loaded": len(keys)}

    monkeypatch.setattr(auth_bridge, "get_gateway_client", lambda: _FakeGatewayClient())

    def _assert_no_reserved_bundle_keys(meta: dict):
        for k in meta:
            assert k != "billing_mode" and not k.startswith("bundle_"), (
                f"Forbidden reserved bundle key {k!r} sent on create/PUT: {meta}"
            )

    # 1. POST /-/keys (provision_key): must strip spoof AND omit CloudBundleSeat bundle_* keys
    auth_bridge.provision_key(
        name="dev-key",
        owner="alice",
        user=SimpleNamespace(pk="user-1"),
        organization=SimpleNamespace(id="org-1"),
        metadata={
            "env": "prod",
            "bundle_tier": "tier_c",
            "billing_mode": "bundle_then_wallet",
        },
    )
    assert len(create_calls) == 1
    _assert_no_reserved_bundle_keys(create_calls[0]["metadata"])
    assert create_calls[0]["metadata"] == {
        "env": "prod",
        "org_id": "org-1",
        "user_id": "user-1",
    }

    # 2. PUT /-/keys/{id} (update_key): must omit bundle_* and billing_mode (no 409)
    auth_bridge.update_key(
        saved_key_row,
        metadata={
            "env": "staging",
            "bundle_tier": "tier_c",
            "billing_mode": "bundle_then_wallet",
        },
    )
    assert len(update_calls) == 1
    _assert_no_reserved_bundle_keys(update_calls[0]["metadata"])
    assert update_calls[0]["metadata"] == {"env": "staging", "org_id": "org-1"}

    # 3. PUT /-/keys/{id} (notify_gateway_key_change): must omit bundle_* and billing_mode
    update_calls.clear()
    assert auth_bridge.notify_gateway_key_change(
        key_pk="pk-1", gateway_key_id="gw-key-1"
    )
    assert len(update_calls) == 1
    _assert_no_reserved_bundle_keys(update_calls[0]["metadata"])
    assert "bundle_tier" not in update_calls[0]["metadata"]

    # 4. Control-plane bulk pull (GET /agentcc/api-keys/bulk/ -> gateway_key_payload):
    #    - Legacy non-opted-in production key gets NO bundle_* stamping (N7)!
    saved_key_row.metadata = {"env": "prod", "bundle_tier": "tier_c"}
    legacy_bulk = auth_bridge.gateway_key_payload(saved_key_row)
    _assert_no_reserved_bundle_keys(legacy_bulk["metadata"])
    assert legacy_bulk["metadata"] == {
        "env": "prod",
        "org_id": "org-1",
        "user_id": "user-1",
    }

    #    - Explicitly bundle-enrolled key (use_model_bundle="true") DOES carry
    #      authoritative CloudBundleSeat per-seat bundle_* + billing_mode!
    saved_key_row.metadata = {
        "env": "prod",
        "use_model_bundle": "true",
        "bundle_tier": "tier_c",
    }
    bulk_payload = auth_bridge.gateway_key_payload(saved_key_row)
    assert bulk_payload["metadata"]["org_id"] == "org-1"
    assert bulk_payload["metadata"]["user_id"] == "user-1"
    assert bulk_payload["metadata"]["env"] == "prod"
    assert bulk_payload["metadata"]["use_model_bundle"] == "true"
    assert bulk_payload["metadata"]["bundle_tier"] == "tier_b"
    assert bulk_payload["metadata"]["bundle_promo"] == "true"
    assert bulk_payload["metadata"]["bundle_promo_expires_at"] == "2028-06-15T00:00:00Z"
    assert bulk_payload["metadata"]["billing_mode"] == "bundle_only"
    assert bulk_payload["metadata"]["bundle_seat_user_id"] == "user-1"
    assert "bundle_account_age_days" in bulk_payload["metadata"]

    # 5. Source guard: push_seat_bundle_key_metadata must never call PUT /-/keys/{id}
    config_push_src = (REPO_FUTUREAGI / "agentcc/services/config_push.py").read_text()
    cp_tree = ast.parse(config_push_src)
    cp_funcs = {
        node.name: node
        for node in ast.walk(cp_tree)
        if isinstance(node, ast.FunctionDef)
    }
    push_fn_src = ast.get_source_segment(
        config_push_src, cp_funcs["push_seat_bundle_key_metadata"]
    )
    assert push_fn_src is not None
    assert "notify_gateway_key_change" not in push_fn_src
    assert "update_key" not in push_fn_src
    assert "return 0" in push_fn_src


def test_auth_bridge_schedules_bundle_sync_only_for_opted_in_keys(monkeypatch):
    """provision_key and update_key trigger best-effort schedule_seat_bundle_key_sync
    after commit ONLY when the key metadata explicitly opts into model-bundle sync.
    """
    import importlib
    from contextlib import nullcontext

    sync_calls: list[tuple[str, str]] = []
    raise_on_sync = False

    def _fake_schedule(org_id: str, user_id: str = "") -> None:
        if raise_on_sync:
            raise RuntimeError("redis down")
        sync_calls.append((org_id, user_id))

    for mod_name in ("ee", "ee.cloud", "ee.cloud.billing"):
        if mod_name not in sys.modules:
            pkg = types.ModuleType(mod_name)
            pkg.__path__ = []
            monkeypatch.setitem(sys.modules, mod_name, pkg)
    sync_mod = types.ModuleType("ee.cloud.billing.gateway_bundle_sync")
    sync_mod.schedule_seat_bundle_key_sync = _fake_schedule
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.gateway_bundle_sync", sync_mod)
    monkeypatch.setattr(key_metadata.apps, "ready", True, raising=False)
    monkeypatch.setattr(
        key_metadata.apps,
        "is_installed",
        lambda name: False,
    )

    saved_key_row = SimpleNamespace(
        pk="pk-2",
        id="pk-2",
        gateway_key_id="gw-key-2",
        name="optin-key",
        owner="bob",
        key_hash="b" * 64,
        key_prefix="acc_live_",
        allowed_models=[],
        allowed_providers=[],
        metadata={"env": "prod"},
        metadata_enforcement="off",
        expires_at=None,
        organization_id="org-2",
        user_id="user-2",
        workspace_id=None,
        status="active",
        deleted=False,
        save=lambda **kw: None,
    )

    class _FakeQS:
        def __init__(self, items):
            self._items = items

        def first(self):
            return self._items[0] if self._items else None

        def exists(self):
            return bool(self._items)

        def __iter__(self):
            return iter(self._items)

    class _FakeAgentccAPIKey:
        ACTIVE = "active"
        REVOKED = "revoked"
        _base_manager = SimpleNamespace(filter=lambda **kw: _FakeQS([saved_key_row]))
        no_workspace_objects = SimpleNamespace(
            filter=lambda **kw: _FakeQS([]),
            update_or_create=lambda **kw: (saved_key_row, True),
            select_for_update=lambda: SimpleNamespace(
                filter=lambda **kw: SimpleNamespace(
                    values=lambda *a: _FakeQS(
                        [
                            {
                                "status": saved_key_row.status,
                                "metadata": saved_key_row.metadata,
                            }
                        ]
                    )
                )
            ),
        )

    fake_agentcc_models = types.ModuleType("agentcc.models")
    fake_agentcc_models.AgentccAPIKey = _FakeAgentccAPIKey
    monkeypatch.setitem(sys.modules, "agentcc.models", fake_agentcc_models)

    for mod_name in ("accounts", "accounts.models"):
        if mod_name not in sys.modules:
            pkg = types.ModuleType(mod_name)
            pkg.__path__ = []
            monkeypatch.setitem(sys.modules, mod_name, pkg)
    fake_user_mod = types.ModuleType("accounts.models.user")
    fake_user_mod.User = SimpleNamespace(
        objects=SimpleNamespace(
            select_for_update=lambda **kw: SimpleNamespace(
                filter=lambda **fkw: _FakeQS([SimpleNamespace(pk="user-2")])
            )
        )
    )
    monkeypatch.setitem(sys.modules, "accounts.models.user", fake_user_mod)
    monkeypatch.delitem(sys.modules, "agentcc.services.auth_bridge", raising=False)

    auth_bridge = importlib.import_module("agentcc.services.auth_bridge")
    monkeypatch.setattr(auth_bridge.transaction, "atomic", lambda: nullcontext())
    monkeypatch.setattr(auth_bridge.transaction, "on_commit", lambda fn: fn())

    class _FakeGatewayClient:
        def create_key(self, **kwargs):
            return {
                "id": "gw-key-2",
                "key": "acc_live_optin_secret",
                "key_prefix": "acc_live_",
                "models": [],
                "providers": [],
            }

        def update_key(self, key_id, **kwargs):
            return {"id": key_id}

    monkeypatch.setattr(auth_bridge, "get_gateway_client", lambda: _FakeGatewayClient())

    # Legacy key create/update MUST NOT trigger bundle sync.
    auth_bridge.provision_key(
        name="legacy-key",
        owner="bob",
        user=SimpleNamespace(pk="user-2"),
        organization=SimpleNamespace(id="org-2"),
        metadata={"env": "prod"},
    )
    auth_bridge.update_key(saved_key_row, metadata={"env": "staging"})
    assert sync_calls == []

    # Opted-in key create/update DOES schedule seat bundle key sync.
    auth_bridge.provision_key(
        name="optin-key",
        owner="bob",
        user=SimpleNamespace(pk="user-2"),
        organization=SimpleNamespace(id="org-2"),
        metadata={"env": "prod", "use_model_bundle": "true"},
    )
    auth_bridge.update_key(
        saved_key_row,
        metadata={"env": "staging", "purpose": "model_bundle"},
    )
    assert sync_calls == [("org-2", "user-2"), ("org-2", "user-2")]

    # Sync scheduling failure is best-effort and never breaks key provisioning.
    raise_on_sync = True
    key_obj, raw = auth_bridge.provision_key(
        name="optin-key-err",
        owner="bob",
        user=SimpleNamespace(pk="user-2"),
        organization=SimpleNamespace(id="org-2"),
        metadata={"surface": "omega_console"},
    )
    assert key_obj is saved_key_row
    assert raw == "acc_live_optin_secret"
