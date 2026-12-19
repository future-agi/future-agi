"""Unit tests for idempotent same-digest early return in ingest_result_receipt."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from simulate.services import hosted_harness_ingestion as ingestion


def _signed_receipt(
    *,
    job_id: str = "job-1",
    attempt_id: str = "att-1",
    scenario_key: str = "sc-1",
    scenario_id: str = "scen-1",
    status: str = "completed",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": job_id,
        "attempt_id": attempt_id,
        "scenario_key": scenario_key,
        "scenario_id": scenario_id,
        "status": status,
        "sub_goals": [],
        "evaluations": [],
        "call": None,
        "failure": None,
    }
    body["digest"] = ingestion.canonical_digest(body)
    return body


def _wire_ingestion_fakes(
    monkeypatch,
    *,
    existing_receipt=None,
    needs_modality_repair: bool = False,
    needs_recovered_media: bool = False,
) -> dict[str, Any]:
    job = SimpleNamespace(
        id="job-1", payload={"metadata": {"policy_routed_seen": True}}
    )
    attempt = SimpleNamespace(
        id="att-1",
        job=job,
        job_id=job.id,
        attempt_number=1,
        cleanup_verified_at=None,
    )
    registration = SimpleNamespace(
        scenario_id="scen-1",
        job=job,
        call_execution=SimpleNamespace(
            simulation_call_type="text",
            call_metadata={},
        ),
    )

    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value = attempt_qs
    attempt_qs.select_related.return_value = attempt_qs
    attempt_qs.get.return_value = attempt

    exec_qs = MagicMock()
    exec_qs.select_related.return_value = exec_qs
    exec_qs.select_for_update.return_value = exec_qs
    exec_qs.filter.return_value = exec_qs
    exec_qs.first.return_value = None

    scen_qs = MagicMock()
    scen_qs.select_related.return_value = scen_qs
    scen_qs.select_for_update.return_value = scen_qs
    scen_qs.get.return_value = registration

    created_receipt = SimpleNamespace(id="rec-new", digest="new", attempt_number=1)
    receipt_qs = MagicMock()
    receipt_qs.select_for_update.return_value = receipt_qs
    receipt_qs.filter.return_value = receipt_qs
    receipt_qs.first.return_value = existing_receipt
    receipt_qs.create.return_value = created_receipt

    monkeypatch.setattr(ingestion.transaction, "atomic", lambda: nullcontext())
    monkeypatch.setattr(ingestion.transaction, "on_commit", lambda fn, **_kw: fn())
    monkeypatch.setattr(
        ingestion,
        "HostedHarnessAttempt",
        SimpleNamespace(no_workspace_objects=attempt_qs),
    )
    monkeypatch.setattr(
        ingestion,
        "HostedHarnessExecution",
        SimpleNamespace(no_workspace_objects=exec_qs),
    )
    monkeypatch.setattr(
        ingestion,
        "HostedHarnessScenario",
        SimpleNamespace(no_workspace_objects=scen_qs, DoesNotExist=LookupError),
    )
    monkeypatch.setattr(
        ingestion,
        "HostedHarnessReceipt",
        SimpleNamespace(no_workspace_objects=receipt_qs),
    )
    monkeypatch.setattr(ingestion, "_assert_body_binding", lambda *_a, **_kw: None)
    monkeypatch.setattr(ingestion, "_assert_current_attempt", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        ingestion,
        "_receipt_needs_modality_repair",
        lambda *_a, **_kw: needs_modality_repair,
    )
    monkeypatch.setattr(
        ingestion,
        "_receipt_needs_recovered_media",
        lambda *_a, **_kw: needs_recovered_media,
    )

    spies: dict[str, Any] = {
        "assert_artifacts": MagicMock(),
        "apply": MagicMock(),
        "counts": MagicMock(),
        "replay_usage": MagicMock(),
        "receipt_create": receipt_qs.create,
        "created_receipt": created_receipt,
        "attempt": attempt,
    }
    monkeypatch.setattr(
        ingestion, "_assert_receipt_artifacts", spies["assert_artifacts"]
    )
    monkeypatch.setattr(ingestion, "_apply_receipt_to_call", spies["apply"])
    monkeypatch.setattr(ingestion, "update_execution_counts", spies["counts"])

    import simulate.services.harness_usage as harness_usage

    monkeypatch.setattr(harness_usage, "replay_harness_usage", spies["replay_usage"])
    return spies


def test_same_digest_retry_with_repair_existing_false_returns_early_without_reapply_or_artifact_check(
    monkeypatch,
):
    body = _signed_receipt()
    existing = SimpleNamespace(id="rec-1", digest=body["digest"], attempt_number=1)
    spies = _wire_ingestion_fakes(monkeypatch, existing_receipt=existing)

    receipt, created = ingestion.ingest_result_receipt(
        spies["attempt"], body, replay_usage=False, repair_existing=False
    )

    assert created is False
    assert receipt is existing
    spies["assert_artifacts"].assert_not_called()
    spies["apply"].assert_not_called()
    spies["counts"].assert_not_called()
    spies["replay_usage"].assert_not_called()


def test_same_digest_retry_with_explicit_repair_existing_reapplies(monkeypatch):
    body = _signed_receipt()
    existing = SimpleNamespace(id="rec-1", digest=body["digest"], attempt_number=1)
    spies = _wire_ingestion_fakes(monkeypatch, existing_receipt=existing)

    receipt, created = ingestion.ingest_result_receipt(
        spies["attempt"], body, replay_usage=False, repair_existing=True
    )

    assert created is False
    assert receipt is existing
    spies["assert_artifacts"].assert_called_once()
    spies["apply"].assert_called_once()
    spies["counts"].assert_called_once()


def test_same_digest_retry_repairs_when_modality_repair_needed(monkeypatch):
    body = _signed_receipt()
    existing = SimpleNamespace(id="rec-1", digest=body["digest"], attempt_number=1)
    spies = _wire_ingestion_fakes(
        monkeypatch, existing_receipt=existing, needs_modality_repair=True
    )

    receipt, created = ingestion.ingest_result_receipt(
        spies["attempt"], body, replay_usage=False, repair_existing=False
    )

    assert created is False
    assert receipt is existing
    spies["assert_artifacts"].assert_called_once()
    spies["apply"].assert_called_once()
    spies["counts"].assert_called_once()


def test_same_digest_retry_repairs_when_recovered_media_missing(monkeypatch):
    body = _signed_receipt()
    existing = SimpleNamespace(id="rec-1", digest=body["digest"], attempt_number=1)
    spies = _wire_ingestion_fakes(
        monkeypatch, existing_receipt=existing, needs_recovered_media=True
    )

    receipt, created = ingestion.ingest_result_receipt(
        spies["attempt"],
        body,
        recovered_artifact_ids=["sha256:abc"],
        replay_usage=False,
        repair_existing=False,
    )

    assert created is False
    assert receipt is existing
    spies["assert_artifacts"].assert_called_once()
    spies["apply"].assert_called_once()
    spies["counts"].assert_called_once()


def test_new_digest_receipt_still_validates_artifacts_and_applies_normally(monkeypatch):
    body = _signed_receipt()
    spies = _wire_ingestion_fakes(monkeypatch, existing_receipt=None)

    receipt, created = ingestion.ingest_result_receipt(
        spies["attempt"], body, replay_usage=False
    )

    assert created is True
    assert receipt is spies["created_receipt"]
    spies["assert_artifacts"].assert_called_once()
    spies["receipt_create"].assert_called_once()
    spies["apply"].assert_called_once()
    spies["counts"].assert_called_once()


def test_http_results_view_passes_repair_existing_false(monkeypatch):
    from simulate.views import hosted_harness as views_mod

    captured: dict[str, Any] = {}

    def _fake_ingest(
        attempt, validated_data, *, digest_body=None, repair_existing=True
    ):
        captured["attempt"] = attempt
        captured["validated_data"] = validated_data
        captured["digest_body"] = digest_body
        captured["repair_existing"] = repair_existing
        return SimpleNamespace(id="rec-1"), False

    monkeypatch.setattr(views_mod, "ingest_result_receipt", _fake_ingest)
    monkeypatch.setattr(
        views_mod.HostedHarnessAttemptViewSet,
        "_attempt",
        property(lambda _self: SimpleNamespace(id="att-1")),
    )
    view = views_mod.HostedHarnessAttemptViewSet()
    req = SimpleNamespace(
        validated_data={"digest": "abc"},
        data={"digest": "abc"},
    )

    resp = views_mod.HostedHarnessAttemptViewSet.results.__wrapped__(view, req)
    assert resp.status_code == 200
    assert resp.data == {"accepted": True, "duplicate": True}
    assert captured["repair_existing"] is False
