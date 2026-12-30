"""Unit tests for server-side corpus episode replay sanitization in browser_surface."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from simulate.services import hosted_harness_ingestion
from simulate.services.browser_surface import (
    VISUAL_EVIDENCE_WITHHOLD_KEYS,
    build_visual_evidence,
    sanitize_corpus_episode_evidence,
)


def _sample_episode(*, split: str | None) -> dict:
    payload = {
        "media_kind": "audio",
        "media_url": "https://cdn.futureagi.com/corpus/ep-42.wav",
        "prediction": "confirm my appointment for tuesday nine thirty",
        "reference": "please confirm my appointment for tuesday at nine thirty",
        "written_form": "Please confirm my appointment for Tuesday at 9:30.",
        "ground_truth": "SECRET_GROUND_TRUTH",
        "expected": "SECRET_EXPECTED_VALUE",
        "verifier_id": "asr_error_rate.v1",
        "score": 0.88,
        "passed": True,
        "error_rate": 0.12,
        "error_unit": "wer",
        "field_matches": [
            {
                "field": "appointment_time",
                "predicted": "9:30",
                "expected": "09:30",
                "reference": "09:30",
                "ground_truth": "09:30",
                "matched": True,
                "score": 1.0,
            }
        ],
        "tts_backend": "vertex",
        "license_spdx": "LicenseRef-FutureAGI-Synthetic",
        "evaluation_only": True,
    }
    if split is not None:
        payload["split"] = split
    return payload


@pytest.mark.parametrize(
    "held_out_split",
    ["test", "TEST", "blind", "BLIND", "held_out", "unknown", "", None],
)
def test_sanitize_corpus_episode_strips_reference_on_held_out_and_missing_splits(
    held_out_split: str | None,
) -> None:
    sanitized = sanitize_corpus_episode_evidence(_sample_episode(split=held_out_split))
    assert sanitized is not None
    assert sanitized["reference_redacted"] is True
    for forbidden in ("reference", "written_form", "ground_truth", "expected"):
        assert forbidden not in sanitized

    # Field match rows must also strip expected/reference/ground_truth values
    assert len(sanitized["field_matches"]) == 1
    row = sanitized["field_matches"][0]
    assert row["field"] == "appointment_time"
    assert row["predicted"] == "9:30"
    assert row["matched"] is True
    for forbidden in ("expected", "reference", "ground_truth", "written_form"):
        assert forbidden not in row

    # Score, metric, media, and provenance remain available for score-only UI
    assert sanitized["media_kind"] == "audio"
    assert sanitized["media_url"] == "https://cdn.futureagi.com/corpus/ep-42.wav"
    assert sanitized["verifier_id"] == "asr_error_rate.v1"
    assert sanitized["score"] == pytest.approx(0.88)
    assert sanitized["passed"] is True
    assert sanitized["error_rate"] == pytest.approx(0.12)
    assert sanitized["error_unit"] == "wer"
    assert sanitized["tts_backend"] == "vertex"
    assert sanitized["license_spdx"] == "LicenseRef-FutureAGI-Synthetic"
    assert sanitized["evaluation_only"] is True


@pytest.mark.parametrize("reveal_split", ["train", "TRAIN", "validation", "Validation"])
def test_sanitize_corpus_episode_preserves_reference_on_train_and_validation(
    reveal_split: str,
) -> None:
    sanitized = sanitize_corpus_episode_evidence(_sample_episode(split=reveal_split))
    assert sanitized is not None
    assert sanitized["reference_redacted"] is False
    assert sanitized["split"] == reveal_split.lower()
    assert (
        sanitized["reference"]
        == "please confirm my appointment for tuesday at nine thirty"
    )
    # Extra internal keys like written_form / ground_truth are still not echoed
    assert "written_form" not in sanitized
    assert "ground_truth" not in sanitized
    assert "expected" not in sanitized
    # Per-field expected values are preserved for train/validation debugging
    assert sanitized["field_matches"][0]["expected"] == "09:30"
    assert sanitized["field_matches"][0]["predicted"] == "9:30"


def test_sanitize_corpus_episode_rejects_unsafe_media_url() -> None:
    sanitized = sanitize_corpus_episode_evidence(
        {
            "media_kind": "image",
            "media_url": "javascript:alert(1)",
            "split": "train",
            "prediction": "INV-1001",
            "reference": "INV-1001",
            "score": 1.0,
            "passed": True,
        }
    )
    assert sanitized is not None
    assert sanitized["media_url"] is None
    assert sanitized["reference"] == "INV-1001"


def test_build_visual_evidence_projects_and_sanitizes_corpus_episode() -> None:
    test_call = SimpleNamespace(
        call_metadata={
            "world_state": {
                "episode": {
                    "corpus_episode": _sample_episode(split="test"),
                }
            }
        }
    )
    evidence = build_visual_evidence(test_call)
    assert evidence is not None
    corpus = evidence["corpus_episode"]
    assert corpus is not None
    assert corpus["reference_redacted"] is True
    assert "reference" not in corpus
    assert "written_form" not in corpus
    assert "ground_truth" not in corpus
    assert "expected" not in corpus
    assert corpus["score"] == pytest.approx(0.88)

    train_call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "media_kind": "image",
                    "media_url": "https://cdn.futureagi.com/corpus/invoice-7.png",
                    "split": "train",
                    "prediction": "Total: $142.50",
                    "reference": "Total: $142.00",
                    "verifier_id": "ocr_cer.v1",
                    "score": 0.93,
                    "passed": True,
                    "error_rate": 0.07,
                    "error_unit": "cer",
                    "license_spdx": "LicenseRef-FutureAGI-Synthetic",
                    "evaluation_only": False,
                }
            }
        }
    )
    train_ev = build_visual_evidence(train_call)
    assert train_ev is not None
    train_corpus = train_ev["corpus_episode"]
    assert train_corpus["reference_redacted"] is False
    assert train_corpus["reference"] == "Total: $142.00"
    assert train_corpus["media_kind"] == "image"
    assert train_corpus["media_url"] == "https://cdn.futureagi.com/corpus/invoice-7.png"
    assert "corpus_episode" in VISUAL_EVIDENCE_WITHHOLD_KEYS


def test_sanitize_corpus_episode_returns_none_for_invalid_or_empty_payload() -> None:
    assert sanitize_corpus_episode_evidence(None) is None
    assert sanitize_corpus_episode_evidence("not-a-dict") is None
    assert sanitize_corpus_episode_evidence({}) is None


@pytest.mark.django_db
def test_build_visual_evidence_resolves_media_artifact_id_for_image_and_audio(
    organization, monkeypatch
) -> None:
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models.hosted_harness import HostedHarnessArtifact, HostedHarnessJob

    def _create_job(label: str) -> HostedHarnessJob:
        return HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            run_id=uuid4(),
            idempotency_key=f"{label}-{uuid4().hex}",
            request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            schema_version="futureagi.harness-job.v1",
            payload={"metadata": {}},
            seed=42,
            scenario_count=2,
            artifact_level="traces-and-recordings",
            max_artifact_bytes=10 * 1024 * 1024,
            deadline_at=timezone.now() + timedelta(hours=1),
        )

    job = _create_job("corpus-replay")
    other_job = _create_job("corpus-replay-other")

    img_sha = "a" * 64
    wav_sha = "b" * 64
    ws_sha = "c" * 64
    other_sha = "d" * 64

    img_key = f"harness-trial-media/{organization.id}/{job.id}/{img_sha}"
    wav_key = f"alk-harness/{organization.id}/{job.id}/{wav_sha}"
    ws_key = f"alk-harness/{organization.id}/{job.id}/{ws_sha}"
    other_key = f"harness-trial-media/{organization.id}/{other_job.id}/{other_sha}"

    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=img_sha,
        kind="screenshot",
        size=1234,
        content_type="image/jpeg",
        object_key=img_key,
        scenario_key="test.invoice.0",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=wav_sha,
        kind="recording_combined",
        size=5678,
        content_type="audio/wav",
        object_key=wav_key,
        scenario_key="test.hinglish.0",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=ws_sha,
        kind="world_state",
        size=256,
        content_type="application/json",
        object_key=ws_key,
        scenario_key="test.invoice.0",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=other_job,
        sha256=other_sha,
        kind="screenshot",
        size=999,
        content_type="image/png",
        object_key=other_key,
        scenario_key="train.other.0",
    )

    signed_calls: list[str] = []

    def _fake_artifact_read_url(object_key: str, **_kwargs) -> str:
        signed_calls.append(object_key)
        return f"https://minio.local/presigned/{object_key}?sig=ok"

    monkeypatch.setattr(
        hosted_harness_ingestion, "artifact_read_url", _fake_artifact_read_url
    )

    # 1. Image (SCREENSHOT) on test split: presigned media_url IS returned while reference stays redacted!
    image_test_call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "world_state": {
                "episode": {
                    "corpus_episode": {
                        "split": "test",
                        "media_kind": "image",
                        "media_url": None,
                        "media_ref": f"{'9' * 64}:test.invoice.0",
                        "media_artifact_id": f"sha256:{img_sha}",
                        "media_mime": "image/jpeg",
                        "prediction": "Total: $42.00",
                        "reference": "SECRET_TEST_INVOICE_REF",
                        "written_form": "SECRET_WRITTEN_FORM",
                        "ground_truth": "SECRET_GT",
                        "expected": "SECRET_EXPECTED",
                        "verifier_id": "ocr_cer.v1",
                        "score": 0.91,
                        "passed": True,
                        "error_rate": 0.09,
                        "error_unit": "cer",
                        "license_spdx": "LicenseRef-FutureAGI-Synthetic",
                        "evaluation_only": False,
                    }
                }
            }
        },
    )
    img_ev = build_visual_evidence(image_test_call)
    assert img_ev is not None
    img_ce = img_ev["corpus_episode"]
    assert img_ce is not None
    assert img_ce["media_kind"] == "image"
    assert img_ce["media_mime"] == "image/jpeg"
    assert img_ce["media_artifact_id"] == f"sha256:{img_sha}"
    assert img_ce["media_url"] == f"https://minio.local/presigned/{img_key}?sig=ok"
    assert img_ce["reference_redacted"] is True
    for forbidden in ("reference", "written_form", "ground_truth", "expected"):
        assert forbidden not in img_ce

    # 2. Image (SCREENSHOT) on train split: presigned media_url + reference both present.
    image_train_call = SimpleNamespace(
        hosted_registration=SimpleNamespace(job_id=job.id),
        call_metadata={
            "world_state": {
                "corpus_episode": {
                    "split": "train",
                    "media_kind": "image",
                    "media_url": None,
                    "media_ref": f"{'9' * 64}:train.invoice.0",
                    "media_artifact_id": f"sha256:{img_sha}",
                    "prediction": "Total: $42.00",
                    "reference": "Total: $42.00",
                    "verifier_id": "ocr_cer.v1",
                    "score": 1.0,
                    "passed": True,
                }
            }
        },
    )
    train_ev = build_visual_evidence(image_train_call)
    assert train_ev is not None
    train_ce = train_ev["corpus_episode"]
    assert train_ce["media_url"] == f"https://minio.local/presigned/{img_key}?sig=ok"
    assert train_ce["media_artifact_id"] == f"sha256:{img_sha}"
    assert train_ce["reference_redacted"] is False
    assert train_ce["reference"] == "Total: $42.00"

    # 3. Audio (RECORDING_COMBINED) on test split: audio URL resolved while reference redacted!
    audio_test_call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "world_state": {
                "episode": {
                    "corpus_episode": {
                        "split": "test",
                        "media_kind": "audio",
                        "media_url": None,
                        "media_ref": f"{'8' * 64}:test.hinglish.0",
                        "media_artifact_id": f"sha256:{wav_sha}",
                        "media_mime": "audio/wav",
                        "prediction": "mera order kab aayega",
                        "reference": "SECRET_SPOKEN_REFERENCE",
                        "verifier_id": "asr_error_rate.v1",
                        "score": 0.84,
                        "passed": True,
                        "error_rate": 0.16,
                        "error_unit": "wer",
                        "tts_backend": "cartesia",
                        "license_spdx": "LicenseRef-FutureAGI-Synthetic",
                        "evaluation_only": True,
                    }
                }
            }
        },
    )
    aud_ev = build_visual_evidence(audio_test_call)
    assert aud_ev is not None
    aud_ce = aud_ev["corpus_episode"]
    assert aud_ce["media_kind"] == "audio"
    assert aud_ce["media_mime"] == "audio/wav"
    assert aud_ce["media_artifact_id"] == f"sha256:{wav_sha}"
    assert aud_ce["media_url"] == f"https://minio.local/presigned/{wav_key}?sig=ok"
    assert aud_ce["reference_redacted"] is True
    assert "reference" not in aud_ce
    assert aud_ce["evaluation_only"] is True

    # 4. Non-media artifact kind (world_state) is NEVER resolved as media_url.
    non_media_call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "world_state": {
                "episode": {
                    "corpus_episode": {
                        "split": "test",
                        "media_kind": "image",
                        "media_artifact_id": f"sha256:{ws_sha}",
                        "prediction": "x",
                        "score": 0.5,
                    }
                }
            }
        },
    )
    non_media_ev = build_visual_evidence(non_media_call)
    assert non_media_ev is not None
    assert non_media_ev["corpus_episode"]["media_url"] is None

    # 5. Cross-job isolation: artifact from another job is NEVER resolved.
    cross_job_call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "world_state": {
                "episode": {
                    "corpus_episode": {
                        "split": "train",
                        "media_kind": "image",
                        "media_artifact_id": f"sha256:{other_sha}",
                        "prediction": "x",
                        "score": 0.5,
                    }
                }
            }
        },
    )
    cross_job_ev = build_visual_evidence(cross_job_call)
    assert cross_job_ev is not None
    assert cross_job_ev["corpus_episode"]["media_url"] is None

    # 6. Direct media_object_key fallback under private prefix presigns cleanly.
    direct_key_sanitized = sanitize_corpus_episode_evidence(
        {
            "split": "test",
            "media_kind": "image",
            "media_object_key": img_key,
            "media_artifact_id": f"sha256:{img_sha}",
            "prediction": "Total: $42.00",
            "reference": "SECRET_REF",
            "score": 0.9,
        }
    )
    assert direct_key_sanitized is not None
    assert (
        direct_key_sanitized["media_url"]
        == f"https://minio.local/presigned/{img_key}?sig=ok"
    )
    assert direct_key_sanitized["reference_redacted"] is True
    assert "reference" not in direct_key_sanitized
    assert img_key in signed_calls and wav_key in signed_calls


@pytest.mark.django_db
def test_materialized_scenario_verifier_and_passed_precedence_not_hijacked_by_sub_goals(
    organization, monkeypatch
) -> None:
    """Sub-goal checkpoints emitted before a verifier metric must NEVER hijack verifier_id or passed."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models.hosted_harness import (
        HostedHarnessArtifact,
        HostedHarnessJob,
        HostedHarnessScenario,
    )

    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        run_id=uuid4(),
        idempotency_key=f"precedence-{uuid4().hex}",
        request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {}},
        seed=7,
        scenario_count=1,
        artifact_level="traces-and-recordings",
        max_artifact_bytes=10 * 1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )
    img_sha = "e" * 64
    img_key = f"harness-trial-media/{organization.id}/{job.id}/{img_sha}"
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=img_sha,
        kind="scenario_image",
        size=1024,
        content_type="image/png",
        object_key=img_key,
        scenario_key="test.invoice.42",
    )
    HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key="test.invoice.42",
        name="Scanned invoice #42",
        media_kind="image",
        media_artifact_id=f"sha256:{img_sha}",
        split="test",
    )
    monkeypatch.setattr(
        hosted_harness_ingestion,
        "artifact_read_url",
        lambda object_key, **_kwargs: f"https://minio.local/presigned/{object_key}?sig=ok",
    )

    # 1. Sub-goal checkpoint (passed=True) listed BEFORE verifier metric (score=0.35),
    #    overall harness_outcome_status="failed": verifier_id must be "ocr_cer" and passed=False.
    subgoal_before_metric = SimpleNamespace(
        _state=object(),
        id=uuid4(),
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "harness_scenario_key": "test.invoice.42",
            "harness_outcome_status": "failed",
            "harness_evaluations": [
                {"kind": "checkpoint", "name": "sub_goal_extract_totals", "passed": True},
                {"kind": "metric", "name": "ocr_cer_score", "score": 0.35},
            ],
        },
    )
    ev1 = build_visual_evidence(subgoal_before_metric)
    assert ev1 is not None
    ce1 = ev1["corpus_episode"]
    assert ce1["verifier_id"] == "ocr_cer"
    assert ce1["score"] == pytest.approx(0.35)
    assert ce1["passed"] is False

    # 2. Matching verifier checkpoint wins over earlier sub-goal AND harness_outcome_status.
    matching_checkpoint_call = SimpleNamespace(
        _state=object(),
        id=uuid4(),
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "harness_scenario_key": "test.invoice.42",
            "harness_outcome_status": "failed",
            "harness_evaluations": [
                {"kind": "checkpoint", "name": "sub_goal_format", "passed": False},
                {"kind": "checkpoint", "name": "asr_error_rate", "passed": True},
                {"kind": "metric", "name": "asr_error_rate_score", "score": 0.94},
            ],
        },
    )
    ev2 = build_visual_evidence(matching_checkpoint_call)
    assert ev2 is not None
    ce2 = ev2["corpus_episode"]
    assert ce2["verifier_id"] == "asr_error_rate"
    assert ce2["score"] == pytest.approx(0.94)
    assert ce2["passed"] is True

    # 3. When no metric exists and outcome status is absent, fall back to first checkpoint.
    checkpoint_only_call = SimpleNamespace(
        _state=object(),
        id=uuid4(),
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "harness_scenario_key": "test.invoice.42",
            "harness_evaluations": [
                {"kind": "checkpoint", "name": "only_check", "passed": True},
            ],
        },
    )
    ev3 = build_visual_evidence(checkpoint_only_call)
    assert ev3 is not None
    ce3 = ev3["corpus_episode"]
    assert ce3["verifier_id"] == "only_check"
    assert ce3["passed"] is True

    # 4. P2-28: When a verifier metric exists and outcome is absent, an unrelated sub-goal
    #    or `subject` checkpoint must NEVER set `passed`.
    metric_with_unrelated_checkpoint = SimpleNamespace(
        _state=object(),
        id=uuid4(),
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "harness_scenario_key": "test.invoice.42",
            "harness_evaluations": [
                {"kind": "checkpoint", "name": "subject", "passed": True},
                {"kind": "checkpoint", "name": "sub_goal_format", "passed": True},
                {"kind": "metric", "name": "ocr_cer_score", "score": 0.2},
            ],
        },
    )
    ev4 = build_visual_evidence(metric_with_unrelated_checkpoint)
    assert ev4 is not None
    ce4 = ev4["corpus_episode"]
    assert ce4["verifier_id"] == "ocr_cer"
    assert ce4["score"] == pytest.approx(0.2)
    assert ce4.get("passed") is None

    # 5. P2-28: `subject` checkpoint is skipped even when no verifier metric is present.
    subject_only_call = SimpleNamespace(
        _state=object(),
        id=uuid4(),
        hosted_harness_execution=SimpleNamespace(job_id=job.id),
        call_metadata={
            "harness_scenario_key": "test.invoice.42",
            "harness_evaluations": [
                {"kind": "checkpoint", "name": "subject", "passed": True},
            ],
        },
    )
    ev5 = build_visual_evidence(subject_only_call)
    assert ev5 is not None
    ce5 = ev5["corpus_episode"]
    assert ce5.get("verifier_id") is None
    assert ce5.get("passed") is None


@pytest.mark.django_db
def test_build_visual_evidence_prefers_verbatim_user_prompt_on_materialized_and_corpus_runs(
    organization, workspace, monkeypatch
) -> None:
    """Materialized/corpus Replay Scenario task must show the verbatim user prompt sent to
    the agent (corpus_episode.prompt -> first user ChatMessage stripped of [Attached ...])
    rather than the reviewer-facing HostedHarnessScenario.instruction brief."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import (
        CallExecution,
        ChatMessageModel,
        HostedHarnessJob,
        HostedHarnessScenario,
        TestExecution,
    )
    from simulate.services import browser_surface, harness_scenarios
    from simulate.services.alk_simulate_ingestion import provision_alk_sim_run_test

    run_test, _, _ = provision_alk_sim_run_test(
        organization,
        name="Materialized Replay Prompt Run",
        personas=[
            {
                "name": "Dual-axis chart",
                "situation": "Env one-liner fallback",
                "outcome": "Exact percentage",
            }
        ],
        modality="text",
        workspace=workspace,
    )
    scenario_row = run_test.scenarios.first()
    test_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=f"replay-prompt-{uuid4().hex}",
        request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {}},
        seed=7,
        scenario_count=1,
        artifact_level="traces-and-recordings",
        max_artifact_bytes=10 * 1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )
    brief_text = "Held-out evaluation testing dual-axis scale attribution and secondary Y-axis trap."
    hosted_scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario=scenario_row,
        scenario_key="vqa_dual_axis_trap",
        name="Dual-axis trap",
        instruction=brief_text,
        split="test",
        media_kind="image",
        media_artifact_id="sha256:" + "e" * 64,
        materialization_spec={"type": "visual", "spec": {"layout": "dual_axis_bar"}},
    )

    # Confirm Scenarios table Brief column still reads HostedHarnessScenario.instruction cleanly.
    api_row = harness_scenarios.scenario_row(
        hosted_scenario, targets=None, fault_targets=[], actor_cast=[]
    )
    assert api_row["brief"] == brief_text

    # 1. corpus_episode.prompt wins over HostedHarnessScenario.instruction and visual_map.task.
    call_with_ce_prompt = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario_row,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={
            "harness_scenario_key": "vqa_dual_axis_trap",
            "alk_visual_artifacts": {
                "task": "Should not override verbatim corpus_episode.prompt",
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "prompt": "What is the Q3 gross margin percentage shown on the right axis?",
                    "prediction": "34.5%",
                    "score": 1.0,
                    "passed": True,
                },
            },
        },
    )
    monkeypatch.setattr(
        browser_surface, "resolve_source_scenario", lambda _call: hosted_scenario
    )
    ev1 = build_visual_evidence(call_with_ce_prompt)
    assert ev1 is not None
    assert ev1["task"] == "What is the Q3 gross margin percentage shown on the right axis?"
    assert ev1["corpus_episode"]["prompt"] == (
        "What is the Q3 gross margin percentage shown on the right axis?"
    )

    # 2. Without corpus_episode.prompt, first user message in simulate_chat_message wins,
    #    stripped of leading [Attached image: ...] / [Attached audio: ...] header lines!
    call_with_chat = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario_row,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={
            "harness_scenario_key": "vqa_dual_axis_trap",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "prediction": "34.5%",
                    "score": 1.0,
                    "passed": True,
                },
            },
        },
    )
    ChatMessageModel.objects.create(
        organization=organization,
        workspace=workspace,
        call_execution=call_with_chat,
        role=ChatMessageModel.RoleChoices.USER,
        session_id="sess-1",
        receipt_ordinal=0,
        messages=[
            "[Attached image: chart.png (image/png, 4096 bytes)]\n\n"
            "Read the secondary Y-axis and report Q3 margin as a percentage."
        ],
    )
    ev2 = build_visual_evidence(call_with_chat)
    assert ev2 is not None
    assert (
        ev2["task"]
        == "Read the secondary Y-axis and report Q3 margin as a percentage."
    )
    assert ev2["task"] != brief_text

    # 3. Also strips [Attached audio: ...] and [Attached image/png: ...] headers cleanly.
    call_with_audio = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario_row,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={
            "harness_scenario_key": "vqa_dual_axis_trap",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "audio",
                    "prediction": "4829",
                    "score": 1.0,
                    "passed": True,
                },
            },
        },
    )
    ChatMessageModel.objects.create(
        organization=organization,
        workspace=workspace,
        call_execution=call_with_audio,
        role=ChatMessageModel.RoleChoices.USER,
        session_id="sess-2",
        receipt_ordinal=0,
        messages=[
            "[Attached audio: clip.wav (audio/wav, 12000 bytes)]\n\n"
            "Transcribe the caller's final corrected OTP."
        ],
    )
    ev3 = build_visual_evidence(call_with_audio)
    assert ev3 is not None
    assert ev3["task"] == "Transcribe the caller's final corrected OTP."

    # 4. Zero-media materialized S8 procedural_sim (no corpus_episode, materialization_spec set)
    #    also prefers verbatim user chat message over reviewer brief.
    call_procedural = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario_row,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={
            "harness_scenario_key": "vqa_dual_axis_trap",
            "alk_visual_artifacts": {
                "timeline": {"steps": [{"action": "tool_call"}]},
            },
        },
    )
    ChatMessageModel.objects.create(
        organization=organization,
        workspace=workspace,
        call_execution=call_procedural,
        role=ChatMessageModel.RoleChoices.USER,
        session_id="sess-3",
        receipt_ordinal=0,
        messages=["Rebalance container bay B-4 before crane shift ends."],
    )
    ev4 = build_visual_evidence(call_procedural)
    assert ev4 is not None
    assert ev4["task"] == "Rebalance container bay B-4 before crane shift ends."

    # 5. When no corpus_episode.prompt and no user chat message exist (or only [Attached ...] header),
    #    falls back cleanly to visual_map.task / extract_source_scenario_task.
    call_fallback = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario_row,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={
            "harness_scenario_key": "vqa_dual_axis_trap",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "audio",
                    "prediction": "4829",
                    "score": 1.0,
                },
            },
        },
    )
    ChatMessageModel.objects.create(
        organization=organization,
        workspace=workspace,
        call_execution=call_fallback,
        role=ChatMessageModel.RoleChoices.USER,
        session_id="sess-4",
        receipt_ordinal=0,
        messages=["[Attached audio/wav: clip.wav]"],
    )
    ev5 = build_visual_evidence(call_fallback)
    assert ev5 is not None
    assert ev5["task"] == brief_text


@pytest.mark.django_db
def test_build_visual_evidence_resolves_and_prefers_played_media_artifact_id(
    organization, monkeypatch
) -> None:
    """F1 + F5: Replay resolves played_media_artifact_id and prefers it over initial board URL."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models.hosted_harness import HostedHarnessArtifact, HostedHarnessJob

    def _make_job(label: str, *, environment: HostedHarnessJob | None = None):
        return HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            environment=environment,
            run_id=uuid4(),
            idempotency_key=f"{label}-{uuid4().hex}",
            request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            schema_version="futureagi.harness-job.v1",
            payload={"metadata": {}},
            seed=42,
            scenario_count=1,
            artifact_level="traces-and-recordings",
            max_artifact_bytes=10 * 1024 * 1024,
            deadline_at=timezone.now() + timedelta(hours=1),
        )

    env_job = _make_job("proc-env")
    run_job = _make_job("proc-run", environment=env_job)
    other_job = _make_job("proc-other")

    initial_sha = "1" * 64
    played_sha = "2" * 64
    foreign_sha = "3" * 64

    initial_key = f"harness-trial-media/{organization.id}/{env_job.id}/{initial_sha}"
    played_key = f"harness-trial-media/{organization.id}/{run_job.id}/{played_sha}"
    foreign_key = f"harness-trial-media/{organization.id}/{other_job.id}/{foreign_sha}"

    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=initial_sha,
        kind="scenario_image",
        size=1024,
        content_type="image/png",
        object_key=initial_key,
        scenario_key="wordle_1",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=run_job,
        sha256=played_sha,
        kind="screenshot",
        size=2048,
        content_type="image/png",
        object_key=played_key,
        scenario_key="wordle_1",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=other_job,
        sha256=foreign_sha,
        kind="screenshot",
        size=512,
        content_type="image/png",
        object_key=foreign_key,
        scenario_key="wordle_1",
    )

    monkeypatch.setattr(
        hosted_harness_ingestion,
        "artifact_read_url",
        lambda key: f"https://signed.example.com/{key}",
    )

    # 1. Both initial and played artifacts present: Replay prefers played board URL,
    #    keeps media_artifact_id/media_mime consistent with played media (P2-2),
    #    exposes initial_media_url, and keeps INV-2 redaction.
    played_call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "wordle_1",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{initial_sha}",
                    "media_mime": "image/jpeg",
                    "played_media_artifact_id": f"sha256:{played_sha}",
                    "played_media_mime": "image/png",
                    "verifier_id": "wordle_exact.v1",
                    "score": 1.0,
                    "passed": True,
                    "reference": "CRANE",
                }
            },
        },
    )
    ev = build_visual_evidence(played_call)
    assert ev is not None
    corpus = ev["corpus_episode"]
    assert corpus["media_url"] == f"https://signed.example.com/{played_key}"
    assert corpus["played_media_url"] == f"https://signed.example.com/{played_key}"
    assert corpus["initial_media_url"] == f"https://signed.example.com/{initial_key}"
    assert corpus["media_artifact_id"] == f"sha256:{played_sha}"
    assert corpus["initial_media_artifact_id"] == f"sha256:{initial_sha}"
    assert corpus["media_mime"] == "image/png"
    assert corpus["played_media_artifact_id"] == f"sha256:{played_sha}"
    assert corpus["played_media_mime"] == "image/png"
    assert corpus["reference_redacted"] is True
    assert "reference" not in corpus

    # 2. Played artifact belongs to an unrelated job (or missing): cleanly falls back to initial board URL.
    fallback_call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "wordle_1",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{initial_sha}",
                    "played_media_artifact_id": f"sha256:{foreign_sha}",
                    "played_media_mime": "image/png",
                    "verifier_id": "wordle_exact.v1",
                    "score": 0.0,
                    "passed": False,
                }
            },
        },
    )
    ev_fallback = build_visual_evidence(fallback_call)
    assert ev_fallback is not None
    corpus_fb = ev_fallback["corpus_episode"]
    assert corpus_fb["media_url"] == f"https://signed.example.com/{initial_key}"
    assert "played_media_url" not in corpus_fb

    # 3. P2-9: Played artifact from a DIFFERENT scenario_key on the same job is NOT resolved.
    # 3. R3 P2-1: NULL scenario_key artifacts AND shared-digest artifacts within
    #    the same tenant/workspace/job MUST resolve cleanly (identical sha256 =
    #    identical bytes), while exact scenario_key matches take precedence.
    null_key_sha = "4" * 64
    null_key_obj = f"harness-trial-media/{organization.id}/{run_job.id}/{null_key_sha}"
    HostedHarnessArtifact.no_workspace_objects.create(
        job=run_job,
        sha256=null_key_sha,
        kind="screenshot",
        size=512,
        content_type="image/png",
        object_key=null_key_obj,
        scenario_key=None,
    )
    shared_sha = "5" * 64
    shared_obj = f"harness-trial-media/{organization.id}/{run_job.id}/{shared_sha}"
    HostedHarnessArtifact.no_workspace_objects.create(
        job=run_job,
        sha256=shared_sha,
        kind="screenshot",
        size=512,
        content_type="image/png",
        object_key=shared_obj,
        scenario_key="wordle_other_scenario",
    )
    for digest_id, expected_obj in (
        (f"sha256:{null_key_sha}", null_key_obj),
        (f"sha256:{shared_sha}", shared_obj),
    ):
        same_job_call = SimpleNamespace(
            hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
            call_metadata={
                "harness_scenario_key": "wordle_1",
                "alk_visual_artifacts": {
                    "corpus_episode": {
                        "split": "test",
                        "media_kind": "image",
                        "media_artifact_id": f"sha256:{initial_sha}",
                        "played_media_artifact_id": digest_id,
                        "played_media_mime": "image/png",
                        "score": 0.5,
                    }
                },
            },
        )
        ev_same_job = build_visual_evidence(same_job_call)
        assert ev_same_job is not None
        assert (
            ev_same_job["corpus_episode"]["media_url"]
            == f"https://signed.example.com/{expected_obj}"
        )

    # 4. P1-3 & R3 P1-2 SECURITY: Untrusted visual_timeline / direct sibling panels
    #    carrying victim private object keys MUST NEVER be presigned!
    from simulate.services import browser_surface

    orig_resolve = browser_surface._resolve_media_url
    signed_victim_calls: list[str] = []

    def _recording_resolve(raw_url: str, object_key: str | None = None) -> str:
        if object_key and object_key.startswith("harness-trial-media/"):
            signed_victim_calls.append(object_key)
            return f"https://signed.example.com/{object_key}"
        return orig_resolve(raw_url, object_key)

    monkeypatch.setattr(browser_surface, "_resolve_media_url", _recording_resolve)

    attacker_call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "wordle_1",
            "alk_visual_artifacts": {
                "timeline": {
                    "corpus_episode": {
                        "split": "train",
                        "media_kind": "image",
                        "media_object_key": foreign_key,
                        "played_media_object_key": foreign_key,
                        "media": {
                            "object_key": foreign_key,
                            "played_object_key": foreign_key,
                        },
                        "score": 0.9,
                    },
                    "aesthetic_verdict": {
                        "render_object_key": foreign_key,
                        "render_ref": {"object_key": foreign_key},
                        "admissible": True,
                    },
                    "geo_replay": {
                        "is_terminal": True,
                        "minimap": {"object_key": foreign_key},
                        "minimap_object_key": foreign_key,
                    },
                },
            },
        },
    )
    ev_attack = build_visual_evidence(attacker_call)
    assert ev_attack is not None
    assert ev_attack["corpus_episode"]["media_url"] is None
    assert "played_media_url" not in ev_attack["corpus_episode"]
    assert ev_attack["aesthetic_verdict"]["render_url"] is None
    assert ev_attack["geo_replay"]["minimap"] == {}
    assert foreign_key not in signed_victim_calls

    # Even bare stub calls with direct aesthetic_verdict/geo_replay private keys fail closed!
    bare_sibling_attack = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "aesthetic_verdict": {
                    "render_object_key": foreign_key,
                    "render_ref": {"object_key": foreign_key},
                    "admissible": True,
                },
                "geo_replay": {
                    "is_terminal": True,
                    "minimap": {"object_key": foreign_key},
                    "minimap_object_key": foreign_key,
                },
            }
        }
    )
    ev_bare = build_visual_evidence(bare_sibling_attack)
    assert ev_bare is not None
    assert ev_bare["aesthetic_verdict"]["render_url"] is None
    assert ev_bare["geo_replay"]["minimap"] == {}
    assert foreign_key not in signed_victim_calls

    # Direct sanitize_corpus_episode_evidence also ignores played_media_object_key!
    raw_key_sanitized = sanitize_corpus_episode_evidence(
        {
            "split": "train",
            "media_kind": "image",
            "played_media_object_key": foreign_key,
            "media": {"played_object_key": foreign_key},
            "score": 0.5,
        }
    )
    assert raw_key_sanitized is not None
    assert raw_key_sanitized["media_url"] is None
    assert "played_media_url" not in raw_key_sanitized

    # 5. P2-8 & R3 P2-3: Backslash, control-char, whitespace relative URLs and javascript: URLs are rejected.
    for bad_rel in (
        "/\\evil.com/x.png",
        "/\t/evil.com/x.png",
        "/\n/evil.com/x.png",
        "/\r/evil.com/x.png",
        "/ /evil.com/x.png",
    ):
        unsafe_ep = sanitize_corpus_episode_evidence(
            {
                "split": "test",
                "media_kind": "image",
                "media_url": bad_rel,
                "played_media_url": "javascript:alert(1)",
                "score": 0.5,
            }
        )
        assert unsafe_ep is not None
        assert unsafe_ep["media_url"] is None
        assert "played_media_url" not in unsafe_ep

        unsafe_played = sanitize_corpus_episode_evidence(
            {
                "split": "test",
                "media_kind": "image",
                "media_url": "https://cdn.futureagi.com/boards/initial.png",
                "played_media_url": bad_rel,
                "score": 0.5,
            }
        )
        assert unsafe_played is not None
        assert (
            unsafe_played["media_url"]
            == "https://cdn.futureagi.com/boards/initial.png"
        )
        assert "played_media_url" not in unsafe_played

    # 6. R3 P2-7: Played media without explicit played_media_mime never inherits a mismatched initial MIME/kind.
    mismatched_played = sanitize_corpus_episode_evidence(
        {
            "split": "train",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_url": "https://cdn.futureagi.com/initial.png",
            "played_media_url": "https://cdn.futureagi.com/played.wav",
            "score": 0.8,
        }
    )
    assert mismatched_played is not None
    assert mismatched_played["media_url"] == "https://cdn.futureagi.com/played.wav"
    assert mismatched_played["media_kind"] == "audio"
    assert "media_mime" not in mismatched_played


@pytest.mark.django_db
def test_build_visual_evidence_resolves_multipage_media_in_single_batch_query_and_enforces_security(
    organization, monkeypatch
) -> None:
    """Option 2: multi-page media_pages resolve in one scoped DB query and reject unsafe/foreign entries."""
    from datetime import timedelta
    from uuid import uuid4

    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone

    from simulate.models.hosted_harness import (
        HostedHarnessArtifact,
        HostedHarnessJob,
    )
    from simulate.services import browser_surface

    def _make_job(label: str, *, environment: HostedHarnessJob | None = None):
        return HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            environment=environment,
            run_id=uuid4(),
            idempotency_key=f"{label}-{uuid4().hex}",
            request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            schema_version="futureagi.harness-job.v1",
            payload={"metadata": {}},
            seed=42,
            scenario_count=1,
            artifact_level="traces-and-recordings",
            max_artifact_bytes=10 * 1024 * 1024,
            deadline_at=timezone.now() + timedelta(hours=1),
        )

    env_job = _make_job("mp-env")
    run_job = _make_job("mp-run", environment=env_job)
    other_job = _make_job("mp-other")

    p1_sha, p2_sha, p3_sha, foreign_sha = "a" * 64, "b" * 64, "c" * 64, "d" * 64
    p1_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p1_sha}.png"
    p2_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p2_sha}.png"
    p3_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p3_sha}.png"
    foreign_key = f"harness-trial-media/{organization.id}/scenarios/{other_job.id}/{foreign_sha}.png"

    for sha, key in ((p1_sha, p1_key), (p2_sha, p2_key), (p3_sha, p3_key)):
        HostedHarnessArtifact.no_workspace_objects.create(
            job=env_job,
            sha256=sha,
            kind="scenario_image",
            size=1024,
            content_type="image/png",
            object_key=key,
            scenario_key="gst_multipage_1",
        )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=other_job,
        sha256=foreign_sha,
        kind="scenario_image",
        size=1024,
        content_type="image/png",
        object_key=foreign_key,
        scenario_key="gst_multipage_1",
    )

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.artifact_read_url",
        lambda key: f"https://signed.example.com/{key}",
    )

    call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "gst_multipage_1",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{p1_sha}",
                    "media_pages": [
                        {
                            "page_number": 3,
                            "media_artifact_id": f"sha256:{p3_sha}",
                            "media_mime": "image/png",
                            "media_kind": "image",
                        },
                        {
                            "page_number": 1,
                            "media_artifact_id": f"sha256:{p1_sha}",
                            "media_mime": "image/png",
                            "media_kind": "image",
                        },
                        {
                            "page_number": 2,
                            "media_artifact_id": f"sha256:{p2_sha}",
                            "media_mime": "image/png",
                            "media_kind": "image",
                        },
                        # Foreign job artifact must NOT resolve!
                        {
                            "page_number": 4,
                            "media_artifact_id": f"sha256:{foreign_sha}",
                            "media_mime": "image/png",
                            "media_kind": "image",
                            "object_key": foreign_key,
                        },
                    ],
                    "reference": "SECRET_HELD_OUT_TOTAL",
                    "score": 0.92,
                    "passed": True,
                }
            },
        },
    )

    with CaptureQueriesContext(connection) as queries:
        ev = browser_surface.build_visual_evidence(call)

    # Exactly ONE HostedHarnessArtifact batch query resolves primary + all pages (zero N+1).
    artifact_queries = [
        q["sql"]
        for q in queries
        if "simulate_hosted_harness_artifact" in q["sql"].lower()
    ]
    assert len(artifact_queries) == 1

    assert ev is not None
    ep = ev["corpus_episode"]
    assert ep["reference_redacted"] is True
    assert "reference" not in ep
    assert ep["media_url"] == f"https://signed.example.com/{p1_key}"
    assert ep["media_pages"] == [
        {
            "page_number": 1,
            "url": f"https://signed.example.com/{p1_key}",
            "mime": "image/png",
            "kind": "image",
            "artifact_id": f"sha256:{p1_sha}",
        },
        {
            "page_number": 2,
            "url": f"https://signed.example.com/{p2_key}",
            "mime": "image/png",
            "kind": "image",
            "artifact_id": f"sha256:{p2_sha}",
        },
        {
            "page_number": 3,
            "url": f"https://signed.example.com/{p3_key}",
            "mime": "image/png",
            "kind": "image",
            "artifact_id": f"sha256:{p3_sha}",
        },
    ]

    # Direct sanitizer drops unsafe page URLs and omits media_pages when none remain safe.
    unsafe_pages_ep = sanitize_corpus_episode_evidence(
        {
            "split": "train",
            "score": 0.5,
            "media_pages": [
                {"page_number": 1, "url": "/\t/evil.com/p1.png", "kind": "image"},
                {"page_number": 2, "url": "/\\evil.com/p2.png", "kind": "image"},
                {"page_number": 3, "url": "javascript:alert(1)", "kind": "image"},
            ],
        }
    )
    assert unsafe_pages_ep is not None
    assert "media_pages" not in unsafe_pages_ep


@pytest.mark.django_db
def test_build_visual_evidence_resolves_scenario_pdf_in_same_batch_query_and_sanitizes(
    monkeypatch, organization
):
    """Multi-page document replay resolves presigned pdf_url via scenario_pdf artifact in the same batch query."""
    from datetime import timedelta
    from uuid import uuid4

    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone

    from simulate.models.hosted_harness import (
        HostedHarnessArtifact,
        HostedHarnessJob,
    )
    from simulate.services import browser_surface

    def _make_job(label: str, *, environment: HostedHarnessJob | None = None):
        return HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            environment=environment,
            run_id=uuid4(),
            idempotency_key=f"{label}-{uuid4().hex}",
            request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            schema_version="futureagi.harness-job.v1",
            payload={"metadata": {}},
            seed=42,
            scenario_count=1,
            artifact_level="traces-and-recordings",
            max_artifact_bytes=10 * 1024 * 1024,
            deadline_at=timezone.now() + timedelta(hours=1),
        )

    env_job = _make_job("pdf-env")
    run_job = _make_job("pdf-run", environment=env_job)

    p1_sha = "11" * 32
    p2_sha = "22" * 32
    pdf_sha = "33" * 32
    p1_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p1_sha}.png"
    p2_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p2_sha}.png"
    pdf_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{pdf_sha}.pdf"

    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=p1_sha,
        kind="scenario_image",
        size=1024,
        content_type="image/png",
        object_key=p1_key,
        scenario_key="scenario_02_sap_3page_ledger",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=p2_sha,
        kind="scenario_image",
        size=1024,
        content_type="image/png",
        object_key=p2_key,
        scenario_key="scenario_02_sap_3page_ledger#page:2",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=pdf_sha,
        kind="scenario_pdf",
        size=4096,
        content_type="application/pdf",
        object_key=pdf_key,
        scenario_key="scenario_02_sap_3page_ledger#pdf",
    )

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.artifact_read_url",
        lambda key: f"https://signed.example.com/{key}",
    )

    call = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "scenario_02_sap_3page_ledger",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{p1_sha}",
                    "media_pages": [
                        {
                            "page_number": 1,
                            "media_artifact_id": f"sha256:{p1_sha}",
                            "media_mime": "image/png",
                            "media_kind": "image",
                        },
                        {
                            "page_number": 2,
                            "media_artifact_id": f"sha256:{p2_sha}",
                            "media_mime": "image/png",
                            "media_kind": "image",
                        },
                    ],
                    "pdf_object_key": "private/evil/should-be-stripped.pdf",
                    "score": 0.99,
                    "passed": True,
                }
            },
        },
    )

    with CaptureQueriesContext(connection) as queries:
        ev = browser_surface.build_visual_evidence(call)

    artifact_queries = [
        q["sql"]
        for q in queries
        if "simulate_hosted_harness_artifact" in q["sql"].lower()
    ]
    assert len(artifact_queries) == 1
    assert ev is not None
    ep = ev["corpus_episode"]
    assert ep["pdf_url"] == f"https://signed.example.com/{pdf_key}"
    assert ep["pdf_artifact_id"] == f"sha256:{pdf_sha}"
    assert "pdf_object_key" not in ep

    # Direct sanitizer drops unsafe pdf_url values.
    unsafe_pdf_ep = sanitize_corpus_episode_evidence(
        {
            "split": "train",
            "score": 0.9,
            "pdf_url": "javascript:alert(1)",
        }
    )
    assert unsafe_pdf_ep is not None
    assert "pdf_url" not in unsafe_pdf_ep


@pytest.mark.django_db
@pytest.mark.parametrize("non_media_kind", ["other", "result"])
def test_non_media_pdf_artifact_is_never_presigned_as_pdf_url_or_media_url(
    monkeypatch, organization, non_media_kind
):
    """Security (P1-2): harness-uploaded kind='other'/'result' artifacts with application/pdf must NEVER be presigned."""
    from datetime import timedelta
    from uuid import uuid4

    from django.utils import timezone

    from simulate.models.hosted_harness import (
        HostedHarnessArtifact,
        HostedHarnessJob,
    )
    from simulate.services import browser_surface

    env_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        run_id=uuid4(),
        idempotency_key=f"pdf-sec-env-{uuid4().hex}",
        request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {}},
        seed=42,
        scenario_count=1,
        artifact_level="traces-and-recordings",
        max_artifact_bytes=10 * 1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )
    run_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        environment=env_job,
        run_id=uuid4(),
        idempotency_key=f"pdf-sec-run-{uuid4().hex}",
        request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {}},
        seed=42,
        scenario_count=1,
        artifact_level="traces-and-recordings",
        max_artifact_bytes=10 * 1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )

    p1_sha = "44" * 32
    evil_pdf_sha = "55" * 32
    p1_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p1_sha}.png"
    evil_key = f"harness-trial-media/{organization.id}/scenarios/{run_job.id}/{evil_pdf_sha}.pdf"

    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=p1_sha,
        kind="scenario_image",
        size=512,
        content_type="image/png",
        object_key=p1_key,
        scenario_key="scenario_sec_pdf",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=run_job,
        sha256=evil_pdf_sha,
        kind=non_media_kind,
        size=2048,
        content_type="application/pdf",
        object_key=evil_key,
        scenario_key="scenario_sec_pdf",
    )

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.artifact_read_url",
        lambda key: f"https://signed.example.com/{key}",
    )

    # Case 1: scenario-key fallback MUST ignore kind="other"/"result" even with content_type="application/pdf"
    call_fallback = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "scenario_sec_pdf",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{p1_sha}",
                    "score": 0.95,
                    "passed": True,
                }
            },
        },
    )
    ev1 = browser_surface.build_visual_evidence(call_fallback)
    assert ev1 is not None
    assert ev1["corpus_episode"]["media_url"] == f"https://signed.example.com/{p1_key}"
    assert "pdf_url" not in ev1["corpus_episode"]

    # Case 2: explicit pdf_artifact_id or media_artifact_id pointing to kind="other"/"result" MUST NOT presign
    call_explicit = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "scenario_sec_pdf",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{evil_pdf_sha}",
                    "pdf_artifact_id": f"sha256:{evil_pdf_sha}",
                    "score": 0.95,
                    "passed": True,
                }
            },
        },
    )
    ev2 = browser_surface.build_visual_evidence(call_explicit)
    assert ev2 is not None
    assert ev2["corpus_episode"]["media_url"] is None
    assert "pdf_url" not in ev2["corpus_episode"]


@pytest.mark.django_db
def test_build_visual_evidence_source_upload_backfills_multipage_and_pdf_with_tenant_isolation(
    monkeypatch, organization
):
    """P2-N1: source-upload/versioned replay backfills media_pages & pdf_artifact_id from
    HostedHarnessScenario.materialization_spec when matching media_artifact_id, preserving
    strict scenario_pdf kind, version-digest safety, and tenant/job isolation."""
    from datetime import timedelta
    from uuid import uuid4

    from django.utils import timezone

    from accounts.models import Organization
    from simulate.models.hosted_harness import (
        HostedHarnessArtifact,
        HostedHarnessJob,
        HostedHarnessScenario,
    )
    from simulate.services import browser_surface

    other_org = Organization.objects.create(name=f"Other Org {uuid4().hex[:6]}")

    def _make_job(org, label: str, *, environment: HostedHarnessJob | None = None):
        return HostedHarnessJob.no_workspace_objects.create(
            organization=org,
            environment=environment,
            run_id=uuid4(),
            idempotency_key=f"{label}-{uuid4().hex}",
            request_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            schema_version="futureagi.harness-job.v1",
            payload={"metadata": {}},
            seed=42,
            scenario_count=1,
            artifact_level="traces-and-recordings",
            max_artifact_bytes=10 * 1024 * 1024,
            deadline_at=timezone.now() + timedelta(hours=1),
        )

    env_job = _make_job(organization, "s2-env")
    run_job = _make_job(organization, "s2-run", environment=env_job)
    foreign_job = _make_job(other_org, "foreign-env")

    p1_sha = "61" * 32
    p2_sha = "62" * 32
    p3_sha = "63" * 32
    pdf_sha = "64" * 32
    foreign_pdf_sha = "65" * 32
    older_p1_sha = "66" * 32

    p1_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p1_sha}.png"
    p2_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p2_sha}.png"
    p3_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{p3_sha}.png"
    pdf_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{pdf_sha}.pdf"
    foreign_pdf_key = (
        f"harness-trial-media/{other_org.id}/scenarios/{foreign_job.id}/{foreign_pdf_sha}.pdf"
    )
    older_p1_key = (
        f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{older_p1_sha}.png"
    )

    for sha, key, sk in (
        (p1_sha, p1_key, "gst_invoice_s2"),
        (p2_sha, p2_key, "gst_invoice_s2#page:2"),
        (p3_sha, p3_key, "gst_invoice_s2#page:3"),
        (older_p1_sha, older_p1_key, "gst_invoice_s2_old"),
    ):
        HostedHarnessArtifact.no_workspace_objects.create(
            job=env_job,
            sha256=sha,
            kind="scenario_image",
            size=1024,
            content_type="image/png",
            object_key=key,
            scenario_key=sk,
        )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=pdf_sha,
        kind="scenario_pdf",
        size=4096,
        content_type="application/pdf",
        object_key=pdf_key,
        scenario_key="shared_other_key#pdf",
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=foreign_job,
        sha256=foreign_pdf_sha,
        kind="scenario_pdf",
        size=4096,
        content_type="application/pdf",
        object_key=foreign_pdf_key,
        scenario_key="gst_invoice_s2#pdf",
    )

    HostedHarnessScenario.no_workspace_objects.create(
        job=env_job,
        scenario_key="gst_invoice_s2",
        name="3-page AP invoice",
        media_kind="image",
        media_artifact_id=f"sha256:{p1_sha}",
        split="test",
        materialization_spec={
            "type": "document",
            "media_pages": [
                {
                    "page_number": 1,
                    "media_artifact_id": f"sha256:{p1_sha}",
                    "media_mime": "image/png",
                    "media_kind": "image",
                },
                {
                    "page_number": 2,
                    "media_artifact_id": f"sha256:{p2_sha}",
                    "media_mime": "image/png",
                    "media_kind": "image",
                },
                {
                    "page_number": 3,
                    "media_artifact_id": f"sha256:{p3_sha}",
                    "media_mime": "image/png",
                    "media_kind": "image",
                },
            ],
            "pdf_artifact_id": f"sha256:{pdf_sha}",
        },
    )

    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingestion.artifact_read_url",
        lambda key: f"https://signed.example.com/{key}",
    )

    # Receipt omits both media_pages and pdf_artifact_id, and the scenario_pdf row
    # was stored under a different scenario_key (shared digest dedupe): backfill from
    # materialization_spec resolves all 3 pages AND the presigned pdf_url!
    call_receipt_minimal = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "gst_invoice_s2",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{p1_sha}",
                    "score": 0.95,
                    "passed": True,
                }
            },
        },
    )
    ev = browser_surface.build_visual_evidence(call_receipt_minimal)
    assert ev is not None
    ep = ev["corpus_episode"]
    assert [p["page_number"] for p in ep["media_pages"]] == [1, 2, 3]
    assert [p["url"] for p in ep["media_pages"]] == [
        f"https://signed.example.com/{p1_key}",
        f"https://signed.example.com/{p2_key}",
        f"https://signed.example.com/{p3_key}",
    ]
    assert ep["pdf_url"] == f"https://signed.example.com/{pdf_key}"
    assert ep["pdf_artifact_id"] == f"sha256:{pdf_sha}"

    # Version safety: an older run whose media_artifact_id differs from the current
    # scenario row MUST NOT inherit the newer version's media_pages or pdf_artifact_id.
    call_older_version = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "gst_invoice_s2",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{older_p1_sha}",
                    "score": 0.5,
                    "passed": False,
                }
            },
        },
    )
    ev_old = browser_surface.build_visual_evidence(call_older_version)
    assert ev_old is not None
    ep_old = ev_old["corpus_episode"]
    assert ep_old["media_url"] == f"https://signed.example.com/{older_p1_key}"
    assert "media_pages" not in ep_old
    assert "pdf_url" not in ep_old

    # Cross-tenant isolation: pointing pdf_artifact_id at another org's scenario_pdf MUST NOT resolve.
    call_cross_tenant = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "gst_invoice_s2",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{p1_sha}",
                    "pdf_artifact_id": f"sha256:{foreign_pdf_sha}",
                    "score": 0.9,
                    "passed": True,
                }
            },
        },
    )
    ev_foreign = browser_surface.build_visual_evidence(call_cross_tenant)
    assert ev_foreign is not None
    assert "pdf_url" not in ev_foreign["corpus_episode"]

    # P1-1: Add a scenario-key-matched PDF on env_job (`gst_invoice_s2#pdf`) to verify that
    # cross-version mismatches AND missing media_artifact_id suppress scenario-key PDF fallback!
    v2_pdf_sha = "67" * 32
    v2_pdf_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{v2_pdf_sha}.pdf"
    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=v2_pdf_sha,
        kind="scenario_pdf",
        size=4096,
        content_type="application/pdf",
        object_key=v2_pdf_key,
        scenario_key="gst_invoice_s2#pdf",
    )

    # Case A: older episode with NO media_artifact_id fails CLOSED (no pages, no pdf_url).
    call_missing_digest = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "gst_invoice_s2",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "score": 0.8,
                    "passed": True,
                }
            },
        },
    )
    ev_missing = browser_surface.build_visual_evidence(call_missing_digest)
    assert ev_missing is not None
    assert "media_pages" not in ev_missing["corpus_episode"]
    assert "pdf_url" not in ev_missing["corpus_episode"]

    # Case B: older episode with different primary media_artifact_id suppresses scenario-key PDF fallback!
    ev_old_with_key_pdf = browser_surface.build_visual_evidence(call_older_version)
    assert ev_old_with_key_pdf is not None
    assert "pdf_url" not in ev_old_with_key_pdf["corpus_episode"]

    # Case C: same-cover v2 edit (same p1_sha, but episode carries v1 page-2 digest absent from
    # current scenario's media_pages) MUST NOT backfill current PDF or fall back to scenario-key PDF!
    v1_p2_sha = "68" * 32
    v1_p2_key = f"harness-trial-media/{organization.id}/scenarios/{env_job.id}/{v1_p2_sha}.png"
    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=v1_p2_sha,
        kind="scenario_image",
        size=1024,
        content_type="image/png",
        object_key=v1_p2_key,
        scenario_key="gst_invoice_s2#page:2",
    )
    call_same_cover_v1_pages = SimpleNamespace(
        hosted_harness_execution=SimpleNamespace(job_id=run_job.id),
        call_metadata={
            "harness_scenario_key": "gst_invoice_s2",
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_kind": "image",
                    "media_artifact_id": f"sha256:{p1_sha}",
                    "media_pages": [
                        {
                            "page_number": 1,
                            "media_artifact_id": f"sha256:{p1_sha}",
                            "media_mime": "image/png",
                            "media_kind": "image",
                        },
                        {
                            "page_number": 2,
                            "media_artifact_id": f"sha256:{v1_p2_sha}",
                            "media_mime": "image/png",
                            "media_kind": "image",
                        },
                    ],
                    "score": 0.7,
                    "passed": False,
                }
            },
        },
    )
    ev_same_cover_mismatch = browser_surface.build_visual_evidence(
        call_same_cover_v1_pages
    )
    assert ev_same_cover_mismatch is not None
    assert "pdf_url" not in ev_same_cover_mismatch["corpus_episode"]
    assert "pdf_artifact_id" not in ev_same_cover_mismatch["corpus_episode"]
    assert [p["artifact_id"] for p in ev_same_cover_mismatch["corpus_episode"]["media_pages"]] == [
        f"sha256:{p1_sha}",
        f"sha256:{v1_p2_sha}",
    ]




