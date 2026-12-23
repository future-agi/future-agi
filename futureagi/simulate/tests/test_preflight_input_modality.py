"""Tests for Wave 2E: Platform preflight input_modality detection & override forwarding."""

from __future__ import annotations

import io
import tarfile
from unittest.mock import patch

import pytest

from simulate.serializers.harness_job import (
    HarnessJobCreateSerializer,
    HarnessPreflightResponseSerializer,
    HarnessPreflightSerializer,
)
from simulate.services.hosted_harness_gateway import detect_source_input_modality
from simulate.tests.test_harness_agent_creation import (
    PREFLIGHT_URL,
    _repo,
)
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - pytest fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - pytest fixture
)

pytestmark = pytest.mark.django_db


def _tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel_path, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"source/{rel_path}")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


@pytest.fixture(autouse=True)
def preflight_hosted_settings(settings):
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = True


# ---------------------------------------------------------------------------
# 1. Static archive heuristic unit tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {
                "extract.py": (
                    "import pytesseract\n"
                    "from pdf2image import convert_from_path\n"
                    "def parse_invoice(p):\n"
                    "    return pytesseract.image_to_string(convert_from_path(p)[0])\n"
                )
            },
            "ocr_document",
        ),
        (
            {
                "asr.py": (
                    "from faster_whisper import WhisperModel\n"
                    "def transcribe(wav):\n"
                    "    return WhisperModel('small').transcribe(wav)\n"
                )
            },
            "speech_asr",
        ),
        (
            {
                "vqa.py": (
                    "def answer_chart_qa(image_url, question):\n"
                    "    return {'image_url': image_url, 'bar_chart': question}\n"
                )
            },
            "multimodal_vqa",
        ),
        (
            {
                "solver.py": (
                    "from ortools.sat.python import cp_model\n"
                    "import highspy\n"
                    "def optimize(): return cp_model.CpSolver(), highspy.Highs()\n"
                )
            },
            "procedural_sim",
        ),
        (
            {
                "agent.py": (
                    "def chat(message: str) -> str:\n"
                    "    return f'echo: {message}'\n"
                )
            },
            "text",
        ),
    ],
)
def test_detect_source_input_modality_heuristics(files: dict[str, str], expected: str):
    archive = _tarball(files)
    assert detect_source_input_modality(archive) == expected


def test_detect_source_input_modality_respects_subfolder_and_handles_corrupt_archive():
    archive = _tarball(
        {
            "agents/ocr/app.py": "import easyocr\ndef run(p): return easyocr.Reader(['en'])\n",
            "agents/chat/app.py": "def run(msg): return 'hi'\n",
        }
    )
    assert detect_source_input_modality(archive, subfolder="agents/ocr") == "ocr_document"
    assert detect_source_input_modality(archive, subfolder="agents/chat") == "text"
    assert detect_source_input_modality(b"not-a-tarball") is None


# ---------------------------------------------------------------------------
# 2. Serializer acceptance & metadata forwarding
# ---------------------------------------------------------------------------


def _base_job_payload(**extra):
    payload = _repo(values={"OPENAI_API_KEY": "sk-dummy-test-val"})
    payload.update(extra)
    return payload


@pytest.mark.parametrize("serializer_cls", [HarnessJobCreateSerializer, HarnessPreflightSerializer])
def test_serializer_accepts_and_forwards_input_modality(serializer_cls):
    # Top-level override forwards into metadata["input_modality"] and pops top-level key.
    s1 = serializer_cls(data=_base_job_payload(input_modality="ocr_document"))
    assert s1.is_valid(), s1.errors
    assert "input_modality" not in s1.validated_data
    assert s1.validated_data["metadata"]["input_modality"] == "ocr_document"

    # Metadata override stays in metadata["input_modality"].
    meta_payload = _base_job_payload()
    meta_payload["metadata"] = {**meta_payload.get("metadata", {}), "input_modality": "speech_asr"}
    s2 = serializer_cls(data=meta_payload)
    assert s2.is_valid(), s2.errors
    assert s2.validated_data["metadata"]["input_modality"] == "speech_asr"

    # "auto" is accepted and omitted from metadata so auto-detection runs.
    s3 = serializer_cls(data=_base_job_payload(input_modality="auto"))
    assert s3.is_valid(), s3.errors
    assert "input_modality" not in s3.validated_data["metadata"]

    meta_auto = _base_job_payload()
    meta_auto["metadata"] = {**meta_auto.get("metadata", {}), "input_modality": "auto"}
    s4 = serializer_cls(data=meta_auto)
    assert s4.is_valid(), s4.errors
    assert "input_modality" not in s4.validated_data["metadata"]

    # Invalid values are rejected (both top-level and inside metadata).
    s_bad_top = serializer_cls(data=_base_job_payload(input_modality="video_3d"))
    assert not s_bad_top.is_valid()
    assert "input_modality" in s_bad_top.errors

    bad_meta = _base_job_payload()
    bad_meta["metadata"] = {**bad_meta.get("metadata", {}), "input_modality": "video_3d"}
    s_bad_meta = serializer_cls(data=bad_meta)
    assert not s_bad_meta.is_valid()
    assert "metadata" in s_bad_meta.errors


# ---------------------------------------------------------------------------
# 3. Preflight endpoint returns detected_input_modality & honors overrides
# ---------------------------------------------------------------------------


def test_preflight_endpoint_returns_detected_input_modality_for_ocr_and_text(
    client,  # noqa: F811
    workspace,
    monkeypatch,
):
    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.probe_all",
        lambda _values: [],
    )

    ocr_archive = _tarball(
        {
            "requirements.txt": "pytesseract\npdf2image\nopenai\n",
            "main.py": (
                "import os\n"
                "import pytesseract\n"
                "from pdf2image import convert_from_path\n"
                "def extract_invoice(path):\n"
                "    _ = os.environ['OPENAI_API_KEY']\n"
                "    return pytesseract.image_to_string(convert_from_path(path)[0])\n"
            ),
        }
    )
    text_archive = _tarball(
        {
            "requirements.txt": "openai\n",
            "main.py": (
                "import os\n"
                "def reply(msg: str) -> str:\n"
                "    _ = os.environ['OPENAI_API_KEY']\n"
                "    return msg\n"
            ),
        }
    )

    with (
        patch("simulate.services.harness_provider._validate_known_hosted_egress"),
        patch("simulate.services.harness_provider._validate_phone_connectivity"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(ocr_archive, "a" * 40),
        ),
    ):
        resp_ocr = client.post(
            PREFLIGHT_URL,
            _repo(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert resp_ocr.status_code == 200, resp_ocr.content
    ocr_body = resp_ocr.json()
    assert ocr_body["detected_input_modality"] == "ocr_document"
    validated_resp = HarnessPreflightResponseSerializer(data=ocr_body)
    assert validated_resp.is_valid(), validated_resp.errors

    # Override sent in metadata is accepted while preflight still reports detected_input_modality.
    override_payload = _repo(values={"OPENAI_API_KEY": "sk-dummy-test-val"})
    override_payload["metadata"] = {
        **override_payload.get("metadata", {}),
        "input_modality": "speech_asr",
    }
    with (
        patch("simulate.services.harness_provider._validate_known_hosted_egress"),
        patch("simulate.services.harness_provider._validate_phone_connectivity"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(ocr_archive, "a" * 40),
        ),
    ):
        resp_override = client.post(
            PREFLIGHT_URL,
            override_payload,
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert resp_override.status_code == 200, resp_override.content
    assert resp_override.json()["detected_input_modality"] == "ocr_document"

    # Plain text repo returns "text".
    with (
        patch("simulate.services.harness_provider._validate_known_hosted_egress"),
        patch("simulate.services.harness_provider._validate_phone_connectivity"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(text_archive, "b" * 40),
        ),
    ):
        resp_text = client.post(
            PREFLIGHT_URL,
            _repo(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert resp_text.status_code == 200, resp_text.content
    assert resp_text.json()["detected_input_modality"] == "text"
