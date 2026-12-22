"""Thin Platform orchestration for the ALK Synthetic Modality Engine.

Keeps Platform strictly a thin runner/orchestrator over ALK's sealed corpus and runner formats:
- Normalizes synthetic design job specs (stripping raw sample bytes, rejecting ElevenLabs).
- Resolves Future AGI's existing platform Vertex/Gemini/Cartesia TTS credentials and opens
  sandbox egress ONLY for the chosen TTS host (ZERO ElevenLabs, ZERO second E2B template).
- Settles sealed corpus bundles (uploading sources/ and shards/ to ``RL_CORPUS_BUCKET`` under
  ``synthetic/{org_id}/{snapshot12}/``, calling ``register_release``, and upserting
  ``HarnessCorpusSource(provider="platform")``) and sealed runner bundles (reusing
  ``_verify_sealed_tarball`` + ``register_release``).
- Executes solver-backed ``procedural_sim`` generation locally in the Platform worker outside
  the E2B ``hosted`` runtime sandbox so ``ortools``/``highspy`` never enter E2B.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from django.conf import settings
from django.utils import timezone

from simulate.constants.harness_environment import (
    SYNTHETIC_MODALITIES,
    SYNTHETIC_MODALITY_MULTIMODAL_VQA,
    SYNTHETIC_MODALITY_OCR_DOCUMENT,
    SYNTHETIC_MODALITY_PROCEDURAL_SIM,
    SYNTHETIC_MODALITY_SPEECH_ASR,
)
from simulate.models import HarnessCorpusSource
from simulate.services.harness_releases import (
    ENVIRONMENT_RELEASE_SCHEMA,
    SUITE_RELEASE_SCHEMA,
    register_release,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.public_benchmark_runtime.e2b_jobs import _verify_sealed_tarball
from simulate.services.rl_corpora import (
    SYNTHETIC_CORPUS_LICENSE,
    _join_prefix,
    _platform_corpus_bucket,
    _safe_relative_path,
    _snapshot12,
    validate_corpus_license,
)

SYNTH_JOB_RESULT_SCHEMA = "futureagi.synth-job-result.v1"
SYNTHESIS_SPEC_SCHEMA = "futureagi.synthesis-spec.v1"
SYNTH_OUTPUT_DIR = "/work/synth-output"
SYNTH_JOB_PATH = "/work/synth-job.json"
SYNTH_DOCUMENTS_ROOT = "/work/documents"

DEFAULT_SYNTH_COUNT = 100
MAX_SYNTH_COUNT = 2000
DEFAULT_SYNTH_SEED = 42

DEFAULT_DOMAIN_BY_MODALITY: dict[str, str] = {
    SYNTHETIC_MODALITY_OCR_DOCUMENT: "invoice",
    SYNTHETIC_MODALITY_SPEECH_ASR: "clinic_intake",
    SYNTHETIC_MODALITY_MULTIMODAL_VQA: "bar_chart",
    SYNTHETIC_MODALITY_PROCEDURAL_SIM: "portsim",
}

DEFAULT_PERTURB_PROFILE_BY_MODALITY: dict[str, str] = {
    SYNTHETIC_MODALITY_OCR_DOCUMENT: "office_scan",
    SYNTHETIC_MODALITY_SPEECH_ASR: "clean",
    SYNTHETIC_MODALITY_MULTIMODAL_VQA: "clean",
    SYNTHETIC_MODALITY_PROCEDURAL_SIM: "none",
}

VALID_DIFFICULTIES: frozenset[str] = frozenset({"easy", "medium", "hard", "mixed"})
ALLOWED_TTS_BACKENDS: frozenset[str] = frozenset(
    {"auto", "vertex", "gemini", "cartesia"}
)
EXCLUDED_TTS_BACKENDS: frozenset[str] = frozenset(
    {"elevenlabs", "eleven_labs", "eleven-labs", "11labs"}
)
ELEVENLABS_REFUSAL_MESSAGE = "ElevenLabs is excluded due to Terms of Service prohibiting ML dataset/training use."

TTS_EGRESS_HOST_BY_BACKEND: dict[str, str] = {
    "vertex": "texttospeech.googleapis.com",
    "gemini": "generativelanguage.googleapis.com",
    "cartesia": "api.cartesia.ai",
}
_VERTEX_TTS_OAUTH_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/cloud-platform",
)
_LOCAL_TTS_BACKENDS: frozenset[str] = frozenset({"kokoro_onnx", "local", "none"})

_RAW_SAMPLE_BYTE_KEYS: frozenset[str] = frozenset(
    {
        "raw_bytes",
        "sample_bytes",
        "bytes",
        "body",
        "content_bytes",
        "image_bytes",
        "audio_bytes",
        "base64",
        "data_uri",
    }
)


def is_synthetic_modality(modality: str | None) -> bool:
    """Return True when ``modality`` is one of the 4 synthetic modality generators."""
    if not isinstance(modality, str):
        return False
    return modality.strip() in SYNTHETIC_MODALITIES


def is_excluded_tts_backend(backend: str | None) -> bool:
    """Return True if ``backend`` names an excluded TTS provider (ElevenLabs)."""
    if not isinstance(backend, str):
        return False
    cleaned = backend.strip().lower()
    if not cleaned:
        return False
    normalized = re.sub(r"[^a-z0-9]", "", cleaned)
    return (
        cleaned in EXCLUDED_TTS_BACKENDS
        or "elevenlabs" in normalized
        or normalized == "11labs"
    )


def _extract_design_dict(design_job: Any) -> dict[str, Any]:
    if isinstance(design_job, Mapping):
        if "design" in design_job and isinstance(design_job["design"], Mapping):
            return dict(design_job["design"])
        return dict(design_job)
    payload = getattr(design_job, "payload", None)
    if isinstance(payload, Mapping):
        metadata = payload.get("metadata")
        if isinstance(metadata, Mapping) and isinstance(
            metadata.get("design"), Mapping
        ):
            return dict(metadata["design"])
    raise HostedHarnessError(
        "synthetic_design_missing",
        "Design job does not carry metadata.design.",
        status_code=422,
    )


def _strip_raw_sample_bytes(value: Any) -> Any:
    """Recursively strip binary payloads and raw sample-byte fields from spec dicts."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _RAW_SAMPLE_BYTE_KEYS:
                continue
            if isinstance(v, (bytes, bytearray, memoryview)):
                continue
            cleaned[key_str] = _strip_raw_sample_bytes(v)
        return cleaned
    if isinstance(value, list):
        return [
            _strip_raw_sample_bytes(item)
            for item in value
            if not isinstance(item, (bytes, bytearray, memoryview))
        ]
    return value


def _check_no_excluded_tts(value: Any) -> None:
    if isinstance(value, str) and is_excluded_tts_backend(value):
        raise HostedHarnessError(
            "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
        )
    if isinstance(value, Mapping):
        for k, v in value.items():
            if "tts" in str(k).lower() or "voice_provider" in str(k).lower():
                _check_no_excluded_tts(v)
            elif isinstance(v, Mapping):
                _check_no_excluded_tts(v)


def build_synth_job_spec(design_job: Any) -> dict[str, Any]:
    """Build a strict, sample-byte-free ``fi.alk.synth.hosted`` job JSON dict."""
    design = _extract_design_dict(design_job)
    raw_modality = design.get("modality")
    modality = str(raw_modality or "").strip()
    if not is_synthetic_modality(modality):
        raise HostedHarnessError(
            "synthetic_modality_invalid",
            f"Unsupported synthetic modality {raw_modality!r}; expected one of {SYNTHETIC_MODALITIES}.",
            status_code=422,
        )

    raw_synth = design.get("synthesis")
    synth: dict[str, Any] = dict(raw_synth) if isinstance(raw_synth, Mapping) else {}
    _check_no_excluded_tts(synth)

    raw_tts = synth.get("tts_backend", "auto")
    tts_backend = str(raw_tts if raw_tts is not None else "auto").strip().lower()
    if is_excluded_tts_backend(tts_backend):
        raise HostedHarnessError(
            "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
        )
    if tts_backend not in ALLOWED_TTS_BACKENDS:
        raise HostedHarnessError(
            "invalid_tts_backend",
            f"Unsupported tts_backend {raw_tts!r}; expected one of {sorted(ALLOWED_TTS_BACKENDS)}.",
            status_code=400,
        )
    if modality != SYNTHETIC_MODALITY_SPEECH_ASR and tts_backend != "auto":
        raise HostedHarnessError(
            "invalid_tts_backend",
            "tts_backend may only be configured when modality is 'speech_asr'.",
            status_code=400,
        )

    raw_domain = synth.get("domain")
    domain = (
        str(raw_domain).strip()
        if isinstance(raw_domain, str) and raw_domain.strip()
        else DEFAULT_DOMAIN_BY_MODALITY[modality]
    )

    raw_count = synth.get("count", DEFAULT_SYNTH_COUNT)
    if (
        isinstance(raw_count, bool)
        or not isinstance(raw_count, int)
        or not (1 <= raw_count <= MAX_SYNTH_COUNT)
    ):
        raise HostedHarnessError(
            "synthetic_spec_invalid",
            f"synthesis.count must be an integer between 1 and {MAX_SYNTH_COUNT}.",
            status_code=400,
        )

    raw_seed = synth.get("seed", DEFAULT_SYNTH_SEED)
    if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
        raise HostedHarnessError(
            "synthetic_spec_invalid",
            "synthesis.seed must be an integer.",
            status_code=400,
        )

    raw_languages = synth.get("languages")
    if raw_languages is None:
        languages = ["en"]
    elif isinstance(raw_languages, list):
        languages = [
            str(lang).strip()
            for lang in raw_languages
            if isinstance(lang, str) and lang.strip()
        ]
        if not languages or len(languages) != len(raw_languages):
            raise HostedHarnessError(
                "synthetic_spec_invalid",
                "synthesis.languages must be a non-empty list of language codes.",
                status_code=400,
            )
    else:
        raise HostedHarnessError(
            "synthetic_spec_invalid",
            "synthesis.languages must be a list of language codes.",
            status_code=400,
        )

    difficulty = str(synth.get("difficulty") or "mixed").strip().lower()
    if difficulty not in VALID_DIFFICULTIES:
        raise HostedHarnessError(
            "synthetic_spec_invalid",
            f"synthesis.difficulty must be one of {sorted(VALID_DIFFICULTIES)}.",
            status_code=400,
        )

    raw_profile = synth.get("perturb_profile")
    perturb_profile = (
        str(raw_profile).strip()
        if isinstance(raw_profile, str) and raw_profile.strip()
        else DEFAULT_PERTURB_PROFILE_BY_MODALITY[modality]
    )

    raw_schema = synth.get("field_schema")
    if raw_schema is None:
        field_schema: dict[str, Any] = {}
    elif isinstance(raw_schema, Mapping):
        cleaned_schema = _strip_raw_sample_bytes(raw_schema)
        field_schema = cleaned_schema if isinstance(cleaned_schema, dict) else {}
    else:
        raise HostedHarnessError(
            "synthetic_spec_invalid",
            "synthesis.field_schema must be a JSON object.",
            status_code=400,
        )

    # Hosted Platform cloud-TTS builds have no public/ungated training opt-in
    # (Founder Decision #3): always force allow_training_with_cloud_tts=False.
    allow_training_with_cloud_tts = False

    raw_extra = synth.get("extra")
    extra: dict[str, Any] = {}
    if isinstance(raw_extra, Mapping):
        cleaned_extra = _strip_raw_sample_bytes(raw_extra)
        if isinstance(cleaned_extra, dict):
            extra = cleaned_extra

    sample_paths: list[str] = []
    raw_docs = design.get("documents")
    if isinstance(raw_docs, list):
        for doc in raw_docs:
            if not isinstance(doc, Mapping):
                continue
            doc_name = Path(str(doc.get("name") or "").replace("\\", "/")).name.strip()
            if doc_name and not doc_name.startswith("."):
                sample_paths.append(f"{SYNTH_DOCUMENTS_ROOT}/{doc_name}")

    name = str(design.get("name") or "").strip() or f"synth_{modality}_{domain}"
    spec: dict[str, Any] = {
        "modality": modality,
        "domain": domain,
        "count": raw_count,
        "seed": raw_seed,
        "languages": languages,
        "difficulty": difficulty,
        "perturb_profile": perturb_profile,
        "field_schema": field_schema,
        "tts_backend": tts_backend,
        "allow_training_with_cloud_tts": allow_training_with_cloud_tts,
        "extra": extra,
    }
    return {
        "name": name,
        "hosted": True,
        "spec": spec,
        "samples": sample_paths,
    }


def _env_or_setting(env_name: str, setting_name: str | None = None) -> str:
    val = str(os.environ.get(env_name) or "").strip()
    if val:
        return val
    if setting_name:
        return str(getattr(settings, setting_name, "") or "").strip()
    return ""


def _mint_vertex_tts_access_token() -> str | None:
    """Mint a short-lived Google OAuth2 access token on the Platform host.

    Uses ``google.auth.default`` (backed by ``GOOGLE_APPLICATION_CREDENTIALS`` or host
    ADC/Workload Identity) so host filesystem credential paths are never forwarded into
    E2B sandboxes. Returns ``None`` cleanly when credentials are unavailable.
    """
    creds_path = _env_or_setting("GOOGLE_APPLICATION_CREDENTIALS")
    project = _env_or_setting("GOOGLE_CLOUD_PROJECT") or _env_or_setting(
        "VERTEX_PROJECT_ID"
    )
    if not creds_path and not project:
        return None
    try:
        import google.auth
        import google.auth.transport.requests

        credentials, _detected_project = google.auth.default(
            scopes=_VERTEX_TTS_OAUTH_SCOPES
        )
        if not credentials.valid or not getattr(credentials, "token", None):
            credentials.refresh(google.auth.transport.requests.Request())
        token = str(getattr(credentials, "token", "") or "").strip()
        return token or None
    except Exception:  # noqa: BLE001 - unconfigured or unavailable host GCP creds
        return None


def _vertex_tts_env() -> dict[str, str]:
    """Build sandbox-safe Vertex TTS env vars without forwarding host credential paths."""
    env: dict[str, str] = {}
    project = _env_or_setting("GOOGLE_CLOUD_PROJECT") or _env_or_setting(
        "VERTEX_PROJECT_ID"
    )
    if project:
        env["GOOGLE_CLOUD_PROJECT"] = project
    location = _env_or_setting("GOOGLE_CLOUD_LOCATION") or _env_or_setting(
        "VERTEX_LOCATION"
    )
    if location:
        env["GOOGLE_CLOUD_LOCATION"] = location
    for var in (
        "VERTEX_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_API_KEY",
    ):
        val = _env_or_setting(var)
        if val:
            env[var] = val
    if not any(
        k in env
        for k in (
            "VERTEX_TTS_ACCESS_TOKEN",
            "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
            "GOOGLE_CLOUD_TTS_API_KEY",
        )
    ):
        minted = _mint_vertex_tts_access_token()
        if minted:
            env["VERTEX_TTS_ACCESS_TOKEN"] = minted
    return env


def _gemini_tts_env() -> dict[str, str]:
    env: dict[str, str] = {}
    gemini_key = _env_or_setting("GEMINI_API_KEY")
    if gemini_key:
        env["GEMINI_API_KEY"] = gemini_key
    google_key = _env_or_setting("GOOGLE_API_KEY")
    if google_key and "GEMINI_API_KEY" not in env:
        env["GOOGLE_API_KEY"] = google_key
    return env


def _cartesia_tts_env() -> dict[str, str]:
    key = _env_or_setting("CARTESIA_API_KEY", "CARTESIA_API_KEY")
    return {"CARTESIA_API_KEY": key} if key else {}


def platform_tts_env_and_egress(
    tts_backend: str = "auto",
) -> tuple[dict[str, str], list[str]]:
    """Resolve Future AGI's existing platform TTS env vars and ONLY the chosen TTS egress host.

    Priority for ``"auto"`` matches ALK's ``resolve_tts_backend``:
    Vertex -> Gemini -> Cartesia. Never includes ElevenLabs or OpenAI keys/hosts,
    and never forwards host filesystem paths (like ``GOOGLE_APPLICATION_CREDENTIALS``).
    """
    cleaned = str(tts_backend or "auto").strip().lower()
    if is_excluded_tts_backend(cleaned):
        raise HostedHarnessError(
            "excluded_tts_backend", ELEVENLABS_REFUSAL_MESSAGE, status_code=400
        )
    if cleaned not in ALLOWED_TTS_BACKENDS:
        raise HostedHarnessError(
            "invalid_tts_backend",
            f"Unsupported tts_backend {tts_backend!r}; expected one of {sorted(ALLOWED_TTS_BACKENDS)}.",
            status_code=400,
        )

    if cleaned == "vertex":
        return _vertex_tts_env(), [TTS_EGRESS_HOST_BY_BACKEND["vertex"]]
    if cleaned == "gemini":
        return _gemini_tts_env(), [TTS_EGRESS_HOST_BY_BACKEND["gemini"]]
    if cleaned == "cartesia":
        return _cartesia_tts_env(), [TTS_EGRESS_HOST_BY_BACKEND["cartesia"]]

    # Auto priority: Vertex (only with usable token/key) -> Gemini -> Cartesia.
    vertex_env = _vertex_tts_env()
    has_vertex_auth = any(
        k in vertex_env
        for k in (
            "VERTEX_TTS_ACCESS_TOKEN",
            "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
            "GOOGLE_CLOUD_TTS_API_KEY",
        )
    )
    if has_vertex_auth:
        return vertex_env, [TTS_EGRESS_HOST_BY_BACKEND["vertex"]]
    gemini_env = _gemini_tts_env()
    if gemini_env:
        return gemini_env, [TTS_EGRESS_HOST_BY_BACKEND["gemini"]]
    cartesia_env = _cartesia_tts_env()
    if cartesia_env:
        return cartesia_env, [TTS_EGRESS_HOST_BY_BACKEND["cartesia"]]
    return {}, []


def _resolve_contained_path(output_dir: Path, raw_value: Any, default_rel: str) -> Path:
    root = output_dir.resolve()
    direct = (root / default_rel).resolve()
    if direct.exists() and direct.is_relative_to(root):
        return direct
    if isinstance(raw_value, str) and raw_value.strip():
        candidate_raw = Path(raw_value.strip())
        candidate = (
            candidate_raw.resolve()
            if candidate_raw.is_absolute()
            else (root / candidate_raw).resolve()
        )
        if candidate.is_relative_to(root) and candidate.exists():
            return candidate
    raise HostedHarnessError(
        "synthetic_output_missing",
        f"Expected synthetic output path {default_rel!r} is missing from output directory.",
        status_code=422,
    )


def _upload_corpus_tree(
    *,
    output_dir: Path,
    corpus_doc: Mapping[str, Any],
    bucket: str,
    prefix: str,
) -> int:
    from tfc.utils.storage_client import get_storage_client

    client = get_storage_client()
    root = output_dir.resolve()
    rel_paths: list[str] = []
    seen: set[str] = set()
    for section in ("sources", "shards"):
        entries = corpus_doc.get(section) or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            rel = _safe_relative_path(entry.get("path"), field_name=f"{section} path")
            if rel not in seen:
                seen.add(rel)
                rel_paths.append(rel)

    uploaded = 0
    for rel in rel_paths:
        local_path = (root / PurePosixPath(rel)).resolve()
        if not local_path.is_relative_to(root) or not local_path.is_file():
            raise HostedHarnessError(
                "synthetic_output_missing",
                f"Synthetic corpus file {rel!r} is missing from output directory.",
                status_code=422,
            )
        body = local_path.read_bytes()
        object_key = _join_prefix(prefix, rel)
        content_type = (
            "application/octet-stream"
            if not rel.endswith(".json")
            else "application/json"
        )
        client.put_object(
            bucket,
            object_key,
            io.BytesIO(body),
            len(body),
            content_type=content_type,
        )
        uploaded += 1
    return uploaded


def _write_verified_files(files: Mapping[str, bytes], dest: Path) -> None:
    root = dest.resolve()
    root.mkdir(parents=True, exist_ok=True)
    for rel, body in files.items():
        safe_rel = _safe_relative_path(rel, field_name="archive member")
        target = (root / PurePosixPath(safe_rel)).resolve()
        if not target.is_relative_to(root):
            raise HostedHarnessError(
                "synthetic_output_invalid",
                f"Archive member escapes extraction directory: {rel!r}",
                status_code=422,
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)


def _is_cloud_tts_result(
    result: Mapping[str, Any],
    design_job: Any,
    corpus_meta: Mapping[str, Any] | None = None,
) -> bool:
    modality = str(result.get("modality") or "").strip()
    if not modality:
        try:
            modality = str(
                _extract_design_dict(design_job).get("modality") or ""
            ).strip()
        except HostedHarnessError:
            modality = ""
    raw_tts = result.get("tts_backend")
    if raw_tts is None and isinstance(corpus_meta, Mapping):
        raw_tts = corpus_meta.get("tts_backend")
    tts = str(raw_tts or "").strip().lower()
    if tts and tts not in _LOCAL_TTS_BACKENDS:
        return True
    if modality == SYNTHETIC_MODALITY_SPEECH_ASR and tts not in _LOCAL_TTS_BACKENDS:
        return True
    return False


def _resolve_evaluation_only(
    result: Mapping[str, Any],
    *,
    design_job: Any,
    corpus_meta: Mapping[str, Any] | None = None,
) -> bool:
    """Resolve ``evaluation_only`` fail-closed for speech / cloud-TTS builds (Decision #3)."""
    cloud_tts = _is_cloud_tts_result(result, design_job, corpus_meta)
    raw = result.get("evaluation_only")
    if raw is None and isinstance(corpus_meta, Mapping):
        raw = corpus_meta.get("evaluation_only")
    if raw is None:
        return cloud_tts
    if cloud_tts:
        return True
    return bool(raw)


def _settle_corpus_bundle(
    design_job: Any,
    *,
    output_dir: Path,
    result: Mapping[str, Any],
    organization: Any,
) -> dict[str, Any]:
    if str(result.get("license_spdx") or "").strip() != SYNTHETIC_CORPUS_LICENSE:
        raise HostedHarnessError(
            "synthetic_license_invalid",
            f"Synthetic corpus must declare license_spdx={SYNTHETIC_CORPUS_LICENSE!r}.",
            status_code=422,
        )

    env_dir = _resolve_contained_path(
        output_dir, result.get("environment_dir"), "environment"
    )
    suite_dir = _resolve_contained_path(output_dir, result.get("suite_dir"), "suite")

    try:
        corpus_doc = json.loads((suite_dir / "corpus.json").read_text(encoding="utf-8"))
        suite_doc = json.loads((suite_dir / "suite.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HostedHarnessError(
            "synthetic_output_invalid",
            f"Synthetic corpus output is missing valid suite.json/corpus.json: {exc}",
            status_code=422,
        ) from exc

    corpus_meta = suite_doc.get("corpus") if isinstance(suite_doc, Mapping) else None
    license_doc = (
        corpus_meta.get("license") if isinstance(corpus_meta, Mapping) else None
    )
    license_info = validate_corpus_license(
        license_doc,
        is_system_release=False,
        suite_name=str(suite_doc.get("name") or ""),
    )
    if license_info["spdx"] != SYNTHETIC_CORPUS_LICENSE:
        raise HostedHarnessError(
            "synthetic_license_invalid",
            f"Synthetic corpus manifest license must be {SYNTHETIC_CORPUS_LICENSE!r}.",
            status_code=422,
        )

    snapshot = str(corpus_doc.get("snapshot") or result.get("snapshot") or "").strip()
    try:
        snap12 = _snapshot12(snapshot)
    except ValueError as exc:
        raise HostedHarnessError(
            "synthetic_output_invalid", str(exc), status_code=422
        ) from exc

    org_id = getattr(organization, "id", organization)
    bucket = _platform_corpus_bucket()
    prefix = f"synthetic/{org_id}/{snap12}"

    uploaded_count = _upload_corpus_tree(
        output_dir=output_dir,
        corpus_doc=corpus_doc,
        bucket=bucket,
        prefix=prefix,
    )

    workspace = getattr(design_job, "workspace", None)
    environment, suite = register_release(
        env_dir,
        suite_dir,
        organization=organization,
        workspace=workspace,
    )

    source, _created = HarnessCorpusSource.no_workspace_objects.update_or_create(
        suite=suite,
        deleted=False,
        defaults={
            "organization": organization,
            "provider": HarnessCorpusSource.Provider.PLATFORM,
            "bucket": bucket,
            "prefix": prefix,
            "endpoint": "",
            "region": "",
            "secret_name": "",
            "license_spdx": SYNTHETIC_CORPUS_LICENSE,
            "commercial_use": bool(license_info["commercial_use"]),
            "license_sha256": str(license_info["text_sha256"]),
            "acknowledged_at": timezone.now(),
        },
    )

    counts_raw = result.get("counts_by_split")
    counts_by_split: dict[str, int] = (
        {
            str(k): int(v)
            for k, v in counts_raw.items()
            if isinstance(v, int) and not isinstance(v, bool)
        }
        if isinstance(counts_raw, Mapping)
        else {}
    )
    total_tasks = sum(counts_by_split.values())
    modality = str(result.get("modality") or "").strip() or None
    evaluation_only = _resolve_evaluation_only(
        result,
        design_job=design_job,
        corpus_meta=corpus_meta if isinstance(corpus_meta, Mapping) else None,
    )
    return {
        "environment": {
            "id": str(environment.id),
            "digest": environment.digest,
            "name": environment.name,
        },
        "suite": {
            "id": str(suite.id),
            "digest": suite.digest,
            "name": suite.name,
            "scenarios": total_tasks,
        },
        "modality": modality,
        "bundle_kind": "corpus",
        "snapshot": snapshot,
        "corpus_source_id": str(source.id),
        "corpus_prefix": prefix,
        "uploaded_objects": uploaded_count,
        "license_spdx": SYNTHETIC_CORPUS_LICENSE,
        "evaluation_only": evaluation_only,
        "counts_by_split": counts_by_split,
    }


def _settle_runner_bundle(
    design_job: Any,
    *,
    output_dir: Path,
    result: Mapping[str, Any],
    organization: Any,
) -> dict[str, Any]:
    env_tarball = _resolve_contained_path(
        output_dir,
        result.get("environment_tarball"),
        "environment_release.tar.gz",
    )
    suite_tarball = _resolve_contained_path(
        output_dir,
        result.get("suite_tarball"),
        "suite_release.tar.gz",
    )

    _env_manifest, env_files = _verify_sealed_tarball(
        env_tarball.read_bytes(),
        manifest_filename="release.json",
        expected_schema=ENVIRONMENT_RELEASE_SCHEMA,
    )
    _suite_manifest, suite_files = _verify_sealed_tarball(
        suite_tarball.read_bytes(),
        manifest_filename="suite.json",
        expected_schema=SUITE_RELEASE_SCHEMA,
    )

    workspace = getattr(design_job, "workspace", None)
    with tempfile.TemporaryDirectory(prefix="synth-runner-settle-") as tmpdir:
        tmp_root = Path(tmpdir)
        env_dir = tmp_root / "environment"
        suite_dir = tmp_root / "suite"
        _write_verified_files(env_files, env_dir)
        _write_verified_files(suite_files, suite_dir)
        environment, suite = register_release(
            env_dir,
            suite_dir,
            organization=organization,
            workspace=workspace,
        )

    counts_raw = result.get("counts_by_split")
    counts_by_split: dict[str, int] = (
        {
            str(k): int(v)
            for k, v in counts_raw.items()
            if isinstance(v, int) and not isinstance(v, bool)
        }
        if isinstance(counts_raw, Mapping)
        else {}
    )
    modality = str(result.get("modality") or "").strip() or None
    evaluation_only = _resolve_evaluation_only(result, design_job=design_job)
    return {
        "environment": {
            "id": str(environment.id),
            "digest": environment.digest,
            "name": environment.name,
        },
        "suite": {
            "id": str(suite.id),
            "digest": suite.digest,
            "name": suite.name,
            "scenarios": len(suite.personas) or sum(counts_by_split.values()),
        },
        "modality": modality,
        "bundle_kind": "runner",
        "snapshot": str(result.get("snapshot") or suite.digest),
        "license_spdx": str(result.get("license_spdx") or SYNTHETIC_CORPUS_LICENSE),
        "evaluation_only": evaluation_only,
        "counts_by_split": counts_by_split,
    }


def settle_synthetic_output(
    design_job: Any, *, output_dir: Path, organization: Any
) -> dict[str, Any]:
    """Settle a completed synthetic modality job from ``<output_dir>/result.json``."""
    root = Path(output_dir)
    result_path = root / "result.json"
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HostedHarnessError(
            "synthetic_result_missing",
            f"Synthetic job wrote no valid result.json: {exc}",
            status_code=422,
        ) from exc

    if not isinstance(result, Mapping):
        raise HostedHarnessError(
            "synthetic_result_invalid",
            "Synthetic result.json must decode to a JSON object.",
            status_code=422,
        )
    if result.get("schema_version") != SYNTH_JOB_RESULT_SCHEMA:
        raise HostedHarnessError(
            "synthetic_result_invalid",
            f"Unexpected synthetic result schema_version {result.get('schema_version')!r}; "
            f"expected {SYNTH_JOB_RESULT_SCHEMA!r}.",
            status_code=422,
        )

    bundle_kind = str(result.get("bundle_kind") or "").strip()
    if bundle_kind == "corpus":
        return _settle_corpus_bundle(
            design_job, output_dir=root, result=result, organization=organization
        )
    if bundle_kind == "runner":
        return _settle_runner_bundle(
            design_job, output_dir=root, result=result, organization=organization
        )
    raise HostedHarnessError(
        "synthetic_result_invalid",
        f"Unsupported synthetic bundle_kind {bundle_kind!r}; expected 'corpus' or 'runner'.",
        status_code=422,
    )


DEFAULT_ALK_RUNNER_PYTHON = "/opt/alk-venv/bin/python"
PROCEDURAL_SYNTH_TIMEOUT_SECONDS = 1800


def resolve_alk_runner_python(python_executable: str | None = None) -> str:
    """Resolve the isolated ALK venv Python interpreter (``ALK_RUNNER_PYTHON``).

    The Django backend image deliberately does NOT bundle ``fi.alk``; ALK runs in
    the dedicated ``/opt/alk-venv`` venv on ``simulation_runner`` workers.
    """
    raw = str(
        python_executable
        or os.getenv("ALK_RUNNER_PYTHON")
        or getattr(settings, "ALK_RUNNER_PYTHON", "")
        or ""
    ).strip()
    if raw:
        candidate = Path(raw)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise HostedHarnessError(
            "procedural_synth_worker_unavailable",
            f"Configured ALK_RUNNER_PYTHON is not executable: {raw}",
            status_code=503,
        )
    default = Path(DEFAULT_ALK_RUNNER_PYTHON)
    if default.is_file() and os.access(default, os.X_OK):
        return str(default)
    raise HostedHarnessError(
        "procedural_synth_worker_unavailable",
        "ALK_RUNNER_PYTHON is not configured and /opt/alk-venv/bin/python is not installed in this worker.",
        status_code=503,
    )


def run_procedural_synth_worker(
    design_job: Any,
    *,
    out_dir: Path,
    python_executable: str | None = None,
    timeout_seconds: int = PROCEDURAL_SYNTH_TIMEOUT_SECONDS,
) -> Path:
    """Run solver-backed ``procedural_sim`` generation in the isolated ALK worker venv.

    Per Founder Decision #2, ``ortools`` and ``highspy`` are NOT baked into the E2B
    ``hosted`` runtime image; procedural generation runs outside E2B by spawning
    ``ALK_RUNNER_PYTHON -m fi.alk.synth.hosted`` (never importing ``fi.alk`` in the
    Django backend process).
    """
    job_spec = build_synth_job_spec(design_job)
    modality = job_spec["spec"]["modality"]
    if modality != SYNTHETIC_MODALITY_PROCEDURAL_SIM:
        raise HostedHarnessError(
            "synthetic_worker_modality_invalid",
            f"run_procedural_synth_worker only accepts {SYNTHETIC_MODALITY_PROCEDURAL_SIM!r}, "
            f"got {modality!r}.",
            status_code=400,
        )

    alk_python = resolve_alk_runner_python(python_executable)
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="procedural-synth-job-") as staging:
        job_path = Path(staging) / "synth-job.json"
        job_path.write_text(
            json.dumps(job_spec, indent=2, sort_keys=True), encoding="utf-8"
        )
        cmd = [
            alk_python,
            "-m",
            "fi.alk.synth.hosted",
            "--job",
            str(job_path),
            "--output",
            str(target_dir),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_seconds,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise HostedHarnessError(
                "procedural_synth_worker_unavailable",
                f"Unable to execute ALK runner interpreter {alk_python}: {exc}",
                status_code=503,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise HostedHarnessError(
                "procedural_synth_worker_timeout",
                f"Procedural synthesis exceeded {timeout_seconds}s worker timeout.",
                status_code=504,
            ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        lower = detail.lower()
        if (
            "no module named" in lower
            and ("fi.alk" in lower or "ortools" in lower or "highspy" in lower)
        ) or "[bench-or]" in lower:
            raise HostedHarnessError(
                "procedural_synth_worker_unavailable",
                f"ALK runner venv lacks required procedural synthesis dependencies: {detail[:500]}",
                status_code=503,
            )
        raise HostedHarnessError(
            "procedural_synth_worker_failed",
            f"Procedural synthesis failed (exit {proc.returncode}): {detail[:500]}",
            status_code=422,
        )
    if not (target_dir / "result.json").is_file():
        raise HostedHarnessError(
            "synthetic_result_missing",
            "Procedural synthesis completed without writing result.json.",
            status_code=422,
        )
    return target_dir
