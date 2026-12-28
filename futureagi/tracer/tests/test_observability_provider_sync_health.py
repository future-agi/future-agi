"""Tests for voice observability provider sync health, backoff, and serializer visibility."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from model_hub.models.ai_model import AIModel
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project
from tracer.serializers.observability_provider import ObservabilityProviderSerializer
from tracer.services.observability_providers import (
    ObservabilityService,
    VapiConfigurationError,
)
from tracer.utils import observability_provider as provider_utils


class _FakeRows:
    """In-memory CAS stub matching ObservabilityProvider.all_objects.using().filter()."""

    def __init__(self, store: dict[str, dict]) -> None:
        self._store = store
        self._expected = None
        self._id = None

    def using(self, alias: str) -> _FakeRows:
        return self

    def filter(self, **kwargs) -> _FakeRows:
        clone = _FakeRows(self._store)
        clone._id = kwargs.get("id", self._id)
        clone._expected = kwargs.get("poll_state", self._expected)
        return clone

    def values_list(self, field: str) -> _FakeRows:
        return self

    def first(self):
        key = str(self._id)
        if key not in self._store:
            return None
        return (self._store[key],)

    def update(self, **kwargs) -> int:
        key = str(self._id)
        if key not in self._store:
            return 0
        if self._expected is not None and self._store[key] != self._expected:
            return 0
        self._store[key] = kwargs["poll_state"]
        return 1


def test_record_sync_error_increments_failures_and_sets_exponential_backoff(
    monkeypatch,
):
    monkeypatch.setattr(
        ObservabilityService, "_get_agent_definition", staticmethod(lambda _p: None)
    )
    provider_id = uuid.uuid4()
    store = {str(provider_id): {"retell": {"watermark": "2026-12-01T00:00:00Z"}}}
    monkeypatch.setattr(
        provider_utils,
        "ObservabilityProvider",
        SimpleNamespace(all_objects=_FakeRows(store)),
    )

    t0 = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    provider = SimpleNamespace(id=provider_id, poll_state=store[str(provider_id)])

    h1 = provider_utils._record_provider_sync_error(provider, "auth_failed", now=t0)
    assert h1["status"] == "error"
    assert h1["last_error_code"] == "auth_failed"
    assert h1["consecutive_failures"] == 1
    assert h1["next_retry_at"] is None
    assert store[str(provider_id)]["retell"] == {"watermark": "2026-12-01T00:00:00Z"}

    provider.poll_state = store[str(provider_id)]
    h2 = provider_utils._record_provider_sync_error(
        provider, "auth_failed", now=t0 + timedelta(minutes=5)
    )
    assert h2["consecutive_failures"] == 2
    assert h2["next_retry_at"] is None

    provider.poll_state = store[str(provider_id)]
    t3 = t0 + timedelta(minutes=10)
    h3 = provider_utils._record_provider_sync_error(provider, "auth_failed", now=t3)
    assert h3["consecutive_failures"] == 3
    assert (
        h3["next_retry_at"]
        == (t3 + provider_utils.PROVIDER_ERROR_BACKOFF_BASE).isoformat()
    )

    provider.poll_state = store[str(provider_id)]
    t4 = t3 + timedelta(minutes=15)
    h4 = provider_utils._record_provider_sync_error(provider, "auth_failed", now=t4)
    assert h4["consecutive_failures"] == 4
    assert (
        h4["next_retry_at"]
        == (t4 + provider_utils.PROVIDER_ERROR_BACKOFF_BASE * 2).isoformat()
    )


def test_record_sync_success_resets_error_and_backoff_preserving_retell_state(
    monkeypatch,
):
    monkeypatch.setattr(
        ObservabilityService, "_get_agent_definition", staticmethod(lambda _p: None)
    )
    provider_id = uuid.uuid4()
    t0 = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    store = {
        str(provider_id): {
            "retell": {"cursor": "abc"},
            "sync_health": {
                "status": "error",
                "last_error_code": "auth_failed",
                "last_error_at": t0.isoformat(),
                "last_success_at": None,
                "consecutive_failures": 5,
                "next_retry_at": (t0 + timedelta(hours=1)).isoformat(),
            },
        }
    }
    monkeypatch.setattr(
        provider_utils,
        "ObservabilityProvider",
        SimpleNamespace(all_objects=_FakeRows(store)),
    )

    provider = SimpleNamespace(id=provider_id, poll_state=store[str(provider_id)])
    t1 = t0 + timedelta(hours=2)
    health = provider_utils._record_provider_sync_success(provider, now=t1)

    assert health["status"] == "ok"
    assert health["last_error_code"] is None
    assert health["consecutive_failures"] == 0
    assert health["next_retry_at"] is None
    assert health["last_success_at"] == t1.isoformat()
    assert store[str(provider_id)]["retell"] == {"cursor": "abc"}


def test_is_sync_health_in_backoff_respects_window_and_legacy_rows():
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    assert (
        provider_utils._is_sync_health_in_backoff(
            SimpleNamespace(poll_state={}), now=now
        )
        is False
    )
    assert (
        provider_utils._is_sync_health_in_backoff(
            SimpleNamespace(poll_state=None), now=now
        )
        is False
    )
    assert (
        provider_utils._is_sync_health_in_backoff(
            SimpleNamespace(
                poll_state={"sync_health": {"next_retry_at": "not-a-date"}}
            ),
            now=now,
        )
        is False
    )

    future = (now + timedelta(minutes=10)).isoformat()
    past = (now - timedelta(minutes=1)).isoformat()
    assert (
        provider_utils._is_sync_health_in_backoff(
            SimpleNamespace(poll_state={"sync_health": {"next_retry_at": future}}),
            now=now,
        )
        is True
    )
    assert (
        provider_utils._is_sync_health_in_backoff(
            SimpleNamespace(poll_state={"sync_health": {"next_retry_at": past}}),
            now=now,
        )
        is False
    )


def test_fetch_logs_skips_scheduled_poll_in_backoff_but_allows_manual_run(monkeypatch):
    provider_id = uuid.uuid4()
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    provider = SimpleNamespace(
        id=provider_id,
        provider=ProviderChoices.VAPI,
        poll_state={
            "sync_health": {
                "status": "error",
                "last_error_code": "auth_failed",
                "consecutive_failures": 4,
                "next_retry_at": (now + timedelta(minutes=20)).isoformat(),
            }
        },
    )

    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        provider_utils,
        "ObservabilityProvider",
        SimpleNamespace(
            objects=SimpleNamespace(get=lambda id, project__deleted: provider),
            DoesNotExist=ObservabilityProvider.DoesNotExist,
        ),
    )
    monkeypatch.setattr(provider_utils.timezone, "now", lambda: now)

    polled = []
    recorded_successes = []
    monkeypatch.setattr(
        provider_utils,
        "_poll_other_provider",
        lambda p, **kw: polled.append(p.id) or "OK",
    )
    monkeypatch.setattr(
        provider_utils,
        "_record_provider_sync_success",
        lambda p, **kw: recorded_successes.append(p.id) or {},
    )

    # Scheduled poll skips while in backoff
    assert (
        provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=True, start_time=None, end_time=None
        )
        is None
    )
    assert polled == []

    # Manual run (explicit bounds) bypasses backoff
    res = provider_utils.fetch_logs_for_provider(
        provider_id,
        scheduled=False,
        start_time=now - timedelta(hours=1),
        end_time=now,
    )
    assert res == "OK"
    assert polled == [provider_id]


def test_fetch_logs_records_sync_errors_for_vapi_auth_config_and_missing_key(
    monkeypatch,
):
    provider_id = uuid.uuid4()
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    provider = SimpleNamespace(
        id=provider_id,
        provider=ProviderChoices.VAPI,
        poll_state={},
    )
    recorded_errors: list[str] = []
    recorded_successes: list[uuid.UUID] = []

    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        provider_utils,
        "ObservabilityProvider",
        SimpleNamespace(
            objects=SimpleNamespace(get=lambda id, project__deleted: provider),
            DoesNotExist=ObservabilityProvider.DoesNotExist,
        ),
    )
    monkeypatch.setattr(provider_utils.timezone, "now", lambda: now)
    monkeypatch.setattr(
        provider_utils,
        "_record_provider_sync_error",
        lambda p, code, **kw: recorded_errors.append(code),
    )
    monkeypatch.setattr(
        provider_utils,
        "_record_provider_sync_success",
        lambda p, **kw: recorded_successes.append(p.id),
    )

    # 1. Non-Retell 401 HTTPError -> auth_failed
    resp = MagicMock(status_code=401)
    monkeypatch.setattr(
        provider_utils,
        "_poll_other_provider",
        lambda p, **kw: (_ for _ in ()).throw(requests.HTTPError(response=resp)),
    )
    assert (
        provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=True, start_time=None, end_time=None
        )
        is None
    )
    assert recorded_errors == ["auth_failed"]

    # 2. VapiConfigurationError -> configuration_error
    monkeypatch.setattr(
        provider_utils,
        "_poll_other_provider",
        lambda p, **kw: (_ for _ in ()).throw(
            VapiConfigurationError("Vapi API key is not configured")
        ),
    )
    assert (
        provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=True, start_time=None, end_time=None
        )
        is None
    )
    assert recorded_errors == ["auth_failed", "configuration_error"]

    # 2b. Credential-binding refusal before listing must not mutate poll_state
    monkeypatch.setattr(
        provider_utils,
        "_poll_other_provider",
        lambda p, **kw: (_ for _ in ()).throw(
            VapiConfigurationError("Vapi import refused: credential_owner_mismatch")
        ),
    )
    assert (
        provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=True, start_time=None, end_time=None
        )
        is None
    )
    assert recorded_errors == ["auth_failed", "configuration_error"]

    # 3. Missing API key flagged on provider -> missing_api_key (no success recorded)
    def _missing_key_poll(p, **kw):
        p._last_key_validation_error = "missing_api_key"
        return "EMPTY_OUTCOME"

    monkeypatch.setattr(provider_utils, "_poll_other_provider", _missing_key_poll)
    assert (
        provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=True, start_time=None, end_time=None
        )
        == "EMPTY_OUTCOME"
    )
    assert recorded_errors == ["auth_failed", "configuration_error", "missing_api_key"]
    assert recorded_successes == []

    # 4. Clean poll -> records sync success
    def _clean_poll(p, **kw):
        p._last_key_validation_error = None
        return "GOOD_OUTCOME"

    monkeypatch.setattr(provider_utils, "_poll_other_provider", _clean_poll)
    assert (
        provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=True, start_time=None, end_time=None
        )
        == "GOOD_OUTCOME"
    )
    assert recorded_successes == [provider_id]


def test_validate_agent_api_key_marks_error_reason_on_provider(monkeypatch):
    provider = SimpleNamespace(provider=ProviderChoices.ELEVEN_LABS)

    assert (
        ObservabilityService._validate_agent_api_key(None, provider, "ElevenLabs")
        is None
    )
    assert provider._last_key_validation_error == "missing_api_key"

    blank_agent = SimpleNamespace(deleted=False, api_key="   ")
    assert (
        ObservabilityService._validate_agent_api_key(
            blank_agent, provider, "ElevenLabs"
        )
        is None
    )
    assert provider._last_key_validation_error == "missing_api_key"

    good_agent = SimpleNamespace(deleted=False, api_key="sk-valid")
    monkeypatch.setattr(
        "tracer.services.observability_providers._api_key_matches_provider",
        lambda agent, prov: False,
    )
    assert (
        ObservabilityService._validate_agent_api_key(good_agent, provider, "ElevenLabs")
        is None
    )
    assert provider._last_key_validation_error == "provider_mismatch"

    monkeypatch.setattr(
        "tracer.services.observability_providers._api_key_matches_provider",
        lambda agent, prov: True,
    )
    assert (
        ObservabilityService._validate_agent_api_key(good_agent, provider, "ElevenLabs")
        == "sk-valid"
    )
    assert provider._last_key_validation_error is None


@pytest.mark.django_db
def test_serializer_exposes_sync_health_and_clears_backoff_on_update(
    organization, workspace
):
    project = Project.no_workspace_objects.create(
        name=f"sync-health-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    provider = ObservabilityProvider.all_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
        last_fetched_at=now,
        poll_state={
            "sync_health": {
                "status": "error",
                "last_error_code": "auth_failed",
                "last_error_at": now.isoformat(),
                "last_success_at": None,
                "consecutive_failures": 4,
                "next_retry_at": (now + timedelta(minutes=20)).isoformat(),
            }
        },
    )

    data = ObservabilityProviderSerializer(provider).data
    assert "poll_state" not in data
    assert data["last_fetched_at"] is not None
    assert data["sync_health"]["status"] == "error"
    assert data["sync_health"]["last_error_code"] == "auth_failed"
    assert data["sync_health"]["consecutive_failures"] == 4

    # Updating the provider clears backoff so polling resumes on the next cycle.
    serializer = ObservabilityProviderSerializer(
        provider,
        data={"metadata": {"assistant_id": "reconnected"}},
        partial=True,
    )
    assert serializer.is_valid(), serializer.errors
    updated = serializer.save()
    updated.refresh_from_db()
    assert updated.poll_state["sync_health"]["next_retry_at"] is None
    assert updated.poll_state["sync_health"]["consecutive_failures"] == 0


def test_record_sync_error_reads_fresh_db_state_inside_cas_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ObservabilityService, "_get_agent_definition", staticmethod(lambda _p: None)
    )
    """A stale in-memory provider row must not overwrite a concurrent DB backoff reset."""
    provider_id = "prov-cas-fresh"
    store = {
        provider_id: {
            "sync_health": {
                "status": "error",
                "consecutive_failures": 0,
                "next_retry_at": None,
                "last_success_at": None,
            }
        }
    }
    monkeypatch.setattr(
        provider_utils.ObservabilityProvider.all_objects,
        "using",
        lambda _alias: _FakeRows(store),
    )
    stale_provider = SimpleNamespace(
        id=provider_id,
        poll_state={"sync_health": {"consecutive_failures": 5}},
    )
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    updated = provider_utils._record_provider_sync_error(
        stale_provider, "auth_failed", now=now
    )
    assert updated["consecutive_failures"] == 1
    assert store[provider_id]["sync_health"]["consecutive_failures"] == 1


def test_fetch_logs_does_not_record_success_on_none_outcome_and_clears_on_manual_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_id = uuid.uuid4()
    provider = SimpleNamespace(
        id=provider_id,
        provider=ProviderChoices.RETELL,
        poll_state={},
        _last_key_validation_error=None,
    )
    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        provider_utils,
        "ObservabilityProvider",
        SimpleNamespace(
            objects=SimpleNamespace(get=lambda id, project__deleted: provider),
            DoesNotExist=ObservabilityProvider.DoesNotExist,
        ),
    )
    recorded_successes: list[str] = []
    recorded_errors: list[str] = []

    def _rec_ok(_p, **_kw):
        recorded_successes.append("ok")
        return {}

    def _rec_err(_p, code, **_kw):
        recorded_errors.append(code)
        return {}

    monkeypatch.setattr(provider_utils, "_record_provider_sync_success", _rec_ok)
    monkeypatch.setattr(provider_utils, "_record_provider_sync_error", _rec_err)

    monkeypatch.setattr(provider_utils, "_poll_retell_provider", lambda p, **kw: None)
    assert (
        provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=True, start_time=None, end_time=None
        )
        is None
    )
    assert recorded_successes == []
    assert recorded_errors == ["sync_failed"]

    monkeypatch.setattr(provider_utils, "_manual_retell_run", lambda p, **kw: "SYNCED")
    assert (
        provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=False, start_time=None, end_time=None
        )
        == "SYNCED"
    )
    assert recorded_successes == ["ok"]


def test_set_enabled_clears_sync_backoff_and_serializer_keeps_fields_read_only() -> (
    None
):
    row = ObservabilityProvider(
        provider=ProviderChoices.VAPI,
        enabled=False,
        poll_state={
            "sync_health": {
                "status": "error",
                "consecutive_failures": 4,
                "next_retry_at": "2026-12-19T18:00:00+00:00",
            }
        },
    )
    fields = row.set_enabled(True)
    assert "poll_state" in fields
    assert row.poll_state["sync_health"]["consecutive_failures"] == 0
    assert row.poll_state["sync_health"]["next_retry_at"] is None

    assert "sync_health" in ObservabilityProviderSerializer.Meta.read_only_fields
    assert "last_fetched_at" in ObservabilityProviderSerializer.Meta.read_only_fields
    ser = ObservabilityProviderSerializer(
        data={
            "provider": ProviderChoices.VAPI,
            "sync_health": {"status": "ok", "consecutive_failures": 0},
            "last_fetched_at": "2026-12-19T00:00:00Z",
        },
        partial=True,
    )
    assert ser.is_valid(), ser.errors
    assert "sync_health" not in ser.validated_data
    assert "last_fetched_at" not in ser.validated_data


def test_retell_backoff_skip_does_not_record_sync_success(monkeypatch) -> None:
    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled",
        lambda: True,
    )
    provider_id = uuid.uuid4()
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    provider = SimpleNamespace(
        id=provider_id,
        provider=ProviderChoices.RETELL,
        enabled=True,
        poll_state={
            "retell": {"backoff_until": (now + timedelta(minutes=15)).isoformat()},
            "sync_health": {
                "status": "error",
                "last_error_code": "sync_failed",
                "consecutive_failures": 2,
                "next_retry_at": None,
            },
        },
        last_fetched_at=now,
    )
    monkeypatch.setattr(
        provider_utils,
        "ObservabilityProvider",
        SimpleNamespace(
            objects=SimpleNamespace(get=lambda id, project__deleted: provider),
            DoesNotExist=ObservabilityProvider.DoesNotExist,
        ),
    )
    monkeypatch.setattr(provider_utils.timezone, "now", lambda: now)

    recorded_successes: list[str] = []
    recorded_errors: list[str] = []

    def _rec_ok(_p, **_kw):
        recorded_successes.append("ok")
        return {}

    def _rec_err(_p, code, **_kw):
        recorded_errors.append(code)
        return {}

    monkeypatch.setattr(provider_utils, "_record_provider_sync_success", _rec_ok)
    monkeypatch.setattr(provider_utils, "_record_provider_sync_error", _rec_err)

    outcome = provider_utils.fetch_logs_for_provider(
        provider_id, scheduled=True, start_time=None, end_time=None
    )

    assert outcome == provider_utils.StoreOutcome(0, 0, 0)
    assert recorded_successes == []
    assert recorded_errors == []
    assert provider.poll_state["sync_health"]["status"] == "error"


def test_manual_sync_records_key_validation_error_instead_of_ok(monkeypatch) -> None:
    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled",
        lambda: True,
    )
    provider_id = uuid.uuid4()
    provider = SimpleNamespace(
        id=provider_id,
        provider=ProviderChoices.VAPI,
        enabled=True,
        poll_state={},
        last_fetched_at=None,
    )
    monkeypatch.setattr(
        provider_utils,
        "ObservabilityProvider",
        SimpleNamespace(
            objects=SimpleNamespace(get=lambda id, project__deleted: provider),
            DoesNotExist=ObservabilityProvider.DoesNotExist,
        ),
    )

    def _fake_poll_other(p, **kw):
        p.__dict__["_last_key_validation_error"] = "missing_api_key"
        return 0

    monkeypatch.setattr(provider_utils, "_poll_other_provider", _fake_poll_other)
    recorded_successes: list[str] = []
    recorded_errors: list[str] = []

    def _rec_ok(_p, **_kw):
        recorded_successes.append("ok")
        return {}

    def _rec_err(_p, code, **_kw):
        recorded_errors.append(code)
        return {}

    monkeypatch.setattr(provider_utils, "_record_provider_sync_success", _rec_ok)
    monkeypatch.setattr(provider_utils, "_record_provider_sync_error", _rec_err)

    provider_utils.fetch_logs_for_provider(
        provider_id, scheduled=False, start_time=None, end_time=None
    )

    assert recorded_successes == []
    assert recorded_errors == ["missing_api_key"]


def test_credential_change_clears_sync_backoff_on_next_poll(monkeypatch) -> None:
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    agent = SimpleNamespace(
        id=uuid.uuid4(),
        api_key="old-broken-key",
        provider="vapi",
        deleted=False,
        updated_at=now,
    )
    provider = SimpleNamespace(
        id=uuid.uuid4(),
        provider=ProviderChoices.VAPI,
        enabled=True,
        metadata={"assistant_id": "a1"},
        poll_state={},
    )
    monkeypatch.setattr(
        ObservabilityService,
        "_get_agent_definition",
        staticmethod(lambda _p: agent),
    )
    old_fp = provider_utils._credential_fingerprint(provider)
    provider.poll_state = {
        "sync_health": {
            "status": "error",
            "last_error_code": "auth_failed",
            "consecutive_failures": 4,
            "next_retry_at": (now + timedelta(hours=2)).isoformat(),
            "credential_fingerprint": old_fp,
        }
    }

    # Unchanged credentials stay in backoff.
    assert provider_utils._is_sync_health_in_backoff(provider, now=now) is True

    # Rotating the API key on the linked agent clears backoff immediately.
    agent.api_key = "new-valid-key"
    cleared_updates: list[dict] = []

    def _fake_update(_pid, build_health):
        updated = build_health(dict(provider.poll_state["sync_health"]))
        cleared_updates.append(updated)
        return updated

    monkeypatch.setattr(provider_utils, "_update_sync_health", _fake_update)

    assert provider_utils._is_sync_health_in_backoff(provider, now=now) is False
    assert len(cleared_updates) == 1
    assert cleared_updates[0]["next_retry_at"] is None
    assert cleared_updates[0]["consecutive_failures"] == 0
    assert provider.poll_state["sync_health"]["next_retry_at"] is None


def test_retell_window_restart_vs_stuck_branches_sync_health(
    monkeypatch,
) -> None:
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled", lambda: True
    )
    monkeypatch.setattr(
        provider_utils, "_is_sync_health_in_backoff", lambda *_a, **_kw: False
    )
    monkeypatch.setattr(provider_utils, "_write_retell_state", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        provider_utils, "_credential_fingerprint", lambda _p: "fp-retell"
    )

    def _run_case(
        *,
        bootstrapped: bool,
        window: dict,
        fetch_page,
    ) -> SimpleNamespace:
        provider_id = uuid.uuid4()
        retell_state: dict = {"window": window}
        if bootstrapped:
            retell_state["bootstrapped"] = True
        provider = SimpleNamespace(
            id=provider_id,
            provider=ProviderChoices.RETELL,
            enabled=True,
            last_fetched_at=now - timedelta(hours=2),
            poll_state={"retell": retell_state},
            metadata={},
        )

        def _fake_update_sync_health(_pid, build_health):
            existing = dict(provider.poll_state.get("sync_health") or {})
            updated = build_health(existing)
            provider.poll_state = {**provider.poll_state, "sync_health": updated}
            return updated

        monkeypatch.setattr(
            provider_utils,
            "ObservabilityProvider",
            SimpleNamespace(
                objects=SimpleNamespace(get=lambda id, project__deleted: provider),
                DoesNotExist=provider_utils.ObservabilityProvider.DoesNotExist,
            ),
        )
        monkeypatch.setattr(
            provider_utils, "_update_sync_health", _fake_update_sync_health
        )
        monkeypatch.setattr(
            ObservabilityService,
            "fetch_retell_page",
            staticmethod(fetch_page),
        )
        result = provider_utils.fetch_logs_for_provider(
            provider_id, scheduled=True, start_time=None, end_time=None
        )
        assert result is None
        return provider

    # 1. Plain page_cap restart below RETELL_MAX_WINDOW_RESTARTS: routine restart,
    #    must NOT increment consecutive_failures.
    plain_window = provider_utils._new_window(
        now - timedelta(hours=1), now, opened_at_hint=False, narrowed=False
    )
    plain_window["pages_stored"] = provider_utils.RETELL_MAX_PAGES_PER_WINDOW - 1
    plain_window["restarts"] = 0
    plain_provider = _run_case(
        bootstrapped=True,
        window=plain_window,
        fetch_page=lambda *_a, **_kw: SimpleNamespace(
            listing_id="lst-plain",
            has_more=True,
            digest="d-plain",
            calls=[],
            indices=[],
        ),
    )
    assert plain_provider.poll_state.get("sync_health") is None

    # 2. Terminal bootstrap_stuck branch: must record sync_failed and increment failures.
    bootstrap_window = provider_utils._new_window(
        None, now, opened_at_hint=False, narrowed=False
    )
    bootstrap_window["restarts"] = provider_utils.RETELL_MAX_WINDOW_RESTARTS - 1
    bootstrap_window["skip"] = 0

    def _reject_cursor(*_a, **_kw):
        raise provider_utils.RetellCursorRejected(cause="cursor_rejected")

    bootstrap_provider = _run_case(
        bootstrapped=False,
        window=bootstrap_window,
        fetch_page=_reject_cursor,
    )
    bootstrap_health = bootstrap_provider.poll_state["sync_health"]
    assert bootstrap_health["status"] == "error"
    assert bootstrap_health["last_error_code"] == "sync_failed"
    assert bootstrap_health["consecutive_failures"] == 1

    # 3. Terminal retell_window_stuck branch: must record sync_failed and increment failures.
    stuck_window = provider_utils._new_window(
        now - provider_utils.RETELL_MIN_WINDOW,
        now,
        opened_at_hint=False,
        narrowed=True,
    )
    stuck_window["pages_stored"] = provider_utils.RETELL_MAX_PAGES_PER_WINDOW - 1
    stuck_window["restarts"] = provider_utils.RETELL_MAX_WINDOW_RESTARTS - 1
    stuck_window["skip"] = 0
    stuck_provider = _run_case(
        bootstrapped=True,
        window=stuck_window,
        fetch_page=lambda *_a, **_kw: SimpleNamespace(
            listing_id="lst-stuck",
            has_more=True,
            digest="d-stuck",
            calls=[],
            indices=[],
        ),
    )
    stuck_health = stuck_provider.poll_state["sync_health"]
    assert stuck_health["status"] == "error"
    assert stuck_health["last_error_code"] == "sync_failed"
    assert stuck_health["consecutive_failures"] == 1


def test_active_version_switch_clears_sync_backoff_on_next_poll(monkeypatch) -> None:
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    v1 = SimpleNamespace(
        id=uuid.uuid4(),
        api_key="bad-version-key",
        secret_ref_id=None,
        updated_at=now,
    )
    v2 = SimpleNamespace(
        id=uuid.uuid4(),
        api_key="good-version-key",
        secret_ref_id=None,
        updated_at=now + timedelta(minutes=5),
    )
    agent = SimpleNamespace(
        id=uuid.uuid4(),
        api_key="unchanged-agent-key",
        provider="vapi",
        deleted=False,
        updated_at=now,
        active_version=v1,
    )
    provider = SimpleNamespace(
        id=uuid.uuid4(),
        provider=ProviderChoices.VAPI,
        enabled=True,
        metadata={"assistant_id": "a1"},
        poll_state={},
    )
    monkeypatch.setattr(
        ObservabilityService,
        "_get_agent_definition",
        staticmethod(lambda _p: agent),
    )
    old_fp = provider_utils._credential_fingerprint(provider)
    provider.poll_state = {
        "sync_health": {
            "status": "error",
            "last_error_code": "auth_failed",
            "consecutive_failures": 4,
            "next_retry_at": (now + timedelta(hours=2)).isoformat(),
            "credential_fingerprint": old_fp,
        }
    }

    assert provider_utils._is_sync_health_in_backoff(provider, now=now) is True

    agent.active_version = v2
    cleared_updates: list[dict] = []

    def _fake_update(_pid, build_health):
        updated = build_health(dict(provider.poll_state["sync_health"]))
        cleared_updates.append(updated)
        return updated

    monkeypatch.setattr(provider_utils, "_update_sync_health", _fake_update)

    assert provider_utils._is_sync_health_in_backoff(provider, now=now) is False
    assert len(cleared_updates) == 1
    assert cleared_updates[0]["next_retry_at"] is None
    assert cleared_updates[0]["consecutive_failures"] == 0


def test_twilio_key_without_colon_records_configuration_error(monkeypatch):
    from tracer.services import observability_providers as ops

    agent = SimpleNamespace(provider="twilio", api_key="ACxxxxnocolon", assistant_id="")
    provider = SimpleNamespace(
        id=uuid.uuid4(),
        provider=ProviderChoices.TWILIO,
        agent_definition=agent,
    )
    monkeypatch.setattr(
        ops.requests,
        "get",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("HTTP unexpected")),
    )

    assert ObservabilityService._fetch_twilio_logs(provider) == []
    assert provider._last_key_validation_error == "configuration_error"


def test_scheduled_poll_with_key_error_records_error_and_keeps_watermark(monkeypatch):
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    provider_id = uuid.uuid4()
    provider = SimpleNamespace(
        id=provider_id,
        provider=ProviderChoices.BLAND,
        last_fetched_at=now - timedelta(days=2),
        poll_state={},
    )
    recorded_errors: list[str] = []
    recorded_successes: list[uuid.UUID] = []
    watermark_calls: list[tuple] = []
    store_calls: list[tuple] = []

    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        provider_utils,
        "ObservabilityProvider",
        SimpleNamespace(
            objects=SimpleNamespace(get=lambda id, project__deleted: provider),
            DoesNotExist=ObservabilityProvider.DoesNotExist,
        ),
    )
    monkeypatch.setattr(provider_utils.timezone, "now", lambda: now)
    monkeypatch.setattr(
        provider_utils,
        "_record_provider_sync_error",
        lambda p, code, **kw: recorded_errors.append(code),
    )
    monkeypatch.setattr(
        provider_utils,
        "_record_provider_sync_success",
        lambda p, **kw: recorded_successes.append(p.id),
    )
    monkeypatch.setattr(
        provider_utils,
        "_advance_watermark",
        lambda pid, end: watermark_calls.append((pid, end)),
    )
    monkeypatch.setattr(
        provider_utils,
        "process_and_store_logs",
        lambda logs, p, **kw: (
            store_calls.append((logs, p)) or provider_utils.StoreOutcome(0, 0, 0)
        ),
    )

    def fake_get_call_logs(provider, **_kw):
        provider.__dict__["_last_key_validation_error"] = "missing_api_key"
        return []

    monkeypatch.setattr(ObservabilityService, "get_call_logs", fake_get_call_logs)

    result = provider_utils.fetch_logs_for_provider(
        provider_id, scheduled=True, start_time=None, end_time=None
    )

    assert result is None
    assert recorded_errors == ["missing_api_key"]
    assert recorded_successes == []
    assert watermark_calls == []
    assert store_calls == []


@pytest.mark.django_db
def test_fetch_observability_logs_and_single_fetch_skip_deleted_project(
    monkeypatch, project, organization, workspace
):
    from tracer.models.observability_provider import (
        ObservabilityProvider,
        ProviderChoices,
    )
    from tracer.models.project import Project

    dead_project = Project.no_workspace_objects.create(
        name="Deleted voice project",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    live_provider = ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    dead_provider = ObservabilityProvider.no_workspace_objects.create(
        project=dead_project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    Project.no_workspace_objects.filter(pk=dead_project.pk).update(deleted=True)

    polled_ids = []
    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        provider_utils,
        "fetch_logs_for_provider",
        lambda pid, **_kw: (
            polled_ids.append(pid) or provider_utils.StoreOutcome(0, 0, 0)
        ),
    )

    provider_utils.fetch_observability_logs._original_func()

    assert live_provider.id in polled_ids
    assert dead_provider.id not in polled_ids


@pytest.mark.django_db
def test_fetch_logs_for_provider_ignores_deleted_project(
    monkeypatch, organization, workspace
):
    from tracer.models.observability_provider import (
        ObservabilityProvider,
        ProviderChoices,
    )
    from tracer.models.project import Project

    dead_project = Project.no_workspace_objects.create(
        name="Deleted manual poll project",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    dead_provider = ObservabilityProvider.no_workspace_objects.create(
        project=dead_project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    Project.no_workspace_objects.filter(pk=dead_project.pk).update(deleted=True)

    monkeypatch.setattr(
        "tracer.services.collector_ingest.provider_import_poll_enabled",
        lambda: True,
    )
    vendor_called = []
    monkeypatch.setattr(
        ObservabilityService,
        "get_call_logs",
        lambda *_a, **_kw: vendor_called.append(True) or [],
    )

    result = provider_utils.fetch_logs_for_provider(
        dead_provider.id, scheduled=False, start_time=None, end_time=None
    )

    assert result is None
    assert vendor_called == []
