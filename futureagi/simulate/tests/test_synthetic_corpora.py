"""Unit tests for Wave 4 Platform Backend: Synthetic Modality Engine orchestration."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from django.test import override_settings

from simulate.constants.harness_environment import (
    AGENT_TYPE_CHAT,
    AGENT_TYPE_VOICE,
    SYNTHETIC_MODALITIES,
    SYNTHETIC_MODALITY_MULTIMODAL_VQA,
    SYNTHETIC_MODALITY_OCR_DOCUMENT,
    SYNTHETIC_MODALITY_PROCEDURAL_SIM,
    SYNTHETIC_MODALITY_SPEECH_ASR,
)
from simulate.models import HarnessCorpusSource, HostedHarnessJob
from simulate.models.rl_catalog import HOSTABLE_CORPUS_LICENSES
from simulate.serializers.harness_release import (
    HarnessDesignRequestSerializer,
    SynthesisConfigSerializer,
)
from simulate.services import (
    harness_designs,
    harness_releases,
    hosted_harness_gateway,
    rl_corpora,
    synthetic_corpora,
)
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32


# --- Archive & sealed-bundle test builders ------------------------------------------------


def _file_entries(root: Path, exclude: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        if rel == exclude:
            continue
        body = path.read_bytes()
        entries.append(
            {
                "path": rel,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        )
    return entries


def _write_sealed_manifest(
    root: Path, filename: str, payload: dict[str, Any]
) -> dict[str, Any]:
    with_files = {**payload, "files": _file_entries(root, filename)}
    digest = harness_releases.release_manifest_digest(with_files)
    sealed = {**with_files, "digest": digest}
    (root / filename).write_text(json.dumps(sealed, indent=2), encoding="utf-8")
    return sealed


def _tar_dir(root: Path, target_tarball: Path) -> Path:
    with tarfile.open(target_tarball, mode="w:gz") as tar:
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            rel = path.relative_to(root).as_posix()
            tar.add(path, arcname=rel)
    return target_tarball


def _build_synthetic_corpus_output(
    out_dir: Path,
    *,
    license_spdx: str = "LicenseRef-FutureAGI-Synthetic",
    commercial_use: bool = True,
    modality: str = SYNTHETIC_MODALITY_OCR_DOCUMENT,
) -> tuple[Path, str]:
    snapshot = "abcdef123456" + "0" * 52
    snap12 = snapshot[:12]

    env_dir = out_dir / "environment"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "tools.json").write_text("[]", encoding="utf-8")
    (env_dir / "policy.json").write_text("{}", encoding="utf-8")
    env_manifest = _write_sealed_manifest(
        env_dir,
        "release.json",
        {
            "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
            "name": "synth_invoice_ocr",
        },
    )

    sources_dir = out_dir / "sources"
    shards_dir = out_dir / "shards"
    sources_dir.mkdir(parents=True, exist_ok=True)
    shards_dir.mkdir(parents=True, exist_ok=True)

    parquet_bytes = b"PAR1synthetic-rows-payloadPAR1"
    source_file = sources_dir / "part-00000.parquet"
    source_file.write_bytes(parquet_bytes)

    train_shard_bytes = b"sqlite-train-shard"
    test_shard_bytes = b"sqlite-test-shard"
    (shards_dir / "train_0.sqlite.gz").write_bytes(train_shard_bytes)
    (shards_dir / "test_0.sqlite.gz").write_bytes(test_shard_bytes)

    groups = [
        {
            "key": "invoice.en",
            "split": "train",
            "labels": {"domain": "invoice", "language": "en"},
            "count": 8,
        },
        {
            "key": "invoice.en",
            "split": "test",
            "labels": {"domain": "invoice", "language": "en"},
            "count": 4,
        },
    ]
    corpus_doc = {
        "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
        "snapshot": snapshot,
        "groups": groups,
        "sources": [
            {
                "path": "sources/part-00000.parquet",
                "size": len(parquet_bytes),
                "sha256": hashlib.sha256(parquet_bytes).hexdigest(),
            }
        ],
        "shards": [
            {
                "group": 0,
                "first": 0,
                "count": 8,
                "path": "shards/train_0.sqlite.gz",
                "size": len(train_shard_bytes),
                "sha256": hashlib.sha256(train_shard_bytes).hexdigest(),
            },
            {
                "group": 1,
                "first": 0,
                "count": 4,
                "path": "shards/test_0.sqlite.gz",
                "size": len(test_shard_bytes),
                "sha256": hashlib.sha256(test_shard_bytes).hexdigest(),
            },
        ],
    }
    blind_handles = [f"{snap12}.test.invoice.en.{i}" for i in range(4)]

    suite_dir = out_dir / "suite"
    suite_dir.mkdir(parents=True, exist_ok=True)
    (suite_dir / "corpus.json").write_text(
        json.dumps(corpus_doc, indent=2), encoding="utf-8"
    )
    (suite_dir / "blind.json").write_text(
        json.dumps(blind_handles, indent=2), encoding="utf-8"
    )
    (suite_dir / "proofs.json").write_text(
        json.dumps(
            {
                "environment": env_manifest["digest"],
                "corpus": {
                    "engine": rl_corpora.CORPUS_PROOF_ENGINE,
                    "document_overlap": 0,
                    "blind_load_failures": 0,
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    _write_sealed_manifest(
        suite_dir,
        "suite.json",
        {
            "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
            "name": "synth_invoice_ocr_v1",
            "environment": {"digest": env_manifest["digest"]},
            "source": rl_corpora.CORPUS_SOURCE,
            "scenarios": [],
            "corpus": {
                "snapshot": snapshot,
                "groups": groups,
                "blind_count": len(blind_handles),
                "evaluation_only": False,
                "license": {
                    "spdx": license_spdx,
                    "commercial_use": commercial_use,
                    "text_sha256": "b" * 64,
                    "attribution": "Synthetic data generated by Future AGI ALK.",
                },
            },
        },
    )

    result_doc = {
        "schema_version": synthetic_corpora.SYNTH_JOB_RESULT_SCHEMA,
        "modality": modality,
        "domain": "invoice",
        "bundle_kind": "corpus",
        "snapshot": snapshot,
        "environment_dir": "/work/synth-output/environment",
        "suite_dir": "/work/synth-output/suite",
        "sources_dir": "/work/synth-output/sources",
        "shards_dir": "/work/synth-output/shards",
        "license_spdx": license_spdx,
        "evaluation_only": False,
        "counts_by_split": {"train": 8, "test": 4},
    }
    (out_dir / "result.json").write_text(
        json.dumps(result_doc, indent=2), encoding="utf-8"
    )
    return out_dir, snapshot


def _build_synthetic_runner_output(out_dir: Path, *, tamper: bool = False) -> Path:
    staging = out_dir / "_staging"
    env_dir = staging / "environment"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "tools.json").write_text("[]", encoding="utf-8")
    (env_dir / "policy.json").write_text("{}", encoding="utf-8")
    env_manifest = _write_sealed_manifest(
        env_dir,
        "release.json",
        {
            "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
            "name": "synth_portsim",
            "world_runtime": "discrete_event_ops",
        },
    )

    suite_dir = staging / "suite"
    scen_dir = suite_dir / "scenarios" / "portsim_0"
    scen_dir.mkdir(parents=True, exist_ok=True)
    (scen_dir / "scenario.json").write_text(
        json.dumps({"use_case": "portsim"}), encoding="utf-8"
    )
    (suite_dir / "proofs.json").write_text(
        json.dumps(
            {
                "parity_proof": {
                    "engine": "bench_oracle_nop_contrast",
                    "parity_matched": True,
                    "known_failure_matched": True,
                }
            }
        ),
        encoding="utf-8",
    )
    (suite_dir / "provision.json").write_text(
        json.dumps({"personas": [{"scenario_key": "portsim_0"}]}), encoding="utf-8"
    )
    suite_manifest = _write_sealed_manifest(
        suite_dir,
        "suite.json",
        {
            "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
            "name": "synth_portsim_v1",
            "environment": {"digest": env_manifest["digest"]},
            "world_runtime": "discrete_event_ops",
            "scenarios": [
                {
                    "key": "portsim_0",
                    "origin": "base",
                    "path": "scenarios/portsim_0",
                }
            ],
        },
    )

    if tamper:
        (env_dir / "tools.json").write_text('[{"tampered": true}]', encoding="utf-8")

    _tar_dir(env_dir, out_dir / "environment_release.tar.gz")
    _tar_dir(suite_dir, out_dir / "suite_release.tar.gz")

    result_doc = {
        "schema_version": synthetic_corpora.SYNTH_JOB_RESULT_SCHEMA,
        "modality": SYNTHETIC_MODALITY_PROCEDURAL_SIM,
        "domain": "portsim",
        "bundle_kind": "runner",
        "snapshot": suite_manifest["digest"],
        "license_spdx": "LicenseRef-FutureAGI-Synthetic",
        "evaluation_only": False,
        "counts_by_split": {"train": 1, "test": 0},
    }
    (out_dir / "result.json").write_text(
        json.dumps(result_doc, indent=2), encoding="utf-8"
    )
    return out_dir


# --- 1. Constants & Serializers -----------------------------------------------------------


def test_synthetic_modalities_constant_and_existing_preserved():
    assert SYNTHETIC_MODALITIES == (
        "ocr_document",
        "speech_asr",
        "multimodal_vqa",
        "procedural_sim",
    )
    assert AGENT_TYPE_CHAT == "chat"
    assert AGENT_TYPE_VOICE == "voice"


def test_synthesis_config_serializer_defaults_and_bounds():
    assert "allow_training_with_cloud_tts" not in SynthesisConfigSerializer().fields

    s = SynthesisConfigSerializer(data={"allow_training_with_cloud_tts": True})
    assert s.is_valid(), s.errors
    assert s.validated_data == {
        "count": 100,
        "seed": 42,
        "languages": ["en"],
        "difficulty": "mixed",
        "tts_backend": "auto",
    }
    assert "allow_training_with_cloud_tts" not in s.validated_data

    for bad_count in (0, -5, 2001):
        bad = SynthesisConfigSerializer(data={"count": bad_count})
        assert not bad.is_valid()
        assert "count" in bad.errors

    for ok_count in (1, 2000):
        ok = SynthesisConfigSerializer(data={"count": ok_count})
        assert ok.is_valid(), ok.errors


@pytest.mark.parametrize(
    "bad_backend",
    [
        "elevenlabs",
        "ElevenLabs",
        "eleven_labs",
        "eleven-labs",
        "eleven labs",
        "Eleven Labs",
        "eleven.labs",
        "11labs",
        "11 labs",
    ],
)
def test_synthesis_config_serializer_hard_rejects_elevenlabs(bad_backend: str):
    assert synthetic_corpora.is_excluded_tts_backend(bad_backend) is True
    s = SynthesisConfigSerializer(data={"tts_backend": bad_backend})
    assert not s.is_valid()
    assert "tts_backend" in s.errors
    assert "ElevenLabs" in str(s.errors["tts_backend"][0])


@pytest.mark.parametrize(
    "backend",
    ["auto", "vertex", "gemini", "cartesia"],
)
def test_synthesis_config_serializer_accepts_allowed_tts_backends(backend: str):
    s = SynthesisConfigSerializer(data={"tts_backend": backend})
    assert s.is_valid(), s.errors
    assert s.validated_data["tts_backend"] == backend


def test_synthesis_config_and_service_reject_openai_tts():
    s = SynthesisConfigSerializer(data={"tts_backend": "openai"})
    assert not s.is_valid()
    assert "tts_backend" in s.errors

    with pytest.raises(HostedHarnessError) as svc_exc:
        synthetic_corpora.platform_tts_env_and_egress("openai")
    assert svc_exc.value.code == "invalid_tts_backend"
    assert svc_exc.value.status_code == 400

    job = SimpleNamespace(
        payload={
            "metadata": {
                "design": {
                    "name": "asr_openai_bad",
                    "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
                    "synthesis": {"tts_backend": "openai"},
                }
            }
        }
    )
    with pytest.raises(HostedHarnessError) as spec_exc:
        synthetic_corpora.build_synth_job_spec(job)
    assert spec_exc.value.code == "invalid_tts_backend"
    assert spec_exc.value.status_code == 400


def test_design_request_serializer_synthetic_modalities_and_validation():
    base = {
        "name": "Synth Env",
        "requirements": "Build OCR invoices",
        "idempotency_key": "k1",
    }
    for mod in SYNTHETIC_MODALITIES:
        s = HarnessDesignRequestSerializer(
            data={**base, "modality": mod, "synthesis": {"count": 50, "seed": 7}}
        )
        assert s.is_valid(), s.errors
        assert s.validated_data["modality"] == mod
        assert s.validated_data["synthesis"]["count"] == 50

    # tts_backend is allowed on speech_asr, rejected on non-speech synthetic modalities.
    speech_ok = HarnessDesignRequestSerializer(
        data={
            **base,
            "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
            "synthesis": {"tts_backend": "vertex"},
        }
    )
    assert speech_ok.is_valid(), speech_ok.errors

    for non_speech in (
        SYNTHETIC_MODALITY_OCR_DOCUMENT,
        SYNTHETIC_MODALITY_MULTIMODAL_VQA,
        SYNTHETIC_MODALITY_PROCEDURAL_SIM,
    ):
        bad_tts = HarnessDesignRequestSerializer(
            data={
                **base,
                "modality": non_speech,
                "synthesis": {"tts_backend": "vertex"},
            }
        )
        assert not bad_tts.is_valid()
        assert "synthesis" in bad_tts.errors

    # Non-synthetic modality with synthesis config is rejected.
    bad = HarnessDesignRequestSerializer(
        data={**base, "modality": "chat", "synthesis": {"count": 10}}
    )
    assert not bad.is_valid()
    assert "synthesis" in bad.errors

    bad_null = HarnessDesignRequestSerializer(data={**base, "synthesis": {"count": 10}})
    assert not bad_null.is_valid()
    assert "synthesis" in bad_null.errors


def test_byo_corpus_register_serializer_excludes_platform_provider():
    from rest_framework import serializers

    from simulate.serializers.rl_corpora import HarnessCorpusRegisterRequestSerializer

    provider_field = HarnessCorpusRegisterRequestSerializer().fields["provider"]
    assert isinstance(provider_field, serializers.ChoiceField)
    assert "platform" not in provider_field.choices
    bad = HarnessCorpusRegisterRequestSerializer(
        data={"provider": "platform", "bucket": "fagi-bucket"}
    )
    assert not bad.is_valid()
    assert "provider" in bad.errors


# --- 2. Image magic-byte & size validation ------------------------------------------------


@pytest.mark.parametrize(
    "name,body,expected",
    [
        ("sample.png", PNG_BYTES, "image/png"),
        ("SAMPLE.PNG", PNG_BYTES, "image/png"),
        ("scan.jpg", JPEG_BYTES, "image/jpeg"),
        ("scan.jpeg", JPEG_BYTES, "image/jpeg"),
    ],
)
def test_document_type_accepts_valid_images(name: str, body: bytes, expected: str):
    assert harness_designs.document_type(name, body) == expected


@pytest.mark.parametrize(
    "name,body",
    [
        ("fake.png", b"not a png at all"),
        ("wrong.png", JPEG_BYTES),
        ("wrong.jpg", PNG_BYTES),
        ("fake.jpeg", b"hello world"),
    ],
)
def test_document_type_rejects_bad_image_magic_bytes(name: str, body: bytes):
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs.document_type(name, body)
    assert exc_info.value.code == "document_unsupported"
    assert exc_info.value.status_code == 415


def test_document_type_enforces_20mb_image_cap():
    too_big_png = PNG_BYTES + b"\x00" * (20 * 1024 * 1024)
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs.document_type("huge.png", too_big_png)
    assert exc_info.value.code == "document_too_large"
    assert exc_info.value.status_code == 413


# --- 3. License allowlist -----------------------------------------------------------------


def test_synthetic_license_in_allowlist_and_validate_corpus_license():
    assert "LicenseRef-FutureAGI-Synthetic" in HOSTABLE_CORPUS_LICENSES
    doc = {
        "spdx": "LicenseRef-FutureAGI-Synthetic",
        "commercial_use": True,
        "text_sha256": "a" * 64,
        "attribution": "Generated by Future AGI ALK",
    }
    validated = rl_corpora.validate_corpus_license(
        doc, is_system_release=True, suite_name="synth_suite"
    )
    assert validated["spdx"] == "LicenseRef-FutureAGI-Synthetic"
    assert validated["commercial_use"] is True

    with pytest.raises(HostedHarnessError) as exc_info:
        rl_corpora.validate_corpus_license(
            {**doc, "spdx": "CC-BY-NC-4.0", "commercial_use": False},
            is_system_release=True,
            suite_name="nc_suite",
        )
    assert exc_info.value.code == "corpus_license_not_hostable"


# --- 4. build_synth_job_spec & platform_tts_env_and_egress --------------------------------


def test_build_synth_job_spec_defaults_and_strips_raw_sample_bytes():
    job = SimpleNamespace(
        payload={
            "metadata": {
                "design": {
                    "name": "invoice_ocr",
                    "modality": SYNTHETIC_MODALITY_OCR_DOCUMENT,
                    "documents": [
                        {"id": str(uuid4()), "name": "sample_1.png", "size": 100}
                    ],
                    "synthesis": {
                        "count": 25,
                        "field_schema": {
                            "total": "decimal",
                            "raw_bytes": b"\x89PNG\r\n\x1a\nsecret",
                            "base64": "aGVsbG8=",
                        },
                        "extra": {
                            "dpi": 200,
                            "sample_bytes": b"raw-audio-or-image",
                            "image_bytes": b"secret",
                            "nested": {"body": "should-be-stripped", "keep": "ok"},
                        },
                    },
                }
            }
        }
    )
    spec_doc = synthetic_corpora.build_synth_job_spec(job)
    assert spec_doc["name"] == "invoice_ocr"
    assert spec_doc["hosted"] is True
    assert spec_doc["samples"] == ["/work/documents/sample_1.png"]
    spec = spec_doc["spec"]
    assert spec["modality"] == "ocr_document"
    assert spec["domain"] == "invoice"
    assert spec["perturb_profile"] == "office_scan"
    assert spec["count"] == 25
    assert spec["seed"] == 42
    assert spec["languages"] == ["en"]
    assert spec["field_schema"] == {"total": "decimal"}
    assert spec["extra"] == {"dpi": 200, "nested": {"keep": "ok"}}


def test_build_synth_job_spec_rejects_elevenlabs():
    job = SimpleNamespace(
        payload={
            "metadata": {
                "design": {
                    "name": "asr_bad",
                    "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
                    "synthesis": {"tts_backend": "elevenlabs"},
                }
            }
        }
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        synthetic_corpora.build_synth_job_spec(job)
    assert exc_info.value.code == "excluded_tts_backend"


def test_platform_tts_env_and_egress_priority_and_elevenlabs_rejection(monkeypatch):
    for var in (
        "GOOGLE_CLOUD_PROJECT",
        "VERTEX_PROJECT_ID",
        "GOOGLE_CLOUD_LOCATION",
        "VERTEX_LOCATION",
        "VERTEX_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CARTESIA_API_KEY",
        "OPENAI_API_KEY",
        "ELEVENLABS_API_KEY",
        "ELEVEN_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("ELEVENLABS_API_KEY", "never-leak")
    with pytest.raises(HostedHarnessError) as exc_info:
        synthetic_corpora.platform_tts_env_and_egress("elevenlabs")
    assert exc_info.value.code == "excluded_tts_backend"

    # Cartesia only -> auto selects Cartesia and opens ONLY api.cartesia.ai.
    monkeypatch.setenv("CARTESIA_API_KEY", "cart-key")
    env, hosts = synthetic_corpora.platform_tts_env_and_egress("auto")
    assert env == {"CARTESIA_API_KEY": "cart-key"}
    assert hosts == ["api.cartesia.ai"]
    assert "ELEVENLABS_API_KEY" not in env

    # Adding Gemini -> auto prefers Gemini over Cartesia, opening ONLY Gemini host.
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    env, hosts = synthetic_corpora.platform_tts_env_and_egress("auto")
    assert env == {"GEMINI_API_KEY": "gem-key"}
    assert hosts == ["generativelanguage.googleapis.com"]

    # Adding Vertex auth -> auto prefers Vertex, opening ONLY texttospeech.googleapis.com.
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "fagi-proj")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", "vtx-tok")
    env, hosts = synthetic_corpora.platform_tts_env_and_egress("auto")
    assert env == {
        "GOOGLE_CLOUD_PROJECT": "fagi-proj",
        "GOOGLE_CLOUD_LOCATION": "us-central1",
        "VERTEX_TTS_ACCESS_TOKEN": "vtx-tok",
    }
    assert hosts == ["texttospeech.googleapis.com"]

    # Explicit cartesia still returns ONLY cartesia env & host.
    env, hosts = synthetic_corpora.platform_tts_env_and_egress("cartesia")
    assert env == {"CARTESIA_API_KEY": "cart-key"}
    assert hosts == ["api.cartesia.ai"]


def test_platform_tts_vertex_mints_token_and_auto_falls_back_when_unavailable(
    monkeypatch,
):
    for var in (
        "GOOGLE_CLOUD_PROJECT",
        "VERTEX_PROJECT_ID",
        "GOOGLE_CLOUD_LOCATION",
        "VERTEX_LOCATION",
        "VERTEX_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CARTESIA_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    # Host has GOOGLE_APPLICATION_CREDENTIALS path + GEMINI_API_KEY + CARTESIA_API_KEY.
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/host/only/sa.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "fagi-prod")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-fallback-key")
    monkeypatch.setenv("CARTESIA_API_KEY", "cart-fallback-key")

    # 1. When token minting succeeds -> picks Vertex with minted token, NEVER host path.
    monkeypatch.setattr(
        synthetic_corpora,
        "_mint_vertex_tts_access_token",
        lambda: "minted-short-lived-token",
    )
    env, hosts = synthetic_corpora.platform_tts_env_and_egress("auto")
    assert env == {
        "GOOGLE_CLOUD_PROJECT": "fagi-prod",
        "VERTEX_TTS_ACCESS_TOKEN": "minted-short-lived-token",
    }
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert hosts == ["texttospeech.googleapis.com"]

    # 2. When token minting returns None -> auto falls back to Gemini (never broken Vertex).
    monkeypatch.setattr(
        synthetic_corpora, "_mint_vertex_tts_access_token", lambda: None
    )
    env, hosts = synthetic_corpora.platform_tts_env_and_egress("auto")
    assert env == {"GEMINI_API_KEY": "gem-fallback-key"}
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert hosts == ["generativelanguage.googleapis.com"]

    # 3. Without Gemini -> auto falls back to Cartesia.
    monkeypatch.delenv("GEMINI_API_KEY")
    env, hosts = synthetic_corpora.platform_tts_env_and_egress("auto")
    assert env == {"CARTESIA_API_KEY": "cart-fallback-key"}
    assert hosts == ["api.cartesia.ai"]

    # 4. Without any usable auth -> returns empty (never broken Vertex with project only).
    monkeypatch.delenv("CARTESIA_API_KEY")
    env, hosts = synthetic_corpora.platform_tts_env_and_egress("auto")
    assert env == {}
    assert hosts == []


def test_tts_secrets_travel_via_request_env_never_cmdline():
    from simulate.services.hosted_sandbox.base import (
        SandboxCommandRequest,
        SandboxCommandStep,
    )
    from simulate.services.hosted_sandbox.e2b import E2BProcess
    from simulate.services.hosted_sandbox.session_commands import (
        isolated_session_command,
    )

    secret_token = "super-secret-vertex-tts-token-999"
    cmd = "python -m fi.alk.synth.hosted --job /work/synth-job.json --output /work/synth-output"
    # Design steps carry NO env on SandboxCommandStep; TTS secrets travel via request.env.
    step = SandboxCommandStep(cmd, harness=True)
    wrapped = isolated_session_command(
        (step,),
        "user",
        "/run/futureagi/provider-commands/t.log",
        "/run/futureagi/provider-commands/t.exit",
    )
    assert secret_token not in wrapped
    assert "VERTEX_TTS_ACCESS_TOKEN" not in wrapped

    # Verify E2BProcess forwards request.env via E2B envs= on both isolated and plain paths.
    class FakeCommands:
        def __init__(self, isolate_exit: int, captured: dict[str, Any]) -> None:
            self._isolate_exit = isolate_exit
            self._captured = captured

        def run(self, command, **kwargs):
            if command.startswith("test -f "):
                return SimpleNamespace(
                    exit_code=self._isolate_exit, stdout="", stderr=""
                )
            self._captured["command"] = command
            self._captured["kwargs"] = kwargs
            return SimpleNamespace(pid=42)

    for isolate_exit in (0, 1):
        captured: dict[str, Any] = {}
        fake_e2b = SimpleNamespace(
            sandbox_id="sbx-tts-1", commands=FakeCommands(isolate_exit, captured)
        )
        proc = E2BProcess(fake_e2b, os_user="user")
        req = SandboxCommandRequest(
            command=cmd,
            env={"VERTEX_TTS_ACCESS_TOKEN": secret_token, "GOOGLE_CLOUD_PROJECT": "p1"},
            run_async=True,
            steps=(step,),
        )
        proc.execute_session_command("alk-entrypoint", req)
        assert secret_token not in captured["command"]
        assert "VERTEX_TTS_ACCESS_TOKEN" not in captured["command"]
        assert captured["kwargs"]["envs"]["VERTEX_TTS_ACCESS_TOKEN"] == secret_token
        assert captured["kwargs"]["envs"]["GOOGLE_CLOUD_PROJECT"] == "p1"


# --- 5. Provider=PLATFORM read_grant & org/prefix isolation -------------------------------


@pytest.mark.django_db
def test_platform_provider_read_grant_presigns_and_enforces_org_isolation(
    organization, monkeypatch
):
    from accounts.models import Organization

    other_org = Organization.objects.create(name="Other Synth Org")
    snapshot = "123456abcdef" + "0" * 52
    corpus_doc = {
        "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
        "snapshot": snapshot,
        "groups": [{"key": "invoice.en", "split": "train", "count": 4}],
        "sources": [
            {"path": "sources/part-00000.parquet", "size": 100, "sha256": "a" * 64}
        ],
        "shards": [
            {
                "group": 0,
                "first": 0,
                "count": 4,
                "path": "shards/train_0.sqlite.gz",
                "size": 50,
                "sha256": "b" * 64,
            }
        ],
    }

    with override_settings(RL_CORPUS_BUCKET="fagi-rl-corpora"):
        env = harness_releases.HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            name="org_synth_env",
            digest=f"sha256:{uuid4().hex}",
            manifest={},
            object_key="releases/env.tar.gz",
        )
        suite = harness_releases.HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            environment=env,
            name="org_synth_suite",
            digest=f"sha256:{uuid4().hex}",
            manifest={
                "source": rl_corpora.CORPUS_SOURCE,
                "corpus": {"snapshot": snapshot},
            },
            object_key="releases/suite.tar.gz",
            personas=[],
        )
        source = HarnessCorpusSource.no_workspace_objects.create(
            organization=organization,
            suite=suite,
            provider=HarnessCorpusSource.Provider.PLATFORM,
            bucket="fagi-rl-corpora",
            prefix=f"synthetic/{organization.id}/{snapshot[:12]}",
            license_spdx="LicenseRef-FutureAGI-Synthetic",
            commercial_use=True,
            license_sha256="c" * 64,
        )

        # Build an in-memory suite archive carrying corpus.json
        buf = io.BytesIO()
        raw_corpus = json.dumps(corpus_doc).encode("utf-8")
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("corpus.json")
            info.size = len(raw_corpus)
            tar.addfile(info, io.BytesIO(raw_corpus))
        suite_tar = buf.getvalue()

        signed_calls: list[tuple[str, str]] = []

        def fake_presign(bucket: str, key: str, *, expires):
            signed_calls.append((bucket, key))
            return f"https://storage.example.com/{bucket}/{key}?sig=ok"

        monkeypatch.setattr(harness_releases, "_download", lambda _k: suite_tar)
        monkeypatch.setattr(
            "tfc.utils.storage_client.get_presigned_object_url", fake_presign
        )

        playable = SimpleNamespace(suite_release=suite)
        grant = rl_corpora.read_grant(
            playable, ttl_seconds=900, organization=organization
        )
        assert grant is not None
        assert set(grant["grant"]["urls"].keys()) == {
            "shards/train_0.sqlite.gz",
            "sources/part-00000.parquet",
        }
        assert grant["egress_hosts"] == ["storage.example.com"]
        assert len(grant["redact_values"]) == 2
        for bucket_arg, key_arg in signed_calls:
            assert bucket_arg == "fagi-rl-corpora"
            assert key_arg.startswith(f"synthetic/{organization.id}/{snapshot[:12]}/")

        # Cross-org access is refused (410).
        with pytest.raises(HostedHarnessError) as cross_org:
            rl_corpora.read_grant(playable, ttl_seconds=900, organization=other_org)
        assert cross_org.value.code == "release_removed"

        # Prefix outside org's synthetic namespace is refused (403).
        source.prefix = f"synthetic/{other_org.id}/{snapshot[:12]}"
        source.save(update_fields=["prefix"])
        with pytest.raises(HostedHarnessError) as bad_prefix:
            rl_corpora.read_grant(playable, ttl_seconds=900, organization=organization)
        assert bad_prefix.value.code == "corpus_prefix_invalid"
        assert bad_prefix.value.status_code == 403

        # BYO registration endpoint refuses provider="platform".
        user = SimpleNamespace(is_authenticated=True, is_anonymous=False)
        with override_settings(RL_BYO_CORPORA=True):
            with pytest.raises(HostedHarnessError) as bad_byo:
                rl_corpora.register_byo_corpus(
                    organization=organization,
                    user=user,
                    archive_bytes=b"irrelevant",
                    provider="platform",
                    bucket="fagi-rl-corpora",
                )
        assert bad_byo.value.code == "corpus_provider_invalid"


# --- 6. settle_synthetic_output (corpus + runner) -----------------------------------------


@pytest.mark.django_db
def test_settle_synthetic_output_corpus_uploads_registers_and_creates_source(
    organization, tmp_path, monkeypatch
):
    out_dir, snapshot = _build_synthetic_corpus_output(tmp_path / "out")

    uploaded_objects: dict[tuple[str, str], bytes] = {}

    class FakeStorageClient:
        def put_object(self, bucket, key, data, length, content_type=""):
            raw = data.read()
            assert len(raw) == length
            uploaded_objects[(bucket, key)] = raw

    fake_storage = FakeStorageClient()
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client", lambda: fake_storage
    )
    monkeypatch.setattr(
        "simulate.services.harness_releases._upload", lambda *_a, **_k: None
    )

    job = SimpleNamespace(organization=organization, workspace=None)
    with override_settings(RL_CORPUS_BUCKET="fagi-synth-bucket"):
        settled = synthetic_corpora.settle_synthetic_output(
            job, output_dir=out_dir, organization=organization
        )

    snap12 = snapshot[:12]
    expected_prefix = f"synthetic/{organization.id}/{snap12}"
    assert settled["bundle_kind"] == "corpus"
    assert settled["license_spdx"] == "LicenseRef-FutureAGI-Synthetic"
    assert settled["corpus_prefix"] == expected_prefix
    assert settled["uploaded_objects"] == 3
    assert set(uploaded_objects.keys()) == {
        ("fagi-synth-bucket", f"{expected_prefix}/sources/part-00000.parquet"),
        ("fagi-synth-bucket", f"{expected_prefix}/shards/train_0.sqlite.gz"),
        ("fagi-synth-bucket", f"{expected_prefix}/shards/test_0.sqlite.gz"),
    }

    source = HarnessCorpusSource.no_workspace_objects.get(
        id=settled["corpus_source_id"]
    )
    assert source.provider == HarnessCorpusSource.Provider.PLATFORM
    assert source.organization_id == organization.id
    assert source.bucket == "fagi-synth-bucket"
    assert source.prefix == expected_prefix
    assert source.license_spdx == "LicenseRef-FutureAGI-Synthetic"
    assert source.commercial_use is True


@pytest.mark.django_db
def test_settle_synthetic_output_corpus_rejects_non_synthetic_license(
    organization, tmp_path
):
    out_dir, _ = _build_synthetic_corpus_output(
        tmp_path / "bad_lic", license_spdx="Apache-2.0"
    )
    job = SimpleNamespace(organization=organization, workspace=None)
    with pytest.raises(HostedHarnessError) as exc_info:
        synthetic_corpora.settle_synthetic_output(
            job, output_dir=out_dir, organization=organization
        )
    assert exc_info.value.code == "synthetic_license_invalid"


@pytest.mark.django_db
def test_settle_synthetic_output_runner_verifies_tarballs_and_registers(
    organization, tmp_path, monkeypatch
):
    out_dir = _build_synthetic_runner_output(tmp_path / "runner_ok")
    monkeypatch.setattr(
        "simulate.services.harness_releases._upload", lambda *_a, **_k: None
    )

    job = SimpleNamespace(organization=organization, workspace=None)
    settled = synthetic_corpora.settle_synthetic_output(
        job, output_dir=out_dir, organization=organization
    )
    assert settled["bundle_kind"] == "runner"
    assert settled["modality"] == SYNTHETIC_MODALITY_PROCEDURAL_SIM
    assert settled["environment"]["name"] == "synth_portsim"
    assert settled["suite"]["name"] == "synth_portsim_v1"

    # Tampered tarball is rejected by _verify_sealed_tarball before registration.
    tampered_dir = _build_synthetic_runner_output(
        tmp_path / "runner_tampered", tamper=True
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        synthetic_corpora.settle_synthetic_output(
            job, output_dir=tampered_dir, organization=organization
        )
    assert exc_info.value.code == "benchmark_seal_file_digest_mismatch"


# --- 7. design_launch_for, complete_design & run_procedural_synth_worker ------------------


@pytest.mark.django_db
def test_design_launch_for_synthetic_reuses_single_hosted_template_and_tts_egress(
    organization, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "plat-gem-key")
    for var in (
        "VERTEX_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "CARTESIA_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    with override_settings(ALK_E2B_TEMPLATE_REFERENCE="alk-hosted-e2b:build-999"):
        # OCR: single hosted template, ZERO TTS env/egress.
        ocr_job = HostedHarnessJob(
            organization=organization,
            payload={
                "metadata": {
                    "design": {
                        "name": "ocr_test",
                        "modality": SYNTHETIC_MODALITY_OCR_DOCUMENT,
                        "synthesis": {"count": 40},
                    }
                }
            },
        )
        ocr_launch = harness_designs.design_launch_for(ocr_job)
        assert ocr_launch is not None
        assert synthetic_corpora.SYNTH_JOB_PATH == "/work/synth-job.json"
        assert ocr_launch.execution_target == "e2b"
        assert ocr_launch.template_reference == "alk-hosted-e2b:build-999"
        assert (
            ocr_launch.command
            == "python -m fi.alk.synth.hosted --job /work/synth-job.json --output /work/synth-output"
        )
        assert any(path == "/work/synth-job.json" for path, _ in ocr_launch.uploads)
        assert not any(path == "/work/job.json" for path, _ in ocr_launch.uploads)
        assert ocr_launch.output_dir == "/work/synth-output"
        assert ocr_launch.env == ()
        assert ocr_launch.egress_hosts == ()

        # Speech ASR: single hosted template, attaches ONLY chosen platform TTS env & host.
        asr_job = HostedHarnessJob(
            organization=organization,
            payload={
                "metadata": {
                    "design": {
                        "name": "asr_test",
                        "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
                        "synthesis": {"count": 30, "tts_backend": "auto"},
                    }
                }
            },
        )
        asr_launch = harness_designs.design_launch_for(asr_job)
        assert asr_launch is not None
        assert asr_launch.execution_target == "e2b"
        assert asr_launch.template_reference == "alk-hosted-e2b:build-999"
        assert dict(asr_launch.env) == {"GEMINI_API_KEY": "plat-gem-key"}
        assert asr_launch.egress_hosts == ("generativelanguage.googleapis.com",)

        # Procedural sim: executes on platform_worker, NEVER E2B.
        proc_job = HostedHarnessJob(
            organization=organization,
            payload={
                "metadata": {
                    "design": {
                        "name": "portsim_test",
                        "modality": SYNTHETIC_MODALITY_PROCEDURAL_SIM,
                        "synthesis": {"domain": "portsim", "count": 10},
                    }
                }
            },
        )
        proc_launch = harness_designs.design_launch_for(proc_job)
        assert proc_launch is not None
        assert proc_launch.execution_target == "platform_worker"
        assert proc_launch.template_reference is None
        assert proc_launch.command == ""
        assert proc_launch.egress_hosts == ()


def test_run_procedural_synth_worker_invokes_alk_runner_subprocess(
    tmp_path, monkeypatch
):
    called: dict[str, Any] = {}
    fake_python = tmp_path / "alk-python"
    fake_python.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_python.chmod(0o755)
    monkeypatch.setenv("ALK_RUNNER_PYTHON", str(fake_python))

    def fake_subprocess_run(cmd, **_kwargs):
        called["cmd"] = list(cmd)
        job_idx = cmd.index("--job") + 1
        out_idx = cmd.index("--output") + 1
        called["job"] = json.loads(Path(cmd[job_idx]).read_text(encoding="utf-8"))
        out_dir = Path(cmd[out_idx])
        called["out_dir"] = out_dir
        (out_dir / "result.json").write_text('{"ok": true}', encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(synthetic_corpora.subprocess, "run", fake_subprocess_run)

    proc_job = SimpleNamespace(
        payload={
            "metadata": {
                "design": {
                    "name": "airops_demo",
                    "modality": SYNTHETIC_MODALITY_PROCEDURAL_SIM,
                    "synthesis": {"domain": "airops", "count": 12, "seed": 9},
                }
            }
        }
    )
    out = synthetic_corpora.run_procedural_synth_worker(
        proc_job, out_dir=tmp_path / "proc_out"
    )
    assert out == tmp_path / "proc_out"
    assert (out / "result.json").is_file()
    assert called["cmd"][:3] == [str(fake_python), "-m", "fi.alk.synth.hosted"]
    assert called["job"]["spec"]["modality"] == "procedural_sim"
    assert called["job"]["spec"]["domain"] == "airops"
    assert called["job"]["spec"]["count"] == 12

    # Missing ALK_RUNNER_PYTHON / missing /opt/alk-venv fails loudly with 503.
    monkeypatch.setenv("ALK_RUNNER_PYTHON", str(tmp_path / "nonexistent-python"))
    with pytest.raises(HostedHarnessError) as missing_exc:
        synthetic_corpora.run_procedural_synth_worker(
            proc_job, out_dir=tmp_path / "proc_missing"
        )
    assert missing_exc.value.code == "procedural_synth_worker_unavailable"
    assert missing_exc.value.status_code == 503

    # Missing fi.alk.synth module in subprocess maps cleanly to 503.
    monkeypatch.setenv("ALK_RUNNER_PYTHON", str(fake_python))
    monkeypatch.setattr(
        synthetic_corpora.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="ModuleNotFoundError: No module named 'fi.alk.synth'",
        ),
    )
    with pytest.raises(HostedHarnessError) as mod_exc:
        synthetic_corpora.run_procedural_synth_worker(
            proc_job, out_dir=tmp_path / "proc_nomod"
        )
    assert mod_exc.value.code == "procedural_synth_worker_unavailable"
    assert mod_exc.value.status_code == 503

    # Non-procedural modality is rejected.
    ocr_job = SimpleNamespace(
        payload={
            "metadata": {
                "design": {
                    "name": "not_proc",
                    "modality": SYNTHETIC_MODALITY_OCR_DOCUMENT,
                }
            }
        }
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        synthetic_corpora.run_procedural_synth_worker(
            ocr_job, out_dir=tmp_path / "bad_proc"
        )
    assert exc_info.value.code == "synthetic_worker_modality_invalid"


@pytest.mark.django_db
def test_complete_design_delegates_synthetic_modality_to_settle(
    organization, tmp_path, monkeypatch
):
    payload = harness_designs.design_payload(
        organization,
        name="Synthetic VQA",
        requirements="Charts QA",
        modality=SYNTHETIC_MODALITY_MULTIMODAL_VQA,
        synthesis={"domain": "bar_chart", "count": 20},
    )
    job, _ = create_hosted_job(organization, payload, idempotency_key="synth-vqa-1")
    attempt = SimpleNamespace(
        id=uuid4(), job_id=job.id, attempt_number=job.current_attempt_number
    )
    settled_stub = {
        "environment": {"id": str(uuid4()), "digest": "sha256:env", "name": "vqa_env"},
        "suite": {
            "id": str(uuid4()),
            "digest": "sha256:suite",
            "name": "vqa_suite",
            "scenarios": 20,
        },
        "modality": SYNTHETIC_MODALITY_MULTIMODAL_VQA,
        "bundle_kind": "corpus",
    }
    settle_mock = MagicMock(return_value=settled_stub)
    monkeypatch.setattr(synthetic_corpora, "settle_synthetic_output", settle_mock)
    monkeypatch.setattr(
        harness_designs.HarnessEnvironmentRelease.no_workspace_objects,
        "select_related",
        lambda *_a: SimpleNamespace(get=lambda **_k: None),
    )
    monkeypatch.setattr(harness_designs, "design_world_outputs", lambda *_a, **_k: [])

    finished = harness_designs.complete_design(attempt, tmp_path)
    finished.refresh_from_db()
    assert finished.state == HostedHarnessJob.State.COMPLETED
    assert finished.payload["metadata"]["design_result"] == settled_stub
    assert (
        finished.payload["metadata"]["design"]["modality"]
        == SYNTHETIC_MODALITY_MULTIMODAL_VQA
    )
    settle_mock.assert_called_once()


# --- 8. Gateway /work/authoring/synthesis.json handoff ------------------------------------


@pytest.mark.django_db
def test_gateway_maybe_dispatch_synthesis_from_authoring(
    organization, tmp_path, monkeypatch
):
    usage_calls: list[str] = []
    workflow_calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring",
        lambda org_id: usage_calls.append(org_id),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingress._public_base_url",
        lambda _req: "https://api.futureagi.test",
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args: workflow_calls.append(args),
    )
    parent_payload = harness_designs.design_payload(
        organization,
        name="Customer Invoice Agent",
        requirements="Build synthetic OCR suite",
        modality=AGENT_TYPE_CHAT,
    )
    parent_job, _ = create_hosted_job(
        organization, parent_payload, idempotency_key="builder-parent-1"
    )

    assert (
        hosted_harness_gateway._SYNTHESIS_SPEC_PATH == "/work/authoring/synthesis.json"
    )

    # Absent synthesis.json -> returns None.
    assert (
        hosted_harness_gateway.maybe_dispatch_synthesis_from_authoring(
            parent_job, authoring_dir=tmp_path
        )
        is None
    )

    # Valid synthesis.json -> validates schema and dispatches idempotent child design job.
    valid_doc = {
        "schema_version": "futureagi.synthesis-spec.v1",
        "spec": {
            "modality": "ocr_document",
            "domain": "invoice",
            "count": 80,
            "seed": 123,
            "languages": ["en", "hi"],
            "difficulty": "medium",
            "perturb_profile": "phone_photo",
        },
        "preview": [],
    }
    (tmp_path / "synthesis.json").write_text(json.dumps(valid_doc), encoding="utf-8")

    dispatched = hosted_harness_gateway.maybe_dispatch_synthesis_from_authoring(
        parent_job, authoring_dir=tmp_path, dispatch=True
    )
    assert dispatched is not None
    assert dispatched["modality"] == "ocr_document"
    assert dispatched["spec"]["count"] == 80
    assert dispatched["parent_job_id"] == str(parent_job.id)
    assert dispatched["created"] is True
    assert dispatched["workflow_started"] is True
    assert usage_calls == [str(organization.id)]
    assert len(workflow_calls) == 1
    assert workflow_calls[0][0] == dispatched["child_job_id"]

    child_job = HostedHarnessJob.no_workspace_objects.get(id=dispatched["child_job_id"])
    assert child_job.payload["metadata"]["parent_job_id"] == str(parent_job.id)
    assert (
        child_job.payload["metadata"]["source_authoring_spec"]
        == "/work/authoring/synthesis.json"
    )
    assert child_job.payload["metadata"]["design"]["modality"] == "ocr_document"

    # Calling again is idempotent (same child job, created=False, workflow not re-started).
    second = hosted_harness_gateway.maybe_dispatch_synthesis_from_authoring(
        parent_job, authoring_dir=tmp_path, dispatch=True
    )
    assert second is not None
    assert second["child_job_id"] == dispatched["child_job_id"]
    assert second["created"] is False
    assert second["workflow_started"] is False
    assert len(usage_calls) == 1
    assert len(workflow_calls) == 1

    # ElevenLabs inside synthesis.json is rejected.
    bad_tts_doc = {
        "schema_version": "futureagi.synthesis-spec.v1",
        "spec": {
            "modality": "speech_asr",
            "domain": "clinic_intake",
            "tts_backend": "elevenlabs",
        },
    }
    with pytest.raises(HostedHarnessError) as exc_info:
        hosted_harness_gateway.maybe_dispatch_synthesis_from_authoring(
            parent_job, raw_bytes=json.dumps(bad_tts_doc).encode("utf-8")
        )
    assert exc_info.value.code == "synthesis_spec_invalid"

    # Bad schema version is rejected.
    with pytest.raises(HostedHarnessError) as bad_schema:
        hosted_harness_gateway.maybe_dispatch_synthesis_from_authoring(
            parent_job,
            raw_bytes=json.dumps(
                {"schema_version": "unknown.v0", "spec": {"modality": "ocr_document"}}
            ).encode("utf-8"),
        )
    assert bad_schema.value.code == "synthesis_spec_invalid"


@pytest.mark.django_db
def test_build_synth_job_spec_forces_allow_training_with_cloud_tts_false():
    job = SimpleNamespace(
        payload={
            "metadata": {
                "design": {
                    "name": "asr_no_opt_in",
                    "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
                    "synthesis": {
                        "tts_backend": "vertex",
                        "allow_training_with_cloud_tts": True,
                    },
                }
            }
        }
    )
    spec = synthetic_corpora.build_synth_job_spec(job)["spec"]
    assert spec["allow_training_with_cloud_tts"] is False


@pytest.mark.django_db
def test_settle_synthetic_output_fail_closed_evaluation_only_for_speech_and_cloud_tts(
    organization, tmp_path, monkeypatch
):
    out_dir, _snapshot = _build_synthetic_corpus_output(
        tmp_path / "speech_missing_eval_only",
        modality=SYNTHETIC_MODALITY_SPEECH_ASR,
    )
    # Remove evaluation_only from both result.json and suite.json corpus metadata
    # to prove fail-closed default to True for speech_asr / cloud TTS.
    result_path = out_dir / "result.json"
    result_doc = json.loads(result_path.read_text(encoding="utf-8"))
    result_doc.pop("evaluation_only", None)
    result_path.write_text(json.dumps(result_doc), encoding="utf-8")

    suite_dir = out_dir / "suite"
    suite_doc = json.loads((suite_dir / "suite.json").read_text(encoding="utf-8"))
    suite_doc["corpus"].pop("evaluation_only", None)
    suite_doc.pop("digest", None)
    _write_sealed_manifest(suite_dir, "suite.json", suite_doc)

    class FakeStorageClient:
        def put_object(self, bucket, key, data, length, content_type=""):
            data.read()

    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client", lambda: FakeStorageClient()
    )
    monkeypatch.setattr(
        "simulate.services.harness_releases._upload", lambda *_a, **_k: None
    )

    job = SimpleNamespace(
        organization=organization,
        workspace=None,
        payload={
            "metadata": {
                "design": {
                    "name": "asr_eval_only",
                    "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
                }
            }
        },
    )
    with override_settings(RL_CORPUS_BUCKET="fagi-synth-bucket"):
        settled = synthetic_corpora.settle_synthetic_output(
            job, output_dir=out_dir, organization=organization
        )
    assert settled["evaluation_only"] is True


@pytest.mark.django_db
def test_gateway_launch_procedural_sim_runs_on_platform_worker_without_e2b(
    organization, tmp_path, monkeypatch
):
    payload = harness_designs.design_payload(
        organization,
        name="PortSim Local",
        requirements="Procedural port scheduling sim",
        modality=SYNTHETIC_MODALITY_PROCEDURAL_SIM,
        synthesis={"domain": "portsim", "count": 5, "seed": 7},
    )
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="proc-worker-launch-1"
    )

    fake_python = tmp_path / "alk-python"
    fake_python.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_python.chmod(0o755)
    monkeypatch.setenv("ALK_RUNNER_PYTHON", str(fake_python))
    spawned_cmds: list[list[str]] = []

    def fake_subprocess_run(cmd, **_kwargs):
        spawned_cmds.append(list(cmd))
        job_idx = cmd.index("--job") + 1
        out_idx = cmd.index("--output") + 1
        loaded = json.loads(Path(cmd[job_idx]).read_text(encoding="utf-8"))
        assert loaded["spec"]["modality"] == SYNTHETIC_MODALITY_PROCEDURAL_SIM
        assert loaded["spec"]["domain"] == "portsim"
        _build_synthetic_runner_output(Path(cmd[out_idx]))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(synthetic_corpora.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        "simulate.services.harness_releases._upload", lambda *_a, **_k: None
    )
    monkeypatch.setattr(harness_designs, "design_world_outputs", lambda *_a, **_k: [])

    class FailIfSandboxCreatedClient:
        name = "e2b"
        runtime_name = "alk-hosted"
        runtime_digest = "sha256:never-used"

        def create(self, *_args, **_kwargs):
            raise AssertionError("E2B sandbox must never be created for procedural_sim")

    gateway = hosted_harness_gateway.HostedHarnessGateway(require_provider=False)
    gateway.client = FailIfSandboxCreatedClient()  # type: ignore[assignment]
    attempt = gateway.launch(job, endpoint_base_url="https://api.futureagi.test")
    job.refresh_from_db()
    attempt.refresh_from_db()

    assert len(spawned_cmds) == 1
    assert spawned_cmds[0][:3] == [str(fake_python), "-m", "fi.alk.synth.hosted"]
    assert not attempt.provider_ref
    assert attempt.cleanup_verified_at is not None
    assert job.state == HostedHarnessJob.State.COMPLETED
    design_result = job.payload["metadata"]["design_result"]
    assert design_result["bundle_kind"] == "runner"
    assert design_result["modality"] == SYNTHETIC_MODALITY_PROCEDURAL_SIM
    assert design_result["environment"]["name"] == "synth_portsim"
    assert design_result["suite"]["name"] == "synth_portsim_v1"


@pytest.mark.django_db
def test_gateway_settle_dispatches_synthesis_from_authoring_sandbox(
    organization, monkeypatch
):
    from simulate.models import HostedHarnessAttempt, HostedHarnessConversation

    parent_payload = harness_designs.design_payload(
        organization,
        name="Builder Chat OCR",
        requirements="Create OCR synthetic corpus from builder chat",
        modality=AGENT_TYPE_CHAT,
    )
    parent_job, _ = create_hosted_job(
        organization, parent_payload, idempotency_key="builder-settle-handoff-1"
    )
    conv, _ = HostedHarnessConversation.no_workspace_objects.get_or_create(
        job=parent_job,
        defaults={"organization": organization},
    )
    synth_doc = {
        "schema_version": "futureagi.synthesis-spec.v1",
        "spec": {
            "modality": "ocr_document",
            "domain": "invoice",
            "count": 25,
            "seed": 19,
            "languages": ["en"],
            "difficulty": "easy",
            "perturb_profile": "office_scan",
        },
        "preview": [],
    }
    synth_bytes = json.dumps(synth_doc).encode("utf-8")

    import base64

    encoded_synth = (
        f"{len(synth_bytes)}\n{base64.b64encode(synth_bytes).decode('ascii')}"
    )

    def fake_exec(command: str, **_kwargs):
        if hosted_harness_gateway._SYNTHESIS_SPEC_PATH in command:
            return SimpleNamespace(
                exit_code=0, stdout=encoded_synth, result=encoded_synth
            )
        return SimpleNamespace(exit_code=0, stdout="", result="")

    fake_sandbox = SimpleNamespace(
        id="sbx-chat-settle-1",
        process=SimpleNamespace(exec=fake_exec),
    )

    class FakeClient:
        name = "e2b"

        def get(self, _ref, **_kwargs):
            return fake_sandbox

        def delete(self, _sbx, **_kwargs):
            return True

    usage_calls: list[str] = []
    workflow_calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring",
        lambda org_id: usage_calls.append(org_id),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_ingress._public_base_url",
        lambda _req: "https://api.futureagi.test",
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args: workflow_calls.append(args),
    )

    gateway = hosted_harness_gateway.HostedHarnessGateway(require_provider=False)
    gateway.client = FakeClient()  # type: ignore[assignment]
    monkeypatch.setattr(gateway, "_read_chat_sandbox_spend", lambda *_a, **_k: None)

    deleted = gateway._delete_chat_sandbox(
        "sbx-chat-settle-1", conv.id, revoke_key=False
    )
    assert deleted is True

    children = list(
        HostedHarnessJob.no_workspace_objects.filter(
            organization=organization,
            payload__metadata__parent_job_id=str(parent_job.id),
        )
    )
    assert len(children) == 1
    assert children[0].payload["metadata"]["design"]["modality"] == "ocr_document"
    assert children[0].payload["metadata"]["design"]["synthesis"]["count"] == 25
    assert usage_calls == [str(organization.id)]
    assert len(workflow_calls) == 1
    assert workflow_calls[0][0] == str(children[0].id)
    assert workflow_calls[0][1] == "https://api.futureagi.test"

    # Also verify _finish_design settle path invokes the handoff idempotently
    # without double-charging usage or double-starting the workflow.
    from datetime import timedelta

    from django.utils import timezone

    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=parent_job,
        attempt_number=parent_job.current_attempt_number,
        provider_ref="sbx-chat-settle-1",
        state=HostedHarnessAttempt.State.RUNNING,
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    monkeypatch.setattr(gateway, "_delete_and_record", lambda att: att.job)
    monkeypatch.setattr(harness_designs, "complete_design", lambda att, _out: att.job)
    monkeypatch.setattr(
        hosted_harness_gateway, "_read_packed_archive", lambda *_a, **_k: None
    )
    gateway._finish_design(attempt)
    assert (
        HostedHarnessJob.no_workspace_objects.filter(
            organization=organization,
            payload__metadata__parent_job_id=str(parent_job.id),
        ).count()
        == 1
    )
    assert len(usage_calls) == 1
    assert len(workflow_calls) == 1


@pytest.mark.django_db
def test_capture_documents_skips_png_and_jpeg_style_samples(organization, monkeypatch):
    from simulate.models import HarnessDesignDocument
    from simulate.services import harness_sources

    txt_bytes = b"Invoice policy: verify subtotal and tax.\n"
    stored: dict[str, bytes] = {
        "designs/sample.png": PNG_BYTES,
        "designs/scan.jpg": JPEG_BYTES,
        "designs/policy.txt": txt_bytes,
    }
    monkeypatch.setattr(harness_sources, "read_private", lambda key: stored[key])

    png_doc = HarnessDesignDocument.no_workspace_objects.create(
        organization=organization,
        name="sample.png",
        content_type="image/png",
        size=len(PNG_BYTES),
        sha256=hashlib.sha256(PNG_BYTES).hexdigest(),
        object_key="designs/sample.png",
    )
    jpg_doc = HarnessDesignDocument.no_workspace_objects.create(
        organization=organization,
        name="scan.jpg",
        content_type="image/jpeg",
        size=len(JPEG_BYTES),
        sha256=hashlib.sha256(JPEG_BYTES).hexdigest(),
        object_key="designs/scan.jpg",
    )
    txt_doc = HarnessDesignDocument.no_workspace_objects.create(
        organization=organization,
        name="policy.txt",
        content_type="text/plain",
        size=len(txt_bytes),
        sha256=hashlib.sha256(txt_bytes).hexdigest(),
        object_key="designs/policy.txt",
    )

    owner = SimpleNamespace(organization=organization, workspace_id=None)
    # Image-only upload returns empty captured tuple without raising source_format_unsupported.
    assert harness_sources.capture_documents(owner, [png_doc.id, jpg_doc.id]) == ()

    # Mixed upload skips PNG/JPG cleanly and still captures the text document.
    captured = harness_sources.capture_documents(
        owner, [png_doc.id, jpg_doc.id, txt_doc.id]
    )
    assert len(captured) == 1
    assert captured[0].origin["original_name"] == "policy.txt"
