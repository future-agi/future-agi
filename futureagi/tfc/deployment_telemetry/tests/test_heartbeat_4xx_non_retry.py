"""Offline tests proving 4xx heartbeats are never retried or resent across flush cycles."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest import mock
from uuid import UUID

import pytest

FUTUREAGI_DIR = Path(__file__).resolve().parents[3]
TRANSPORT_PATH = FUTUREAGI_DIR / "tfc" / "deployment_telemetry" / "transport.py"
SENDER_PATH = FUTUREAGI_DIR / "tfc" / "deployment_telemetry" / "sender.py"


def _load_transport():
    """Load transport.py in isolation without requiring full Django settings."""
    saved = {
        k: sys.modules.get(k)
        for k in list(sys.modules)
        if k.startswith("tfc.deployment_telemetry")
    }
    try:
        pkg = types.ModuleType("tfc.deployment_telemetry")
        cfg = types.ModuleType("tfc.deployment_telemetry.config")
        cfg.get_telemetry_timeout_seconds = lambda: 5.0
        cfg.get_telemetry_url = lambda: "https://telemetry.example.test"
        cfg.telemetry_is_disabled = lambda: False
        schema = types.ModuleType("tfc.deployment_telemetry.schema")
        schema.MAX_PAYLOAD_BYTES = 65536
        sys.modules["tfc.deployment_telemetry"] = pkg
        sys.modules["tfc.deployment_telemetry.config"] = cfg
        sys.modules["tfc.deployment_telemetry.schema"] = schema

        spec = importlib.util.spec_from_file_location(
            "tfc.deployment_telemetry.transport", TRANSPORT_PATH
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["tfc.deployment_telemetry.transport"] = mod
        spec.loader.exec_module(mod)
        return mod, cfg
    finally:
        for k in list(sys.modules):
            if k.startswith("tfc.deployment_telemetry") and k not in saved:
                sys.modules.pop(k, None)
        for k, v in saved.items():
            if v is not None:
                sys.modules[k] = v


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
def test_transport_does_not_retry_permanent_4xx(status_code):
    transport, _ = _load_transport()
    fake_resp = mock.MagicMock(status_code=status_code)
    with (
        mock.patch.object(
            transport.requests, "post", return_value=fake_resp
        ) as post_mock,
        mock.patch.object(transport.time, "sleep") as sleep_mock,
    ):
        client = transport.TelemetryClient(
            base_url="https://telemetry.example.test", secret="s" * 32
        )
        result = client.post("/telemetry/heartbeat/", {"hello": "world"})
    assert result.ok is False
    assert result.status_code == status_code
    assert post_mock.call_count == 1
    assert sleep_mock.call_count == 0


@pytest.mark.parametrize("status_code", [408, 429, 500, 503])
def test_transport_retries_transient_408_429_and_5xx(status_code):
    transport, _ = _load_transport()
    fake_resp = mock.MagicMock(status_code=status_code)
    with (
        mock.patch.object(
            transport.requests, "post", return_value=fake_resp
        ) as post_mock,
        mock.patch.object(transport.time, "sleep") as sleep_mock,
    ):
        client = transport.TelemetryClient(
            base_url="https://telemetry.example.test", secret="s" * 32
        )
        result = client.post("/telemetry/heartbeat/", {"hello": "world"})
    assert result.ok is False
    assert result.status_code == status_code
    assert post_mock.call_count == 3
    assert sleep_mock.call_count == 2


def test_sender_flush_buffer_drops_4xx_window_and_continues_but_keeps_5xx():
    transport, _ = _load_transport()
    inst_id = UUID("11111111-1111-1111-1111-111111111111")

    # Load sender.py with lightweight stubs for Django ORM & buffer helpers
    saved = {
        k: sys.modules.get(k)
        for k in list(sys.modules)
        if k.startswith("tfc.deployment_telemetry")
    }
    try:
        deleted: list[str] = []
        attempted: list[UUID] = []
        succeeded: list[dict] = []

        w1_payload = {
            "instance_id": str(inst_id),
            "window_start": "2026-12-17T00:00:00Z",
            "window_end": "2026-12-17T01:00:00Z",
        }
        w2_payload = {
            "instance_id": str(inst_id),
            "window_start": "2026-12-17T01:00:00Z",
            "window_end": "2026-12-17T02:00:00Z",
        }
        windows = {"w1.json": w1_payload, "w2.json": w2_payload}

        buf = types.ModuleType("tfc.deployment_telemetry.buffer")
        buf.clear_buffer = lambda **kw: None
        buf.delete_window = lambda path: deleted.append(path)
        buf.load_window = lambda path: windows[path]
        buf.pending_windows = lambda **kw: list(windows.keys())
        buf.prune_expired_windows = lambda **kw: None
        buf.store_window = lambda *a, **kw: None

        collectors = types.ModuleType("tfc.deployment_telemetry.collectors")
        collectors.collect_counts = lambda *a, **kw: {}

        cfg = types.ModuleType("tfc.deployment_telemetry.config")
        cfg.REGISTRATION_CLAIM_TIMEOUT_SECONDS = 300
        cfg.REGISTRATION_RETRY_SECONDS = 3600
        cfg.telemetry_shares_admin_emails = lambda: False
        cfg.get_telemetry_interval_hours = lambda: 1
        cfg.get_telemetry_url = lambda: "https://telemetry.example.test"
        cfg.is_self_hosted_deployment = lambda: True
        cfg.telemetry_is_disabled = lambda: False

        models = types.ModuleType("tfc.deployment_telemetry.models")

        class _FakeQS:
            def first(self):
                return {"instance_id": inst_id, "instance_secret": "s" * 32}

        class _FakeState:
            objects = types.SimpleNamespace(values=lambda *a: _FakeQS())

        models.DeploymentTelemetryState = _FakeState

        payloads = types.ModuleType("tfc.deployment_telemetry.payloads")
        payloads.build_full_registration_payload = lambda *a: {}
        payloads.build_heartbeat_payload = lambda *a: {}
        payloads.build_minimal_registration_payload = lambda *a: {}

        state_mod = types.ModuleType("tfc.deployment_telemetry.state")
        state_mod.get_or_create_telemetry_state = lambda: None

        sys.modules["tfc.deployment_telemetry"] = types.ModuleType(
            "tfc.deployment_telemetry"
        )
        sys.modules["tfc.deployment_telemetry.buffer"] = buf
        sys.modules["tfc.deployment_telemetry.collectors"] = collectors
        sys.modules["tfc.deployment_telemetry.config"] = cfg
        sys.modules["tfc.deployment_telemetry.models"] = models
        sys.modules["tfc.deployment_telemetry.payloads"] = payloads
        sys.modules["tfc.deployment_telemetry.state"] = state_mod
        sys.modules["tfc.deployment_telemetry.transport"] = transport

        spec = importlib.util.spec_from_file_location(
            "tfc.deployment_telemetry.sender", SENDER_PATH
        )
        sender = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sender)
        sender._record_heartbeat_attempt = lambda uid: attempted.append(uid)
        sender._record_heartbeat_success = lambda p: succeeded.append(p)

        # Case 1: w1 returns 400 (permanent 4xx -> deleted & skipped), w2 returns 200 (sent & deleted)
        responses = iter(
            [
                transport.TelemetryResponse(ok=False, status_code=400),
                transport.TelemetryResponse(ok=True, status_code=200),
            ]
        )
        with mock.patch.object(sender, "TelemetryClient") as client_cls:
            client_cls.return_value.post.side_effect = lambda path, payload: next(
                responses
            )
            sent_count, flush_complete = sender._flush_buffer()

        assert sent_count == 1
        assert flush_complete is True
        assert deleted == ["w1.json", "w2.json"]
        assert succeeded == [w2_payload]

        # Case 2: w1 returns 503 (transient -> NOT deleted, flush stops for retry)
        deleted.clear()
        succeeded.clear()
        with mock.patch.object(sender, "TelemetryClient") as client_cls:
            client_cls.return_value.post.return_value = transport.TelemetryResponse(
                ok=False, status_code=503
            )
            sent_count, flush_complete = sender._flush_buffer()

        assert sent_count == 0
        assert flush_complete is False
        assert deleted == []
        assert succeeded == []

        # Case 3: w1 returns 429 (retryable 4xx -> NOT deleted, flush stops for retry)
        with mock.patch.object(sender, "TelemetryClient") as client_cls:
            client_cls.return_value.post.return_value = transport.TelemetryResponse(
                ok=False, status_code=429
            )
            sent_count, flush_complete = sender._flush_buffer()

        assert sent_count == 0
        assert flush_complete is False
        assert deleted == []

        # Case 4: w1 returns 401/403 (auth error -> NOT deleted, flush stops so secret can be fixed)
        for auth_status in (401, 403):
            deleted.clear()
            succeeded.clear()
            with mock.patch.object(sender, "TelemetryClient") as client_cls:
                client_cls.return_value.post.return_value = transport.TelemetryResponse(
                    ok=False, status_code=auth_status
                )
                sent_count, flush_complete = sender._flush_buffer()

            assert sent_count == 0
            assert flush_complete is False
            assert deleted == []
            assert succeeded == []
    finally:
        for k in list(sys.modules):
            if k.startswith("tfc.deployment_telemetry") and k not in saved:
                sys.modules.pop(k, None)
        for k, v in saved.items():
            if v is not None:
                sys.modules[k] = v
