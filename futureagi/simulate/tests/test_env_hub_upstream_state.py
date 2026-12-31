"""Tests for upstream pin materialization state machine (`state.py`)."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from django.utils import timezone

from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers.contracts import (
    UpstreamErrorCode,
    UpstreamIndexError,
)
from simulate.services.env_hub.importers.state import (
    deterministic_workflow_id,
    record_pin_use,
    request_materialization,
)

SHA_A = "c" * 40


@dataclass
class SpyMaterializer:
    calls: list[str] = field(default_factory=list)

    def request(self, pin: EnvHubUpstreamPin) -> str:
        self.calls.append(str(pin.id))
        return f"temporal-wf-{len(self.calls)}-{pin.id}"


def _make_pin(
    *,
    tier: UpstreamStorageTier = UpstreamStorageTier.LONG_TAIL,
    state: UpstreamPinState = UpstreamPinState.POINTER,
    repo: str = "FineEnvs/state-sample",
    tombstoned: bool = False,
) -> EnvHubUpstreamPin:
    return EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=repo,
        revision=SHA_A,
        tier=tier,
        state=state,
        tombstoned_at=timezone.now() if tombstoned else None,
        tombstone_reason="upstream_gone" if tombstoned else "",
    )


@pytest.mark.django_db
def test_request_materialization_transitions_and_is_idempotent() -> None:
    mat = SpyMaterializer()
    pin = _make_pin(tier=UpstreamStorageTier.LONG_TAIL, state=UpstreamPinState.POINTER)

    updated, wf_id = request_materialization(pin, materializer=mat)
    assert updated.state == UpstreamPinState.MATERIALIZING
    assert updated.materialize_attempts == 1
    assert updated.last_used_at is not None
    assert wf_id == deterministic_workflow_id(pin)
    assert len(mat.calls) == 1

    # Second call while MATERIALIZING returns same workflow id without re-requesting.
    updated2, wf_id2 = request_materialization(updated, materializer=mat)
    assert updated2.state == UpstreamPinState.MATERIALIZING
    assert updated2.materialize_attempts == 1
    assert wf_id2 == wf_id
    assert len(mat.calls) == 1

    # Also idempotent while CERTIFYING.
    EnvHubUpstreamPin.objects.filter(pk=pin.pk).update(state=UpstreamPinState.CERTIFYING)
    pin.refresh_from_db()
    updated3, wf_id3 = request_materialization(pin, materializer=mat)
    assert updated3.state == UpstreamPinState.CERTIFYING
    assert wf_id3 == wf_id
    assert len(mat.calls) == 1


@pytest.mark.django_db
def test_request_materialization_sealed_is_noop_and_touches_last_used() -> None:
    mat = SpyMaterializer()
    pin = _make_pin(tier=UpstreamStorageTier.LONG_TAIL, state=UpstreamPinState.SEALED)
    assert pin.last_used_at is None

    updated, wf_id = request_materialization(pin, materializer=mat)
    assert updated.state == UpstreamPinState.SEALED
    assert wf_id is None
    assert updated.last_used_at is not None
    assert mat.calls == []


@pytest.mark.django_db
def test_request_materialization_hard_forbids_tier3() -> None:
    mat = SpyMaterializer()
    pin = _make_pin(tier=UpstreamStorageTier.BYO, state=UpstreamPinState.POINTER)

    with pytest.raises(UpstreamIndexError) as exc_info:
        request_materialization(pin, materializer=mat)
    assert exc_info.value.code is UpstreamErrorCode.LICENSE_REFUSED
    assert exc_info.value.status_code == 409
    assert mat.calls == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "state,tombstoned",
    [
        (UpstreamPinState.REFUSED, False),
        (UpstreamPinState.TOMBSTONED, False),
        (UpstreamPinState.POINTER, True),
        (UpstreamPinState.SEALED, True),
    ],
)
def test_request_materialization_forbids_terminal_or_tombstoned_pins(
    state: UpstreamPinState,
    tombstoned: bool,
) -> None:
    mat = SpyMaterializer()
    pin = _make_pin(
        tier=UpstreamStorageTier.LONG_TAIL,
        state=state,
        tombstoned=tombstoned,
    )

    with pytest.raises(UpstreamIndexError) as exc_info:
        request_materialization(pin, materializer=mat)
    assert exc_info.value.code is UpstreamErrorCode.UPSTREAM_GONE
    assert exc_info.value.status_code == 410
    assert mat.calls == []
    pin.refresh_from_db()
    assert pin.last_used_at is None


@pytest.mark.django_db
def test_request_materialization_transitions_to_failed_on_dispatch_error_and_allows_retry() -> None:
    class _FailingMaterializer:
        def request(self, pin: EnvHubUpstreamPin) -> str:
            raise RuntimeError("temporal unreachable token=hf_secret1234567890")

    pin = _make_pin(
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.POINTER,
        repo="FineEnvs/dispatch-error",
    )
    with pytest.raises(RuntimeError, match="temporal unreachable"):
        request_materialization(pin, materializer=_FailingMaterializer())

    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.FAILED
    assert pin.last_error_code == "DISPATCH_FAILED"
    assert "temporal unreachable" in pin.last_error_message
    assert "hf_secret1234567890" not in pin.last_error_message
    assert pin.prepare_started_at is not None

    # Explicit retry from FAILED dispatches again and clears previous errors.
    mat = SpyMaterializer()
    retried, wf_id = request_materialization(pin, materializer=mat)
    assert retried.state == UpstreamPinState.MATERIALIZING
    assert retried.materialize_attempts == 2
    assert retried.last_error_code == ""
    assert retried.last_error_message == ""
    assert wf_id == deterministic_workflow_id(pin)
    assert len(mat.calls) == 1


@pytest.mark.django_db
def test_request_materialization_redispatches_stale_materializing_pin() -> None:
    from datetime import timedelta

    mat = SpyMaterializer()
    pin = _make_pin(
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.MATERIALIZING,
        repo="FineEnvs/stale-retry",
    )
    stale_started = timezone.now() - timedelta(minutes=60)
    EnvHubUpstreamPin.objects.filter(pk=pin.pk).update(
        prepare_started_at=stale_started,
        materialize_attempts=1,
    )
    pin.refresh_from_db()

    updated, wf_id = request_materialization(pin, materializer=mat)
    assert updated.state == UpstreamPinState.MATERIALIZING
    assert updated.materialize_attempts == 2
    assert updated.prepare_started_at is not None
    assert updated.prepare_started_at > stale_started
    assert wf_id == deterministic_workflow_id(pin)
    assert len(mat.calls) == 1


@pytest.mark.django_db
def test_record_pin_use_updates_last_used_at() -> None:
    pin = _make_pin()
    assert pin.last_used_at is None

    record_pin_use(pin.id)
    pin.refresh_from_db()
    assert pin.last_used_at is not None
