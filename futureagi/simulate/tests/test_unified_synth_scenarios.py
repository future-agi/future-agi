"""Tests for Wave 3: Unified Synthetic-Modality Scenario Pipeline (G4 + G5).

Verifies:
- Unified ALK design dispatch for ocr_document, speech_asr, multimodal_vqa, procedural_sim
  (NO parallel fi.alk.synth.hosted or platform_worker silo; preserves 512 MiB output ceiling
  and speech_asr TTS env/egress injection with ElevenLabs rejection).
- Sealed suite release indexing (index_suite_release_scenarios) extracts full
  HostedHarnessScenario metadata + uploads media_path bytes to private storage + registers
  HostedHarnessArtifact rows + updates linked Scenarios rows + seeds tags.
- Scenario API serializer (scenario_row / _scenario_row / HarnessEnvironmentScenarioSerializer)
  exposes media_preview_url, media_kind, materialization_spec, ground_truth_digest, split,
  and brief.
- INV-2 Security Gate: TEST/blind/held_out split API responses NEVER leak field_overrides,
  written_form, qa_tasks[*].answer, custom_html, expected answers, or check code.
- browser_surface corpus replay resolves scenario_image / scenario_audio artifacts from both
  run jobs and parent environment jobs.
"""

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

from accounts.models import Organization
from simulate.constants.harness_environment import (
    AGENT_TYPE_CHAT,
    AGENT_TYPE_VOICE,
    SYNTHETIC_MODALITIES,
    SYNTHETIC_MODALITY_OCR_DOCUMENT,
    SYNTHETIC_MODALITY_SPEECH_ASR,
)
from simulate.models import (
    HarnessCorpusSource,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessArtifact,
    HostedHarnessJob,
    HostedHarnessScenario,
    Scenarios,
)
from simulate.models.harness_scenario_tags import HarnessScenarioTags
from simulate.models.rl_catalog import HOSTABLE_CORPUS_LICENSES
from simulate.serializers.harness_environment import HarnessScenarioRowSerializer
from simulate.serializers.harness_release import HarnessDesignRequestSerializer
from simulate.serializers.rl_corpora import HarnessCorpusRegisterRequestSerializer
from simulate.services import (
    browser_surface,
    harness_designs,
    harness_releases,
    harness_scenarios,
)
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64
_NO_CAST: dict = {"targets": None, "fault_targets": [], "actor_cast": []}


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, body in files.items():
            info = tarfile.TarInfo(name=path)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _sha256_id(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _make_design_job(
    organization: Organization,
    *,
    modality: str,
    synthesis: dict | None = None,
) -> HostedHarnessJob:
    payload = harness_designs.design_payload(
        organization,
        name=f"Unified {modality} env",
        requirements=f"Build diverse edge-case scenarios for {modality}.",
        modality=modality,
        synthesis=synthesis,
    )
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"unified-design-{modality}-{uuid4().hex[:8]}",
    )
    return job


# ---------------------------------------------------------------------------
# 1. Unified Design Dispatch & Preserved TTS / Ceiling / Serializer Contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("modality", SYNTHETIC_MODALITIES)
@pytest.mark.django_db
def test_design_launch_dispatches_all_synthetic_modalities_through_unified_alk_builder(
    modality: str, monkeypatch
) -> None:
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("VERTEX_PROJECT_ID", raising=False)
    monkeypatch.delenv("VERTEX_TTS_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_TTS_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_TTS_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("SIMULATOR_CARTESIA_API_KEY", raising=False)
    monkeypatch.setenv("CARTESIA_API_KEY", "test-cartesia-key")

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_design_job(org, modality=modality)

    launch = harness_designs.design_launch_for(job)
    assert launch is not None
    # Unified ALK builder command — NEVER the deleted fi.alk.synth.hosted silo!
    assert "python -m fi.alk.harness.design hosted" in launch.command
    assert "fi.alk.synth.hosted" not in launch.command
    assert launch.execution_target == "e2b"
    assert launch.output_dir == harness_designs.DESIGN_OUTPUT
    assert harness_designs.design_output_dir_for(job) == harness_designs.DESIGN_OUTPUT
    assert (
        harness_designs.design_output_max_bytes_for(job)
        == harness_designs.SYNTHETIC_DESIGN_OUTPUT_MAX_BYTES
    )

    if modality == SYNTHETIC_MODALITY_SPEECH_ASR:
        assert dict(launch.env) == {
            "ALK_SYNTH_TTS_PREFER": "cartesia",
            "CARTESIA_API_KEY": "test-cartesia-key",
        }
        assert launch.egress_hosts == ("api.cartesia.ai",)
    else:
        assert launch.env == ()
        assert launch.egress_hosts == ()


@pytest.mark.django_db
def test_design_output_max_bytes_keeps_64mib_for_chat_and_voice() -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    for modality in (AGENT_TYPE_CHAT, AGENT_TYPE_VOICE):
        job = _make_design_job(org, modality=modality)
        assert (
            harness_designs.design_output_max_bytes_for(job)
            == harness_designs.DESIGN_OUTPUT_MAX_BYTES
        )


def test_platform_tts_env_and_egress_priority_and_elevenlabs_rejection(
    monkeypatch,
) -> None:
    for var in (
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
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(harness_designs, "_mint_vertex_tts_access_token", lambda: None)

    # ElevenLabs hard-rejected across spellings
    for bad in ("elevenlabs", "Eleven_Labs", "eleven-labs", "11labs"):
        with pytest.raises(HostedHarnessError) as exc_info:
            harness_designs.platform_tts_env_and_egress(bad)
        assert exc_info.value.code == "excluded_tts_backend"
        assert "ElevenLabs" in exc_info.value.message

    # OpenAI rejected as unsupported
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs.platform_tts_env_and_egress("openai")
    assert exc_info.value.code == "invalid_tts_backend"

    # Auto mode forwards ALL configured providers with Cartesia-first priority
    monkeypatch.setenv("CARTESIA_API_KEY", "cart-1")
    env, hosts = harness_designs.platform_tts_env_and_egress("auto")
    assert env == {
        "CARTESIA_API_KEY": "cart-1",
        "ALK_SYNTH_TTS_PREFER": "cartesia",
    }
    assert hosts == ["api.cartesia.ai"]

    monkeypatch.setenv("GEMINI_API_KEY", "gem-1")
    env, hosts = harness_designs.platform_tts_env_and_egress("auto")
    assert env == {
        "CARTESIA_API_KEY": "cart-1",
        "GEMINI_API_KEY": "gem-1",
        "ALK_SYNTH_TTS_PREFER": "cartesia",
    }
    assert hosts == ["api.cartesia.ai", "generativelanguage.googleapis.com"]

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "gcp-proj")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/host/secret/sa.json")
    monkeypatch.setattr(
        harness_designs, "_mint_vertex_tts_access_token", lambda: "ya29.short-lived"
    )
    env, hosts = harness_designs.platform_tts_env_and_egress("auto")
    assert env["CARTESIA_API_KEY"] == "cart-1"
    assert env["VERTEX_TTS_ACCESS_TOKEN"] == "ya29.short-lived"
    assert env["GOOGLE_CLOUD_PROJECT"] == "gcp-proj"
    assert env["GEMINI_API_KEY"] == "gem-1"
    assert env["ALK_SYNTH_TTS_PREFER"] == "cartesia"
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert hosts == [
        "api.cartesia.ai",
        "texttospeech.googleapis.com",
        "generativelanguage.googleapis.com",
    ]


def test_design_request_serializer_accepts_unified_modalities_without_synthesis_form() -> None:
    for modality in SYNTHETIC_MODALITIES:
        ser = HarnessDesignRequestSerializer(
            data={
                "name": f"Design {modality}",
                "requirements": "Generate diverse edge-case scenarios.",
                "modality": modality,
                "idempotency_key": f"design-{modality}-1",
            }
        )
        assert ser.is_valid(), ser.errors
        assert ser.validated_data["modality"] == modality

    # ElevenLabs still rejected if optional synthesis block is passed
    bad_ser = HarnessDesignRequestSerializer(
        data={
            "name": "Speech env",
            "requirements": "Noisy clinic calls",
            "modality": SYNTHETIC_MODALITY_SPEECH_ASR,
            "idempotency_key": "design-speech-bad",
            "synthesis": {"tts_backend": "elevenlabs"},
        }
    )
    assert not bad_ser.is_valid()


@pytest.mark.django_db
def test_register_preserves_synthetic_modality_in_design_result(
    tmp_path: Path, monkeypatch
) -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_design_job(org, modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    attempt_id = uuid4()

    (tmp_path / "environment").mkdir()
    (tmp_path / "suite").mkdir()
    (tmp_path / "result.json").write_text(
        json.dumps(
            {
                "attempt_id": str(attempt_id),
                "status": "completed",
                "modality": SYNTHETIC_MODALITY_OCR_DOCUMENT,
                "environment": {"digest": "sha256:" + "a" * 64},
                "suite": {"digest": "sha256:" + "b" * 64},
            }
        ),
        encoding="utf-8",
    )

    fake_env = SimpleNamespace(id=uuid4(), digest="sha256:" + "a" * 64, name="ocr_env")
    fake_suite = SimpleNamespace(
        id=uuid4(),
        digest="sha256:" + "b" * 64,
        name="ocr_suite",
        personas=[{"scenario_key": "void_invoice"}],
    )
    monkeypatch.setattr(
        harness_designs, "register_release", lambda *a, **kw: (fake_env, fake_suite)
    )

    design_result, failure = harness_designs._register(job, tmp_path, attempt_id)
    assert failure is None
    assert design_result["modality"] == SYNTHETIC_MODALITY_OCR_DOCUMENT
    assert design_result["suite"]["scenarios"] == 1


# ---------------------------------------------------------------------------
# 2. Sealed Suite Indexing (Media Artifacts + Full HostedHarnessScenario Fields)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_index_suite_release_scenarios_materialized_all_modalities_and_media_artifacts(
    monkeypatch,
) -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_design_job(org, modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)

    env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=org,
        digest="sha256:" + "1" * 64,
        name="unified_multimodal_env",
        object_key=f"harness-releases/{org.id}/env/1.tar.gz",
        manifest={"name": "unified_multimodal_env"},
        tools=[],
        policy={},
    )

    ocr_media_id = _sha256_id(_PNG_BYTES)
    asr_media_id = _sha256_id(_WAV_BYTES)
    vqa_png = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
    vqa_media_id = _sha256_id(vqa_png)

    ocr_doc = {
        "key": "ocr_void_gst_invoice",
        "name": "[OCR] Cancelled GST invoice with diagonal VOID stamp",
        "brief": "Detects diagonal VOID stamp and extracts vendor GSTIN despite partial occlusion.",
        "use_case": "Stamps & Status Overlays",
        "tags": ["cancelled", "stamp", "gst"],
        "split": "train",
        "must_pass": True,
        "persona": {"name": "AP Invoice Extractor", "role": "OCR extraction agent"},
        "sub_goals": [
            {
                "name": "Detect CANCELLED status",
                "check": "result.get('document_status') == 'CANCELLED'",
                "judged": None,
            },
            {
                "name": "Extract vendor_gstin accurately",
                "check": "result.get('vendor_gstin') == gt['vendor_gstin']",
                "judged": None,
            },
        ],
        "materialization_spec": {
            "type": "document",
            "spec": {
                "family": "invoice",
                "language": "en",
                "field_overrides": {
                    "vendor_gstin": "07AABCT1234L1ZP",
                    "grand_total": 52340.0,
                },
                "mutations": [
                    {"op": "diagonal_stamp", "text": "VOID", "opacity": 0.7},
                    {"op": "office_scan"},
                ],
            },
        },
        "media_artifact_id": ocr_media_id,
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/ocr_void_gst_invoice/media.png",
        "ground_truth_digest": "sha256:" + "a" * 64,
        "verifier_id": "ocr_field_f1.v1",
    }

    asr_doc = {
        "key": "asr_horn_self_correction",
        "name": "[ASR] Self-corrected OTP over street horn burst",
        "brief": "Caller corrects OTP digits mid-sentence while a traffic horn interrupts.",
        "use_case": "Noisy Telephony & Self-Correction",
        "tags": ["telephony", "horn", "otp"],
        "split": "test",
        "must_pass": True,
        "sub_goals": ["Exact normalized OTP transcription"],
        "tests": "assert wer(pred, 'four eight two nine') < 0.05",
        "materialization_spec": {
            "type": "utterance",
            "spec": {
                "domain": "clinic_intake",
                "language": "en",
                "written_form": "My OTP is 4829, sorry not 4729.",
                "spoken_form": "my o t p is four eight two nine sorry not four seven two nine",
                "text": "My OTP is 4829",
                "mutations": [
                    {"op": "telephony_8k"},
                    {"op": "street_horn_burst", "snr_db": 6.0},
                ],
            },
        },
        "media_artifact_id": asr_media_id,
        "media_kind": "audio",
        "media_mime": "audio/wav",
        "media_path": "scenarios/asr_horn_self_correction/media.wav",
        "ground_truth_digest": "sha256:" + "b" * 64,
        "verifier_id": "asr_wer.v1",
    }

    vqa_doc = {
        "key": "vqa_dual_axis_trap",
        "name": "[VQA] Dual-axis revenue chart with overlapping labels",
        "description": "Tests reading secondary Y-axis percentage instead of primary revenue axis.",
        "use_case": "Chart Traps",
        "tags": ["chart", "dual_axis"],
        "split": "test",
        "must_pass": False,
        "sub_goals": ["Read secondary axis accurately"],
        "materialization_spec": {
            "type": "visual",
            "spec": {
                "layout": "dual_axis_bar",
                "custom_html": "<svg data-gt='34.5%'>secret</svg>",
                "qa_tasks": [
                    {
                        "question": "What is Q3 margin percentage?",
                        "answer": "34.5%",
                        "expected": 34.5,
                    }
                ],
                "mutations": [{"op": "overlapping_labels"}],
            },
        },
        "media_artifact_id": vqa_media_id,
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/vqa_dual_axis_trap/media.png",
        "ground_truth_digest": "sha256:" + "c" * 64,
        "verifier_id": "vqa_exact.v1",
    }

    proc_doc = {
        "key": "proc_typhoon_berth_outage",
        "name": "[Proc] Category-4 typhoon closing berths 2-3 with medical cargo",
        "brief": "Reschedule urgent medical vessel within 6h deadline while berths 2-3 are closed.",
        "use_case": "Port Crisis Scheduling",
        "tags": ["typhoon", "portsim"],
        "split": "test",
        "must_pass": True,
        "sub_goals": ["Zero crane overlap", "Medical cargo on time"],
        "materialization_spec": {
            "type": "procedural_task",
            "spec": {
                "domain": "portsim",
                "tier": "hard",
                "closed_berths": [2, 3],
                "optimal_value": 142.5,
                "optimal_certificate": {"assignments": [1, 4, 1]},
            },
        },
        "media_artifact_id": "",
        "media_kind": "",
        "ground_truth_digest": "sha256:" + "d" * 64,
        "verifier_id": "portsim_cpsat.v1",
    }

    suite_tar = _make_tar_gz(
        {
            "scenarios/ocr_void_gst_invoice/scenario.json": json.dumps(ocr_doc).encode(),
            "scenarios/ocr_void_gst_invoice/media.png": _PNG_BYTES,
            "scenarios/asr_horn_self_correction/scenario.json": json.dumps(
                asr_doc
            ).encode(),
            "scenarios/asr_horn_self_correction/media.wav": _WAV_BYTES,
            "scenarios/vqa_dual_axis_trap/scenario.json": json.dumps(vqa_doc).encode(),
            "scenarios/vqa_dual_axis_trap/media.png": vqa_png,
            "scenarios/proc_typhoon_berth_outage/scenario.json": json.dumps(
                proc_doc
            ).encode(),
        }
    )

    suite_rel = HarnessSuiteRelease.no_workspace_objects.create(
        organization=org,
        digest="sha256:" + "2" * 64,
        name="unified_suite",
        environment=env_rel,
        object_key=f"harness-releases/{org.id}/suite/2.tar.gz",
        manifest={
            "name": "unified_suite",
            "scenarios": [
                {
                    "key": "ocr_void_gst_invoice",
                    "path": "scenarios/ocr_void_gst_invoice/scenario.json",
                },
                {
                    "key": "asr_horn_self_correction",
                    "path": "scenarios/asr_horn_self_correction/scenario.json",
                },
                {
                    "key": "vqa_dual_axis_trap",
                    "path": "scenarios/vqa_dual_axis_trap/scenario.json",
                },
                {
                    "key": "proc_typhoon_berth_outage",
                    "path": "scenarios/proc_typhoon_berth_outage/scenario.json",
                },
            ],
        },
        personas=[],
    )

    # Pre-link a dedicated Scenarios row to verify linked Scenarios sync
    linked_scenario = Scenarios.objects.create(
        name="placeholder",
        description="",
        source="unified",
        organization=org,
    )
    HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key="ocr_void_gst_invoice",
        scenario=linked_scenario,
    )

    uploaded: list[tuple[str, bytes, str]] = []
    monkeypatch.setattr(harness_releases, "_download", lambda _key: suite_tar)
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: uploaded.append((key, body, content_type)),
    )

    count = harness_releases.index_suite_release_scenarios(job, suite_rel, prune=True)
    assert count == 4

    # 3 media files uploaded to private storage under org-scoped harness-trial-media/
    assert len(uploaded) == 3
    for obj_key, _body, _ct in uploaded:
        assert obj_key.startswith(f"harness-trial-media/{org.id}/scenarios/{job.id}/")

    # 3 HostedHarnessArtifact rows created matching sha256 digests
    artifacts = {
        art.sha256: art
        for art in HostedHarnessArtifact.no_workspace_objects.filter(job=job)
    }
    assert len(artifacts) == 3
    ocr_hex = hashlib.sha256(_PNG_BYTES).hexdigest()
    asr_hex = hashlib.sha256(_WAV_BYTES).hexdigest()
    assert artifacts[ocr_hex].kind == "scenario_image"
    assert artifacts[ocr_hex].content_type == "image/png"
    assert artifacts[asr_hex].kind == "scenario_audio"
    assert artifacts[asr_hex].content_type == "audio/wav"

    # Full HostedHarnessScenario rows populated
    rows = {
        r.scenario_key: r
        for r in HostedHarnessScenario.no_workspace_objects.filter(job=job)
    }
    ocr_row = rows["ocr_void_gst_invoice"]
    assert ocr_row.name == "[OCR] Cancelled GST invoice with diagonal VOID stamp"
    assert "VOID stamp" in ocr_row.instruction
    assert ocr_row.use_case == "Stamps & Status Overlays"
    assert ocr_row.sub_goals == [
        "Detect CANCELLED status",
        "Extract vendor_gstin accurately",
    ]
    assert ocr_row.media_artifact_id == ocr_media_id
    assert ocr_row.media_kind == "image"
    assert ocr_row.ground_truth_digest == "sha256:" + "a" * 64
    assert ocr_row.split == "train"
    assert ocr_row.materialization_spec["type"] == "document"

    # Linked Scenarios row synced cleanly
    linked_scenario.refresh_from_db()
    assert linked_scenario.name == ocr_row.name
    assert linked_scenario.description == ocr_row.instruction
    assert linked_scenario.metadata["media_artifact_id"] == ocr_media_id
    assert linked_scenario.metadata["split"] == "train"

    # Tags seeded into HarnessScenarioTags
    tag_row = HarnessScenarioTags.no_workspace_objects.get(
        environment=job, scenario_key="ocr_void_gst_invoice"
    )
    assert tag_row.tags == ["cancelled", "stamp", "gst"]

    # Serializer & presigned URL resolution (batch + single-row)
    monkeypatch.setattr(
        harness_scenarios,
        "_presign_artifact_object_key",
        lambda key: f"https://signed.example.com/{key}?sig=ok",
    )
    batch_urls = harness_scenarios.scenario_media_preview_urls(job, rows.values())
    assert ocr_media_id in batch_urls
    assert asr_media_id in batch_urls
    assert vqa_media_id in batch_urls

    # TRAIN scenario preserves spec and exposes signed media_preview_url
    train_api_row = harness_scenarios.scenario_row(
        ocr_row, **_NO_CAST, media_preview_urls=batch_urls
    )
    assert train_api_row["media_preview_url"].startswith(
        "https://signed.example.com/harness-trial-media/"
    )
    assert train_api_row["media_kind"] == "image"
    assert train_api_row["split"] == "train"
    assert train_api_row["ground_truth_digest"] == "sha256:" + "a" * 64
    assert train_api_row["brief"] == ocr_row.instruction
    assert (
        train_api_row["materialization_spec"]["spec"]["field_overrides"]["vendor_gstin"]
        == "07AABCT1234L1ZP"
    )

    # DRF response serializer accepts all new fields cleanly
    drf_ser = HarnessScenarioRowSerializer(train_api_row)
    serialized = drf_ser.data
    assert serialized["media_preview_url"] == train_api_row["media_preview_url"]
    assert serialized["media_kind"] == "image"
    assert serialized["split"] == "train"
    assert serialized["ground_truth_digest"] == "sha256:" + "a" * 64

    # -----------------------------------------------------------------------
    # 3. INV-2 SECURITY GATE: Zero TEST-split GT leak across ALL modalities!
    # -----------------------------------------------------------------------
    asr_api_row = harness_scenarios.scenario_row(
        rows["asr_horn_self_correction"], **_NO_CAST, media_preview_urls=batch_urls
    )
    assert asr_api_row["split"] == "test"
    assert asr_api_row["media_kind"] == "audio"
    assert asr_api_row["media_preview_url"].endswith(".wav?sig=ok")
    assert asr_api_row["tests"] == ""  # check code redacted on test split!
    asr_spec = asr_api_row["materialization_spec"]["spec"]
    for forbidden in ("written_form", "spoken_form", "text", "transcript"):
        assert forbidden not in asr_spec
    assert "4829" not in json.dumps(asr_api_row)
    assert "four eight two nine" not in json.dumps(asr_api_row)
    # Safe acoustic mutation descriptors preserved
    assert [m["op"] for m in asr_spec["mutations"]] == [
        "telephony_8k",
        "street_horn_burst",
    ]

    vqa_api_row = harness_scenarios.scenario_row(
        rows["vqa_dual_axis_trap"], **_NO_CAST, media_preview_urls=batch_urls
    )
    assert vqa_api_row["split"] == "test"
    vqa_spec = vqa_api_row["materialization_spec"]["spec"]
    assert "custom_html" not in vqa_spec
    assert "qa_tasks" not in vqa_spec
    assert "34.5" not in json.dumps(vqa_api_row)

    proc_api_row = harness_scenarios.scenario_row(
        rows["proc_typhoon_berth_outage"], **_NO_CAST, media_preview_urls=batch_urls
    )
    assert proc_api_row["split"] == "test"
    assert proc_api_row["media_preview_url"] is None
    assert proc_api_row["media_kind"] == ""
    proc_spec = proc_api_row["materialization_spec"]["spec"]
    assert proc_spec["domain"] == "portsim"
    assert "closed_berths" not in proc_spec
    assert "optimal_value" not in proc_spec
    assert "optimal_certificate" not in proc_spec
    assert "142.5" not in json.dumps(proc_api_row)


@pytest.mark.parametrize("held_out_split", ["test", "TEST", "blind", "held_out"])
def test_inv2_sanitize_materialization_spec_strips_document_field_overrides_and_overwrites(
    held_out_split: str,
) -> None:
    raw = {
        "type": "document",
        "spec": {
            "family": "invoice",
            "language": "en",
            "field_overrides": {
                "vendor_gstin": "07AABCT1234L1ZP",
                "grand_total": 52340.0,
            },
            "custom_html": "<div data-gt='52340.00'>secret</div>",
            "mutations": [
                {
                    "op": "handwritten_overwrite",
                    "target_field": "grand_total",
                    "original_value": 500.0,
                    "new_value": 450.0,
                    "value": "$999",
                    "corrected_text": "SECRET_CORRECTION",
                },
                {"op": "diagonal_stamp", "text": "VOID", "opacity": 0.7},
            ],
        },
    }
    sanitized = harness_scenarios.sanitize_materialization_spec(
        raw, split=held_out_split
    )
    assert sanitized is not None
    spec = sanitized["spec"]
    assert "field_overrides" not in spec
    assert "custom_html" not in spec
    assert spec["family"] == "invoice"
    assert spec["mutations"] == [
        {"op": "handwritten_overwrite"},
        {"op": "diagonal_stamp"},
    ]
    dumped = json.dumps(sanitized)
    for leaked in (
        "07AABCT1234L1ZP",
        "52340",
        "450.0",
        "500.0",
        "$999",
        "SECRET_CORRECTION",
        "VOID",
        "grand_total",
        "data-gt",
    ):
        assert leaked not in dumped


@pytest.mark.parametrize("held_out_split", ["test", "blind", "held_out"])
def test_inv2_strict_display_allowlist_strips_arbitrary_secret_keys_and_mutation_values(
    held_out_split: str,
) -> None:
    """P1-4 regression: strict allowlist blocks slot_overrides, data, extra, value, script."""
    raw = {
        "type": "utterance",
        "domain": "banking_ivr",
        "secret_top_level": "DO_NOT_LEAK_TOP",
        "spec": {
            "domain": "banking_ivr",
            "language": "en",
            "difficulty": "hard",
            "acoustic_profile": "street_noise",
            "script": "My DOB is 1990-02-01 and OTP is 4829",
            "slot_overrides": {"dob": "1990-02-01"},
            "data": {"ans": 42},
            "extra": {"k": "v"},
            "parameters": {"secret_param": "xyz"},
            "written_form": "4829",
            "field_overrides": {"account": "9999"},
            "custom_html": "<b>secret</b>",
            "mutations": [
                {
                    "op": "handwritten_overwrite",
                    "name": "amt_override",
                    "value": "$999",
                    "corrected_text": "nine ninety nine",
                    "new_value": "999",
                    "text": "leaked_text",
                }
            ],
            "perturbations": [
                {"op": "street_horn_burst", "value": "secret_horn_val"},
            ],
        },
    }
    sanitized = harness_scenarios.sanitize_materialization_spec(
        raw, split=held_out_split
    )
    assert sanitized == {
        "type": "utterance",
        "domain": "banking_ivr",
        "spec": {
            "domain": "banking_ivr",
            "language": "en",
            "difficulty": "hard",
            "acoustic_profile": "street_noise",
            "mutations": [{"op": "handwritten_overwrite", "name": "amt_override"}],
            "perturbations": [{"op": "street_horn_burst"}],
        },
    }
    dumped = json.dumps(sanitized)
    for forbidden in (
        "DO_NOT_LEAK_TOP",
        "slot_overrides",
        "1990-02-01",
        "4829",
        '"data"',
        "42",
        "extra",
        "parameters",
        "written_form",
        "field_overrides",
        "custom_html",
        "$999",
        "corrected_text",
        "nine ninety nine",
        "new_value",
        "leaked_text",
        "secret_horn_val",
        '"script"',
    ):
        assert forbidden not in dumped


@pytest.mark.django_db
def test_index_suite_release_scenarios_rejects_digest_mismatch_and_unsafe_mime(
    monkeypatch,
) -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_design_job(org, modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=org,
        digest="sha256:" + "3" * 64,
        name="env_bad",
        object_key=f"harness-releases/{org.id}/env/3.tar.gz",
        manifest={"name": "env_bad"},
        tools=[],
        policy={},
    )

    # 1. Digest mismatch fails closed
    bad_digest_doc = {
        "key": "tampered",
        "name": "Tampered",
        "media_artifact_id": "sha256:" + "f" * 64,
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/tampered/media.png",
    }
    tar_bad_digest = _make_tar_gz(
        {
            "scenarios/tampered/scenario.json": json.dumps(bad_digest_doc).encode(),
            "scenarios/tampered/media.png": _PNG_BYTES,
        }
    )
    suite_bad_digest = HarnessSuiteRelease.no_workspace_objects.create(
        organization=org,
        digest="sha256:" + "4" * 64,
        name="suite_bad_digest",
        environment=env_rel,
        object_key=f"harness-releases/{org.id}/suite/4.tar.gz",
        manifest={
            "name": "suite_bad_digest",
            "scenarios": [
                {"key": "tampered", "path": "scenarios/tampered/scenario.json"}
            ],
        },
        personas=[],
    )
    monkeypatch.setattr(harness_releases, "_download", lambda _key: tar_bad_digest)
    monkeypatch.setattr(harness_releases, "put_private", MagicMock())
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases.index_suite_release_scenarios(job, suite_bad_digest)
    assert exc_info.value.code == "release_invalid"

    # 2. Unsafe MIME (image/svg+xml) fails closed
    bad_mime_doc = {
        "key": "xss_svg",
        "name": "XSS SVG",
        "media_kind": "image",
        "media_mime": "image/svg+xml",
        "media_path": "scenarios/xss_svg/media.svg",
    }
    tar_bad_mime = _make_tar_gz(
        {
            "scenarios/xss_svg/scenario.json": json.dumps(bad_mime_doc).encode(),
            "scenarios/xss_svg/media.svg": b"<svg onload=alert(1)/>",
        }
    )
    suite_bad_mime = HarnessSuiteRelease.no_workspace_objects.create(
        organization=org,
        digest="sha256:" + "5" * 64,
        name="suite_bad_mime",
        environment=env_rel,
        object_key=f"harness-releases/{org.id}/suite/5.tar.gz",
        manifest={
            "name": "suite_bad_mime",
            "scenarios": [{"key": "xss_svg", "path": "scenarios/xss_svg/scenario.json"}],
        },
        personas=[],
    )
    monkeypatch.setattr(harness_releases, "_download", lambda _key: tar_bad_mime)
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases.index_suite_release_scenarios(job, suite_bad_mime)
    assert exc_info.value.code == "release_invalid"


# ---------------------------------------------------------------------------
# 4. Browser Surface Replay for Unified Materialized Scenarios (Env Fallback)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_browser_surface_resolves_unified_scenario_media_from_parent_environment_job(
    monkeypatch,
) -> None:
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    env_job = _make_design_job(org, modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    run_job = _make_design_job(org, modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    run_job.environment = env_job
    run_job.state = HostedHarnessJob.State.COMPLETED
    run_job.save(update_fields=["environment", "state", "updated_at"])

    img_hex = hashlib.sha256(_PNG_BYTES).hexdigest()
    obj_key = f"harness-trial-media/{org.id}/scenarios/{env_job.id}/{img_hex}.png"
    HostedHarnessArtifact.no_workspace_objects.create(
        job=env_job,
        sha256=img_hex,
        kind="scenario_image",
        size=len(_PNG_BYTES),
        content_type="image/png",
        object_key=obj_key,
        scenario_key="ocr_void_gst_invoice",
    )

    monkeypatch.setattr(
        browser_surface,
        "_resolve_media_url",
        lambda url, key: f"https://signed.example.com/{key}" if key else url,
    )

    call_exec = SimpleNamespace(
        hosted_harness_job_id=run_job.id,
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(organization_id=org.id, workspace_id=None)
        ),
        call_metadata={
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "split": "test",
                    "media_artifact_id": f"sha256:{img_hex}",
                    "prediction": {"document_status": "CANCELLED"},
                    "reference": {"document_status": "CANCELLED"},
                    "score": 1.0,
                    "passed": True,
                    "verifier_id": "ocr_field_f1.v1",
                }
            }
        },
    )

    evidence = browser_surface.build_visual_evidence(call_exec)
    assert evidence is not None
    episode = evidence["corpus_episode"]
    assert episode["media_kind"] == "image"
    assert episode["media_url"] == f"https://signed.example.com/{obj_key}"
    assert episode["reference_redacted"] is True
    assert "reference" not in episode


# ---------------------------------------------------------------------------
# 5. Prebuilt RL Catalog Corpora Preservation Check
# ---------------------------------------------------------------------------


def test_prebuilt_rl_corpora_contracts_preserved() -> None:
    assert "LicenseRef-FutureAGI-Synthetic" in HOSTABLE_CORPUS_LICENSES
    assert HarnessCorpusSource.Provider.PLATFORM == "platform"
    bad_byo = HarnessCorpusRegisterRequestSerializer(
        data={
            "provider": "platform",
            "bucket": "rl-bucket",
            "prefix": "rl-catalog/demo",
            "license_spdx": "CC-BY-4.0",
            "commercial_use": True,
        }
    )
    assert not bad_byo.is_valid()


def _build_materialized_suite_dir(
    suite_dir: Path,
    *,
    env_digest: str,
    scenario_keys: tuple[str, ...] = ("void_gst",),
    config_obj: Any = None,
    proofs_obj: Any = None,
    splits_obj: Any = None,
    create_private_gt: bool = True,
    create_stray_gt: bool = False,
    manifest_scenarios_override: Any = None,
    suite_name: str = "gst_unified",
) -> dict[str, Any]:
    """Create and seal a materialized suite directory on disk for proof/split tests."""
    if suite_dir.exists():
        import shutil

        shutil.rmtree(suite_dir)
    suite_dir.mkdir(parents=True)

    scenario_entries = []
    personas = []
    for key in scenario_keys:
        scen_dir = suite_dir / "scenarios" / key
        scen_dir.mkdir(parents=True)
        scen_bytes = json.dumps(
            {"key": key, "name": f"Scenario {key}", "use_case": "ocr"}
        ).encode("utf-8")
        (scen_dir / "scenario.json").write_bytes(scen_bytes)
        if create_private_gt:
            gt_dir = suite_dir / "private" / "ground_truth"
            gt_dir.mkdir(parents=True, exist_ok=True)
            (gt_dir / f"{key}.json").write_text(
                json.dumps({"key": key, "expected": {"status": "CANCELLED"}}),
                encoding="utf-8",
            )
        if create_stray_gt:
            (scen_dir / "ground_truth.json").write_text(
                json.dumps({"leaked": True}), encoding="utf-8"
            )
        scenario_entries.append(
            {
                "key": key,
                "origin": "authored",
                "path": f"scenarios/{key}/scenario.json",
                "sha256": hashlib.sha256(scen_bytes).hexdigest(),
            }
        )
        personas.append({"scenario_key": key, "name": f"Extractor {key}"})

    cfg = (
        {"modality": "ocr_document", "domain": "invoice"}
        if config_obj is None
        else config_obj
    )
    (suite_dir / "materialization_config.json").write_text(
        json.dumps(cfg), encoding="utf-8"
    )
    (suite_dir / "provision.json").write_text(
        json.dumps({"personas": personas}), encoding="utf-8"
    )
    if splits_obj is not None:
        (suite_dir / "splits.json").write_text(json.dumps(splits_obj), encoding="utf-8")

    base_gates = {
        "materialized": True,
        "ground_truth_digest": True,
        "inv2_isolated": True,
        "media_digest": True,
        "quality_passed": True,
    }
    proofs = (
        {
            "environment": env_digest,
            "runtime": None,
            "scenarios": {
                key: {"holds": True, "gates": dict(base_gates)} for key in scenario_keys
            },
        }
        if proofs_obj is None
        else proofs_obj
    )
    (suite_dir / "proofs.json").write_text(json.dumps(proofs), encoding="utf-8")

    file_records = []
    for fp in sorted(
        p for p in suite_dir.rglob("*") if p.is_file() and p.name != "suite.json"
    ):
        raw = fp.read_bytes()
        file_records.append(
            {
                "path": fp.relative_to(suite_dir).as_posix(),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
            }
        )
    suite_manifest = {
        "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
        "name": suite_name,
        "environment": {"digest": env_digest},
        "scenarios": (
            scenario_entries
            if manifest_scenarios_override is None
            else manifest_scenarios_override
        ),
        "files": file_records,
    }
    suite_manifest["digest"] = harness_releases._release_digest(suite_manifest)
    (suite_dir / "suite.json").write_text(
        json.dumps(suite_manifest), encoding="utf-8"
    )
    return suite_manifest


def test_checked_suite_accepts_verified_materialized_proofs_and_rejects_bypasses(
    tmp_path: Path,
) -> None:
    """P1-3 regression: Platform's materialized proof gate mirrors ALK fail-closed checks."""
    env_digest = "sha256:" + "a" * 64
    base_gates = {
        "materialized": True,
        "ground_truth_digest": True,
        "inv2_isolated": True,
        "media_digest": True,
        "quality_passed": True,
    }
    valid_splits = {"rule": "futureagi.split.v1", "splits": {"void_gst": "train"}}

    # 1. Valid materialized suite with runtime=None -> accepted.
    suite_dir = tmp_path / "suite_ok"
    _build_materialized_suite_dir(
        suite_dir, env_digest=env_digest, splits_obj=valid_splits
    )
    suite, personas = harness_releases._checked_suite(
        suite_dir, env_digest, environment_manifest={"name": "gst_unified"}
    )
    assert suite["name"] == "gst_unified"
    assert len(personas) == 1

    # 2. Valid materialized suite with runtime={"engine": "materialization"} -> accepted.
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        splits_obj=valid_splits,
        proofs_obj={
            "environment": env_digest,
            "runtime": {"engine": "materialization"},
            "scenarios": {"void_gst": {"holds": True, "gates": dict(base_gates)}},
        },
    )
    suite, _ = harness_releases._checked_suite(
        suite_dir, env_digest, environment_manifest={"name": "gst_unified"}
    )
    assert suite["name"] == "gst_unified"

    # 3. Bypass: empty materialization_config.json {} -> release_invalid.
    _build_materialized_suite_dir(
        suite_dir, env_digest=env_digest, config_obj={}, splits_obj=valid_splits
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "release_invalid"

    # 4. Bypass: bad modality -> release_invalid.
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        config_obj={"modality": "unsupported_video"},
        splits_obj=valid_splits,
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "release_invalid"

    # 5. Bypass: proofs.json scenarios is non-dict [1] -> release_invalid (NEVER AttributeError!).
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        splits_obj=valid_splits,
        proofs_obj={"environment": env_digest, "runtime": None, "scenarios": [1]},
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "release_invalid"

    # 6. Bypass: suite.json scenarios is [1] -> release_invalid (NEVER AttributeError!).
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        splits_obj=valid_splits,
        manifest_scenarios_override=[1],
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "release_invalid"

    # 7. Bypass: suite.json scenarios is empty [] -> release_invalid.
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        scenario_keys=(),
        proofs_obj={"environment": env_digest, "runtime": None, "scenarios": {}},
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "release_invalid"

    # 8. Bypass: wrong runtime engine -> suite_runtime_unproved.
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        splits_obj=valid_splits,
        proofs_obj={
            "environment": env_digest,
            "runtime": {"engine": "fake_engine"},
            "scenarios": {"void_gst": {"holds": True, "gates": dict(base_gates)}},
        },
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "suite_runtime_unproved"

    # 9. Bypass: missing private/ground_truth/<key>.json -> suite_runtime_unproved.
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        splits_obj=valid_splits,
        create_private_gt=False,
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "suite_runtime_unproved"
    assert "private sealed ground truth missing" in exc_info.value.message

    # 10. Bypass: stray scenarios/<key>/ground_truth.json -> suite_runtime_unproved (INV-2).
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        splits_obj=valid_splits,
        create_stray_gt=True,
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "suite_runtime_unproved"
    assert "INV-2 violation" in exc_info.value.message

    # 11. Bypass: missing/false proof gate (inv2_isolated=False) -> suite_runtime_unproved.
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_digest,
        splits_obj=valid_splits,
        proofs_obj={
            "environment": env_digest,
            "runtime": None,
            "scenarios": {
                "void_gst": {
                    "holds": True,
                    "gates": {**base_gates, "inv2_isolated": False},
                }
            },
        },
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(suite_dir, env_digest)
    assert exc_info.value.code == "suite_runtime_unproved"
    assert "inv2_isolated" in exc_info.value.message


@pytest.mark.django_db
def test_store_suite_unwraps_alk_splits_envelope_and_enables_release_locking(
    tmp_path: Path, monkeypatch
) -> None:
    """P0-1 regression: _store_suite unwraps ALK's {"rule": ..., "splits": {...}} envelope
    so harness_release_locks and ready_splits preserve held-out test splits."""
    import uuid as _uuid

    from simulate.services import harness_release_locks
    from simulate.services.harness_versioning import locked_versions, ready_splits

    env_dir = tmp_path / "env"
    env_dir.mkdir()
    (env_dir / "tools.json").write_text(json.dumps({"tools": []}), encoding="utf-8")
    (env_dir / "policy.json").write_text(json.dumps({}), encoding="utf-8")
    tools_raw = (env_dir / "tools.json").read_bytes()
    policy_raw = (env_dir / "policy.json").read_bytes()
    env_manifest = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": f"mat_env_{uuid4().hex[:6]}",
        "files": [
            {
                "path": "policy.json",
                "sha256": hashlib.sha256(policy_raw).hexdigest(),
                "size": len(policy_raw),
            },
            {
                "path": "tools.json",
                "sha256": hashlib.sha256(tools_raw).hexdigest(),
                "size": len(tools_raw),
            },
        ],
    }
    env_manifest["digest"] = harness_releases._release_digest(env_manifest)
    (env_dir / "release.json").write_text(json.dumps(env_manifest), encoding="utf-8")

    # Need at least MIN_TEST_TASKS test tasks + 1 train task for lock_release.
    n_test = locked_versions.MIN_TEST_TASKS
    keys = ("train_0", *(f"test_{i}" for i in range(n_test)))
    expected_splits = {"train_0": "train", **{f"test_{i}": "test" for i in range(n_test)}}
    alk_splits_envelope = {
        "rule": "futureagi.split.v1",
        "splits": expected_splits,
    }

    suite_dir = tmp_path / "suite"
    _build_materialized_suite_dir(
        suite_dir,
        env_digest=env_manifest["digest"],
        scenario_keys=keys,
        splits_obj=alk_splits_envelope,
        suite_name=f"mat_suite_{uuid4().hex[:6]}",
    )

    stored_objects: dict[str, bytes] = {}
    monkeypatch.setattr(
        harness_releases,
        "_upload",
        lambda key, body: stored_objects.__setitem__(key, body),
    )
    monkeypatch.setattr(
        harness_releases,
        "_download",
        lambda key: stored_objects[key],
    )

    env_release = harness_releases._store_environment(None, env_dir, env_manifest)
    checked_suite, checked_personas = harness_releases._checked_suite(
        suite_dir, env_manifest["digest"], environment_manifest=env_manifest
    )
    suite_release = harness_releases._store_suite(
        None,
        suite_dir,
        checked_suite,
        checked_personas,
        env_release,
    )

    # 1. Stored splits is the clean unwrapped {key: "train"|"test"} map, NOT {"rule": ..., "splits": ...}!
    assert suite_release.splits == expected_splits
    assert "rule" not in suite_release.splits

    # 2. ready_splits.release_splits and locked_versions._ready_plan preserve held-out test splits!
    resolved = ready_splits.release_splits(suite_release)
    assert resolved == expected_splits
    tasks = [
        locked_versions.Task(
            scenario_id=_uuid.uuid5(_uuid.NAMESPACE_URL, key),
            key=key,
            category="ocr",
        )
        for key in keys
    ]
    ready_line = locked_versions.ReadyLine(
        release=suite_release,
        splits=resolved,
        keys=frozenset(keys),
        comparable=True,
        source_lock=None,
    )
    plan = locked_versions._ready_plan(tasks, {}, ready_line)
    assert plan.train == 1
    assert plan.test == n_test
    assert {
        task.key: plan.splits[task.scenario_id] for task in tasks
    } == expected_splits

    # 3. harness_release_locks.lock_release succeeds and preserves all held-out test splits!
    monkeypatch.setattr(
        harness_release_locks, "_verified_tasks", lambda _suite, _files: tasks
    )
    lock = harness_release_locks.lock_release(suite_release)
    assert lock.document["splits"] == expected_splits
    assert lock.document["train"] == 1
    assert lock.document["test"] == n_test

    # 4. Malformed splits.json (e.g. non-train/test values) fails closed in _checked_suite!
    bad_suite_dir = tmp_path / "suite_bad_splits"
    _build_materialized_suite_dir(
        bad_suite_dir,
        env_digest=env_manifest["digest"],
        scenario_keys=("train_0",),
        splits_obj={"train": ["train_0"], "test": []},
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(bad_suite_dir, env_manifest["digest"])
    assert exc_info.value.code == "release_invalid"


@pytest.mark.django_db
def test_design_tts_env_and_egress_skips_archives_and_checkpoints(monkeypatch) -> None:
    """P1-12 regression: lightweight TTS helper resolves env/egress without touching checkpoints/archives."""
    for var in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "VERTEX_PROJECT_ID",
        "VERTEX_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("SIMULATOR_CARTESIA_API_KEY", raising=False)
    monkeypatch.setattr(harness_designs, "_mint_vertex_tts_access_token", lambda: None)
    monkeypatch.setenv("CARTESIA_API_KEY", "cartesia-lightweight-key")

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    speech_job = _make_design_job(org, modality=SYNTHETIC_MODALITY_SPEECH_ASR)
    # Attach a missing resume_from checkpoint & template reference to prove
    # design_tts_env_and_egress never downloads archives or fails on missing checkpoints.
    speech_job.payload["metadata"]["design"]["resume_from"] = str(uuid4())
    speech_job.payload["metadata"]["design"]["template"] = {
        "environment": "sha256:" + "1" * 64,
        "suite": "sha256:" + "2" * 64,
    }
    speech_job.save(update_fields=["payload", "updated_at"])

    # Full design_launch_for would fail/touch archives; lightweight helper succeeds cleanly!
    monkeypatch.setattr(
        harness_designs,
        "_release_archives",
        MagicMock(side_effect=AssertionError("must not download template archives")),
    )
    env, hosts = harness_designs.design_tts_env_and_egress(speech_job)
    assert env == {
        "CARTESIA_API_KEY": "cartesia-lightweight-key",
        "ALK_SYNTH_TTS_PREFER": "cartesia",
    }
    assert hosts == ["api.cartesia.ai"]

    # Non-speech design returns empty env/hosts.
    ocr_job = _make_design_job(org, modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    assert harness_designs.design_tts_env_and_egress(ocr_job) == ({}, [])

    # Both gateway chat launch methods (attempt-attached & cold-resume) use the
    # lightweight helper and never invoke full design_launch_for().
    import inspect

    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    for method_name in ("_start_chat_in_sandbox", "_start_chat_sandbox"):
        src = inspect.getsource(getattr(HostedHarnessGateway, method_name))
        assert "design_tts_env_and_egress" in src
        assert "design_launch_for" not in src


@pytest.mark.django_db
def test_terminal_design_ensure_conversation_runtime_is_idempotent_and_preserves_retired(
    monkeypatch,
) -> None:
    """P2-8 regression: terminal-design settlement in ensure_conversation_runtime is strictly
    idempotent (zero DB writes once settled) and NEVER flips RETIRED back to COLD."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.models.hosted_harness import (
        HostedHarnessConversation,
        HostedHarnessConversationMessage,
    )
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_design_job(org, modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])

    conversation, _ = HostedHarnessConversation.no_workspace_objects.update_or_create(
        job=job,
        defaults={
            "organization": org,
            "state": HostedHarnessConversation.State.RESPONDING,
            "active_invocation_id": uuid4(),
            "blocking_input": {"source": "chat"},
        },
    )
    user_cmd = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        role=HostedHarnessConversationMessage.Role.USER,
        sequence=1,
        state=HostedHarnessConversationMessage.State.QUEUED,
        content="finish design",
    )
    assistant_reply = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        role=HostedHarnessConversationMessage.Role.ASSISTANT,
        sequence=2,
        state=HostedHarnessConversationMessage.State.STREAMING,
        content="working...",
    )

    gateway = HostedHarnessGateway(require_provider=False)

    # 1. First call settles unacked command + streaming reply and moves RESPONDING -> COLD.
    assert (
        gateway.ensure_conversation_runtime(
            job,
            conversation=conversation,
            endpoint_base_url="https://api.example.test",
        )
        is None
    )
    conversation.refresh_from_db()
    user_cmd.refresh_from_db()
    assistant_reply.refresh_from_db()
    assert conversation.state == HostedHarnessConversation.State.COLD
    assert conversation.command_acked_through == 1
    assert conversation.active_invocation_id is None
    assert conversation.blocking_input is None
    assert user_cmd.state == HostedHarnessConversationMessage.State.COMPLETED
    assert assistant_reply.state == HostedHarnessConversationMessage.State.FAILED
    settled_updated_at = conversation.updated_at

    # 2. Second call on already-settled COLD conversation performs ZERO DB writes.
    with CaptureQueriesContext(connection) as ctx:
        assert (
            gateway.ensure_conversation_runtime(
                job,
                conversation=conversation,
                endpoint_base_url="https://api.example.test",
            )
            is None
        )
    write_sqls = [
        q["sql"]
        for q in ctx.captured_queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert write_sqls == []
    conversation.refresh_from_db()
    assert conversation.state == HostedHarnessConversation.State.COLD
    assert conversation.updated_at == settled_updated_at

    # 3. Clean RETIRED conversation stays RETIRED (NEVER flipped to COLD) with ZERO DB writes.
    conversation.state = HostedHarnessConversation.State.RETIRED
    conversation.save(update_fields=["state", "updated_at"])
    retired_updated_at = conversation.updated_at
    with CaptureQueriesContext(connection) as ctx:
        assert (
            gateway.ensure_conversation_runtime(
                job,
                conversation=conversation,
                endpoint_base_url="https://api.example.test",
            )
            is None
        )
    write_sqls = [
        q["sql"]
        for q in ctx.captured_queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert write_sqls == []
    conversation.refresh_from_db()
    assert conversation.state == HostedHarnessConversation.State.RETIRED
    assert conversation.updated_at == retired_updated_at

    # 4. RETIRED conversation with a leftover unacked command settles it AND stays RETIRED.
    leftover_cmd = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        role=HostedHarnessConversationMessage.Role.USER,
        sequence=3,
        state=HostedHarnessConversationMessage.State.QUEUED,
        content="stray",
    )
    assert (
        gateway.ensure_conversation_runtime(
            job,
            conversation=conversation,
            endpoint_base_url="https://api.example.test",
        )
        is None
    )
    conversation.refresh_from_db()
    leftover_cmd.refresh_from_db()
    assert conversation.state == HostedHarnessConversation.State.RETIRED
    assert conversation.command_acked_through == 3
    assert leftover_cmd.state == HostedHarnessConversationMessage.State.COMPLETED


@pytest.mark.parametrize("modality", SYNTHETIC_MODALITIES)
def test_copy_modality_preserves_synthetic_modalities(modality: str) -> None:
    env_from_catalogue = SimpleNamespace(
        manifest={"metadata": {"catalogue": {"channel": modality}}}
    )
    assert harness_releases.copy_modality(env_from_catalogue) == modality

    env_from_metadata = SimpleNamespace(
        manifest={"metadata": {"modality": modality}}
    )
    assert harness_releases.copy_modality(env_from_metadata) == modality

    voice_env = SimpleNamespace(
        manifest={"metadata": {"catalogue": {"channel": "voice"}}}
    )
    assert harness_releases.copy_modality(voice_env) == "voice"

    default_env = SimpleNamespace(manifest={"metadata": {}})
    assert harness_releases.copy_modality(default_env) == "chat"


# ---------------------------------------------------------------------------
# 6. Mode 2/3 Archive Media Indexing, pack_authoring_archive, & Synth Eval Skip
# ---------------------------------------------------------------------------


def _make_mode23_job(
    organization: Organization,
    *,
    input_modality: str | None = None,
    detected_input_modality: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> HostedHarnessJob:
    metadata: dict[str, Any] = {"name": "Mode 2/3 Source Agent"}
    if input_modality is not None:
        metadata["input_modality"] = input_modality
    if detected_input_modality is not None:
        metadata["detected_input_modality"] = detected_input_modality
    if extra_metadata:
        metadata.update(extra_metadata)
    payload: dict[str, Any] = {
        "schema_version": "futureagi.harness-job.v1",
        "execution": "hosted",
        "source": {"kind": "archive", "archive_artifact_id": f"src-{uuid4().hex[:8]}"},
        "agent": {"connector": "code_agent", "config": {}},
        "scenario_count": 2,
        "artifacts": {"level": "metadata_transcript_and_media"},
        "runtime": {"max_duration_seconds": 1800},
        "metadata": metadata,
    }
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"mode23-{uuid4().hex[:10]}",
    )
    return job


@pytest.mark.django_db
def test_mode23_store_authoring_archive_indexes_scenario_media_and_preserves_on_repoll(
    monkeypatch,
) -> None:
    from simulate.services import hosted_harness_gateway as gateway

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)

    ocr_sha = _sha256_id(_PNG_BYTES)
    asr_sha = _sha256_id(_WAV_BYTES)
    scenarios_payload = [
        {
            "scenario_key": "invoice_void_stamp",
            "name": "Invoice with VOID stamp",
            "brief": "Extract GSTIN and mark CANCELLED.",
            "instruction": "Extract all invoice fields as JSON.",
            "use_case": "Stamps",
            "split": "train",
            "sub_goals": ["Detect VOID", "Extract GSTIN"],
            "materialization_spec": {
                "type": "document",
                "spec": {"family": "invoice", "language": "en"},
            },
            "media_path": "scenarios/invoice_void_stamp/media/doc.png",
            "media_artifact_id": ocr_sha,
            "media_kind": "image",
            "media_mime": "image/png",
            "ground_truth_digest": "sha256:" + "a" * 64,
        },
        {
            "scenario_key": "clinic_noisy_otp",
            "name": "Noisy clinic OTP",
            "brief": "Transcribe spoken OTP accurately over horn.",
            "instruction": "Transcribe audio.",
            "use_case": "Telephony",
            "split": "test",
            "sub_goals": ["OTP digits exact"],
            "materialization_spec": {
                "type": "utterance",
                "spec": {"domain": "clinic", "written_form": "OTP 4829"},
            },
            "media_path": "scenarios/clinic_noisy_otp/media/clip.wav",
            "media_kind": "audio",
            "media_mime": "audio/wav",
            "ground_truth_digest": "sha256:" + "b" * 64,
        },
    ]
    archive_bytes = _make_tar_gz(
        {
            "./contract.json": json.dumps(
                {
                    "one_liner": "OCR + ASR extractor",
                    "modality": "text",
                    "input_modality": SYNTHETIC_MODALITY_OCR_DOCUMENT,
                }
            ).encode(),
            "./scenarios.json": json.dumps(scenarios_payload).encode(),
            "./scenarios/invoice_void_stamp/media/doc.png": _PNG_BYTES,
            "./scenarios/clinic_noisy_otp/media/clip.wav": _WAV_BYTES,
        }
    )

    uploaded_media: list[tuple[str, bytes, str]] = []
    monkeypatch.setattr(gateway, "get_storage_client", lambda: object())
    monkeypatch.setattr(gateway, "put_private_object", lambda *a, **kw: None)
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: uploaded_media.append((key, body, content_type)),
    )

    gateway.store_authoring_archive(job, archive_bytes, advance_lifecycle=True)

    # Both PNG and WAV uploaded and registered as HostedHarnessArtifact rows
    assert len(uploaded_media) == 2
    artifacts = {
        art.sha256: art
        for art in HostedHarnessArtifact.no_workspace_objects.filter(job=job)
    }
    png_hex = hashlib.sha256(_PNG_BYTES).hexdigest()
    wav_hex = hashlib.sha256(_WAV_BYTES).hexdigest()
    assert artifacts[png_hex].kind == "scenario_image"
    assert artifacts[png_hex].content_type == "image/png"
    assert artifacts[wav_hex].kind == "scenario_audio"
    assert artifacts[wav_hex].content_type == "audio/wav"

    rows = {
        row.scenario_key: row
        for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
    }
    assert rows["invoice_void_stamp"].media_artifact_id == ocr_sha
    assert rows["invoice_void_stamp"].media_kind == "image"
    assert rows["invoice_void_stamp"].instruction == "Extract GSTIN and mark CANCELLED."
    assert rows["invoice_void_stamp"].split == "train"
    assert rows["invoice_void_stamp"].sub_goals == ["Detect VOID", "Extract GSTIN"]
    assert rows["clinic_noisy_otp"].media_artifact_id == asr_sha
    assert rows["clinic_noisy_otp"].media_kind == "audio"
    assert rows["clinic_noisy_otp"].split == "test"

    # Presigned URLs resolve cleanly for Mode 2/3 scenarios
    monkeypatch.setattr(
        harness_scenarios,
        "_presign_artifact_object_key",
        lambda key: f"https://signed.example.test/{key}",
    )
    urls = harness_scenarios.scenario_media_preview_urls(job, rows.values())
    assert ocr_sha in urls
    assert asr_sha in urls
    api_row = harness_scenarios.scenario_row(
        rows["invoice_void_stamp"], **_NO_CAST, media_preview_urls=urls
    )
    assert api_row["media_preview_url"].startswith(
        "https://signed.example.test/harness-trial-media/"
    )

    # Subsequent poll re-indexing scenarios.json WITHOUT media_artifact_id on the
    # second scenario neither re-uploads nor wipes out media_artifact_id / media_kind!
    uploaded_media.clear()
    repoll_docs = [dict(doc) for doc in scenarios_payload]
    repoll_docs[1].pop("media_artifact_id", None)
    enriched = gateway._index_authoring_scenario_media(job, repoll_docs)
    assert uploaded_media == []
    assert enriched[1]["media_artifact_id"] == asr_sha
    harness_scenarios.index_scenarios(job, repoll_docs)
    rows["clinic_noisy_otp"].refresh_from_db()
    assert rows["clinic_noisy_otp"].media_artifact_id == asr_sha
    assert rows["clinic_noisy_otp"].media_kind == "audio"
    assert rows["clinic_noisy_otp"].materialization_spec["type"] == "utterance"
    assert rows["clinic_noisy_otp"].split == "test"


@pytest.mark.django_db
def test_mode23_live_poll_and_frozen_archive_fallback_index_scenario_media(
    monkeypatch, tmp_path: Path
) -> None:
    from simulate.services import hosted_harness_gateway as gateway

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)

    doc = {
        "scenario_key": "live_doc",
        "name": "Live doc",
        "brief": "Live poll scenario",
        "media_path": "scenarios/live_doc/media/sample.png",
        "media_kind": "image",
        "media_mime": "image/png",
        "materialization_spec": {"type": "document", "spec": {"family": "receipt"}},
    }
    uploaded: list[tuple[str, bytes, str]] = []
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: uploaded.append((key, body, content_type)),
    )

    # 1. Live poll reads missing media via confined O_NOFOLLOW sandbox reader
    read_paths: list[tuple[str, str]] = []

    def _fake_read_confined(
        _sandbox, root: str, rel_path: str, _max_bytes: int, *, timeout: int
    ) -> bytes:
        read_paths.append((root, rel_path))
        assert root == "/work/authoring"
        assert rel_path == "scenarios/live_doc/media/sample.png"
        return _PNG_BYTES

    monkeypatch.setattr(gateway, "read_confined_file_head", _fake_read_confined)
    enriched = gateway._index_authoring_scenario_media(job, [doc], sandbox=object())
    assert len(read_paths) == 1
    assert len(uploaded) == 1
    assert enriched[0]["media_artifact_id"] == _sha256_id(_PNG_BYTES)
    assert HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, kind="scenario_image"
    ).count() == 1

    # 2. Frozen-archive fallback when job has authoring_object_key and artifact is absent
    job2 = _make_mode23_job(
        org,
        input_modality=SYNTHETIC_MODALITY_SPEECH_ASR,
    )
    frozen_key = f"harness-authoring/{org.id}/{job2.id}/frozen.tar.gz"
    job2.payload = {
        **(job2.payload or {}),
        "metadata": {
            **((job2.payload or {}).get("metadata") or {}),
            "authoring_object_key": frozen_key,
        },
    }
    job2.save(update_fields=["payload", "updated_at"])

    asr_doc = {
        "scenario_key": "frozen_asr",
        "name": "Frozen ASR",
        "media_path": "scenarios/frozen_asr/media.wav",
        "media_kind": "audio",
        "media_mime": "audio/wav",
    }
    frozen_tar = _make_tar_gz({"./scenarios/frozen_asr/media.wav": _WAV_BYTES})
    monkeypatch.setattr(
        gateway, "_download_frozen_authoring_archive", lambda key: frozen_tar if key == frozen_key else None
    )
    uploaded.clear()
    enriched2 = gateway._index_authoring_scenario_media(job2, [asr_doc])
    assert len(uploaded) == 1
    assert enriched2[0]["media_artifact_id"] == _sha256_id(_WAV_BYTES)
    assert HostedHarnessArtifact.no_workspace_objects.filter(
        job=job2, kind="scenario_audio"
    ).count() == 1

    # 3. Bundle directory media indexing skips symlinks and uploads real files
    job3 = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "scenarios" / "bundle_doc").mkdir(parents=True)
    (bundle_dir / "scenarios" / "bundle_doc" / "media.png").write_bytes(_PNG_BYTES)
    (bundle_dir / "scenarios" / "bundle_link").mkdir(parents=True)
    outside = tmp_path / "outside.png"
    outside.write_bytes(_PNG_BYTES)
    (bundle_dir / "scenarios" / "bundle_link" / "link.png").symlink_to(outside)

    uploaded.clear()
    enriched3 = gateway._index_authoring_scenario_media(
        job3,
        [
            {
                "scenario_key": "bundle_doc",
                "media_path": "scenarios/bundle_doc/media.png",
                "media_mime": "image/png",
            },
            {
                "scenario_key": "bundle_link",
                "media_path": "scenarios/bundle_link/link.png",
                "media_mime": "image/png",
            },
        ],
        bundle_dir=bundle_dir,
    )
    assert len(uploaded) == 1
    assert enriched3[0]["media_artifact_id"] == _sha256_id(_PNG_BYTES)
    assert not enriched3[1].get("media_artifact_id")


def test_pack_authoring_archive_includes_materialization_and_private_and_skips_symlinks(
    tmp_path: Path,
) -> None:
    from simulate.services.hosted_harness_gateway import pack_authoring_archive

    root = tmp_path / "authoring"
    (root / "scenarios" / "s1" / "media").mkdir(parents=True)
    (root / "private" / "ground_truth").mkdir(parents=True)
    (root / "private" / "checks").mkdir(parents=True)
    (root / "contract.json").write_text('{"modality": "text"}', encoding="utf-8")
    (root / "materialization_config.json").write_text(
        '{"modality": "ocr_document"}', encoding="utf-8"
    )
    (root / "sub_goals.json").write_text('{"sub_goals": []}', encoding="utf-8")
    (root / "scenarios.json").write_text("[]", encoding="utf-8")
    (root / "proofs.json").write_text('{"gates": {}}', encoding="utf-8")
    (root / "world_seed.sql").write_text("INSERT INTO orders VALUES (1);\n", encoding="utf-8")
    (root / "splits.json").write_text('{"splits": {"s1": "train"}}', encoding="utf-8")
    (root / "calibration.json").write_text('{"mean": 0.9}', encoding="utf-8")
    (root / "scenarios" / "s1" / "scenario.json").write_text("{}", encoding="utf-8")
    (root / "scenarios" / "s1" / "media" / "doc.png").write_bytes(_PNG_BYTES)
    (root / "private" / "ground_truth" / "s1.json").write_text(
        '{"vendor_gstin": "07AABCT1234L1ZP"}', encoding="utf-8"
    )
    (root / "private" / "checks" / "s1.py").write_text(
        "def verify(output, gt): return True\n", encoding="utf-8"
    )

    # Symlink inside private/ must be excluded
    secret_outside = tmp_path / "secret.txt"
    secret_outside.write_text("do-not-pack", encoding="utf-8")
    (root / "private" / "ground_truth" / "leak.txt").symlink_to(secret_outside)

    packed = pack_authoring_archive(root)
    with tarfile.open(fileobj=io.BytesIO(packed), mode="r:gz") as tar:
        names = set(tar.getnames())

    for expected in (
        "contract.json",
        "materialization_config.json",
        "sub_goals.json",
        "scenarios.json",
        "proofs.json",
        "world_seed.sql",
        "splits.json",
        "calibration.json",
        "scenarios/s1/scenario.json",
        "scenarios/s1/media/doc.png",
        "private/ground_truth/s1.json",
        "private/checks/s1.py",
    ):
        assert expected in names, f"missing {expected} from pack_authoring_archive"
    assert "private/ground_truth/leak.txt" not in names


@pytest.mark.django_db
def test_mode23_synthetic_modality_skips_conversational_evals_while_chat_voice_unchanged() -> None:
    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models import SimulateEvalConfig
    from simulate.services import (
        harness_evals,
        hosted_harness,
    )
    from simulate.services import hosted_harness_gateway as gateway
    from simulate.services.alk_simulate_ingestion import provision_alk_sim_run_test

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    for eval_name, req_keys in (
        ("customer_agent_prompt_conformance", ["system_prompt", "conversation"]),
        ("intake_field_accuracy", ["conversation"]),
        ("customer_agent_task_completion", ["agent_prompt", "conversation"]),
    ):
        EvalTemplate.objects.get_or_create(
            name=eval_name,
            owner="system",
            defaults={
                "description": eval_name,
                "config": {"required_keys": req_keys},
                "eval_tags": ["Conversation", "Agents"],
                "eval_type": "agent",
                "visible_ui": True,
            },
        )

    # 1. briefing_evals & offered_evals return [] for synthetic modalities, non-empty for text/voice
    for synth_mod in SYNTHETIC_MODALITIES:
        assert harness_evals.offered_evals(org, None, synth_mod) == []
        assert harness_evals.briefing_evals(org, None, synth_mod) == []
    assert harness_evals.briefing_evals(org, None, "text")
    assert harness_evals.briefing_evals(org, None, "voice")

    # 2. _offered_eval_catalogue skips synthetic Mode 2/3 jobs (metadata, contract, or materialized scenarios)
    for synth_mod in SYNTHETIC_MODALITIES:
        job_meta = _make_mode23_job(org, input_modality=synth_mod)
        assert gateway._offered_eval_catalogue(job_meta) == []
        assert gateway._offered_eval_catalogue(job_meta, seeded=True) == []

    job_detected = _make_mode23_job(
        org, detected_input_modality=SYNTHETIC_MODALITY_SPEECH_ASR
    )
    assert gateway._offered_eval_catalogue(job_detected) == []

    job_contract_synth = _make_mode23_job(org)
    job_contract_synth.stage_outputs = [
        {
            "kind": "contract",
            "data": {"modality": "text", "input_modality": "multimodal_vqa"},
        }
    ]
    job_contract_synth.save(update_fields=["stage_outputs", "updated_at"])
    assert gateway._offered_eval_catalogue(job_contract_synth) == []

    job_materialized_only = _make_mode23_job(org)
    HostedHarnessScenario.no_workspace_objects.create(
        job=job_materialized_only,
        scenario_key="mat_case_1",
        materialization_spec={"type": "document", "spec": {"family": "invoice"}},
    )
    assert gateway._offered_eval_catalogue(job_materialized_only) == []

    # Plain chat Mode 2/3 job STILL gets conversational eval catalogue!
    job_chat = _make_mode23_job(org)
    assert gateway._offered_eval_catalogue(job_chat)

    # 3. _select_platform_evals skips binding conversational LLM evals on synthetic Mode 2/3 jobs
    chosen = [
        "customer_agent_prompt_conformance",
        "intake_field_accuracy",
        "customer_agent_task_completion",
    ]
    synth_run_test, _, _ = provision_alk_sim_run_test(
        org,
        name="Synthetic Mode 2/3 Run",
        personas=[{"name": "Case 1", "situation": "Extract invoice", "outcome": "JSON"}],
        modality="text",
    )
    hosted_harness._select_platform_evals(
        job_materialized_only,
        synth_run_test,
        {"chosen_evals": chosen, "modality": "text"},
        "text",
    )
    assert (
        SimulateEvalConfig.objects.filter(
            run_test=synth_run_test, deleted=False
        ).count()
        == 0
    )

    # Non-synthetic chat job STILL binds chosen conversational evals as before!
    chat_run_test, _, _ = provision_alk_sim_run_test(
        org,
        name="Chat Mode 2/3 Run",
        personas=[{"name": "Caller", "situation": "Refund", "outcome": "Resolved"}],
        modality="text",
    )
    hosted_harness._select_platform_evals(
        job_chat,
        chat_run_test,
        {"chosen_evals": chosen, "modality": "text"},
        "text",
    )
    bound_names = set(
        SimulateEvalConfig.objects.filter(
            run_test=chat_run_test, deleted=False
        ).values_list("name", flat=True)
    )
    assert bound_names == set(chosen)


# ---------------------------------------------------------------------------
# 6. Opus Mode 2/3 Audit Security & Architecture Regressions (P0-1, P1-2, P1-3)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_p0_1_media_path_scope_private_cross_scenario_and_magic_bytes_rejected(
    monkeypatch,
) -> None:
    from simulate.services import hosted_harness_gateway as gateway
    from simulate.services.hosted_sandbox import SandboxUnsafePathError

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)

    uploaded: list[tuple[str, bytes, str]] = []
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: uploaded.append((key, body, content_type)),
    )

    secret_gt = b'{"vendor_gstin": "07SECRET1234", "grand_total": 10500}'
    archive_files = {
        "private/ground_truth/s1.json": secret_gt,
        "private/ground_truth/secret.png": _PNG_BYTES,
        "scenarios/s1/private/leak.png": _PNG_BYTES,
        "scenarios/other_key/media.png": _PNG_BYTES,
        "contract.json": b'{"modality": "text"}',
        "scenarios/s1/media.png": _PNG_BYTES,
        "scenarios/s1/spoofed.png": secret_gt,
    }

    # 1. All path-scope escapes fail closed with release_invalid and upload zero bytes.
    forbidden_docs = [
        {"scenario_key": "s1", "media_path": "private/ground_truth/s1.json", "media_mime": "image/png"},
        {"scenario_key": "s1", "media_path": "private/ground_truth/secret.png", "media_mime": "image/png"},
        {"scenario_key": "s1", "media_path": "scenarios/s1/private/leak.png", "media_mime": "image/png"},
        {"scenario_key": "s1", "media_path": "scenarios/other_key/media.png", "media_mime": "image/png"},
        {"scenario_key": "s1", "media_path": "../private/ground_truth/s1.json", "media_mime": "image/png"},
        {"scenario_key": "s1", "media_path": "/etc/passwd", "media_mime": "image/png"},
        {"scenario_key": "s1", "media_path": "contract.json", "media_mime": "image/png"},
        {"scenario_key": "s1", "media_path": "environment-bundle/foo.png", "media_mime": "image/png"},
        {"scenario_key": "../private", "media_path": "media.png", "media_mime": "image/png"},
        {"scenario_key": "s1", "folder": "private/ground_truth", "media_path": "secret.png", "media_mime": "image/png"},
    ]
    for bad_doc in forbidden_docs:
        if bad_doc.get("folder") == "private/ground_truth":
            # Relative secret.png resolves strictly under scenarios/s1/secret.png (absent),
            # NEVER under private/ground_truth/secret.png!
            out = harness_releases._index_scenario_media_artifacts_from_files(
                job, [bad_doc], archive_files
            )
            assert not out[0].get("media_artifact_id")
            assert uploaded == []
        else:
            with pytest.raises(HostedHarnessError) as exc_info:
                harness_releases._index_scenario_media_artifacts_from_files(
                    job, [bad_doc], archive_files
                )
            assert exc_info.value.code == "release_invalid"
            assert uploaded == []

    # 2. Magic-byte MIME spoofing fails closed across all image/audio formats.
    spoof_cases = [
        ("image/png", "scenarios/s1/spoof.png", secret_gt),
        ("image/jpeg", "scenarios/s1/spoof.jpg", secret_gt),
        ("image/webp", "scenarios/s1/spoof.webp", b"RIFF\x24\x00\x00\x00WAVEfmt "),
        ("audio/wav", "scenarios/s1/spoof.wav", b"RIFF\x24\x00\x00\x00WEBPvp8 "),
        ("audio/mpeg", "scenarios/s1/spoof.mp3", b"\xff\xd8\xff\xe0not-mp3-is-jpeg"),
        ("audio/ogg", "scenarios/s1/spoof.ogg", secret_gt),
        ("image/png", "scenarios/s1/wrong_kind.png", _WAV_BYTES),
    ]
    for mime, path, payload_bytes in spoof_cases:
        with pytest.raises(HostedHarnessError) as exc_info:
            harness_releases._index_scenario_media_artifacts_from_files(
                job,
                [{"scenario_key": "s1", "media_path": path, "media_mime": mime}],
                {path: payload_bytes},
            )
        assert exc_info.value.code == "release_invalid"
    assert uploaded == []

    # 3. Valid magic bytes for PNG, JPEG, WEBP, WAV, MP3 (ID3 + sync), OGG all pass.
    valid_cases = [
        ("image/png", "s_png", "media.png", _PNG_BYTES),
        ("image/jpeg", "s_jpg", "media.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 32),
        ("image/webp", "s_webp", "media/doc.webp", b"RIFF\x20\x00\x00\x00WEBP" + b"\x00" * 24),
        ("audio/wav", "s_wav", "media.wav", _WAV_BYTES),
        ("audio/mpeg", "s_mp3_id3", "media.mp3", b"ID3\x03\x00" + b"\x00" * 32),
        ("audio/mpeg", "s_mp3_sync", "media.mp3", b"\xff\xfb\x90\x00" + b"\x00" * 32),
        ("audio/ogg", "s_ogg", "media.ogg", b"OggS\x00\x02" + b"\x00" * 32),
    ]
    for mime, key, rel, payload_bytes in valid_cases:
        canonical = f"scenarios/{key}/{rel}"
        out = harness_releases._index_scenario_media_artifacts_from_files(
            job,
            [{"scenario_key": key, "media_path": rel, "media_mime": mime}],
            {canonical: payload_bytes},
        )
        assert out[0]["media_artifact_id"] == _sha256_id(payload_bytes)
        assert out[0]["media_mime"] == mime

    # 4. Mixed-batch invalid-path bypass (Audit P2-1): invalid doc 1 + missing valid doc 2
    #    must still raise release_invalid on live poll!
    with pytest.raises(HostedHarnessError) as exc_info:
        gateway._index_authoring_scenario_media(
            job,
            [
                {"scenario_key": "s1", "media_path": "private/ground_truth/s1.json", "media_mime": "image/png"},
                {"scenario_key": "s2", "media_path": "scenarios/s2/media.png", "media_mime": "image/png"},
            ],
        )
    assert exc_info.value.code == "release_invalid"

    # 5. Live sandbox symlink escape (SandboxUnsafePathError) fails closed with release_invalid.
    def _raise_symlink(*_a, **_kw):
        raise SandboxUnsafePathError("symlink rejected")

    monkeypatch.setattr(gateway, "read_confined_file_head", _raise_symlink)
    with pytest.raises(HostedHarnessError) as exc_info:
        gateway._index_authoring_scenario_media(
            job,
            [{"scenario_key": "s_sym", "media_path": "scenarios/s_sym/media.png", "media_mime": "image/png"}],
            sandbox=object(),
        )
    assert exc_info.value.code == "release_invalid"


def test_p1_2_extract_archive_files_for_paths_enforces_hardened_read_archive_limits(
    monkeypatch,
) -> None:
    from simulate.services import hosted_harness_gateway as gateway
    from simulate.services.harness_versioning import archives

    # 1. Duplicate member in tar archive rejected fail-closed (no silent last-wins).
    dup_buf = io.BytesIO()
    with tarfile.open(fileobj=dup_buf, mode="w:gz") as tar:
        for body in (_PNG_BYTES, _PNG_BYTES + b"\x01"):
            info = tarfile.TarInfo(name="scenarios/s1/media.png")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    with pytest.raises(HostedHarnessError) as exc_info:
        gateway._extract_archive_files_for_paths(
            dup_buf.getvalue(), {"scenarios/s1/media.png"}
        )
    assert exc_info.value.code == "archive_member_invalid"

    # 2. Symlink member anywhere in archive rejected fail-closed.
    sym_buf = io.BytesIO()
    with tarfile.open(fileobj=sym_buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="scenarios/s1/media.png")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tar.addfile(info)
    with pytest.raises(HostedHarnessError) as exc_info:
        gateway._extract_archive_files_for_paths(
            sym_buf.getvalue(), {"scenarios/s1/media.png"}
        )
    assert exc_info.value.code == "archive_member_invalid"

    # 3. Total inflated size cap enforced across all archive members (anti-bomb).
    monkeypatch.setattr(archives, "MAX_ARCHIVE_INFLATED_BYTES", 100)
    big_tar = _make_tar_gz(
        {
            "scenarios/s1/media.png": _PNG_BYTES,
            "scenarios/s1/padding.bin": b"x" * 100,
        }
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        gateway._extract_archive_files_for_paths(big_tar, {"scenarios/s1/media.png"})
    assert exc_info.value.code == "archive_too_large"

    # 4. File-count cap enforced across all archive members.
    monkeypatch.setattr(archives, "MAX_ARCHIVE_INFLATED_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(archives, "MAX_ARCHIVE_FILES", 2)
    many_tar = _make_tar_gz(
        {
            "scenarios/s1/media.png": _PNG_BYTES,
            "a.txt": b"1",
            "b.txt": b"2",
        }
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        gateway._extract_archive_files_for_paths(many_tar, {"scenarios/s1/media.png"})
    assert exc_info.value.code == "archive_too_large"


@pytest.mark.django_db
def test_p1_3_consolidated_synthetic_predicate_string_flags_and_suite_splits(
    settings,
) -> None:
    from simulate.services import harness_evals
    from simulate.services import hosted_harness_gateway as gateway
    from simulate.services.hosted_sandbox import SandboxCommandStep

    settings.RL_SESSION_REQUIRE_ISOLATION = False
    steps = (
        SandboxCommandStep(
            "python -m fi.alk.harness.hosted_entrypoint", harness=True
        ),
    )
    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")

    # 1. String falsy flags ("false", "0", "no", "off") must NOT trigger synthetic or isolation!
    for falsy in ("false", "False", "0", "no", "off", ""):
        job_false = SimpleNamespace(
            payload={
                "source": {"kind": "archive"},
                "agent": {"connector": "code_agent"},
                "metadata": {
                    "materialized": falsy,
                    "materialized_suite": falsy,
                    "is_synthetic": falsy,
                    "is_synthetic_modality": falsy,
                    "synthetic_modality": falsy,
                    "has_private_ground_truth": falsy,
                    "private_ground_truth": falsy,
                    "corpus": falsy,
                },
            }
        )
        assert harness_evals.is_synthetic_modality_job(job_false) is False
        assert gateway._requires_strict_process_isolation(job_false, steps) is False

    # 2. All shared signals agree between is_synthetic_modality_job and _requires_strict_process_isolation!
    for meta_signal in (
        {"has_private_ground_truth": True},
        {"private_ground_truth": "true"},
        {"corpus": {"source": "docvqa"}},
        {"source": "public_benchmark"},
        {"release_composition": {"suites": [{"materialized_suite": True}]}},
    ):
        job_sig = SimpleNamespace(
            payload={
                "source": {"kind": "archive"},
                "agent": {"connector": "code_agent"},
                "metadata": meta_signal,
            }
        )
        assert harness_evals.is_synthetic_modality_job(job_sig) is True
        assert gateway._requires_strict_process_isolation(job_sig, steps) is True

    # 3. Persisted HarnessSuiteRelease.splits triggers BOTH eval skipping and process isolation!
    env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=org,
        digest="sha256:" + "7" * 64,
        name="split_env",
        object_key=f"harness-releases/{org.id}/env/7.tar.gz",
        manifest={"name": "split_env"},
        tools=[],
        policy={},
    )
    suite_rel = HarnessSuiteRelease.no_workspace_objects.create(
        organization=org,
        digest="sha256:" + "8" * 64,
        name="split_suite",
        environment=env_rel,
        object_key=f"harness-releases/{org.id}/suite/8.tar.gz",
        manifest={"name": "split_suite"},
        personas=[],
        splits={"train": ["s1"], "test": ["s2"]},
    )
    job_splits = _make_mode23_job(
        org,
        extra_metadata={
            "release_composition": {
                "suite": {"digest": suite_rel.digest, "name": suite_rel.name}
            }
        },
    )
    assert harness_evals.is_synthetic_modality_job(job_splits) is True
    assert gateway._requires_strict_process_isolation(job_splits, steps) is True
    assert gateway._offered_eval_catalogue(job_splits) == []


def test_harness_benchmark_trial_artifacts_accepts_inv2_safe_corpus_episode_and_rejects_gt():
    from simulate.serializers.harness_benchmark import (
        HarnessBenchmarkTrialArtifactsSerializer,
    )

    valid = HarnessBenchmarkTrialArtifactsSerializer(
        data={
            "corpus_episode": {
                "split": "test",
                "media_kind": "image",
                "media_artifact_id": "sha256:" + "a" * 64,
                "media_mime": "image/png",
                "media_path": "scenarios/sc_1/media/sc_1.png",
                "verifier_id": "document_fields_with_damage.v1",
                "score": 0.92,
                "passed": True,
                "reference_redacted": True,
                "error_rate": 0.08,
                "error_unit": "field_error",
            }
        }
    )
    assert valid.is_valid(), valid.errors
    assert valid.validated_data["corpus_episode"]["verifier_id"] == "document_fields_with_damage.v1"

    # INV-2 fail-closed: raw ground truth keys inside corpus_episode are rejected!
    for bad_key in ("reference", "ground_truth", "expected_fields", "answers"):
        invalid = HarnessBenchmarkTrialArtifactsSerializer(
            data={"corpus_episode": {"split": "test", bad_key: {"grand_total": 10500}}}
        )
        assert not invalid.is_valid()
        assert bad_key in invalid.errors.get("corpus_episode", {})

    # Non-finite float rejected!
    nan_ep = HarnessBenchmarkTrialArtifactsSerializer(
        data={"corpus_episode": {"split": "train", "score": float("nan")}}
    )
    assert not nan_ep.is_valid()

    # Played procedural board fields accepted alongside initial board fields, while GT keys still rejected.
    played = HarnessBenchmarkTrialArtifactsSerializer(
        data={
            "corpus_episode": {
                "split": "test",
                "media_kind": "image",
                "media_artifact_id": "sha256:" + "a" * 64,
                "media_mime": "image/png",
                "played_media_artifact_id": "sha256:" + "b" * 64,
                "played_media_mime": "image/png",
                "verifier_id": "wordle_exact.v1",
                "score": 1.0,
                "passed": True,
                "reference_redacted": True,
            }
        }
    )
    assert played.is_valid(), played.errors
    assert (
        played.validated_data["corpus_episode"]["played_media_artifact_id"]
        == "sha256:" + "b" * 64
    )
    assert played.validated_data["corpus_episode"]["played_media_mime"] == "image/png"

    played_with_gt = HarnessBenchmarkTrialArtifactsSerializer(
        data={
            "corpus_episode": {
                "split": "test",
                "played_media_artifact_id": "sha256:" + "b" * 64,
                "played_media_mime": "image/png",
                "written_form": "SECRET_WORD",
            }
        }
    )
    assert not played_with_gt.is_valid()
    assert "written_form" in played_with_gt.errors.get("corpus_episode", {})

    # P2-7: Malformed played_media_artifact_id and played_media_mime rejected by serializer.
    for bad_id in ("../../etc/passwd", "sha256:" + "a" * 63, "sha256:" + "z" * 64):
        bad_ser = HarnessBenchmarkTrialArtifactsSerializer(
            data={"corpus_episode": {"split": "test", "played_media_artifact_id": bad_id}}
        )
        assert not bad_ser.is_valid()
        assert "played_media_artifact_id" in bad_ser.errors.get("corpus_episode", {})
    for bad_mime in ("image/png; charset=utf-8", "image/png\r\nX-Hdr: 1", "notamime"):
        bad_ser = HarnessBenchmarkTrialArtifactsSerializer(
            data={"corpus_episode": {"split": "test", "played_media_mime": bad_mime}}
        )
        assert not bad_ser.is_valid()
        assert "played_media_mime" in bad_ser.errors.get("corpus_episode", {})


@pytest.mark.parametrize(
    "held_out_split",
    ["test", "TEST", "blind", "held_out", "held-out", "heldout", "holdout", "eval"],
)
def test_inv2_provision_persona_and_conversation_summary_blank_held_out_tests(
    held_out_split: str,
) -> None:
    """F8 + P1-2 + P2-3: fail-closed held-out redaction across split variants and conflicting sources."""
    from simulate.services.harness_call_context import (
        _scenario as call_context_scenario,
    )
    from simulate.services.hosted_harness import _sanitize_provisioned_persona
    from simulate.services.hosted_harness_conversation import _scenario_summary

    assert harness_scenarios.is_held_out_split(held_out_split) is True
    assert harness_scenarios.is_held_out_split("train") is False
    assert harness_scenarios.is_held_out_split("validation") is False
    assert harness_scenarios.is_held_out_split("") is False

    held_out_row = SimpleNamespace(
        number=1,
        name="Held-out Wordle",
        scenario_key="wordle_held_out_1",
        use_case="Deduction",
        branch="hard",
        instruction="Solve the 5-letter deduction puzzle.",
        tests="SECRET_PASS_CONDITION",
        persona={"name": "Player"},
        sub_goals=["Solve within 6 attempts"],
        coverage={},
        background_noise="quiet line",
        keywords=[],
        max_turns=6,
        split=held_out_split,
        materialization_spec={"type": "procedural_task", "split": held_out_split},
    )
    conflicting_row = SimpleNamespace(
        **{
            **held_out_row.__dict__,
            "split": "train",
            "materialization_spec": {"type": "procedural_task", "split": "test"},
        }
    )
    train_row = SimpleNamespace(
        **{
            **held_out_row.__dict__,
            "scenario_key": "wordle_train_1",
            "split": "train",
            "materialization_spec": {"type": "procedural_task", "split": "train"},
        }
    )

    # Conflicting row.split='train' + materialization_spec.split='test' fails closed!
    assert harness_scenarios.is_held_out_scenario(conflicting_row) is True
    assert harness_scenarios.provision_persona(conflicting_row)["outcome"] == ""
    assert _scenario_summary(conflicting_row, full=True)["ideal_outcome"] == ""

    assert harness_scenarios.provision_persona(held_out_row)["outcome"] == ""
    assert (
        harness_scenarios.provision_persona(train_row)["outcome"]
        == "SECRET_PASS_CONDITION"
    )
    assert _scenario_summary(held_out_row, full=True)["ideal_outcome"] == ""
    assert (
        _scenario_summary(train_row, full=True)["ideal_outcome"]
        == "SECRET_PASS_CONDITION"
    )

    # Guest provisioning sanitizer blanks outcome on held-out keys/splits.
    sanitized_guest = _sanitize_provisioned_persona(
        {
            "scenario_key": "wordle_held_out_1",
            "name": "Player",
            "outcome": "SECRET_PASS_CONDITION",
        },
        held_out_keys={"wordle_held_out_1"},
    )
    assert sanitized_guest["outcome"] == ""

    # Call context omits expected_outcome on held-out calls.
    ctx = call_context_scenario(
        {
            "harness_scenario_key": "wordle_held_out_1",
            "row_data": {"situation": "Solve puzzle", "outcome": "SECRET_PASS_CONDITION"},
            "alk_visual_artifacts": {"corpus_episode": {"split": held_out_split}},
        },
        {},
        "chat",
    )
    assert "expected_outcome" not in ctx

    train_ctx = call_context_scenario(
        {
            "harness_scenario_key": "wordle_train_1",
            "row_data": {"situation": "Solve puzzle", "outcome": "TRAIN_PASS_CONDITION"},
            "alk_visual_artifacts": {"corpus_episode": {"split": "train"}},
        },
        {},
        "chat",
    )
    assert train_ctx["expected_outcome"] == "TRAIN_PASS_CONDITION"


@pytest.mark.django_db
def test_r3_fail_closed_split_writer_stage_outputs_and_serializer_alignment() -> None:
    """R3 P2-4, P2-5, P2-6, P2-7 regressions."""
    from simulate.serializers.harness_benchmark import (
        HarnessBenchmarkTrialArtifactsSerializer,
    )
    from simulate.serializers.hosted_harness import HarnessProvisionPersonaSerializer
    from simulate.serializers.test_execution import CallExecutionDetailSerializer
    from simulate.services.hosted_harness import (
        _held_out_keys_for_provision,
        _sanitize_provisioned_persona,
    )

    # P2-4: Unknown non-empty split tokens persist as "held_out" (fail closed),
    # and conflicting doc/materialization_spec splits persist the held-out split.
    for unknown_split in ("eval", "dev", "val", "custom_blind"):
        fields = harness_scenarios.scenario_fields(
            {
                "scenario_key": f"scn_{unknown_split}",
                "name": "Test",
                "split": unknown_split,
                "tests": "SECRET",
            },
            f"scn_{unknown_split}",
        )
        assert fields["split"] == "held_out"

    conflicting_fields = harness_scenarios.scenario_fields(
        {
            "scenario_key": "scn_conflict",
            "name": "Conflict",
            "split": "train",
            "materialization_spec": {"type": "document", "split": "test"},
            "tests": "SECRET",
        },
        "scn_conflict",
    )
    assert conflicting_fields["split"] == "test"

    # Empty split remains "" for legacy chat/voice scenarios.
    legacy_fields = harness_scenarios.scenario_fields(
        {"scenario_key": "legacy_chat", "name": "Chat", "tests": "Greet caller"},
        "legacy_chat",
    )
    assert legacy_fields["split"] == ""

    # P2-7: Serializer accepts uppercase SHA256: prefix and "validation" split.
    upper_ser = HarnessBenchmarkTrialArtifactsSerializer(
        data={
            "corpus_episode": {
                "split": "validation",
                "played_media_artifact_id": "SHA256:" + "A" * 64,
                "played_media_mime": "image/png",
            }
        }
    )
    assert upper_ser.is_valid(), upper_ser.errors

    # P2-6: List-shaped job.stage_outputs and HarnessProvisionPersonaSerializer.split both work.
    fake_job = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        environment_id=None,
        environment=None,
        stage_outputs=[
            {
                "kind": "scenarios",
                "data": [
                    {"scenario_key": "held_from_stage", "split": "test"},
                    {"scenario_key": "train_from_stage", "split": "train"},
                ],
            }
        ],
    )
    held_keys = _held_out_keys_for_provision(fake_job, registrations=[])
    assert "held_from_stage" in held_keys
    assert "train_from_stage" not in held_keys

    p_ser = HarnessProvisionPersonaSerializer(
        data={
            "scenario_key": "scn_from_split",
            "name": "Player",
            "outcome": "SECRET_OUTCOME",
            "split": "test",
        }
    )
    assert p_ser.is_valid(), p_ser.errors
    sanitized_p = _sanitize_provisioned_persona(p_ser.validated_data, held_out_keys=set())
    assert sanitized_p["outcome"] == ""
    assert "split" not in sanitized_p

    # P2-5: CallExecutionDetailSerializer.get_scenario_columns blanks outcome on held-out calls.
    ser = CallExecutionDetailSerializer()
    cols = ser.get_scenario_columns(
        {
            "call_metadata": {
                "persona_attribution": "mapped",
                "row_data": {
                    "situation": "Solve puzzle",
                    "ideal_outcome": "SECRET_PASS_CONDITION",
                },
                "alk_visual_artifacts": {"corpus_episode": {"split": "test"}},
            }
        }
    )
    assert cols["ideal_outcome"]["value"] == ""
    assert cols["situation"]["value"] == "Solve puzzle"


@pytest.mark.parametrize("split", ["train", "validation", "", "test", "blind"])
def test_sanitize_materialization_spec_strips_oracle_keys_on_all_splits(
    split: str,
) -> None:
    """Secret oracle keys never leak from materialization_spec on train or held-out splits."""
    raw_spec = {
        "type": "procedural_task",
        "domain": "wordle",
        "spec": {
            "family": "wordle",
            "difficulty": "medium",
            "target_word": "CRANE",
            "solution": "CRANE",
            "solution_steps": ["SLATE", "CRANE"],
            "oracle_sql": "SELECT secret FROM answers;",
            "hidden_seed_sql": "INSERT INTO answers VALUES ('CRANE');",
            "secret_seed": 424242,
            "ground_truth": {"word": "CRANE"},
            "raw_ground_truth": "CRANE_RAW",
            "expected_ground_truth": "CRANE_EXP",
            "expected_fields": {"total": "999.00"},
            "reference_transcript": "SECRET_TRANSCRIPT",
            "optimal_solution": "OPT_SOL",
            "optimal_certificate": "OPT_CERT",
            "answer_key": "ANS_KEY",
            "custom_ground_truth_blob": "CUSTOM_GT",
            "parameters": {
                "max_turns": 6,
                "target_word": "CRANE",
                "solution": "CRANE",
                "solution_steps": ["SLATE", "CRANE"],
                "oracle_sql": "SELECT 1;",
                "hidden_seed_sql": "CREATE TABLE hidden (x int);",
                "secret_seed": "top-secret",
                "nested_ground_truth": "NESTED_GT",
            },
        },
    }
    cleaned = harness_scenarios.sanitize_materialization_spec(raw_spec, split=split)
    assert cleaned is not None
    serialized = str(cleaned)
    for forbidden in (
        "target_word",
        "CRANE",
        "solution_steps",
        "oracle_sql",
        "hidden_seed_sql",
        "secret_seed",
        "top-secret",
        "ground_truth",
        "CRANE_RAW",
        "CRANE_EXP",
        "expected_fields",
        "SECRET_TRANSCRIPT",
        "OPT_SOL",
        "OPT_CERT",
        "ANS_KEY",
        "CUSTOM_GT",
        "NESTED_GT",
    ):
        assert forbidden not in serialized
    assert "solution" not in (cleaned.get("spec") or {})
    if split in ("train", "validation", ""):
        assert cleaned["spec"]["parameters"]["max_turns"] == 6
        assert "solution" not in cleaned["spec"]["parameters"]
    assert cleaned["spec"]["family"] == "wordle"


@pytest.mark.django_db
def test_multipage_document_media_indexing_security_and_receipt_serializer(
    monkeypatch,
) -> None:
    """Option 2: multi-page MinIO indexing, traversal/spoof rejection, and strict receipt schema."""
    from simulate.serializers.harness_benchmark import (
        HarnessBenchmarkTrialArtifactsSerializer,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)

    page1_bytes = _PNG_BYTES + b"PAGE1"
    page2_bytes = _PNG_BYTES + b"PAGE2"
    page3_bytes = _PNG_BYTES + b"PAGE3"
    sha1 = hashlib.sha256(page1_bytes).hexdigest()
    sha2 = hashlib.sha256(page2_bytes).hexdigest()
    sha3 = hashlib.sha256(page3_bytes).hexdigest()

    uploaded: list[tuple[str, bytes, str]] = []
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: uploaded.append((key, body, content_type)),
    )

    doc = {
        "scenario_key": "multipage_invoice",
        "name": "3-page GST Invoice",
        "brief": "Extract invoice totals across 3 pages.",
        "split": "test",
        "media_path": "scenarios/multipage_invoice/page_1.png",
        "media_mime": "image/png",
        "media_kind": "image",
        "materialization_spec": {"type": "document", "spec": {"family": "invoice"}},
        "media_pages": [
            {
                "page_number": 2,
                "media_path": "scenarios/multipage_invoice/page_2.png",
                "media_artifact_id": f"sha256:{sha2}",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 1,
                "media_path": "scenarios/multipage_invoice/page_1.png",
                "media_artifact_id": f"sha256:{sha1}",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 3,
                "media_path": "scenarios/multipage_invoice/page_3.png",
                "media_artifact_id": f"sha256:{sha3}",
                "media_mime": "image/png",
                "media_kind": "image",
            },
        ],
    }
    files = {
        "scenarios/multipage_invoice/page_1.png": page1_bytes,
        "scenarios/multipage_invoice/page_2.png": page2_bytes,
        "scenarios/multipage_invoice/page_3.png": page3_bytes,
    }
    enriched = harness_releases._index_scenario_media_artifacts_from_files(
        job, [doc], files
    )
    assert len(enriched) == 1
    # page_1 is deduped across primary media_path and page 1 -> exactly 3 MinIO uploads!
    assert len(uploaded) == 3
    assert HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, kind="scenario_image"
    ).count() == 3

    pages_out = enriched[0]["media_pages"]
    assert [p["page_number"] for p in pages_out] == [1, 2, 3]
    for p in pages_out:
        assert set(p.keys()) == {
            "page_number",
            "media_artifact_id",
            "media_mime",
            "media_kind",
        }
        assert "media_path" not in p

    # scenario_fields stores sanitized media_pages in materialization_spec without media_path.
    fields = harness_scenarios.scenario_fields(enriched[0], "multipage_invoice")
    assert fields["media_artifact_id"] == f"sha256:{sha1}"
    assert [p["page_number"] for p in fields["materialization_spec"]["media_pages"]] == [
        1,
        2,
        3,
    ]

    # Security: path traversal, private/, cross-scenario path, and spoofed magic bytes on media_pages fail closed.
    for bad_path in (
        "../../etc/passwd.png",
        "private/secret.png",
        "scenarios/other_scenario/page_1.png",
    ):
        bad_doc = {
            "scenario_key": "multipage_invoice",
            "media_pages": [
                {
                    "page_number": 1,
                    "media_path": bad_path,
                    "media_mime": "image/png",
                    "media_kind": "image",
                }
            ],
        }
        with pytest.raises(HostedHarnessError):
            harness_releases._index_scenario_media_artifacts_from_files(
                job, [bad_doc], {bad_path: page1_bytes}
            )

    spoofed_doc = {
        "scenario_key": "multipage_invoice",
        "media_pages": [
            {
                "page_number": 1,
                "media_path": "scenarios/multipage_invoice/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            }
        ],
    }
    with pytest.raises(HostedHarnessError):
        harness_releases._index_scenario_media_artifacts_from_files(
            job,
            [spoofed_doc],
            {"scenarios/multipage_invoice/page_1.png": b"NOT_A_PNG_HEADER"},
        )

    # Strict receipt serializer accepts valid 4-key media_pages and rejects >20 pages or unknown/GT keys.
    valid_ser = HarnessBenchmarkTrialArtifactsSerializer(
        data={
            "corpus_episode": {
                "split": "test",
                "media_kind": "image",
                "media_artifact_id": f"sha256:{sha1}",
                "media_pages": [
                    {
                        "page_number": 1,
                        "media_artifact_id": f"SHA256:{sha1.upper()}",
                        "media_mime": "image/png",
                        "media_kind": "image",
                    },
                    {
                        "page_number": 2,
                        "media_artifact_id": f"sha256:{sha2}",
                        "media_mime": "image/webp",
                        "media_kind": "image",
                    },
                ],
            }
        }
    )
    assert valid_ser.is_valid(), valid_ser.errors

    too_many_ser = HarnessBenchmarkTrialArtifactsSerializer(
        data={
            "corpus_episode": {
                "split": "test",
                "media_pages": [
                    {
                        "page_number": min(i, 20),
                        "media_artifact_id": f"sha256:{sha1}",
                        "media_mime": "image/png",
                        "media_kind": "image",
                    }
                    for i in range(1, 22)
                ],
            }
        }
    )
    assert not too_many_ser.is_valid()
    assert "media_pages" in too_many_ser.errors.get("corpus_episode", {})

    for bad_page in (
        {
            "page_number": 1,
            "media_artifact_id": f"sha256:{sha1}",
            "media_mime": "image/png",
            "media_kind": "image",
            "ground_truth": "SECRET",
        },
        {
            "page_number": 1,
            "media_artifact_id": f"sha256:{sha1}",
            "media_mime": "image/png",
            "media_kind": "image",
            "media_path": "scenarios/a/page_1.png",
        },
        {
            "page_number": 1,
            "media_artifact_id": f"sha256:{sha1}",
            "media_mime": "image/svg+xml",
            "media_kind": "image",
        },
        {
            "page_number": 21,
            "media_artifact_id": f"sha256:{sha1}",
            "media_mime": "image/png",
            "media_kind": "image",
        },
    ):
        bad_ser = HarnessBenchmarkTrialArtifactsSerializer(
            data={"corpus_episode": {"split": "test", "media_pages": [bad_page]}}
        )
        assert not bad_ser.is_valid()

    # P2-5: Single-page producers emitting media_pages: null must be accepted cleanly.
    null_pages_ser = HarnessBenchmarkTrialArtifactsSerializer(
        data={
            "corpus_episode": {
                "split": "test",
                "media_kind": "image",
                "media_artifact_id": f"sha256:{sha1}",
                "media_pages": None,
            }
        }
    )
    assert null_pages_ser.is_valid(), null_pages_ser.errors
    assert "media_pages" not in null_pages_ser.validated_data["corpus_episode"]


@pytest.mark.django_db
def test_multipage_live_poll_double_index_preserves_cover_and_pages_without_refetch(
    monkeypatch,
) -> None:
    """Option 2 P1-1, P2-3, P2-4: double live-poll indexing never collides cover with page 3 or wipes pages."""
    from simulate.services import hosted_harness_gateway as gateway

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)

    p1 = _PNG_BYTES + b"LIVE_P1"
    p2 = _PNG_BYTES + b"LIVE_P2"
    p3 = _PNG_BYTES + b"LIVE_P3"
    sha1 = hashlib.sha256(p1).hexdigest()
    sha2 = hashlib.sha256(p2).hexdigest()
    sha3 = hashlib.sha256(p3).hexdigest()

    sandbox_files = {
        "scenarios/inv_live/page_1.png": p1,
        "scenarios/inv_live/page_2.png": p2,
        "scenarios/inv_live/page_3.png": p3,
    }
    reads: list[str] = []
    uploads: list[str] = []

    def _fake_read_confined(_sandbox, _root: str, rel_path: str, _max_bytes: int, *, timeout: int) -> bytes:
        reads.append(rel_path)
        return sandbox_files[rel_path]

    monkeypatch.setattr(gateway, "read_confined_file_head", _fake_read_confined)
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: uploads.append(key),
    )

    # Case A: Normal authored doc WITHOUT pre-declared IDs polled twice through sandbox.
    raw_doc_no_ids = {
        "scenario_key": "inv_live",
        "name": "3-page live invoice",
        "brief": "Extract totals across 3 pages.",
        "split": "test",
        "media_path": "scenarios/inv_live/page_1.png",
        "media_mime": "image/png",
        "media_kind": "image",
        "media_pages": [
            {"page_number": 1, "media_path": "scenarios/inv_live/page_1.png", "media_mime": "image/png", "media_kind": "image"},
            {"page_number": 2, "media_path": "scenarios/inv_live/page_2.png", "media_mime": "image/png", "media_kind": "image"},
            {"page_number": 3, "media_path": "scenarios/inv_live/page_3.png", "media_mime": "image/png", "media_kind": "image"},
        ],
    }

    # Poll 1: reads and uploads all 3 pages cleanly; cover is sha1 (page 1).
    poll1 = gateway._index_authoring_scenario_media(job, [raw_doc_no_ids], sandbox=object())
    assert poll1[0]["media_artifact_id"] == f"sha256:{sha1}"
    assert [p["media_artifact_id"] for p in poll1[0]["media_pages"]] == [
        f"sha256:{sha1}",
        f"sha256:{sha2}",
        f"sha256:{sha3}",
    ]
    assert len(uploads) == 3

    harness_scenarios.index_scenarios(job, poll1)
    row = HostedHarnessScenario.no_workspace_objects.get(job=job, scenario_key="inv_live")
    assert row.media_artifact_id == f"sha256:{sha1}"
    assert len(row.materialization_spec["media_pages"]) == 3

    # Poll 2 (no pre-declared IDs): MUST NOT raise release_invalid, MUST keep cover = sha1,
    # and MUST perform ZERO sandbox reads / ZERO MinIO uploads (P1-1 + P2-3)!
    reads.clear()
    uploads.clear()
    poll2 = gateway._index_authoring_scenario_media(job, [raw_doc_no_ids], sandbox=object())
    assert reads == []
    assert uploads == []
    assert poll2[0]["media_artifact_id"] == f"sha256:{sha1}"
    assert [p["media_artifact_id"] for p in poll2[0]["media_pages"]] == [
        f"sha256:{sha1}",
        f"sha256:{sha2}",
        f"sha256:{sha3}",
    ]

    # Case B: Poll 3 WITH pre-declared page IDs (no top-level ID): cover STILL stays sha1 (never sha3)!
    raw_doc_with_page_ids = {
        **raw_doc_no_ids,
        "media_pages": [
            {**raw_doc_no_ids["media_pages"][0], "media_artifact_id": f"sha256:{sha1}"},
            {**raw_doc_no_ids["media_pages"][1], "media_artifact_id": f"sha256:{sha2}"},
            {**raw_doc_no_ids["media_pages"][2], "media_artifact_id": f"sha256:{sha3}"},
        ],
    }
    poll3 = gateway._index_authoring_scenario_media(job, [raw_doc_with_page_ids], sandbox=object())
    assert reads == []
    assert uploads == []
    assert poll3[0]["media_artifact_id"] == f"sha256:{sha1}"
    harness_scenarios.index_scenarios(job, poll3)
    row.refresh_from_db()
    assert row.media_artifact_id == f"sha256:{sha1}"

    # P2-4: Re-indexing a doc with media_pages paths but NO resolved IDs preserves existing media_pages + cover!
    harness_scenarios.index_scenarios(job, [raw_doc_no_ids])
    row.refresh_from_db()
    assert row.media_artifact_id == f"sha256:{sha1}"
    assert [p["media_artifact_id"] for p in row.materialization_spec["media_pages"]] == [
        f"sha256:{sha1}",
        f"sha256:{sha2}",
        f"sha256:{sha3}",
    ]


@pytest.mark.django_db
def test_scenario_pdf_artifact_indexing_and_reindexing_without_refetch(
    monkeypatch,
) -> None:
    """metadata.pdf_path (document.pdf) is indexed as scenario_pdf with %PDF- validation and persisted on materialization_spec."""
    from simulate.services import hosted_harness_gateway as gateway

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)

    p1 = _PNG_BYTES + b"PDF_P1"
    pdf_bytes = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"
    sha_p1 = hashlib.sha256(p1).hexdigest()
    sha_pdf = hashlib.sha256(pdf_bytes).hexdigest()

    sandbox_files = {
        "scenarios/inv_pdf/page_1.png": p1,
        "scenarios/inv_pdf/document.pdf": pdf_bytes,
    }
    reads: list[str] = []
    uploads: list[tuple[str, str]] = []

    def _fake_read_confined(_sandbox, _root: str, rel_path: str, _max_bytes: int, *, timeout: int) -> bytes:
        reads.append(rel_path)
        return sandbox_files[rel_path]

    monkeypatch.setattr(gateway, "read_confined_file_head", _fake_read_confined)
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: uploads.append((key, content_type)),
    )

    raw_doc = {
        "scenario_key": "inv_pdf",
        "name": "3-page SAP invoice with PDF",
        "brief": "Extract invoice fields.",
        "split": "test",
        "media_path": "scenarios/inv_pdf/page_1.png",
        "media_mime": "image/png",
        "media_kind": "image",
        "metadata": {
            "pdf_path": "scenarios/inv_pdf/document.pdf",
            "pdf_sha256": sha_pdf,
        },
    }

    poll1 = gateway._index_authoring_scenario_media(job, [raw_doc], sandbox=object())
    assert poll1[0]["media_artifact_id"] == f"sha256:{sha_p1}"
    assert poll1[0]["pdf_artifact_id"] == f"sha256:{sha_pdf}"
    assert any(ct == "application/pdf" for _, ct in uploads)

    pdf_art = HostedHarnessArtifact.no_workspace_objects.get(job=job, sha256=sha_pdf)
    assert pdf_art.kind == "scenario_pdf"
    assert pdf_art.content_type == "application/pdf"
    assert pdf_art.scenario_key == "inv_pdf#pdf"

    harness_scenarios.index_scenarios(job, poll1)
    row = HostedHarnessScenario.no_workspace_objects.get(job=job, scenario_key="inv_pdf")
    assert row.materialization_spec["pdf_artifact_id"] == f"sha256:{sha_pdf}"

    # Second poll does not re-read or re-upload the PDF artifact
    reads.clear()
    uploads.clear()
    poll2 = gateway._index_authoring_scenario_media(job, [raw_doc], sandbox=object())
    assert reads == []
    assert uploads == []
    assert poll2[0]["pdf_artifact_id"] == f"sha256:{sha_pdf}"

    # Corrupt non-%PDF- bytes are rejected fail-closed
    bad_files = {
        "scenarios/inv_pdf/document.pdf": b"NOT_A_PDF",
    }
    with pytest.raises(harness_releases.HostedHarnessError):
        harness_releases._index_scenario_media_artifacts_from_files(
            job,
            [
                {
                    "scenario_key": "inv_pdf",
                    "metadata": {"pdf_path": "scenarios/inv_pdf/document.pdf"},
                }
            ],
            bad_files,
        )


def test_corpus_episode_serializer_accepts_bounded_prediction_and_rejects_invalid_or_unknown() -> None:
    """P0-1: HarnessCorpusEpisodeArtifactSerializer accepts bounded string prediction while rejecting invalid/unknown fields."""
    from simulate.serializers.harness_benchmark import (
        HarnessBenchmarkTrialArtifactsSerializer,
    )
    from simulate.services.browser_surface import sanitize_corpus_episode_evidence

    for valid_pred in ('{"answer": "B"}', "", None, "x" * 4096):
        ser = HarnessBenchmarkTrialArtifactsSerializer(
            data={
                "corpus_episode": {
                    "split": "test",
                    "verifier_id": "mcq_vqa.v1",
                    "score": 1.0,
                    "passed": True,
                    "prediction": valid_pred,
                }
            }
        )
        assert ser.is_valid(), ser.errors
        assert ser.validated_data["corpus_episode"]["prediction"] == valid_pred
        sanitized = sanitize_corpus_episode_evidence(
            ser.validated_data["corpus_episode"]
        )
        assert sanitized is not None
        assert sanitized["prediction"] == valid_pred

    # > 4096 chars rejected
    too_long = HarnessBenchmarkTrialArtifactsSerializer(
        data={"corpus_episode": {"split": "test", "prediction": "x" * 4097}}
    )
    assert not too_long.is_valid()
    assert "prediction" in too_long.errors.get("corpus_episode", {})

    # Non-string values (dict, list, int, bool) rejected
    for bad_pred in ({"answer": "B"}, ["B"], 42, True):
        bad_type = HarnessBenchmarkTrialArtifactsSerializer(
            data={"corpus_episode": {"split": "test", "prediction": bad_pred}}
        )
        assert not bad_type.is_valid()
        assert "prediction" in bad_type.errors.get("corpus_episode", {})

    # Truly unknown / ground-truth keys are still rejected
    unknown_key = HarnessBenchmarkTrialArtifactsSerializer(
        data={
            "corpus_episode": {
                "split": "test",
                "prediction": '{"answer": "B"}',
                "reference": "SECRET",
            }
        }
    )
    assert not unknown_key.is_valid()
    assert "reference" in unknown_key.errors.get("corpus_episode", {})


@pytest.mark.django_db
def test_source_upload_versioned_build_indexes_multipage_and_pdf_from_per_scenario_json(
    monkeypatch, settings
) -> None:
    """P2-N1: source-upload / versioned suite builds (S2/S3) whose scenarios.json omits
    media_pages and metadata.pdf_path still index every page and document.pdf from
    scenarios/<key>/scenario.json across record_authoring, archive_body, and live polls."""
    from simulate.models import HarnessSuiteVersion
    from simulate.services import hosted_harness_gateway as gateway
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning.versions import record_authoring

    settings.HARNESS_VERSIONING_ENABLED = True

    org = Organization.objects.create(name=f"Org {uuid4().hex[:6]}")
    job = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)

    p1 = _PNG_BYTES + b"S2_P1"
    p2 = _PNG_BYTES + b"S2_P2"
    p3 = _PNG_BYTES + b"S2_P3"
    pdf_bytes = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"
    sha1 = hashlib.sha256(p1).hexdigest()
    sha2 = hashlib.sha256(p2).hexdigest()
    sha3 = hashlib.sha256(p3).hexdigest()
    sha_pdf = hashlib.sha256(pdf_bytes).hexdigest()

    scenario_key = "gst_s2_three_page_ap_invoice"
    # scenarios.json omits media_pages and metadata.pdf_path (exact S2/S3 shape!)
    stripped_index_entry = {
        "scenario_key": scenario_key,
        "name": "3-page AP Invoice",
        "brief": "Extract invoice fields and verify PO.",
        "instruction": "Return JSON.",
        "split": "test",
        "folder": f"scenarios/{scenario_key}",
        "media_path": f"scenarios/{scenario_key}/media.png",
        "media_kind": "image",
        "media_mime": "image/png",
        "media_artifact_id": f"sha256:{sha1}",
        "materialization_spec": {"type": "document", "spec": {"family": "invoice"}},
    }
    # scenarios/<key>/scenario.json has the full media_pages + metadata.pdf_path + pdf_sha256
    full_scenario_doc = {
        **stripped_index_entry,
        "media_pages": [
            {
                "page_number": 1,
                "media_path": f"scenarios/{scenario_key}/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
                "media_artifact_id": f"sha256:{sha1}",
            },
            {
                "page_number": 2,
                "media_path": f"scenarios/{scenario_key}/page_2.png",
                "media_mime": "image/png",
                "media_kind": "image",
                "media_artifact_id": f"sha256:{sha2}",
            },
            {
                "page_number": 3,
                "media_path": f"scenarios/{scenario_key}/page_3.png",
                "media_mime": "image/png",
                "media_kind": "image",
                "media_artifact_id": f"sha256:{sha3}",
            },
        ],
        "metadata": {
            "pdf_path": f"scenarios/{scenario_key}/document.pdf",
            "pdf_sha256": f"sha256:{sha_pdf}",
        },
    }

    tree = {
        "contract.json": json.dumps({"agent": "ap", "tools": []}).encode(),
        "sub_goals.json": json.dumps({"sub_goals": []}).encode(),
        "scenarios.json": json.dumps([stripped_index_entry]).encode(),
        f"scenarios/{scenario_key}/scenario.json": json.dumps(full_scenario_doc).encode(),
        f"scenarios/{scenario_key}/media.png": p1,
        f"scenarios/{scenario_key}/page_1.png": p1,
        f"scenarios/{scenario_key}/page_2.png": p2,
        f"scenarios/{scenario_key}/page_3.png": p3,
        f"scenarios/{scenario_key}/document.pdf": pdf_bytes,
    }
    archive_bytes = archives.pack_archive(tree)

    stored_archives: dict[str, bytes] = {}
    uploaded_media: list[tuple[str, str]] = []
    monkeypatch.setattr(
        archives,
        "put_archive",
        lambda key, body: stored_archives.__setitem__(key, body),
    )
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: uploaded_media.append((key, content_type)),
    )

    # 1. authoring_stage_outputs_from_archive merges media_pages & pdf_path from scenario.json
    stage_outputs = gateway.authoring_stage_outputs_from_archive(archive_bytes)
    scenarios_stage = next(o for o in stage_outputs if o["kind"] == "scenarios")
    assert len(scenarios_stage["data"][0]["media_pages"]) == 3
    assert (
        scenarios_stage["data"][0]["pdf_path"]
        == f"scenarios/{scenario_key}/document.pdf"
    )

    # 2. Versioned record_authoring indexes all 3 pages + scenario_pdf and persists on
    #    BOTH HostedHarnessScenario.materialization_spec AND HarnessSuiteVersion.documents!
    recorded = record_authoring(job, archive_bytes, origin="authoring")
    assert recorded is not None
    assert any(ct == "application/pdf" for _, ct in uploaded_media)

    pdf_art = HostedHarnessArtifact.no_workspace_objects.get(job=job, sha256=sha_pdf)
    assert pdf_art.kind == "scenario_pdf"
    assert pdf_art.scenario_key == f"{scenario_key}#pdf"
    for page_sha in (sha1, sha2, sha3):
        art = HostedHarnessArtifact.no_workspace_objects.get(job=job, sha256=page_sha)
        assert art.kind == "scenario_image"

    row = HostedHarnessScenario.no_workspace_objects.get(
        job=job, scenario_key=scenario_key
    )
    assert [p["media_artifact_id"] for p in row.materialization_spec["media_pages"]] == [
        f"sha256:{sha1}",
        f"sha256:{sha2}",
        f"sha256:{sha3}",
    ]
    assert row.materialization_spec["pdf_artifact_id"] == f"sha256:{sha_pdf}"

    suite_ver = HarnessSuiteVersion.no_workspace_objects.get(id=recorded.suite.id)
    stored_doc = suite_ver.documents["scenarios"][0]
    assert len(stored_doc["media_pages"]) == 3
    assert stored_doc["pdf_artifact_id"] == f"sha256:{sha_pdf}"

    # 3. Re-indexing the stripped scenarios.json (same primary media_artifact_id) MUST NOT
    #    wipe media_pages or pdf_artifact_id from materialization_spec!
    harness_scenarios.index_scenarios(job, [stripped_index_entry])
    row.refresh_from_db()
    assert len(row.materialization_spec["media_pages"]) == 3
    assert row.materialization_spec["pdf_artifact_id"] == f"sha256:{sha_pdf}"

    # 4. _index_authoring_scenario_media with archive_body on stripped scenarios.json
    #    also extracts scenario.json + all 3 pages + document.pdf!
    job2 = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    enriched_from_archive = gateway._index_authoring_scenario_media(
        job2, [stripped_index_entry], archive_body=archive_bytes
    )
    assert [
        p["media_artifact_id"] for p in enriched_from_archive[0]["media_pages"]
    ] == [f"sha256:{sha1}", f"sha256:{sha2}", f"sha256:{sha3}"]
    assert enriched_from_archive[0]["pdf_artifact_id"] == f"sha256:{sha_pdf}"

    # 5. Frozen-archive fallback (archive_body=None, sandbox=None) reads scenario.json +
    #    all 3 pages + document.pdf in one archive download, and a subsequent live poll
    #    on stripped scenarios.json does ZERO sandbox reads while preserving pages & PDF!
    job3 = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    frozen_key = f"harness-authoring/{org.id}/{job3.id}/frozen-s2.tar.gz"
    job3.payload = {
        **(job3.payload or {}),
        "metadata": {
            **((job3.payload or {}).get("metadata") or {}),
            "authoring_object_key": frozen_key,
        },
    }
    job3.save(update_fields=["payload", "updated_at"])

    downloads: list[str] = []
    fallback_uploads: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gateway,
        "_download_frozen_authoring_archive",
        lambda key: (downloads.append(key) or archive_bytes) if key == frozen_key else None,
    )
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: fallback_uploads.append((key, content_type)),
    )
    enriched_fallback = gateway._index_authoring_scenario_media(
        job3, [stripped_index_entry]
    )
    assert downloads == [frozen_key]
    assert [p["media_artifact_id"] for p in enriched_fallback[0]["media_pages"]] == [
        f"sha256:{sha1}",
        f"sha256:{sha2}",
        f"sha256:{sha3}",
    ]
    assert enriched_fallback[0]["pdf_artifact_id"] == f"sha256:{sha_pdf}"
    assert any(ct == "application/pdf" for _, ct in fallback_uploads)
    harness_scenarios.index_scenarios(job3, enriched_fallback)

    sandbox_reads: list[str] = []
    fallback_uploads.clear()
    monkeypatch.setattr(
        gateway,
        "read_confined_file_head",
        lambda _sb, _root, rel, _cap, *, timeout: (
            sandbox_reads.append(rel) or tree[rel]
        ),
    )
    poll_after = gateway._index_authoring_scenario_media(
        job3, [stripped_index_entry], sandbox=object()
    )
    assert sandbox_reads == []
    assert fallback_uploads == []
    assert [p["media_artifact_id"] for p in poll_after[0]["media_pages"]] == [
        f"sha256:{sha1}",
        f"sha256:{sha2}",
        f"sha256:{sha3}",
    ]
    assert poll_after[0]["pdf_artifact_id"] == f"sha256:{sha_pdf}"

    # 6. Security fail-closed: path traversal or non-%PDF- bytes in scenario.json rejected!
    traversal_files = {
        f"scenarios/{scenario_key}/scenario.json": json.dumps(
            {
                **stripped_index_entry,
                "metadata": {"pdf_path": "../private/secret.pdf"},
            }
        ).encode(),
        "private/secret.pdf": pdf_bytes,
    }
    with pytest.raises(harness_releases.HostedHarnessError):
        harness_releases._index_scenario_media_artifacts_from_files(
            job3, [stripped_index_entry], traversal_files
        )

    forged_pdf_files = {
        f"scenarios/{scenario_key}/scenario.json": json.dumps(
            {
                **stripped_index_entry,
                "metadata": {"pdf_path": f"scenarios/{scenario_key}/document.pdf"},
            }
        ).encode(),
        f"scenarios/{scenario_key}/document.pdf": b"<html>not a pdf</html>",
    }
    with pytest.raises(harness_releases.HostedHarnessError):
        harness_releases._index_scenario_media_artifacts_from_files(
            job3, [stripped_index_entry], forged_pdf_files
        )

    # 7. P1-2: Re-running _index_scenario_media_artifacts_from_files on an already-indexed
    #    job performs ZERO S3 re-uploads (single sha256__in dedupe query), and
    #    record_authoring(..., pre_indexed_documents=...) performs ZERO S3 uploads!
    dedupe_uploads: list[tuple[str, str]] = []
    monkeypatch.setattr(
        harness_releases,
        "put_private",
        lambda key, body, content_type: dedupe_uploads.append((key, content_type)),
    )
    reindexed = harness_releases._index_scenario_media_artifacts_from_files(
        job, [stripped_index_entry], tree
    )
    assert dedupe_uploads == []
    assert len(reindexed[0]["media_pages"]) == 3
    assert reindexed[0]["pdf_artifact_id"] == f"sha256:{sha_pdf}"

    job4 = _make_mode23_job(org, input_modality=SYNTHETIC_MODALITY_OCR_DOCUMENT)
    recorded_pre = record_authoring(
        job4,
        archive_bytes,
        origin="chat",
        pre_indexed_documents=reindexed,
    )
    assert recorded_pre is not None
    assert dedupe_uploads == []
    row4 = HostedHarnessScenario.no_workspace_objects.get(
        job=job4, scenario_key=scenario_key
    )
    assert len(row4.materialization_spec["media_pages"]) == 3
    assert row4.materialization_spec["pdf_artifact_id"] == f"sha256:{sha_pdf}"


def test_harness_result_receipt_serializer_accepts_optional_gating_on_evaluations() -> None:
    """Cross-repo check: ALK Wave-3 Evaluation.gating (bool) validates and persists on receipts."""
    from simulate.serializers.hosted_harness import (
        HarnessCheckpointEvaluationSerializer,
        HarnessMetricEvaluationSerializer,
    )

    chk_ser = HarnessCheckpointEvaluationSerializer(
        data={
            "name": "diagnostic:asr_error_rate.v1",
            "kind": "checkpoint",
            "passed": False,
            "reason": "wer=0.839",
            "gating": False,
        }
    )
    assert chk_ser.is_valid(), chk_ser.errors
    assert chk_ser.validated_data["gating"] is False

    metric_ser = HarnessMetricEvaluationSerializer(
        data={
            "name": "asr_error_rate.v1_score",
            "kind": "metric",
            "score": 0.161,
            "gating": False,
        }
    )
    assert metric_ser.is_valid(), metric_ser.errors
    assert metric_ser.validated_data["gating"] is False

    # Omitting gating remains valid and does not inject a default key
    legacy_ser = HarnessCheckpointEvaluationSerializer(
        data={"name": "spoken_entities.v1", "kind": "checkpoint", "passed": True}
    )
    assert legacy_ser.is_valid(), legacy_ser.errors
    assert "gating" not in legacy_ser.validated_data







