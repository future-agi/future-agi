"""Tests for Lane A: Cartesia-first TTS wiring, multi-provider auto forwarding,
materialization_config backend honoring, and fail-closed design result metadata.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models import Organization
from simulate.constants.harness_environment import (
    SYNTHETIC_MODALITY_OCR_DOCUMENT,
    SYNTHETIC_MODALITY_SPEECH_ASR,
)
from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import harness_designs
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job

_ALL_TTS_ENV_VARS = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "VERTEX_PROJECT_ID",
    "GOOGLE_CLOUD_LOCATION",
    "VERTEX_LOCATION",
    "VERTEX_TTS_ACCESS_TOKEN",
    "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
    "GOOGLE_CLOUD_TTS_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "CARTESIA_API_KEY",
    "SIMULATOR_CARTESIA_API_KEY",
)


def _clear_tts_env(monkeypatch) -> None:
    for var in _ALL_TTS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(harness_designs, "_mint_vertex_tts_access_token", lambda: None)


def _make_speech_design_job(
    organization: Organization,
    *,
    synthesis: dict | None = None,
    materialization_config: dict | None = None,
    modality: str | None = SYNTHETIC_MODALITY_SPEECH_ASR,
) -> HostedHarnessJob:
    payload = harness_designs.design_payload(
        organization,
        name=f"Speech env {uuid4().hex[:6]}",
        requirements="Build realistic Hinglish telephony ASR scenarios.",
        modality=modality,
        synthesis=synthesis,
    )
    if materialization_config is not None:
        payload["metadata"]["design"]["materialization_config"] = materialization_config
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"speech-tts-{uuid4().hex[:8]}",
    )
    return job


# ---------------------------------------------------------------------------
# 1. Auto-mode multi-provider forwarding + Cartesia-first preference
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cartesia_env_var", ["CARTESIA_API_KEY", "SIMULATOR_CARTESIA_API_KEY"]
)
def test_auto_forwards_both_vertex_and_cartesia_with_cartesia_first_preference(
    monkeypatch, cartesia_env_var: str
) -> None:
    _clear_tts_env(monkeypatch)
    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", "ya29.vertex-token-abc123")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "futureagi-prod")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/host/private/sa.json")
    monkeypatch.setenv(cartesia_env_var, "cartesia-secret-xyz789")

    for languages in (None, ["en-US"], ["hinglish", "hi-IN", "en-IN"]):
        env, hosts = harness_designs.platform_tts_env_and_egress(
            "auto", languages=languages
        )
        assert env["CARTESIA_API_KEY"] == "cartesia-secret-xyz789"
        assert env["VERTEX_TTS_ACCESS_TOKEN"] == "ya29.vertex-token-abc123"
        assert env["GOOGLE_CLOUD_PROJECT"] == "futureagi-prod"
        assert env["ALK_SYNTH_TTS_PREFER"] == "cartesia"
        assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
        assert "SIMULATOR_CARTESIA_API_KEY" not in env
        assert hosts == ["api.cartesia.ai", "texttospeech.googleapis.com"]


def test_cartesia_api_key_precedence_over_simulator_key(monkeypatch) -> None:
    _clear_tts_env(monkeypatch)
    monkeypatch.setenv("SIMULATOR_CARTESIA_API_KEY", "sim-key")
    monkeypatch.setenv("CARTESIA_API_KEY", "primary-key")

    env, hosts = harness_designs.platform_tts_env_and_egress("auto")
    assert env == {
        "CARTESIA_API_KEY": "primary-key",
        "ALK_SYNTH_TTS_PREFER": "cartesia",
    }
    assert hosts == ["api.cartesia.ai"]


def test_auto_without_cartesia_forwards_all_other_configured_providers(
    monkeypatch,
) -> None:
    _clear_tts_env(monkeypatch)
    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", "ya29.tok")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key-1")

    env, hosts = harness_designs.platform_tts_env_and_egress("auto")
    assert env == {
        "VERTEX_TTS_ACCESS_TOKEN": "ya29.tok",
        "GEMINI_API_KEY": "gem-key-1",
    }
    assert hosts == [
        "texttospeech.googleapis.com",
        "generativelanguage.googleapis.com",
    ]

    # Project without usable Vertex token/key does NOT open texttospeech egress.
    _clear_tts_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "proj-without-token")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-only")
    env2, hosts2 = harness_designs.platform_tts_env_and_egress("auto")
    assert env2 == {"GEMINI_API_KEY": "gem-only"}
    assert hosts2 == ["generativelanguage.googleapis.com"]


def test_prefers_cartesia_for_languages_helper() -> None:
    assert harness_designs.prefers_cartesia_for_languages(["hi"])
    assert harness_designs.prefers_cartesia_for_languages(["hi-IN"])
    assert harness_designs.prefers_cartesia_for_languages(["hi_in"])
    assert harness_designs.prefers_cartesia_for_languages(["en-IN"])
    assert harness_designs.prefers_cartesia_for_languages(["Hinglish"])
    assert harness_designs.prefers_cartesia_for_languages(["en-US", "en_IN"])
    assert not harness_designs.prefers_cartesia_for_languages(["en-US", "fr-FR"])
    assert not harness_designs.prefers_cartesia_for_languages([])
    assert not harness_designs.prefers_cartesia_for_languages(None)


# ---------------------------------------------------------------------------
# 2. materialization_config.tts_backend honored & explicit fail-closed checks
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_materialization_config_explicit_cartesia_honored_and_fails_loudly_without_key(
    monkeypatch,
) -> None:
    _clear_tts_env(monkeypatch)
    # Vertex IS configured, Cartesia is NOT -> explicit "cartesia" MUST fail loudly!
    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", "ya29.vertex-present")

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_speech_design_job(
        org,
        synthesis={"tts_backend": "auto", "languages": ["hinglish", "hi-IN"]},
        materialization_config={"tts_backend": "cartesia", "languages": ["hinglish"]},
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs.design_tts_env_and_egress(job)
    assert exc_info.value.code == "tts_backend_unavailable"
    assert "cartesia" in exc_info.value.message.lower()
    assert "ya29.vertex-present" not in exc_info.value.message

    # Once SIMULATOR_CARTESIA_API_KEY is present, explicit "cartesia" succeeds and
    # forwards ONLY Cartesia env/egress (not Vertex).
    monkeypatch.setenv("SIMULATOR_CARTESIA_API_KEY", "sim-cartesia-secret-key")
    env, hosts = harness_designs.design_tts_env_and_egress(job)
    assert env == {
        "CARTESIA_API_KEY": "sim-cartesia-secret-key",
        "ALK_SYNTH_TTS_PREFER": "cartesia",
    }
    assert hosts == ["api.cartesia.ai"]


@pytest.mark.django_db
def test_explicit_synthesis_cartesia_not_clobbered_by_auto_materialization_config(
    monkeypatch,
) -> None:
    _clear_tts_env(monkeypatch)
    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", "ya29.vertex-only")

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_speech_design_job(
        org,
        synthesis={"tts_backend": "cartesia"},
        materialization_config={"tts_backend": "auto"},
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs.design_tts_env_and_egress(job)
    assert exc_info.value.code == "tts_backend_unavailable"


def test_explicit_vertex_and_gemini_fail_closed_when_unconfigured(monkeypatch) -> None:
    _clear_tts_env(monkeypatch)
    monkeypatch.setenv("CARTESIA_API_KEY", "cart-present")

    for backend in ("vertex", "gemini"):
        with pytest.raises(HostedHarnessError) as exc_info:
            harness_designs.platform_tts_env_and_egress(backend)
        assert exc_info.value.code == "tts_backend_unavailable"
        assert "cart-present" not in exc_info.value.message


@pytest.mark.django_db
def test_materialization_config_elevenlabs_rejected(monkeypatch) -> None:
    _clear_tts_env(monkeypatch)
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_speech_design_job(
        org,
        materialization_config={"tts_backend": "elevenlabs"},
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs.design_tts_env_and_egress(job)
    assert exc_info.value.code == "excluded_tts_backend"


# ---------------------------------------------------------------------------
# 3. Design result metadata propagation, fail-closed tts_fallback, secret hygiene
# ---------------------------------------------------------------------------


def _write_completed_speech_output(
    root: Path,
    *,
    attempt_id,
    result_extra: dict | None = None,
    suite_mat_config: dict | None = None,
    scenarios: dict[str, dict] | None = None,
) -> None:
    (root / "environment").mkdir(parents=True, exist_ok=True)
    suite_dir = root / "suite"
    suite_dir.mkdir(parents=True, exist_ok=True)
    if suite_mat_config is not None:
        (suite_dir / "materialization_config.json").write_text(
            json.dumps(suite_mat_config), encoding="utf-8"
        )
    if scenarios is not None:
        for key, doc in scenarios.items():
            sc_dir = suite_dir / "scenarios" / key
            sc_dir.mkdir(parents=True, exist_ok=True)
            (sc_dir / "scenario.json").write_text(json.dumps(doc), encoding="utf-8")
    result_doc = {
        "attempt_id": str(attempt_id),
        "status": "completed",
        "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
        "environment": {"digest": "sha256:" + "a" * 64},
        "suite": {"digest": "sha256:" + "b" * 64},
        **(result_extra or {}),
    }
    (root / "result.json").write_text(json.dumps(result_doc), encoding="utf-8")


@pytest.mark.django_db
def test_register_propagates_tts_backend_and_voice_metadata_without_leaking_secrets(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    _clear_tts_env(monkeypatch)
    secret_key = "sk-cartesia-super-secret-9999"
    secret_token = "ya29.super-secret-oauth-token"
    monkeypatch.setenv("CARTESIA_API_KEY", secret_key)
    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", secret_token)

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_speech_design_job(
        org,
        synthesis={"tts_backend": "cartesia", "languages": ["hinglish", "hi-IN"]},
    )
    attempt_id = uuid4()
    _write_completed_speech_output(
        tmp_path,
        attempt_id=attempt_id,
        result_extra={
            # Decoy secrets that must NEVER be copied into public design_result
            "CARTESIA_API_KEY": secret_key,
            "api_key": "should-never-leak",
            "tts_metadata": {
                "tts_model_id": "sonic-3",
                "api_key": "nested-secret-should-never-leak",
                "authorization": "Bearer xyz",
            },
        },
        suite_mat_config={
            "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
            "tts_backend": "cartesia",
            "languages": ["hinglish", "hi-IN"],
        },
        scenarios={
            "s1_hinglish": {
                "key": "s1_hinglish",
                "metadata": {
                    "tts_backend": "cartesia",
                    "voice": "faf0731e-45d2-4d30-a1f2-1b2c3d4e5f60",
                    "speaker_voices": {
                        "caller": "faf0731e-45d2-4d30-a1f2-1b2c3d4e5f60",
                        "agent": "791d5162-d5eb-40f0-8189-f19db44611d8",
                    },
                    "model_id": "sonic-3",
                    "tts_language": "hi",
                    "api_key": "scenario-secret-should-never-leak",
                },
            }
        },
    )

    fake_env = SimpleNamespace(id=uuid4(), digest="sha256:" + "a" * 64, name="asr_env")
    fake_suite = SimpleNamespace(
        id=uuid4(),
        digest="sha256:" + "b" * 64,
        name="asr_suite",
        personas=[{"scenario_key": "s1_hinglish"}],
    )
    monkeypatch.setattr(
        harness_designs, "register_release", lambda *a, **kw: (fake_env, fake_suite)
    )

    with caplog.at_level(logging.DEBUG):
        design_result, failure = harness_designs._register(job, tmp_path, attempt_id)

    assert failure is None
    assert design_result["tts_backend_resolved"] == "cartesia"
    assert design_result["tts_backends_resolved"] == ["cartesia"]
    assert design_result["tts_voice"] == "faf0731e-45d2-4d30-a1f2-1b2c3d4e5f60"
    assert design_result["tts_voices"] == [
        "faf0731e-45d2-4d30-a1f2-1b2c3d4e5f60",
        "791d5162-d5eb-40f0-8189-f19db44611d8",
    ]
    assert design_result["tts_models"] == ["sonic-3"]
    assert design_result["tts_languages"] == ["hi"]

    serialized = json.dumps(design_result)
    for forbidden in (
        secret_key,
        secret_token,
        "should-never-leak",
        "nested-secret-should-never-leak",
        "scenario-secret-should-never-leak",
        "Bearer xyz",
        "api_key",
    ):
        assert forbidden not in serialized
        assert forbidden not in caplog.text


@pytest.mark.django_db
def test_register_and_complete_design_fail_closed_on_explicit_tts_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_speech_design_job(
        org,
        synthesis={"tts_backend": "cartesia", "languages": ["hinglish"]},
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    job.current_attempt_number = 1
    job.save(update_fields=["current_attempt_number", "updated_at"])

    _write_completed_speech_output(
        tmp_path,
        attempt_id=attempt.id,
        scenarios={
            "s1": {
                "key": "s1",
                "metadata": {
                    "tts_backend": "vertex",
                    "voice": "en-US-Chirp3-HD-Orus",
                },
            }
        },
    )

    register_mock = MagicMock(
        side_effect=AssertionError("must not register release after tts_fallback")
    )
    monkeypatch.setattr(harness_designs, "register_release", register_mock)

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs._register(job, tmp_path, attempt.id)
    assert exc_info.value.code == "tts_fallback"
    assert "cartesia" in exc_info.value.message
    assert "vertex" in exc_info.value.message
    register_mock.assert_not_called()

    # complete_design converts HostedHarnessError("tts_fallback") into a FAILED job.
    monkeypatch.setattr(
        "simulate.services.hosted_harness_key_retirement.schedule_job_sandbox_key_retirement",
        lambda *_a, **_kw: None,
    )
    finished = harness_designs.complete_design(attempt, tmp_path)
    assert finished.state == HostedHarnessJob.State.FAILED
    assert finished.failure is not None
    assert finished.failure["code"] == "tts_fallback"
    assert finished.payload["metadata"]["design_result"] is None


@pytest.mark.django_db
def test_register_fails_closed_when_suite_materialization_config_cartesia_falls_back(
    tmp_path: Path, monkeypatch
) -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    # User left synthesis as auto, but builder chose cartesia in suite/materialization_config.json
    job = _make_speech_design_job(org, synthesis=None)
    attempt_id = uuid4()

    _write_completed_speech_output(
        tmp_path,
        attempt_id=attempt_id,
        suite_mat_config={
            "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
            "tts_backend": "cartesia",
        },
        scenarios={
            "s1": {"key": "s1", "metadata": {"tts_backend": "cartesia", "voice": "v1"}},
            "s2": {"key": "s2", "metadata": {"tts_backend": "vertex", "voice": "v2"}},
        },
    )
    monkeypatch.setattr(
        harness_designs,
        "register_release",
        MagicMock(side_effect=AssertionError("must not register mixed fallback")),
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs._register(job, tmp_path, attempt_id)
    assert exc_info.value.code == "tts_fallback"


@pytest.mark.django_db
def test_register_fails_closed_when_explicit_backend_unverified_in_outputs(
    tmp_path: Path, monkeypatch
) -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_speech_design_job(org, synthesis={"tts_backend": "cartesia"})
    attempt_id = uuid4()

    _write_completed_speech_output(tmp_path, attempt_id=attempt_id, scenarios={})
    monkeypatch.setattr(
        harness_designs,
        "register_release",
        MagicMock(side_effect=AssertionError("must not register unverified backend")),
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs._register(job, tmp_path, attempt_id)
    assert exc_info.value.code == "tts_fallback"


@pytest.mark.django_db
def test_register_rejects_elevenlabs_in_outputs_and_ignores_non_speech_modalities(
    tmp_path: Path, monkeypatch
) -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    speech_job = _make_speech_design_job(org)
    attempt_id = uuid4()
    _write_completed_speech_output(
        tmp_path,
        attempt_id=attempt_id,
        scenarios={"s1": {"key": "s1", "metadata": {"tts_backend": "elevenlabs"}}},
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs._register(speech_job, tmp_path, attempt_id)
    assert exc_info.value.code == "excluded_tts_backend"

    # Non-speech design leaves design_result untouched without TTS metadata keys.
    ocr_dir = tmp_path / "ocr"
    (ocr_dir / "environment").mkdir(parents=True)
    (ocr_dir / "suite").mkdir(parents=True)
    ocr_attempt = uuid4()
    (ocr_dir / "result.json").write_text(
        json.dumps(
            {
                "attempt_id": str(ocr_attempt),
                "status": "completed",
                "modality": SYNTHETIC_MODALITY_OCR_DOCUMENT,
                "environment": {"digest": "sha256:" + "c" * 64},
                "suite": {"digest": "sha256:" + "d" * 64},
            }
        ),
        encoding="utf-8",
    )
    ocr_job = _make_speech_design_job(org, modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    fake_env = SimpleNamespace(id=uuid4(), digest="sha256:" + "c" * 64, name="ocr_env")
    fake_suite = SimpleNamespace(
        id=uuid4(), digest="sha256:" + "d" * 64, name="ocr_suite", personas=[]
    )
    monkeypatch.setattr(
        harness_designs, "register_release", lambda *a, **kw: (fake_env, fake_suite)
    )
    design_result, failure = harness_designs._register(ocr_job, ocr_dir, ocr_attempt)
    assert failure is None
    assert "tts_backend_resolved" not in design_result
    assert "tts_voices" not in design_result
